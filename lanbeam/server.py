"""LanBeam HTTP server: token-protected LAN file sharing.

Standard library only. Uploads are parsed by hand (no ``cgi`` module)
and streamed to disk so large files are never held in memory.
"""

from __future__ import annotations

import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import socket
import tempfile
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
TEMP_PREFIX = ".lanbeam-upload-"
_CHUNK = 64 * 1024
_DEFAULT_MAX_UPLOAD = 2 * 1024 * 1024 * 1024  # 2 GiB request body


@dataclass(frozen=True)
class ServerConfig:
    root: Path
    token: str
    readonly: bool = False
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD
    quiet: bool = False


def generate_token() -> str:
    return secrets.token_urlsafe(16)


def validate_token(token: str) -> str:
    if not TOKEN_RE.match(token):
        raise ValueError(
            "token must be 4-128 characters of letters, digits, '-' or '_'"
        )
    return token


def detect_lan_ip() -> str:
    """Best-effort LAN IPv4 address of this machine."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # No packet is actually sent for a UDP connect; this only makes
        # the OS pick the outbound interface.
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def sanitize_filename(name: str) -> str:
    """Reduce an uploaded filename to a safe plain basename."""
    # Strip any directory part, for both POSIX and Windows separators.
    name = name.replace("\\", "/").split("/")[-1]
    name = name.replace("\x00", "")
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127)
    name = re.sub(r'[<>:"|?*]', "_", name)
    name = name.strip().strip(".").strip()
    if name in ("", ".", ".."):
        return ""
    # Windows reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9)
    # cannot be created as files there, with or without an extension.
    stem = name.partition(".")[0].strip().upper()
    if stem in ("CON", "PRN", "AUX", "NUL") or re.fullmatch(
        r"(COM|LPT)[1-9]", stem
    ):
        name = "_" + name
    # Cap at 200 bytes of UTF-8, preserving the extension where possible.
    encoded = name.encode("utf-8")
    if len(encoded) > 200:
        stem, dot, ext = name.rpartition(".")
        if dot and stem and len(ext.encode("utf-8")) <= 20:
            budget = 200 - len(ext.encode("utf-8")) - 1
            stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore")
            name = f"{stem}.{ext}"
        else:
            name = encoded[:200].decode("utf-8", "ignore")
    return name


def resolve_inside(root: Path, rel: str) -> Path:
    """Resolve ``rel`` under ``root``; raise PermissionError on escape.

    Symlinks are resolved too, so a link pointing outside the shared
    directory is rejected just like a ``..`` path.
    """
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or "\x00" in rel:
        raise PermissionError(rel)
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(rel)
    return candidate


def clean_rel_dir(rel_dir: str) -> str:
    """Normalise a user-supplied directory parameter.

    ``""``, ``"/"`` and ``"."`` all mean the shared root; redundant
    separators and ``.`` components are dropped so entry paths stay
    clean. ``..`` components are kept so :func:`resolve_inside` can
    reject them.
    """
    parts = [p for p in rel_dir.replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts)


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"  # pragma: no cover


class RangeNotSatisfiable(Exception):
    pass


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse a single-range ``Range`` header.

    Returns inclusive ``(start, end)``, ``None`` when the header should
    be ignored (absent, malformed, or multi-range), and raises
    :class:`RangeNotSatisfiable` for a well-formed range outside the file.
    """
    if not header:
        return None
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec:  # multi-range: ignore and serve the whole file
        return None
    match = re.fullmatch(r"(\d*)-(\d*)", spec)
    if not match or (match.group(1) == "" and match.group(2) == ""):
        return None
    first, last = match.group(1), match.group(2)
    if size == 0:
        raise RangeNotSatisfiable(header)

    def capped(digits: str) -> int:
        # A Range bound with thousands of digits is simply "huge";
        # int() would raise ValueError past Python's digit limit.
        return int(digits) if len(digits) <= 18 else 10**18

    if first == "":  # suffix range: last N bytes
        count = capped(last)
        if count == 0:
            raise RangeNotSatisfiable(header)
        return (max(0, size - count), size - 1)
    start = capped(first)
    if start >= size:
        raise RangeNotSatisfiable(header)
    end = size - 1 if last == "" else min(capped(last), size - 1)
    if end < start:
        raise RangeNotSatisfiable(header)
    return (start, end)


