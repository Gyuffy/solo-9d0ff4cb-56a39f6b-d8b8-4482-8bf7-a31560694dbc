"""档案正反卷合卷网页服务（仅 Python 标准库）。

内存策略
--------
* multipart 上传在边界状态机里边解析边写入临时目录，磁盘文件不进内存；
  文本字段（纸号）有 2 MiB 上限，总上传量有上限（默认 384 MiB）。
* TIFF 目录解析只读小标量；合卷时条带按 64 KiB 分块在两个源文件与
  成品文件之间流式拷贝，任何阶段都不载入整页像素。
"""

from __future__ import annotations

import html
import os
import re
import shutil
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import BinaryIO
from urllib.parse import urlsplit

from .archive import Archive, ArchiveError, archive_root_from_env
from .merger import MergeError, build_plan, parse_paper_numbers, write_merged
from .routes import handle as handle_route
from .routes import handle_get, versions_html
from .tiff import TIFFError, scan_tiff

_SOCKET_READ = 64 * 1024
_TEXT_FIELD_CAP = 2 * 1024 * 1024
_MERGE_FIELDS = frozenset({"front_file", "back_file", "front_numbers", "back_numbers"})
_MERGE_FILE_FIELDS = frozenset({"front_file", "back_file"})
_ARCHIVE_FIELDS = frozenset({"side", "numbers", "tiff_file"})
_ARCHIVE_FILE_FIELDS = frozenset({"tiff_file"})

