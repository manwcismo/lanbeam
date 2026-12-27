"""End-to-end tests: a real LanBeam server on a random port."""

import http.client
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from lanbeam.cli import build_parser, main as cli_main
from lanbeam.server import (
    RangeNotSatisfiable,
    create_server,
    parse_range,
    sanitize_filename,
)

TOKEN = "test-token_123"
BOUNDARY = "----lanbeam-test-boundary"


def multipart_body(files, fields=None):
    """files: list of (filename, bytes). fields: dict of str -> str."""
    chunks = []
    for name, value in (fields or {}).items():
        chunks.append(
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    for filename, data in files:
        chunks.append(
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode()
            + data
            + b"\r\n"
        )
    chunks.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


class RunningServer:
    def __init__(self, root, **kwargs):
        kwargs.setdefault("token", TOKEN)
        kwargs.setdefault("quiet", True)
        self.server = create_server(root, host="127.0.0.1", port=0, **kwargs)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.05),
            daemon=True,
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def upload(self, files, fields=None, token=TOKEN):
        body = multipart_body(files, fields)
        return self.request(
            "POST",
            f"/t/{token}/upload?format=json",
            body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        )


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "shared"
        self.root.mkdir()
        (self.root / "hello.txt").write_bytes(b"hello lanbeam")
        (self.root / "data.bin").write_bytes(bytes(range(256)) * 4)
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "nested.txt").write_bytes(b"nested content")
        self.secret = Path(self._tmp.name) / "secret.txt"
        self.secret.write_bytes(b"TOP SECRET")
        self._server_ctx = RunningServer(self.root)
        self.srv = self._server_ctx.__enter__()
        self.addCleanup(self._server_ctx.__exit__)


class TestTokenGate(ServerTestCase):
    def test_no_token_is_404(self):
        status, _, body = self.srv.request("GET", "/")
        self.assertEqual(status, 404)
        self.assertNotIn(b"hello.txt", body)

    def test_wrong_token_is_404(self):
        status, _, body = self.srv.request("GET", "/t/wrong-token/")
        self.assertEqual(status, 404)
        self.assertNotIn(b"hello.txt", body)

    def test_non_ascii_token_is_plain_404(self):
        # Regression: hmac.compare_digest on str raises TypeError for
        # non-ASCII, which used to drop the connection with no reply.
        status, _, body = self.srv.request(
            "GET", "/t/%E4%B8%AD%E6%96%87/"
        )
        self.assertEqual(status, 404)
        self.assertNotIn(b"hello.txt", body)

    def test_wrong_token_cannot_download_or_upload(self):
        status, _, _ = self.srv.request("GET", "/t/nope/files/hello.txt")
        self.assertEqual(status, 404)
        status, _, _ = self.srv.upload([("x.txt", b"x")], token="nope")
        self.assertEqual(status, 404)
        self.assertFalse((self.root / "x.txt").exists())