# --------------------------------------------------------------------------
# Hand-rolled streaming multipart/form-data parser
# --------------------------------------------------------------------------


class MultipartError(Exception):
    pass


class _MultipartReader:
    """Incremental multipart parser that streams part bodies to a sink."""

    def __init__(self, rfile: BinaryIO, content_length: int, boundary: bytes):
        self._rfile = rfile
        self._remaining = content_length
        self._boundary = boundary
        self._buffer = bytearray()

    def _fill(self) -> bool:
        if self._remaining <= 0:
            return False
        chunk = self._rfile.read(min(_CHUNK, self._remaining))
        if not chunk:
            self._remaining = 0
            return False
        self._remaining -= len(chunk)
        self._buffer.extend(chunk)
        return True

    def _ensure(self, count: int) -> None:
        while len(self._buffer) < count:
            if not self._fill():
                raise MultipartError("unexpected end of upload body")

    def _read_until(self, needle: bytes, limit: int) -> bytes:
        while True:
            idx = self._buffer.find(needle)
            if idx >= 0:
                data = bytes(self._buffer[:idx])
                del self._buffer[: idx + len(needle)]
                return data
            if len(self._buffer) > limit:
                raise MultipartError("multipart section too large")
            if not self._fill():
                raise MultipartError("unexpected end of upload body")

    def _stream_until_delimiter(self, sink: Callable[[bytes], None]) -> None:
        needle = b"\r\n--" + self._boundary
        keep = len(needle) - 1  # tail that might be a partial needle
        while True:
            idx = self._buffer.find(needle)
            if idx >= 0:
                if idx:
                    sink(bytes(self._buffer[:idx]))
                del self._buffer[: idx + len(needle)]
                return
            safe = len(self._buffer) - keep
            if safe > 0:
                sink(bytes(self._buffer[:safe]))
                del self._buffer[:safe]
            if not self._fill():
                raise MultipartError("upload body ended inside a part")

    def parse(
        self,
        on_field: Callable[[str, bytes], None],
        on_file_start: Callable[[str, str], Callable[[bytes], None] | None],
        on_file_end: Callable[[], None],
    ) -> None:
        """Parse the whole body.

        ``on_file_start(name, filename)`` returns a sink for the file's
        bytes, or ``None`` to discard the part.
        """
        opening = b"--" + self._boundary
        self._ensure(len(opening))
        if bytes(self._buffer[: len(opening)]) != opening:
            raise MultipartError("body does not start with the boundary")
        del self._buffer[: len(opening)]

        while True:
            self._ensure(2)
            marker = bytes(self._buffer[:2])
            del self._buffer[:2]
            if marker == b"--":
                return  # final boundary; any epilogue is ignored
            if marker != b"\r\n":
                raise MultipartError("malformed boundary line")

            raw_headers = self._read_until(b"\r\n\r\n", 64 * 1024)
            disposition = ""
            for line in raw_headers.split(b"\r\n"):
                if b":" in line:
                    key, _, value = line.partition(b":")
                    if key.strip().lower() == b"content-disposition":
                        disposition = value.strip().decode("utf-8", "replace")
            params = _parse_disposition_params(disposition)
            name = params.get("name", "")
            filename = params.get("filename")

            if filename is None:
                collected = bytearray()

                def collect(data: bytes, _buf: bytearray = collected) -> None:
                    _buf.extend(data)
                    if len(_buf) > 1024 * 1024:
                        raise MultipartError("form field too large")

                self._stream_until_delimiter(collect)
                on_field(name, bytes(collected))
            else:
                sink = on_file_start(name, filename)
                self._stream_until_delimiter(sink if sink else (lambda _d: None))
                on_file_end()


