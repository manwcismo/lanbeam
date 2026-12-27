"""LanBeam command-line interface."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from . import __version__
from .server import create_server, detect_lan_ip, validate_token

__all__ = ["main", "build_parser"]


def _token_arg(value: str) -> str:
    try:
        return validate_token(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _port_arg(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"port must be an integer, got {value!r}"
        ) from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lanbeam",
        description=(
            "Share a folder over your LAN with a token-protected link. "
            "局域网文件快传：用带令牌的链接分享文件夹。"
        ),
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="folder to share (default: current directory) / 要共享的目录",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="bind address (default: 0.0.0.0, all interfaces)",
    )
    parser.add_argument(
        "--port",
        type=_port_arg,
        default=8765,
        help="port to listen on (default: 8765; 0 picks a free port)",
    )
    parser.add_argument(
        "--token",
        type=_token_arg,
        default=None,
        help="fixed access token (default: random each run)",
    )
    parser.add_argument(
        "--readonly",
        action="store_true",
        help="disable uploads / 只读模式，禁止上传",
    )
    parser.add_argument(
        "--max-upload-mb",
        type=float,
        default=2048,
        metavar="MB",
        help="maximum upload request size in MiB (default: 2048)",
    )
    parser.add_argument(
        "--version", action="version", version=f"lanbeam {__version__}"
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="do not log requests / 不打印请求日志",
    )
    return parser


def access_urls(host: str, port: int, token: str) -> list[str]:
    path = f"/t/{token}/"
    if host in ("0.0.0.0", "::", ""):
        urls = [f"http://127.0.0.1:{port}{path}"]
        lan_ip = detect_lan_ip()
        if lan_ip != "127.0.0.1":
            urls.append(f"http://{lan_ip}:{port}{path}")
        return urls
    display = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return [f"http://{display}:{port}{path}"]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    max_upload_bytes = (
        int(args.max_upload_mb * 1024 * 1024)
        if math.isfinite(args.max_upload_mb)
        else 0
    )
    if max_upload_bytes < 1:
        print(
            "error: --max-upload-mb must be a positive number "
            "(at least 1 byte)",
            file=sys.stderr,
        )
        return 2
    directory = Path(args.directory).expanduser()
    try:
        server = create_server(
            directory,
            host=args.host,
            port=args.port,
            token=args.token,
            readonly=args.readonly,
            max_upload_bytes=max_upload_bytes,
            quiet=args.quiet,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    config = server.config
    port = server.server_address[1]
    urls = access_urls(args.host, port, config.token)
    mode = "read-only 只读" if config.readonly else "upload enabled 可上传"
    print(f"📡 LanBeam sharing / 正在共享: {config.root}  ({mode})")
    print("Open on your phone (same Wi-Fi) / 手机连同一 Wi-Fi 后打开:")
    for url in urls:
        print(f"  {url}")
    print("Anyone with the link can access it — treat it like a password.")
    print("拿到链接的人都能访问，请当密码保管。按 Ctrl+C 停止。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. / 已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
