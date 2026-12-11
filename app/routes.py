"""接口路由：保留 /merge，另加持久收卷、封存定版、下载发行与在线回收。"""

from __future__ import annotations

import html
from http import HTTPStatus

from .archive import ArchiveError, load_pages_from_tiff, parse_side
from .merger import MergeError, parse_paper_numbers
from .tiff import TIFFError

_STYLE = """
  body { font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
         max-width: 960px; margin: 2rem auto; line-height: 1.65; padding: 0 1rem; }
  fieldset { margin: 1rem 0; padding: 1rem 1.2rem; }
  label { display: block; margin: 0.6rem 0 0.2rem; font-weight: 600; }
  textarea { width: 100%; height: 7rem; font-family: monospace; }
  input[type=file] { width: 100%; }
  button { font-size: 1.05rem; padding: 0.5rem 1.6rem; margin-top: 1rem; }
  .note { color: #555; font-size: 0.92rem; }
  .err { border: 1px solid #b00; background: #fdecea; padding: 0.8rem 1rem;
         white-space: pre-wrap; }
  .ok { border: 1px solid #275; background: #e9f7ef; padding: 0.8rem 1rem; }
  table { border-collapse: collapse; margin: 0.8rem 0; }
  th, td { border: 1px solid #ccc; padding: 0.3rem 0.7rem; }
  code { background: #f2f2f2; padding: 0 0.3rem; }
  nav a { margin-right: 1rem; }
"""


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head><body>"
        "<nav><a href=\"/\">合卷</a><a href=\"/archive\">收卷工作台</a>"
        "<a href=\"/versions\">版本</a></nav>"
        f"{body}</body></html>"
    )


def _notice_page(message: str, extra: str = "") -> str:
    return _page(
        "完成",
        f"<h2>完成</h2><div class=\"ok\">{html.escape(message)}</div>{extra}"
        "<p><a href=\"/archive\">收卷工作台</a> · <a href=\"/versions\">版本列表</a></p>",
    )


def handle(handler, route: str, parts: dict) -> None:
    """按路由分派；parts 是已解析的 multipart 或 query 参数。"""
    if route == "/archive/state":
        _state(handler)
    elif route == "/archive/batch":
        _batch(handler, parts)
    elif route == "/archive/seal":
        _seal(handler)
    elif route == "/archive/recycle":
        _recycle(handler)
    elif route == "/versions/invalidate":
        _invalidate(handler, parts)
    else:
        handler.send_error_page(HTTPStatus.NOT_FOUND, "接口不存在")


def handle_get(handler, route: str, query: dict[str, list[str]]) -> bool:
    if route == "/archive/state":
        _state(handler)
        return True
    return False


def _state(handler) -> None:
    state = handler.server.archive.state()
    rows = "".join(
        "<tr><td>{paper}</td><td>{front}</td><td>{back}</td></tr>".format(
            paper=row["paper"],
            front="已收" if row["front"] else "<b>缺</b>",
            back="已收" if row["back"] else "<b>缺</b>",
        )
        for row in state["rows"]
    )
    if not rows:
        rows = "<tr><td colspan=\"3\">尚无在编纸面</td></tr>"
    missing = "、".join(
        f"纸号 {p} 缺{'正面' if s == 'front' else '背面'}"
        for p, s in state["missing_faces"]
    )
    status = (
        "<div class=\"ok\">配齐：全部纸号正背两面齐全，可以封存定版。</div>"
        if state["complete"]
        else f"<div class=\"err\">尚不可封存：{html.escape(missing) or '尚未收卷'}</div>"
    )
    body = (
        "<h1>收卷工作台</h1>"
        f"<p>在编纸号 {len(state['papers'])} 个，已收纸面 {state['faces']} 个。</p>"
        f"{status}"
        "<table><tr><th>纸号</th><th>正面</th><th>背面</th></tr>"
        f"{rows}</table>"
        "<h2>上传批次</h2>"
        "<form method=\"post\" action=\"/archive/batch\" enctype=\"multipart/form-data\">"
        "<fieldset><label for=\"side\">面别</label>"
        "<select id=\"side\" name=\"side\"><option value=\"front\">正面（front）</option>"
        "<option value=\"back\">背面（back）</option></select>"
        "<label for=\"numbers\">逐页纸号（与本批页序一致，每行一个或空白分隔）</label>"
        "<textarea id=\"numbers\" name=\"numbers\" required placeholder=\"3&#10;1&#10;2\"></textarea>"
        "<label for=\"tiff_file\">本批 TIFF（经典 TIFF，每页一条带，未压缩或 PackBits）</label>"
        "<input id=\"tiff_file\" name=\"tiff_file\" type=\"file\" accept=\".tif,.tiff\" required>"
        "<button type=\"submit\">确认收卷</button></fieldset></form>"
        "<p class=\"note\">同号同面重传只替换该面，另一面保留。批内重号、纸号数与页数不符、"
        "坏魔数、页目录成环、条带越界、文件截断等结构性错误会整批退回，已收纸面不受影响。</p>"
        "<p><form method=\"post\" action=\"/archive/seal\" style=\"display:inline\">"
        "<button type=\"submit\">封存定版</button></form> "
        "<form method=\"post\" action=\"/archive/recycle\" style=\"display:inline\">"
        "<button type=\"submit\">在线回收未引用数据</button></form></p>"
    )
    handler.send_html(HTTPStatus.OK, _page("收卷工作台", body))