class TestListing(ServerTestCase):
    def test_list_shows_files_and_upload_form(self):
        status, headers, body = self.srv.request("GET", f"/t/{TOKEN}/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        text = body.decode()
        self.assertIn("hello.txt", text)
        self.assertIn("data.bin", text)
        self.assertIn("multipart/form-data", text)

    def test_list_subdirectory(self):
        status, _, body = self.srv.request("GET", f"/t/{TOKEN}/?dir=sub")
        self.assertEqual(status, 200)
        self.assertIn("nested.txt", body.decode())

    def test_list_json_api(self):
        status, headers, body = self.srv.request("GET", f"/t/{TOKEN}/api/files")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        names = {e["name"] for e in payload["entries"]}
        self.assertEqual(names, {"hello.txt", "data.bin", "sub"})
        self.assertFalse(payload["readonly"])


    def test_list_json_dir_normalised(self):
        for query in ("", "?dir=/", "?dir=.", "?dir=./"):
            status, _, body = self.srv.request(
                "GET", f"/t/{TOKEN}/api/files{query}"
            )
            self.assertEqual(status, 200, query)
            data = json.loads(body)
            self.assertEqual(data["dir"], "")
            self.assertIn("hello.txt", [e["path"] for e in data["entries"]])

    def test_escaping_symlink_not_listed(self):
        link = self.root / "link-secret.txt"
        try:
            link.symlink_to(self.secret)
        except OSError:
            self.skipTest("symlinks unavailable")
        status, _, body = self.srv.request(
            "GET", f"/t/{TOKEN}/api/files"
        )
        self.assertEqual(status, 200)
        names = [e["name"] for e in json.loads(body)["entries"]]
        self.assertNotIn("link-secret.txt", names)


class TestDownload(ServerTestCase):
    def test_download_roundtrip(self):
        status, headers, body = self.srv.request(
            "GET", f"/t/{TOKEN}/files/hello.txt"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"hello lanbeam")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertIn("attachment", headers["Content-Disposition"])

    def test_download_nested_and_unicode_name(self):
        (self.root / "中文 文件.txt").write_bytes("你好".encode())
        status, _, body = self.srv.request(
            "GET", f"/t/{TOKEN}/files/{quote('中文 文件.txt')}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, "你好".encode())
        status, _, body = self.srv.request(
            "GET", f"/t/{TOKEN}/files/sub/nested.txt"
        )
        self.assertEqual((status, body), (200, b"nested content"))

    def test_missing_file_404(self):
        status, _, _ = self.srv.request("GET", f"/t/{TOKEN}/files/nope.txt")
        self.assertEqual(status, 404)

    def test_head_has_headers_no_body(self):
        status, headers, body = self.srv.request(
            "HEAD", f"/t/{TOKEN}/files/hello.txt"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["Content-Length"], str(len(b"hello lanbeam")))


class TestRange(ServerTestCase):
    def _range(self, value):
        return self.srv.request(
            "GET", f"/t/{TOKEN}/files/data.bin", headers={"Range": value}
        )

    def test_closed_range_206(self):
        status, headers, body = self._range("bytes=10-19")
        self.assertEqual(status, 206)
        self.assertEqual(body, bytes(range(10, 20)))
        self.assertEqual(headers["Content-Range"], "bytes 10-19/1024")
        self.assertEqual(headers["Content-Length"], "10")

    def test_open_ended_range(self):
        status, headers, body = self._range("bytes=1000-")
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 24)
        self.assertEqual(headers["Content-Range"], "bytes 1000-1023/1024")

    def test_suffix_range(self):
        status, headers, body = self._range("bytes=-16")
        self.assertEqual(status, 206)
        self.assertEqual(body, bytes(range(240, 256)))
        self.assertEqual(headers["Content-Range"], "bytes 1008-1023/1024")

    def test_unsatisfiable_range_416(self):
        status, headers, _ = self._range("bytes=99999-")
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], "bytes */1024")

    def test_range_end_clamped_to_file(self):
        status, headers, body = self._range("bytes=1020-99999")
        self.assertEqual(status, 206)
        self.assertEqual(headers["Content-Range"], "bytes 1020-1023/1024")
        self.assertEqual(len(body), 4)