_FORM_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>档案正反卷 TIFF 合卷</title>
<style>
  body { font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
         max-width: 860px; margin: 2rem auto; line-height: 1.6; padding: 0 1rem; }
  fieldset { margin: 1rem 0; padding: 1rem 1.2rem; }
  label { display: block; margin: 0.6rem 0 0.2rem; font-weight: 600; }
  textarea { width: 100%; height: 7rem; font-family: monospace; }
  input[type=file] { width: 100%; }
  button { font-size: 1.05rem; padding: 0.5rem 1.6rem; margin-top: 1rem; }
  .note { color: #555; font-size: 0.92rem; }
  .err { border: 1px solid #b00; background: #fdecea; padding: 0.8rem 1rem;
         white-space: pre-wrap; }
  code { background: #f2f2f2; padding: 0 0.3rem; }
</style>
</head>
<body>
<nav><a href="/">合卷</a> · <a href="/archive">收卷工作台</a> · <a href="/versions">版本</a></nav>
<h1>档案正反卷 TIFF 合卷</h1>
<p>一册档案正反面分两次扫描：正面卷与背面卷分别上传，并逐页填写纸号。
系统按<strong>正面卷的纸序</strong>合卷，每张纸先正面、后背面。</p>
<form method="post" action="/merge" enctype="multipart/form-data">
  <fieldset>
    <legend>正面卷</legend>
    <label for="front_file">TIFF 文件（8 位灰度经典 TIFF，每页一条带，未压缩或 PackBits）</label>
    <input id="front_file" name="front_file" type="file" accept=".tif,.tiff" required>
    <label for="front_numbers">逐页纸号（每行一个，或用空白分隔，顺序与本卷页序一致）</label>
    <textarea id="front_numbers" name="front_numbers" required placeholder="3&#10;1&#10;2"></textarea>
  </fieldset>
  <fieldset>
    <legend>背面卷（补扫页排在卷尾也没关系，按纸号配对）</legend>
    <label for="back_file">TIFF 文件（字节序可与正面卷不同）</label>
    <input id="back_file" name="back_file" type="file" accept=".tif,.tiff" required>
    <label for="back_numbers">逐页纸号</label>
    <textarea id="back_numbers" name="back_numbers" required placeholder="3&#10;2&#10;1"></textarea>
  </fieldset>
  <button type="submit">合卷并下载成品 TIFF</button>
</form>
<p class="note">校验不通过（单卷重号、缺面、纸号数量与页数不符、页目录成环、
条带越界等）时，页面会说明原因且不会产生成品。合卷只搬运条带原始字节，
不做重编码：各页像素与条带字节和源页完全一致。</p>
<p class="note">厚册分批送扫、废面单面补扫请使用
<a href="/archive">持久收卷工作台</a>：逐批收卷、封存定版与在线回收。</p>
</body>
</html>
"""


class UploadError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


class _BoundaryReader:
    """固定小缓冲的 multipart 边界读取器。

    缓冲中始终只保留至多一次 socket 读取量 + 边界长度减 1 字节，
    文件内容通过 sink 直接落盘，不会在内存中堆积。
    """

    def __init__(self, rfile: BinaryIO, boundary: bytes, max_bytes: int, body_length: int | None):
        self._rfile = rfile
        self._buf = bytearray()
        self._eof = False
        self._total = 0
        self.boundary = boundary
        self.max_bytes = max_bytes
        # HTTP/1.1 keep-alive 下 socket 不会在 body 结束时 EOF，
        # 必须以 Content-Length 作为请求体的硬边界。
        self.body_length = body_length

    def _fill(self) -> None:
        if self._eof:
            return
        if self.body_length is not None and self._total >= self.body_length:
            self._eof = True
            return
        if self.body_length is not None:
            size = min(_SOCKET_READ, self.body_length - self._total)
        else:
            size = _SOCKET_READ
        chunk = self._rfile.read(size)
        if not chunk:
            self._eof = True
            return
        self._total += len(chunk)
        if self._total > self.max_bytes:
            raise UploadError(
                f"上传体积超过 {self.max_bytes // (1024 * 1024)} MiB 上限",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
        self._buf.extend(chunk)

    def read_exact(self, size: int, what: str = "multipart 分隔符") -> bytes:
        while len(self._buf) < size and not self._eof:
            self._fill()
        if len(self._buf) < size:
            raise UploadError(f"请求在读取{what}时结束，multipart 报文被截断")
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def read_until(
        self,
        delim: bytes,
        *,
        sink: BinaryIO | None = None,
        cap: int | None = None,
    ) -> bytearray | None:
        """读取直到 delim（delim 本身一并消费）。

        sink 给定时内容写入 sink（无大小上限，受全局上传量限制）；
        否则内容收进返回值并受 cap 限制。
        """
        collected = None if sink is not None else bytearray()
        while True:
            idx = self._buf.find(delim)
            if idx >= 0:
                self._emit(self._buf[:idx], sink, collected, cap)
                del self._buf[: idx + len(delim)]
                return collected
            # 边界可能跨读取块，保留末尾 len(delim)-1 字节
            keep = min(len(self._buf), len(delim) - 1)
            take = len(self._buf) - keep
            if take == 0:
                if self._eof:
                    raise UploadError("未找到 multipart 边界，请求被截断或不是 multipart 报文")
                self._fill()
                continue
            self._emit(self._buf[:take], sink, collected, cap)
            del self._buf[:take]
            if self._eof and not self._buf:
                raise UploadError("未找到 multipart 边界，请求被截断")

    @staticmethod
    def _emit(
        data: bytearray,
        sink: BinaryIO | None,
        collected: bytearray | None,
        cap: int | None,
    ) -> None:
        if not data:
            return
        if sink is not None:
            sink.write(bytes(data))
        else:
            assert collected is not None
            if cap is not None and len(collected) + len(data) > cap:
                raise UploadError("文本字段超过 2 MiB 上限")
            collected.extend(data)


_PARAM_RE = re.compile(r'([\w-]+)\s*=\s*(?:"([^"]*)"|([^\s;]+))')


def _parse_header_params(header_value: str) -> dict[str, str]:
    """解析 Content-Type / Content-Disposition 参数，兼容引号与裸 token。"""
    params: dict[str, str] = {}
    for match in _PARAM_RE.finditer(header_value):
        params[match.group(1)] = match.group(2) if match.group(2) is not None else match.group(3)
    return params


def _parse_part_headers(reader: _BoundaryReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = reader.read_until(b"\r\n", cap=8192)
        if not line:
            return headers
        try:
            text = bytes(line).decode("ascii")
        except UnicodeDecodeError:
            raise UploadError("multipart 部件头不是 ASCII 文本")
        if ":" not in text:
            raise UploadError(f"格式错误的部件头：{text!r}")
        name, value = text.split(":", 1)
        headers[name.strip().lower()] = value.strip()


def _parse_multipart(
    rfile: BinaryIO,
    content_type: str,
    content_length: int | None,
    max_bytes: int,
    dest_dir: str,
    *,
    known_fields: frozenset[str] = _MERGE_FIELDS,
    file_fields: frozenset[str] = _MERGE_FILE_FIELDS,
) -> dict[str, dict[str, object]]:
    if not content_type.startswith("multipart/form-data"):
        raise UploadError("请求必须是 multipart/form-data 表单")
    if content_length is not None:
        try:
            content_length = int(content_length)
        except ValueError:
            raise UploadError("Content-Length 不是整数")
        if content_length > max_bytes:
            raise UploadError(
                f"上传体积 {content_length} 字节超过 {max_bytes // (1024 * 1024)} MiB 上限",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
    params = _parse_header_params(content_type)
    boundary_raw = params.get("boundary")
    if not boundary_raw or len(boundary_raw) > 70:
        raise UploadError("缺少或非法的 multipart boundary")

    boundary = boundary_raw.encode("ascii")
    reader = _BoundaryReader(rfile, boundary, max_bytes, content_length)
    first_mark = b"--" + boundary
    # 跳过 preamble，直到第一个边界
    reader.read_until(first_mark)
    suffix = reader.read_exact(2)
    if suffix == b"--":  # 空表单
        raise UploadError("表单为空：请选择文件并填写必要字段")
    if suffix != b"\r\n":
        raise UploadError("multipart 首边界后缺少 CRLF")

    parts: dict[str, dict[str, object]] = {}
    body_delim = b"\r\n" + first_mark
    while True:
        headers = _parse_part_headers(reader)
        cd = headers.get("content-disposition", "")
        if not cd.startswith("form-data"):
            raise UploadError("部件缺少 Content-Disposition: form-data")
        cd_params = _parse_header_params(cd)
        name = cd_params.get("name")
        if not name:
            raise UploadError("表单部件缺少 name")
        if name not in known_fields:
            raise UploadError(f"未知表单字段：{name}")
        if name in parts:
            raise UploadError(f"表单字段 {name} 重复出现")
        filename = cd_params.get("filename")

        if name in file_fields:
            if filename is None:
                raise UploadError(f"字段 {name} 必须是文件部件")
            safe_name = os.path.basename(filename) or "upload.tif"
            path = os.path.join(dest_dir, name + "-" + safe_name)
            with open(path, "wb") as sink:
                reader.read_until(body_delim, sink=sink)
            if os.path.getsize(path) == 0:
                raise UploadError(f"字段 {name} 的上传文件为空")
            parts[name] = {"path": path, "filename": filename}
        else:
            if filename is not None:
                raise UploadError(f"字段 {name} 必须是文本部件")
            raw = reader.read_until(body_delim, cap=_TEXT_FIELD_CAP)
            parts[name] = {"text": bytes(raw).decode("utf-8", errors="strict")}

        tail = reader.read_exact(2)
        if tail == b"--":  # 闭合边界，消费紧随其后的 CRLF，报文结束
            try:
                reader.read_until(b"\r\n")  # 宽容处理缺失结尾 CRLF 的客户端
            except UploadError:
                pass
            break
        if tail != b"\r\n":
            raise UploadError("multipart 边界后缀非法（应为 CRLF 或 --）")
    return parts


class _SocketWriter:
    """把 wfile 包成可写对象；导出按已知布局顺序写出、无需回退 seek。"""

    def __init__(self, wfile: BinaryIO):
        self._wfile = wfile

    def write(self, data: bytes) -> int:
        self._wfile.write(data)
        return len(data)


class MergeHandler(BaseHTTPRequestHandler):
    server_version = "TiffMerge/2.0"

    def log_message(self, fmt: str, *args: object) -> None:  # 简洁日志
        self.server.debug and print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send_html(self, status: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    # 路由模块使用的公开别名
    def send_html(self, status: int, body: str) -> None:
        self._send_html(status, body)

    def send_error_page(self, status: int, reason: str) -> None:
        self._safe_error_page(status, reason)

    def _send_error_page(self, status: int, reason: str) -> None:
        text = html.escape(reason)
        body = (
            "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
            "<title>操作未生效</title>"
            "<body style=\"max-width:760px;margin:2rem auto;font-family:sans-serif\">"
            f"<h2>请求未生效</h2><div style=\"border:1px solid #b00;"
            f"background:#fdecea;padding:.8rem 1rem;white-space:pre-wrap\">{text}</div>"
            "<p><a href=\"/\">合卷</a> · <a href=\"/archive\">收卷工作台</a></p>"
            "</body>"
        )
        self._send_html(status, body)

    def do_GET(self) -> None:  # noqa: N802 (stdlib 命名)
        path = urlsplit(self.path).path
        query = urlsplit(self.path).query
        try:
            if path in ("/", "/index.html"):
                self._send_html(HTTPStatus.OK, _FORM_HTML)
            elif path == "/healthz":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
            elif path == "/archive":
                from .routes import handle as _handle_route

                _handle_route(self, "/archive/state", {})
            elif path == "/versions":
                self._send_html(HTTPStatus.OK, versions_html(self.server.archive))
            elif path == "/versions/download":
                self._download_version(query)
            elif handle_get(self, path, self._query_dict(query)):
                pass
            else:
                self._send_error_page(HTTPStatus.NOT_FOUND, "页面不存在")
        except ArchiveError as exc:
            self._safe_error_page(HTTPStatus.BAD_REQUEST, str(exc))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    @staticmethod
    def _query_dict(query: str) -> dict[str, list[str]]:
        from urllib.parse import parse_qs

        return parse_qs(query)

    def _download_version(self, query: str) -> None:
        from urllib.parse import parse_qs

        params = parse_qs(query)
        version = (params.get("version") or [""])[0]
        if not version:
            raise ArchiveError("下载必须指定 version")
        archive = self.server.archive
        manifest = archive.load_version(version)
        # 下载开始即固定版本引用，回收不会删掉在途需要的数据
        archive.pin_version(manifest)
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/tiff")
            self.send_header("Content-Length", str(manifest["total_size"]))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{version}.tif"',
            )
            self.end_headers()
            out = _SocketWriter(self.wfile)
            try:
                archive.export_version(manifest, out)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
        finally:
            archive.unpin_version(manifest)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/merge":
            self._do_merge()
            return
        if path in (
            "/archive/batch",
            "/archive/seal",
            "/archive/recycle",
            "/versions/invalidate",
        ):
            self._do_archive(path)
            return
        self._send_error_page(HTTPStatus.NOT_FOUND, "接口不存在")

    def _do_archive(self, path: str) -> None:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self._send_error_page(
                HTTPStatus.LENGTH_REQUIRED,
                "服务只接受带 Content-Length 的表单上传，请直接使用网页表单提交",
            )
            return
        work_dir = tempfile.mkdtemp(prefix="tiffarchive_")
        try:
            if path == "/archive/batch":
                parts = _parse_multipart(
                    self.rfile,
                    self.headers.get("Content-Type", ""),
                    self.headers.get("Content-Length"),
                    self.server.max_upload_bytes,
                    work_dir,
                    known_fields=_ARCHIVE_FIELDS,
                    file_fields=_ARCHIVE_FILE_FIELDS,
                )
                fields = {
                    "side": parts.get("side", {}).get("text", ""),
                    "numbers": parts.get("numbers", {}).get("text", ""),
                }
                fields["tiff_file"] = parts.get("tiff_file", {"path": None})
                handle_route(self, "/archive/batch", fields)
            else:
                # 表单字段在 POST 时走 urlencoded，避免无文件上传开 multipart
                ctype = self.headers.get("Content-Type", "")
                length = int(self.headers.get("Content-Length") or 0)
                if length == 0 or ctype.startswith(
                    "application/x-www-form-urlencoded"
                ):
                    if length > _TEXT_FIELD_CAP:
                        raise UploadError("表单体积超过 2 MiB 上限")
                    raw = self.rfile.read(length) if length else b""
                    from urllib.parse import parse_qs

                    fields = {
                        k: (v[0] if v else "")
                        for k, v in parse_qs(raw.decode("utf-8")).items()
                    }
                else:
                    parts = _parse_multipart(
                        self.rfile,
                        ctype,
                        self.headers.get("Content-Length"),
                        self.server.max_upload_bytes,
                        work_dir,
                    )
                    fields = {
                        k: v.get("text", "") for k, v in parts.items()
                    }
                handle_route(self, path, fields)
        except (UploadError, TIFFError, MergeError, ArchiveError) as exc:
            status = getattr(exc, "status", HTTPStatus.BAD_REQUEST)
            self._safe_error_page(status, str(exc))
        except (UnicodeDecodeError, ValueError) as exc:
            self._safe_error_page(HTTPStatus.BAD_REQUEST, f"输入无法解析：{exc}")
        except OSError as exc:
            self._safe_error_page(
                HTTPStatus.INTERNAL_SERVER_ERROR, f"服务器读写失败：{exc}"
            )
            self.close_connection = True
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _do_merge(self) -> None:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            self._send_error_page(
                HTTPStatus.LENGTH_REQUIRED,
                "服务只接受带 Content-Length 的表单上传，请直接使用网页表单提交",
            )
            return

        max_bytes = self.server.max_upload_bytes
        work_dir = tempfile.mkdtemp(prefix="tiffmerge_")
        headers_sent = False
        try:
            parts = _parse_multipart(
                self.rfile,
                self.headers.get("Content-Type", ""),
                self.headers.get("Content-Length"),
                max_bytes,
                work_dir,
            )
            missing = _MERGE_FIELDS - parts.keys()
            if missing:
                raise UploadError("缺少表单字段：" + ", ".join(sorted(missing)))

            front_numbers = parse_paper_numbers(parts["front_numbers"]["text"])
            back_numbers = parse_paper_numbers(parts["back_numbers"]["text"])

            with open(parts["front_file"]["path"], "rb") as front_fp, open(
                parts["back_file"]["path"], "rb"
            ) as back_fp:
                front_pages = scan_tiff(front_fp, os.fstat(front_fp.fileno()).st_size)
                back_pages = scan_tiff(back_fp, os.fstat(back_fp.fileno()).st_size)
                plan = build_plan(
                    front_pages, front_numbers, back_pages, back_numbers
                )
                out_path = os.path.join(work_dir, "merged.tif")
                with open(out_path, "wb") as out_fp:
                    total = write_merged(plan, front_fp, back_fp, out_fp)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/tiff")
            self.send_header("Content-Length", str(total))
            self.send_header(
                "Content-Disposition", 'attachment; filename="merged.tif"'
            )
            self.end_headers()
            headers_sent = True
            try:
                with open(out_path, "rb") as result_fp:
                    while True:
                        chunk = result_fp.read(_SOCKET_READ)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
        except (UploadError, TIFFError, MergeError) as exc:
            if not headers_sent:
                status = getattr(exc, "status", HTTPStatus.BAD_REQUEST)
                self._safe_error_page(status, str(exc))
        except (UnicodeDecodeError, ValueError) as exc:
            if not headers_sent:
                self._safe_error_page(HTTPStatus.BAD_REQUEST, f"输入无法解析：{exc}")
        except OSError as exc:
            if not headers_sent:
                self._safe_error_page(
                    HTTPStatus.INTERNAL_SERVER_ERROR, f"服务器读写失败：{exc}"
                )
            self.close_connection = True
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _safe_error_page(self, status: int, reason: str) -> None:
        """发送错误页；客户端已断开时安静关闭连接，不让异常逃出请求线程。"""
        try:
            self._send_error_page(status, reason)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True


def create_server(
    host: str,
    port: int,
    max_upload_mib: int,
    debug: bool = False,
    archive_dir: str | None = None,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), MergeHandler)
    server.daemon_threads = True
    server.max_upload_bytes = max_upload_mib * 1024 * 1024
    server.debug = debug
    server.archive = Archive(archive_dir or archive_root_from_env())
    server.current_staging_dir = None
    return server


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    max_upload_mib = int(os.environ.get("MAX_UPLOAD_MIB", "384"))
    debug = os.environ.get("DEBUG", "") == "1"
    httpd = create_server(host, port, max_upload_mib, debug)
    print(
        f"TIFF 合卷服务监听 http://{host}:{port}"
        f"（上传上限 {max_upload_mib} MiB，档案目录 {httpd.archive.root}）"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