def _batch(handler, fields: dict) -> None:
    if "tiff_file" not in fields or fields["tiff_file"].get("path") is None:
        raise ArchiveError("必须上传一个 TIFF 文件")
    side = parse_side(fields.get("side", ""))
    try:
        numbers = parse_paper_numbers(fields.get("numbers", ""))
    except MergeError as exc:
        raise ArchiveError(str(exc))
    tiff_path = fields["tiff_file"]["path"]
    try:
        pages = load_pages_from_tiff(tiff_path)
    except TIFFError as exc:
        raise ArchiveError(f"TIFF 结构不合格，整批退回：{exc}")
    if len(numbers) != len(pages):
        raise ArchiveError(
            f"纸号 {len(numbers)} 条与本批页数 {len(pages)} 不符，整批退回"
        )
    handler.server.archive.commit_batch(
        side,
        numbers,
        tiff_path,
        pages,
    )
    state = handler.server.archive.state()
    extra = ""
    if state["complete"]:
        extra = "<p>当前在编面已配齐，可封存定版。</p>"
    handler.send_html(
        HTTPStatus.OK,
        _notice_page(
            f"已确认收卷 {len(pages)} 页（{'正面' if side == 'front' else '背面'}）。",
            extra,
        ),
    )


def _seal(handler) -> None:
    manifest = handler.server.archive.seal()
    body = (
        f"<p>版本 <code>{html.escape(manifest['version'])}</code> 已封存："
        f"{len(manifest['papers'])} 张纸、{manifest['page_count']} 页，"
        f"成品 {manifest['total_size']} 字节。</p>"
        f"<p><a href=\"/versions/download?version={html.escape(manifest['version'])}\">下载该版本 TIFF</a></p>"
    )
    handler.send_html(
        HTTPStatus.OK,
        _notice_page("封存完成（按纸号升序、先正后背）。", body),
    )


def _recycle(handler) -> None:
    stats = handler.server.archive.recycle()
    used = handler.server.archive.disk_usage()
    body = (
        f"<p>删除未引用对象 {stats['removed_objects']} 个，"
        f"释放 {stats['freed_bytes']} 字节；数据目录现占 {used} 字节。</p>"
    )
    handler.send_html(HTTPStatus.OK, _notice_page("在线回收完成。", body))


def _invalidate(handler, fields: dict) -> None:
    version = (fields.get("version") or "").strip()
    manifest = handler.server.archive.invalidate(version)
    body = (
        f"<p>版本 <code>{html.escape(version)}</code> 已作废，"
        f"不再参与回收引用；已下载的旧版副本不受影响。</p>"
    )
    handler.send_html(HTTPStatus.OK, _notice_page("作废完成。", body))


def versions_html(archive) -> str:
    rows = []
    for v in archive.list_versions():
        rows.append(
            "<tr><td><a href=\"/versions/download?version={v}\">{v}</a></td>"
            "<td>{created}</td><td>{papers}</td><td>{page_count}</td>"
            "<td>{size}</td><td>"
            "<form method=\"post\" action=\"/versions/invalidate\" style=\"display:inline\">"
            "<input type=\"hidden\" name=\"version\" value=\"{v}\">"
            "<button type=\"submit\">作废</button></form></td></tr>".format(
                v=html.escape(v["version"]),
                created=html.escape(str(v["created"])),
                papers=len(v["papers"]),
                page_count=v["page_count"],
                size=v["total_size"],
            )
        )
    if not rows:
        rows.append("<tr><td colspan=\"6\">尚无有效版本</td></tr>")
    body = (
        "<h1>有效版本</h1>"
        "<table><tr><th>版本</th><th>封存时间</th><th>纸数</th><th>页数</th>"
        "<th>字节</th><th>操作</th></tr>" + "".join(rows) + "</table>"
        "<p><form method=\"post\" action=\"/archive/recycle\">"
        "<button type=\"submit\">在线回收未引用数据</button></form></p>"
        "<p class=\"note\">作废版本不会删除其在编引用之外的数据；"
        "回收只删除在编面与有效版都不引用的条带对象。</p>"
    )
    return _page("版本", body)