def _parse_disposition_params(disposition: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for match in re.finditer(r';\s*([A-Za-z0-9_-]+)="((?:[^"\\]|\\.)*)"', disposition):
        value = match.group(2).replace('\\"', '"').replace("\\\\", "\\")
        params[match.group(1).lower()] = value
    # RFC 5987 filename* (UTF-8) wins over the plain filename when present.
    star = re.search(r";\s*filename\*=UTF-8''([^;]+)", disposition, re.IGNORECASE)
    if star:
        params["filename"] = unquote(star.group(1).strip().strip('"'))
    return params


def _extract_boundary(content_type: str) -> bytes | None:
    if not content_type.lower().startswith("multipart/form-data"):
        return None
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type)
    if not match:
        return None
    boundary = (match.group(1) or match.group(2)).encode("utf-8", "replace")
    if not (1 <= len(boundary) <= 200):
        return None
    return boundary


def _unique_destination(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem, dot, ext = filename.rpartition(".")
    if dot and stem:
        base, suffix = stem, f".{ext}"
    else:
        base, suffix = filename, ""
    counter = 1
    while True:
        candidate = directory / f"{base} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

_PAGE_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"Segoe UI",Roboto,"PingFang SC",
"Microsoft YaHei",sans-serif;background:#0f172a;color:#e2e8f0}
main{max-width:720px;margin:0 auto;padding:20px 16px 48px}
h1{font-size:22px;margin:8px 0 4px}
.sub{color:#94a3b8;font-size:13px;margin:0 0 18px;word-break:break-all}
.card{background:#1e293b;border:1px solid #334155;border-radius:14px;
padding:14px 16px;margin-bottom:14px}
a{color:#38bdf8;text-decoration:none}
.row{display:flex;align-items:center;gap:10px;padding:10px 2px;
border-bottom:1px solid #334155}
.row:last-child{border-bottom:none}
.icon{font-size:18px;flex:none}
.name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}
.meta{color:#94a3b8;font-size:12px;flex:none}
input[type=file]{width:100%;margin:8px 0;color:#e2e8f0}
button{background:#0284c7;color:#fff;border:none;border-radius:10px;
padding:11px 22px;font-size:15px;cursor:pointer;width:100%}
.empty{color:#94a3b8;text-align:center;padding:18px 0}
.badge{display:inline-block;background:#334155;border-radius:999px;
padding:2px 10px;font-size:12px;color:#cbd5e1}
"""


def _page(title: str, body: str) -> bytes:
    doc = (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_PAGE_CSS}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )
    return doc.encode("utf-8")


class LanBeamServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, config: ServerConfig):
        self.config = config
        super().__init__(address, _make_handler(config))


class _LanBeamServerV6(LanBeamServer):
    address_family = socket.AF_INET6


def create_server(
    directory: str | Path,
    host: str = "0.0.0.0",
    port: int = 8765,
    token: str | None = None,
    readonly: bool = False,
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD,
    quiet: bool = False,
) -> LanBeamServer:
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"shared directory does not exist: {root}")
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    if max_upload_bytes <= 0:
        raise ValueError("max_upload_bytes must be positive")
    config = ServerConfig(
        root=root,
        token=validate_token(token) if token else generate_token(),
        readonly=readonly,
        max_upload_bytes=max_upload_bytes,
        quiet=quiet,
    )
    server_cls = _LanBeamServerV6 if ":" in host else LanBeamServer
    return server_cls((host, port), config)


def _make_handler(config: ServerConfig):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LanBeam/0.1"
        protocol_version = "HTTP/1.1"

        # -- plumbing --------------------------------------------------
        def log_message(self, fmt, *args):  # noqa: A002 - stdlib name
            if not config.quiet:
                super().log_message(fmt, *args)

        def _send(
            self,
            status: int,
            body: bytes = b"",
            content_type: str = "text/plain; charset=utf-8",
            extra: dict[str, str] | None = None,
            head_only: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; "
                "form-action 'self'; base-uri 'none'",
            )
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body and not head_only:
                self.wfile.write(body)

        def _error(self, status: int, message: str, head_only: bool = False):
            body = _page(
                f"{status}",
                f"<h1>{status}</h1><p class='sub'>{html.escape(message)}</p>",
            )
            self._send(status, body, "text/html; charset=utf-8", head_only=head_only)

        def _route(self) -> tuple[list[str], dict] | None:
            """Return (path segments after the token, query) or None.

            Anything without the exact token is a plain 404 so the
            service does not confirm that a token path exists.
            """
            split = urlsplit(self.path)
            segments = [unquote(s) for s in split.path.split("/") if s != ""]
            if (
                len(segments) < 2
                or segments[0] != "t"
                # Compare as bytes: compare_digest rejects non-ASCII str,
                # and a junk token must be a plain 404, not a dropped
                # connection.
                or not hmac.compare_digest(
                    segments[1].encode("utf-8", "replace"),
                    config.token.encode("ascii"),
                )
            ):
                return None
            return segments[2:], parse_qs(split.query)

        # -- GET / HEAD -------------------------------------------------
        def do_GET(self):
            self._handle_get(head_only=False)

        def do_HEAD(self):
            self._handle_get(head_only=True)

        def _handle_get(self, head_only: bool):
            routed = self._route()
            if routed is None:
                self._error(404, "Not found / 未找到", head_only)
                return
            rest, query = routed
            if rest == []:
                self._list_page(query.get("dir", [""])[0], head_only)
            elif rest == ["api", "files"]:
                self._list_json(query.get("dir", [""])[0], head_only)
            elif rest and rest[0] == "files" and len(rest) >= 2:
                self._download("/".join(rest[1:]), head_only)
            else:
                self._error(404, "Not found / 未找到", head_only)

        def _entries(self, rel_dir: str):
            rel_dir = clean_rel_dir(rel_dir)
            directory = resolve_inside(config.root, rel_dir)
            if not directory.is_dir():
                raise FileNotFoundError(rel_dir)
            entries = []
            with os.scandir(directory) as it:
                for entry in it:
                    if entry.name.startswith(TEMP_PREFIX):
                        continue
                    if entry.is_symlink():
                        # Never list a symlink that escapes the shared
                        # root (or is broken): its target's size/mtime
                        # would leak, and opening it is rejected anyway.
                        target = Path(entry.path).resolve()
                        if target != config.root and (
                            config.root not in target.parents
                            or not target.exists()
                        ):
                            continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                        stat = entry.stat(follow_symlinks=True)
                        size, mtime = stat.st_size, stat.st_mtime
                    except OSError:
                        is_dir, size, mtime = False, 0, 0
                    rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    entries.append(
                        {
                            "name": entry.name,
                            "path": rel,
                            "is_dir": is_dir,
                            "size": size,
                            "mtime": mtime,
                        }
                    )
            entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
            return directory, entries

        def _list_json(self, rel_dir: str, head_only: bool):
            rel_dir = clean_rel_dir(rel_dir)
            try:
                _, entries = self._entries(rel_dir)
            except PermissionError:
                self._error(403, "Forbidden / 禁止访问", head_only)
                return
            except FileNotFoundError:
                self._error(404, "Not found / 未找到", head_only)
                return
            body = json.dumps(
                {"dir": rel_dir, "readonly": config.readonly, "entries": entries},
                ensure_ascii=False,
            ).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8",
                       head_only=head_only)

        def _list_page(self, rel_dir: str, head_only: bool):
            rel_dir = clean_rel_dir(rel_dir)
            try:
                _, entries = self._entries(rel_dir)
            except PermissionError:
                self._error(403, "Forbidden / 禁止访问", head_only)
                return
            except FileNotFoundError:
                self._error(404, "Not found / 未找到", head_only)
                return
            base = f"/t/{config.token}"
            rows = []
            if rel_dir:
                parent = rel_dir.rpartition("/")[0]
                href = f"{base}/" + (f"?dir={quote(parent)}" if parent else "")
                rows.append(
                    f"<div class='row'><span class='icon'>⬆️</span>"
                    f"<a class='name' href='{href}'>..</a></div>"
                )
            for entry in entries:
                if entry["is_dir"]:
                    href = f"{base}/?dir={quote(entry['path'])}"
                    rows.append(
                        f"<div class='row'><span class='icon'>📁</span>"
                        f"<a class='name' href='{href}'>"
                        f"{html.escape(entry['name'])}</a></div>"
                    )
                else:
                    href = f"{base}/files/{quote(entry['path'])}"
                    when = (
                        datetime.fromtimestamp(entry["mtime"]).strftime("%m-%d %H:%M")
                        if entry["mtime"]
                        else ""
                    )
                    rows.append(
                        f"<div class='row'><span class='icon'>📄</span>"
                        f"<a class='name' href='{href}' download>"
                        f"{html.escape(entry['name'])}</a>"
                        f"<span class='meta'>{human_size(entry['size'])}"
                        f" · {when}</span></div>"
                    )
            listing = "".join(rows) or "<div class='empty'>空目录 / Empty</div>"
            upload = ""
            if not config.readonly:
                upload = (
                    "<div class='card'><strong>上传文件 / Upload</strong>"
                    f"<form method='post' action='{base}/upload' "
                    "enctype='multipart/form-data'>"
                    f"<input type='hidden' name='dir' "
                    f"value='{html.escape(rel_dir, quote=True)}'>"
                    "<input type='file' name='file' multiple required>"
                    "<button type='submit'>上传 / Upload</button>"
                    "</form></div>"
                )
            mode = (
                "<span class='badge'>只读 / read-only</span>"
                if config.readonly
                else "<span class='badge'>可上传 / upload enabled</span>"
            )
            where = html.escape("/" + rel_dir if rel_dir else "/")
            body = _page(
                "LanBeam",
                f"<h1>📡 LanBeam</h1><p class='sub'>{where} {mode}</p>"
                f"{upload}<div class='card'>{listing}</div>",
            )
            self._send(200, body, "text/html; charset=utf-8", head_only=head_only)

        def _download(self, rel: str, head_only: bool):
            try:
                path = resolve_inside(config.root, rel)
            except PermissionError:
                self._error(403, "Forbidden / 禁止访问", head_only)
                return
            if not path.is_file():
                self._error(404, "Not found / 未找到", head_only)
                return
            # Open before sending headers so a file that vanished or
            # became unreadable after the check is a clean error,
            # not a truncated response.
            try:
                fh = open(path, "rb")
            except PermissionError:
                self._error(403, "Forbidden / 禁止访问", head_only)
                return
            except OSError:
                self._error(404, "Not found / 未找到", head_only)
                return
            size = os.fstat(fh.fileno()).st_size
            try:
                byte_range = parse_range(self.headers.get("Range"), size)
            except RangeNotSatisfiable:
                fh.close()
                self._send(
                    416,
                    b"Range not satisfiable",
                    extra={"Content-Range": f"bytes */{size}"},
                    head_only=head_only,
                )
                return
            start, end = byte_range if byte_range else (0, size - 1)
            length = max(0, end - start + 1) if size else 0
            content_type = (
                mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            )
            ascii_name = path.name.encode("ascii", "replace").decode().replace(
                '"', "_"
            )
            headers = {
                "Content-Disposition": (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{quote(path.name)}"
                ),
                "Accept-Ranges": "bytes",
            }
            status = 206 if byte_range else 200
            if byte_range:
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if head_only or length == 0:
                fh.close()
                return
            remaining = length
            with fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(_CHUNK, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(chunk)

        # -- POST (upload) ----------------------------------------------
        def do_POST(self):
            routed = self._route()
            if routed is None:
                self.close_connection = True
                self._error(404, "Not found / 未找到")
                return
            rest, query = routed
            if rest != ["upload"]:
                self.close_connection = True
                self._error(404, "Not found / 未找到")
                return
            if config.readonly:
                self.close_connection = True
                self._error(403, "Read-only mode / 只读模式，禁止上传")
                return
            boundary = _extract_boundary(self.headers.get("Content-Type", ""))
            if boundary is None:
                self.close_connection = True
                self._error(400, "Expected multipart/form-data")
                return
            length_header = self.headers.get("Content-Length")
            if length_header is None:
                self.close_connection = True
                self._error(411, "Content-Length required")
                return
            try:
                content_length = int(length_header)
            except ValueError:
                self.close_connection = True
                self._error(400, "Bad Content-Length")
                return
            if content_length < 0:
                self.close_connection = True
                self._error(400, "Bad Content-Length")
                return
            if content_length > config.max_upload_bytes:
                self.close_connection = True
                self._error(
                    413,
                    f"Upload too large / 文件过大（上限 "
                    f"{human_size(config.max_upload_bytes)}）",
                )
                return
            self._receive_upload(boundary, content_length, query)

        def _receive_upload(self, boundary: bytes, content_length: int, query):
            fields: dict[str, str] = {}
            pending: list[tuple[str, Path, int]] = []  # name, temp path, size
            current: dict = {}

            def on_field(name: str, data: bytes) -> None:
                fields[name] = data.decode("utf-8", "replace")

            def on_file_start(name: str, filename: str):
                safe = sanitize_filename(filename)
                if not safe:
                    current.clear()
                    return None  # empty file picker slot: discard
                fd, tmp = tempfile.mkstemp(
                    prefix=TEMP_PREFIX, dir=str(config.root)
                )
                fh = os.fdopen(fd, "wb")
                current.update(name=safe, path=Path(tmp), fh=fh, size=0)

                def sink(data: bytes) -> None:
                    fh.write(data)
                    current["size"] += len(data)

                return sink

            def on_file_end() -> None:
                if current:
                    current["fh"].close()
                    pending.append(
                        (current["name"], current["path"], current["size"])
                    )
                    current.clear()

            reader = _MultipartReader(self.rfile, content_length, boundary)
            try:
                reader.parse(on_field, on_file_start, on_file_end)
            except (MultipartError, OSError) as exc:
                if current.get("fh"):
                    current["fh"].close()
                for _, tmp, _ in pending:
                    tmp.unlink(missing_ok=True)
                if current.get("path"):
                    current["path"].unlink(missing_ok=True)
                self.close_connection = True
                self._error(400, f"Upload failed / 上传失败: {exc}")
                return

            if not pending:
                self._error(400, "No file received / 没有收到文件")
                return

            rel_dir = clean_rel_dir(fields.get("dir", ""))
            try:
                dest_dir = resolve_inside(config.root, rel_dir)
            except PermissionError:
                for _, tmp, _ in pending:
                    tmp.unlink(missing_ok=True)
                self._error(403, "Forbidden / 禁止访问")
                return
            if not dest_dir.is_dir():
                for _, tmp, _ in pending:
                    tmp.unlink(missing_ok=True)
                self._error(400, "Target directory does not exist / 目标目录不存在")
                return

            uploaded = []
            try:
                for safe_name, tmp, size in pending:
                    destination = _unique_destination(dest_dir, safe_name)
                    os.replace(tmp, destination)
                    rel = destination.relative_to(config.root).as_posix()
                    uploaded.append({"name": destination.name, "path": rel,
                                     "size": size})
            except OSError as exc:
                # Clean up temp files that never landed; files already
                # moved stay moved and are named in the error page.
                for _, tmp, _ in pending[len(uploaded):]:
                    tmp.unlink(missing_ok=True)
                done = ", ".join(u["path"] for u in uploaded) or "none"
                self._error(
                    500,
                    f"Upload failed / 上传失败: {exc} "
                    f"(already saved / 已保存: {done})",
                )
                return

            wants_json = (
                query.get("format", [""])[0] == "json"
                or "application/json" in self.headers.get("Accept", "")
            )
            if wants_json:
                body = json.dumps(
                    {"uploaded": uploaded}, ensure_ascii=False
                ).encode("utf-8")
                self._send(201, body, "application/json; charset=utf-8")
            else:
                items = "".join(
                    f"<div class='row'><span class='icon'>✅</span>"
                    f"<span class='name'>{html.escape(u['path'])}</span>"
                    f"<span class='meta'>{human_size(u['size'])}</span></div>"
                    for u in uploaded
                )
                back = f"/t/{config.token}/" + (
                    f"?dir={quote(rel_dir)}" if rel_dir else ""
                )
                body = _page(
                    "LanBeam 上传完成",
                    "<h1>✅ 上传完成 / Uploaded</h1>"
                    f"<div class='card'>{items}</div>"
                    f"<p><a href='{back}'>← 返回文件列表 / Back to files</a></p>",
                )
                self._send(201, body, "text/html; charset=utf-8")

        def _method_not_allowed(self):
            self.close_connection = True
            self._error(405, "Method not allowed")

        do_PUT = _method_not_allowed
        do_DELETE = _method_not_allowed
        do_PATCH = _method_not_allowed

    return Handler