class TestUpload(ServerTestCase):
    def test_upload_roundtrip(self):
        payload = b"\x00\x01binary\xff" * 5000  # ~45 KB, spans chunks
        status, _, body = self.srv.upload([("up.bin", payload)])
        self.assertEqual(status, 201)
        uploaded = json.loads(body)["uploaded"]
        self.assertEqual(uploaded[0]["name"], "up.bin")
        self.assertEqual((self.root / "up.bin").read_bytes(), payload)
        status, _, body = self.srv.request("GET", f"/t/{TOKEN}/files/up.bin")
        self.assertEqual((status, body), (200, payload))

    def test_upload_multiple_files_and_subdir(self):
        status, _, body = self.srv.upload(
            [("a.txt", b"aaa"), ("b.txt", b"bbb")], fields={"dir": "sub"}
        )
        self.assertEqual(status, 201)
        self.assertEqual((self.root / "sub" / "a.txt").read_bytes(), b"aaa")
        self.assertEqual((self.root / "sub" / "b.txt").read_bytes(), b"bbb")
        paths = {u["path"] for u in json.loads(body)["uploaded"]}
        self.assertEqual(paths, {"sub/a.txt", "sub/b.txt"})

    def test_upload_same_name_is_renamed_not_overwritten(self):
        status, _, body = self.srv.upload([("hello.txt", b"new content")])
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["uploaded"][0]["name"], "hello (1).txt")
        self.assertEqual((self.root / "hello.txt").read_bytes(), b"hello lanbeam")
        self.assertEqual(
            (self.root / "hello (1).txt").read_bytes(), b"new content"
        )

    def test_upload_filename_traversal_is_sanitized(self):
        status, _, body = self.srv.upload([("../../evil.txt", b"evil")])
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["uploaded"][0]["name"], "evil.txt")
        self.assertEqual((self.root / "evil.txt").read_bytes(), b"evil")
        self.assertFalse((Path(self._tmp.name) / "evil.txt").exists())

    def test_upload_windows_path_filename_is_sanitized(self):
        status, _, _ = self.srv.upload([(r"C:\temp\win.txt", b"w")])
        self.assertEqual(status, 201)
        self.assertTrue((self.root / "win.txt").exists())

    def test_upload_content_resembling_boundary(self):
        # File bytes containing boundary-like text (not at a line start
        # after CRLF) must survive intact.
        payload = b"start--" + BOUNDARY.encode() + b"--end\r\n--notboundary\r\n"
        status, _, _ = self.srv.upload([("tricky.bin", payload)])
        self.assertEqual(status, 201)
        self.assertEqual((self.root / "tricky.bin").read_bytes(), payload)


class TestPathTraversal(ServerTestCase):
    def test_dotdot_download_rejected(self):
        for path in (
            f"/t/{TOKEN}/files/../secret.txt",
            f"/t/{TOKEN}/files/%2e%2e/secret.txt",
            f"/t/{TOKEN}/files/sub/../../secret.txt",
            f"/t/{TOKEN}/files/%2e%2e%2fsecret.txt",
        ):
            status, _, body = self.srv.request("GET", path)
            self.assertIn(status, (403, 404), path)
            self.assertNotIn(b"TOP SECRET", body, path)

    def test_dotdot_listing_rejected(self):
        status, _, body = self.srv.request("GET", f"/t/{TOKEN}/?dir=..")
        self.assertEqual(status, 403)
        self.assertNotIn(b"secret.txt", body)

    def test_upload_to_escaping_dir_rejected(self):
        status, _, _ = self.srv.upload(
            [("escape.txt", b"x")], fields={"dir": ".."}
        )
        self.assertEqual(status, 403)
        self.assertFalse((Path(self._tmp.name) / "escape.txt").exists())

    def test_symlink_escaping_root_rejected(self):
        link = self.root / "link-secret.txt"
        try:
            link.symlink_to(self.secret)
        except OSError:
            self.skipTest("symlinks unavailable")
        status, _, body = self.srv.request(
            "GET", f"/t/{TOKEN}/files/link-secret.txt"
        )
        self.assertEqual(status, 403)
        self.assertNotIn(b"TOP SECRET", body)


