# LanBeam 📡

**Share a folder over your LAN with one command — phone browser in, files out.**
**一条命令把文件夹共享到局域网，手机浏览器打开就能传文件。**

Zero third-party dependencies: Python 3.10+ standard library only.
零第三方依赖，只用 Python 3.10+ 标准库。

[English](#english) · [中文](#中文)

**Live demo / 在线演示:** https://manwcismo.github.io/lanbeam/

---

## English

### Quick start

```bash
git clone https://github.com/manwcismo/lanbeam.git
cd lanbeam

# from the checkout, no install needed:
python -m lanbeam ~/Downloads

# or install it:
pip install .
lanbeam ~/Downloads
```

LanBeam prints a token-protected link, for example:

```
📡 LanBeam sharing / 正在共享: /home/you/Downloads  (upload enabled 可上传)
Open on your phone (same Wi-Fi) / 手机连同一 Wi-Fi 后打开:
  http://127.0.0.1:8765/t/<token>/
  http://192.168.1.23:8765/t/<token>/
Anyone with the link can access it — treat it like a password.
拿到链接的人都能访问，请当密码保管。按 Ctrl+C 停止。
```

Open the LAN link in your phone browser (same Wi-Fi). You can browse the
shared folder, download files, and upload files back — no app, no account,
no cloud.

> **QR code note:** LanBeam deliberately ships no QR encoder. A correct
> pure-Python QR implementation (Reed–Solomon error correction, mask
> selection, format/version bits) is a large amount of error-prone code
> for a zero-dependency tool, so LanBeam falls back to printing the plain
> text link. Type it into the phone browser once, or paste it into any
> chat/note app you already sync with your phone. If you need a QR code,
> feed the printed URL to any QR generator you trust.

### Features

- **Token link** — every run generates a random token; all pages live
  under `/t/<token>/`. Requests without the exact token get a plain 404,
  so the service doesn't even confirm it exists.
- **Browse & download** — mobile-friendly file list with subfolder
  navigation, human-readable sizes, and a JSON listing at
  `/t/<token>/api/files`.
- **Resumable downloads** — HTTP `Range` support (`206` +
  `Content-Range`, `416` for unsatisfiable ranges, suffix and
  open-ended ranges), streamed in chunks.
- **Uploads** — hand-written streaming `multipart/form-data` parser (the
  removed `cgi` module is not used); large files are written to disk
  incrementally, never loaded into memory. Multiple files per upload,
  upload into the subfolder you're viewing.
- **Safe filenames** — uploaded names are reduced to a sanitized
  basename (`../../evil.txt` becomes `evil.txt`), Windows reserved
  names get a `_` prefix (`CON.txt` → `_CON.txt`); name collisions are
  renamed (`hello (1).txt`), never overwritten.
- **Path-traversal protection** — `..`, URL-encoded traversal, and
  symlinks pointing outside the shared folder are all rejected;
  escaping symlinks are not even shown in listings.
- **Read-only mode & size cap** — `--readonly` disables uploads;
  `--max-upload-mb` caps the upload request size (default 2048 MiB).
- **Auto LAN detection** — prints both the localhost and the detected
  LAN IP link.

### Usage

```
lanbeam [DIRECTORY] [--host HOST] [--port PORT] [--token TOKEN]
        [--readonly] [--max-upload-mb MB] [--quiet] [--version]
```

| Option | Default | Meaning |
|---|---|---|
| `DIRECTORY` | `.` | folder to share |
| `--host` | `0.0.0.0` | bind address (all interfaces; IPv6 like `::1` works too) |
| `--port` | `8765` | listen port (`0` = pick a free port) |
| `--token` | random | fixed token (4–128 chars: letters, digits, `-`, `_`) |
| `--readonly` | off | disable uploads |
| `--max-upload-mb` | `2048` | max upload request size in MiB |
| `--quiet` | off | don't log requests |
| `--version` | — | print version and exit |

Examples:

```bash
lanbeam ~/Photos --readonly                 # share photos, download-only
lanbeam . --port 9000 --token movie-night    # fixed port + memorable token
lanbeam ~/inbox --max-upload-mb 100          # cap uploads at 100 MiB
```

### Security notes

- The token in the URL **is** the password. Anyone who has the link can
  browse/download (and upload, unless `--readonly`). Don't post it
  publicly; stop the server (Ctrl+C) when you're done. A fresh random
  token is generated on every run unless you pin one with `--token`.
- Traffic is plain HTTP on your LAN — fine for a trusted home network,
  not a substitute for HTTPS on untrusted networks. Don't port-forward
  LanBeam to the internet.
- Downloads/uploads cannot escape the shared folder, including via
  symlinks. Uploaded files are stored as-is; LanBeam does not scan them.

### Limitations

- No QR code (see the note above) — text link only.
- Single-range requests only; multi-range `Range` headers are ignored
  and the whole file is served.
- Uploads require a `Content-Length` (all browsers send one); chunked
  transfer encoding is not supported.
- No user accounts, per-file permissions, TLS, or directory creation /
  deletion from the web UI.
- The upload size cap applies to the whole multipart request body, so
  the effective per-file limit is a hair below `--max-upload-mb`.

### Development

```bash
python -m unittest discover -s tests -v
```

Tests start a real server on a random port and cover the token gate,
listing, download, `Range` resume (206/416), upload round-trip,
same-name renaming, filename sanitization, path-traversal rejection,
read-only mode, and the size cap.

### License

MIT © manwcismo — see [LICENSE](LICENSE).

---

## 中文

### 快速开始

```bash
git clone https://github.com/manwcismo/lanbeam.git
cd lanbeam

# 在源码目录里直接跑，无需安装：
python -m lanbeam ~/Downloads

# 或者安装后使用：
pip install .
lanbeam ~/Downloads
```

LanBeam 会打印一个带令牌的访问链接，例如：

```
📡 LanBeam sharing / 正在共享: /home/you/Downloads  (upload enabled 可上传)
Open on your phone (same Wi-Fi) / 手机连同一 Wi-Fi 后打开:
  http://127.0.0.1:8765/t/<token>/
  http://192.168.1.23:8765/t/<token>/
Anyone with the link can access it — treat it like a password.
拿到链接的人都能访问，请当密码保管。按 Ctrl+C 停止。
```

手机连上同一个 Wi-Fi，用浏览器打开局域网那条链接，就能浏览共享目录、
下载文件、把手机里的文件传回电脑——不用装 App、不用注册账号、不走云端。

> **关于二维码：** LanBeam 故意不内置二维码编码器。一套正确的纯 Python
> QR 实现（Reed–Solomon 纠错、掩码选择、格式/版本信息位）代码量大且极易
> 出错，与「零依赖小工具」的定位不符，因此 LanBeam 用纯文本链接兜底：
> 在手机浏览器里输入一次，或把链接粘到你和手机同步的聊天/笔记软件里打开。
> 如果确实需要二维码，把打印出来的链接交给任意你信任的二维码生成工具即可。

### 功能

- **令牌链接**——每次运行随机生成令牌，所有页面都在 `/t/<token>/` 下；
  没有正确令牌的请求一律返回 404，连服务是否存在都不暴露。
- **浏览与下载**——适配手机的文件列表，可进子目录，显示文件大小；
  另有 JSON 列表接口 `/t/<token>/api/files`。
- **断点续传**——支持 HTTP `Range`（`206` + `Content-Range`，越界返回
  `416`，支持后缀区间和开放区间），分块流式发送。
- **上传**——手工实现的流式 `multipart/form-data` 解析器（不用已被移除的
  `cgi` 模块）；大文件边收边写盘，不占内存。支持一次选多个文件，
  可上传到当前正在浏览的子目录。
- **文件名净化**——上传文件名只保留净化后的纯文件名
  （`../../evil.txt` 变成 `evil.txt`），Windows 保留名加 `_` 前缀
  （`CON.txt` → `_CON.txt`）；重名自动改名
  （`hello (1).txt`），绝不覆盖原文件。
- **路径穿越防护**——`..`、URL 编码穿越、指向共享目录外的符号链接
  全部拒绝，逃逸的符号链接连列表里都不会出现。
- **只读模式与大小上限**——`--readonly` 禁止上传；
  `--max-upload-mb` 限制上传请求大小（默认 2048 MiB）。
- **自动探测局域网 IP**——同时打印本机链接和局域网链接。

### 用法

```
lanbeam [目录] [--host 主机] [--port 端口] [--token 令牌]
        [--readonly] [--max-upload-mb MB] [--quiet]
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `目录` | `.` | 要共享的文件夹 |
| `--host` | `0.0.0.0` | 绑定地址（所有网卡；也支持 `::1` 等 IPv6） |
| `--port` | `8765` | 监听端口（`0` = 自动挑空闲端口） |
| `--token` | 随机 | 固定令牌（4–128 位：字母、数字、`-`、`_`） |
| `--readonly` | 关 | 只读模式，禁止上传 |
| `--max-upload-mb` | `2048` | 上传请求大小上限（MiB） |
| `--quiet` | 关 | 不打印请求日志 |
| `--version` | — | 打印版本并退出 |

示例：

```bash
lanbeam ~/Photos --readonly                 # 分享照片，只许下载
lanbeam . --port 9000 --token movie-night    # 固定端口 + 好记的令牌
lanbeam ~/inbox --max-upload-mb 100          # 上传上限 100 MiB
```

### 安全说明

- 链接里的令牌**就是密码**。拿到链接的人就能浏览/下载（非只读时还能
  上传）。不要公开发布链接，用完按 Ctrl+C 停掉服务。除非用 `--token`
  固定，否则每次运行都会换一个新随机令牌。
- 局域网内走的是明文 HTTP——自家可信网络没问题，但不能替代不可信网络
  下的 HTTPS。不要把 LanBeam 做端口转发暴露到公网。
- 下载和上传都无法逃出共享目录，符号链接也不行。上传文件原样保存，
  LanBeam 不做病毒扫描。

### 限制

- 没有二维码（见上文说明），只有文本链接。
- 只支持单区间 `Range`；多区间请求会被忽略，返回整个文件。
- 上传需要 `Content-Length`（浏览器都会带）；不支持 chunked 分块传输。
- 没有账号系统、单文件权限、TLS，网页端也不能新建/删除文件。
- 上传大小上限针对整个 multipart 请求体，单个文件的实际可用上限会
  略低于 `--max-upload-mb`。

### 开发与测试

```bash
python -m unittest discover -s tests -v
```

测试会在随机端口真实起服务，覆盖：无令牌拒绝、文件列表、下载、
Range 断点续传（206/416）、上传往返、重名改名、文件名净化、
路径穿越拒绝、只读模式、大小上限。

### 许可证

MIT © manwcismo，见 [LICENSE](LICENSE)。