class TestReadonlyAndLimits(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "hello.txt").write_bytes(b"hi")

    def test_readonly_blocks_upload_and_hides_form(self):
        with RunningServer(self.root, readonly=True) as srv:
            status, _, body = srv.request("GET", f"/t/{TOKEN}/")
            self.assertEqual(status, 200)
            self.assertNotIn(b"multipart/form-data", body)
            status, _, _ = srv.upload([("x.txt", b"x")])
            self.assertEqual(status, 403)
            self.assertFalse((self.root / "x.txt").exists())
            # Downloads still work in read-only mode.
            status, _, body = srv.request("GET", f"/t/{TOKEN}/files/hello.txt")
            self.assertEqual((status, body), (200, b"hi"))

    def test_upload_size_limit_413(self):
        with RunningServer(self.root, max_upload_bytes=1024) as srv:
            status, _, _ = srv.upload([("big.bin", b"x" * 4096)])
            self.assertEqual(status, 413)
            self.assertFalse((self.root / "big.bin").exists())


class TestUnits(unittest.TestCase):
    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename(r"a\b\c.txt"), "c.txt")
        self.assertEqual(sanitize_filename(".."), "")
        self.assertEqual(sanitize_filename(""), "")
        self.assertEqual(sanitize_filename('a<b>:"|?*.txt'), "a_b______.txt")
        self.assertEqual(sanitize_filename("正常 文件.txt"), "正常 文件.txt")
        # Windows reserved device names get a safe prefix.
        self.assertEqual(sanitize_filename("CON.txt"), "_CON.txt")
        self.assertEqual(sanitize_filename("nul"), "_nul")
        self.assertEqual(sanitize_filename("COM1.log"), "_COM1.log")
        self.assertEqual(sanitize_filename("console.txt"), "console.txt")

    def test_parse_range(self):
        self.assertIsNone(parse_range(None, 100))
        self.assertIsNone(parse_range("items=0-9", 100))
        self.assertIsNone(parse_range("bytes=0-9,20-29", 100))
        self.assertEqual(parse_range("bytes=0-9", 100), (0, 9))
        self.assertEqual(parse_range("bytes=-5", 100), (95, 99))
        with self.assertRaises(RangeNotSatisfiable):
            parse_range("bytes=100-", 100)
        with self.assertRaises(RangeNotSatisfiable):
            parse_range("bytes=50-40", 100)
        # Bounds with thousands of digits must not raise ValueError.
        self.assertEqual(parse_range("bytes=-" + "9" * 5000, 100), (0, 99))
        with self.assertRaises(RangeNotSatisfiable):
            parse_range("bytes=" + "9" * 5000 + "-", 100)

    def test_cli_defaults_and_flags(self):
        args = build_parser().parse_args(["/tmp/share"])
        self.assertEqual(args.directory, "/tmp/share")
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 8765)
        self.assertFalse(args.readonly)
        args = build_parser().parse_args(
            ["--port", "9000", "--host", "127.0.0.1", "--token", "abc-123",
             "--readonly", "--max-upload-mb", "10"]
        )
        self.assertEqual(
            (args.port, args.host, args.token, args.readonly),
            (9000, "127.0.0.1", "abc-123", True),
        )

    def test_cli_rejects_non_finite_max_upload(self):
        with TemporaryDirectory() as tmp:
            for value in ("inf", "nan", "0", "-1", "0.0000000001"):
                self.assertEqual(
                    cli_main(["--max-upload-mb", value, tmp]), 2, value
                )

    def test_create_server_validates_limits(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_server(tmp, host="127.0.0.1", port=70000)
            with self.assertRaises(ValueError):
                create_server(tmp, host="127.0.0.1", port=0,
                              max_upload_bytes=0)

    def test_ipv6_host_binds(self):
        with TemporaryDirectory() as tmp:
            try:
                server = create_server(tmp, host="::1", port=0, quiet=True)
            except OSError:
                self.skipTest("IPv6 unavailable")
            try:
                self.assertGreater(server.server_address[1], 0)
            finally:
                server.server_close()

    def test_invalid_token_rejected(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_server(tmp, host="127.0.0.1", port=0, token="bad token!")


if __name__ == "__main__":
    unittest.main()
