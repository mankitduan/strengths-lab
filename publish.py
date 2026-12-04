"""将 NOTION_ROOTS 中的课程页面树输出到 GitHub Pages。仅做只读静态展示。

每次运行用 synced_from.block_id 重新读取同步块原件，在引用处生成内容。
授权原件所在页即可，不要把个人资料页加入 NOTION_ROOTS。403/404、循环引用
或附件下载错误都会终止构建，由工作流保留上次成功部署。GitHub 的令牌只供构建使用。
此脚本自行生成 HTML/CSS，不包含 Notion 或 Super 的前端。字体、颜色值、栏距、
封面裁切和媒体控件是网页实现；浏览器字体、外站嵌入及 API 未提供的属性无法保证一致。
不会提供数据库视图、编辑协作或 Notion 的全部交互。copy_indicator 不生成可见正文。
"""
import hashlib
import html
import http.client
import json
import os
from pathlib import Path
from functools import lru_cache
import re
import shutil
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from PIL import Image, ImageDraw
from reportlab.graphics.barcode.qrencoder import QRCode

esc = html.escape
STYLE = '*{box-sizing:border-box}html{font:17px/1.8 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;color:#1d2d35;background:#fafbfa}main,footer{max-width:49rem;margin:auto;padding:2rem 1.25rem}main{min-height:70vh}a{color:#17624d;text-underline-offset:.2em;overflow-wrap:anywhere}nav{display:flex;justify-content:space-between;border-bottom:1px solid #cddbd3;padding:.4rem 0 .8rem;font-size:.9rem}h1{font:600 clamp(2rem,5vw,3.2rem)/1.28 Georgia,"Songti SC",serif;margin:2rem 0}h2,h3,h4,h5{line-height:1.4;margin:1.6em 0 .6em}p,li,aside,blockquote,td,summary{white-space:pre-line;overflow-wrap:anywhere}p{margin:.7em 0}blockquote,aside{border-left:3px solid #548574;padding:.55rem 1rem;margin:.8rem 0;background:#eff4f0}figure{margin:1rem 0}img{display:block;max-width:100%;height:auto}small,footer,figcaption{color:#4e5e56;font-size:.87rem}.scroll,pre{overflow-x:auto}table{border-collapse:collapse}td{border:1px solid #cddbd3;padding:.4rem .65rem}details{margin:1rem 0}summary{cursor:pointer}hr{border:0;border-top:1px solid #cddbd3}\n'
STYLE += """
summary{display:list-item;padding:.35em 0}summary>h2,summary>h3,summary>h4,summary>h5{display:inline;margin:0}
.fold-content{margin-inline-start:clamp(.55rem,2vw,1.25rem);padding-inline-start:.55rem;border-inline-start:1px solid #cddbd3}
video,audio,iframe{display:block;width:100%;max-width:100%;border:0}
.video-frame{aspect-ratio:16/9}.pdf-frame{height:70vh;min-height:18rem}
"""
STYLE += """
html{background:white;color:#37352f;font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:756px;padding:0 24px 3rem}.page-title{font-family:inherit;font-size:2.5rem;font-weight:700;line-height:1.2;margin:.35em 0 .8em}
.page-cover{width:100%;height:clamp(9rem,27vh,22rem);object-fit:cover}.page-icon{font-size:3.7rem;line-height:1.15;margin-top:1rem}
.with-cover .page-icon{margin-top:-.55em;position:relative}
.n-icon{display:inline-block;width:1.2em;height:1.2em;object-fit:contain;vertical-align:-.2em;margin-right:.3em}
.columns{display:flex;align-items:flex-start;gap:1.4rem}.column{min-width:0}
aside.callout{border:0;border-radius:4px;background:#f1f1ef;display:flex;align-items:flex-start;gap:.45rem;padding:1rem}
.callout-body{flex:1;min-width:0}td,th{border:1px solid #dededb;padding:.4rem .65rem;text-align:left}
th{background:#f1f1ef}a{color:inherit}blockquote{color:inherit;border-color:currentColor;background:transparent}
@media(max-width:650px){.columns{display:block}.column{width:100%}.page-title{font-size:2rem}}
"""
BASE = os.environ.get("PAGES_URL", "").rstrip("/")
# 浅色网页使用接近 Notion 的调色板；API 提供颜色名，不提供访客端计算后的 CSS。
COLORS = {"gray":"#787774","brown":"#9f6b53","orange":"#d9730d","yellow":"#cb912f",
          "green":"#448361","blue":"#337ea9","purple":"#9065b0","pink":"#c14c8a","red":"#d44c47"}
BACKGROUNDS = {"gray":"#f1f1ef","brown":"#f4eeee","orange":"#fbecdd","yellow":"#fbf3db",
               "green":"#edf3ec","blue":"#e7f3f8","purple":"#f4f0f7","pink":"#f9eef3","red":"#fdebec"}
# 此处仅核验这两门课程现有的签名，不将签名页加入公开目录。
# 若在 Notion 中有意删除或换用新的签名原块，请同步调整本项核验。
SIGNATURE_SOURCE = "36cc9c99af68808b84c0f093845a2270"
SIGNATURE_COURSES = {"3dac9c99af6880a8ac38e8738466142f", "3ddc9c99af68809c82c3f63e939d4012"}


def identifier(value):
    return UUID(value).hex


def page_path(value):
    return BASE + "/p/" + identifier(value) + "/"


def link(url, label):
    return f'<a href="{esc(url)}">{label}</a>'


def safe_url(url):
    return url if url and urlsplit(url).scheme.lower() in ("https", "http", "mailto") else ""


def tone(name):
    if name in COLORS:
        return f' style="color:{COLORS[name]}"'
    if name.endswith("_background") and name[:-11] in BACKGROUNDS:
        return f' style="background:{BACKGROUNDS[name[:-11]]}"'
    return ""


def rich(items, published):
    pieces = []
    for item in items:
        value = esc(item.get("plain_text", ""))
        ann = item.get("annotations", {})
        for key, tag in (("bold","strong"), ("italic","em"), ("code","code"), ("strikethrough","s"), ("underline","u")):
            if ann.get(key):
                value = f"<{tag}>{value}</{tag}>"
        if color := tone(ann.get("color", "")):
            value = f"<span{color}>{value}</span>"
        url = item.get("href") or ""
        parts = urlsplit(url)
        if (parts.hostname or "").endswith(".notion.site") or parts.hostname in ("app.notion.com", "notion.so", "www.notion.so", "notion.com", "www.notion.com") or url.startswith("/"):
            tail = parts.path.rstrip("/").split("/")[-1].replace("-", "")
            dest = tail[-32:].lower()
            if dest in published:
                url = page_path(dest)
                anchor = parts.fragment.replace("-", "")
                if re.fullmatch("[a-fA-F0-9]{32}", anchor):
                    url += "#" + anchor.lower()
                value = link(url, value)
                pieces.append(value)
                continue
        if safe_url(url):
            value = link(url, value)
        pieces.append(value)
    return "".join(pieces)


class Notion:
    def __init__(self, token):
        self.token = token

    def get(self, path):
        req = Request("https://api.notion.com/v1/" + path, headers={
            "Authorization": "Bearer " + self.token, "Notion-Version": "2025-09-03"})
        for attempt in range(4):
            time.sleep(.35)
            try:
                with urlopen(req, timeout=40) as response:
                    return json.load(response)
            except HTTPError as exc:
                if attempt == 3 or exc.code not in (429, 500, 502, 503, 504):
                    raise
                time.sleep(min(60, int(exc.headers.get("Retry-After", 2 ** attempt))))
            except (URLError, TimeoutError):
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)

    def children(self, key):
        path = "blocks/" + identifier(key) + "/children?page_size=100"
        cursor = ""
        while True:
            page = self.get(path + cursor)
            yield from page["results"]
            if not page["has_more"]:
                return
            cursor = "&start_cursor=" + quote(page["next_cursor"], safe="")


def make_qr(url, path):
    qr = QRCode(None, 1)
    qr.addData(url)
    qr.make()
    size = qr.getModuleCount()
    canvas = Image.new("1", ((size + 8) * 8,) * 2, 1)
    pen = ImageDraw.Draw(canvas)
    for y in range(size):
        for x in range(size):
            if qr.isDark(y, x):
                pen.rectangle(((x+4)*8, (y+4)*8, (x+5)*8-1, (y+5)*8-1), fill=0)
    canvas.save(path)


VIDEO_TYPES = {".mp4", ".m4v", ".webm", ".ogv", ".mov"}
MIME_SUFFIX = {
    "application/pdf": ".pdf", "video/mp4": ".mp4", "video/webm": ".webm",
    "video/quicktime": ".mov", "video/ogg": ".ogv",
}
ATTACHMENT_TYPES = VIDEO_TYPES | {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".pdf", ".doc", ".docx",
    ".ppt", ".pptx", ".xls", ".xlsx", ".zip", ".mp3", ".txt", ".csv",
}


def player_url(url):
    parts = urlsplit(url)
    host = parts.hostname
    query = parse_qs(parts.query)
    path = parts.path.strip("/").split("/")
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtube-nocookie.com"}:
        video = query.get("v", [""])[0]
        if host == "youtu.be":
            video = path[0]
        elif len(path) == 2 and path[0] in {"embed", "shorts", "live"}:
            video = path[1]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            return "https://www.youtube-nocookie.com/embed/" + video
    if host in {"www.bilibili.com", "bilibili.com", "m.bilibili.com", "player.bilibili.com"}:
        video = query.get("bvid", [""])[0] if host == "player.bilibili.com" else path[-1]
        if re.fullmatch(r"BV[A-Za-z0-9]{10}", video):
            page = query.get("p", query.get("page", ["1"]))[0]
            page = page if re.fullmatch(r"[1-9][0-9]{0,4}", page) else "1"
            return f"https://player.bilibili.com/player.html?bvid={video}&page={page}&autoplay=0"
    if host in {"v.qq.com", "m.v.qq.com"}:
        video = query.get("vid", [path[-1].removesuffix(".html")])[0]
        if re.fullmatch(r"[A-Za-z0-9]{11}", video):
            return "https://v.qq.com/txp/iframe/player.html?vid=" + video
    if host in {"www.vimeo.com", "vimeo.com", "player.vimeo.com"} and path[-1].isdigit():
        return "https://player.vimeo.com/video/" + path[-1]
    return ""


def media_view(kind, url, label, caption, suffix):
    src = esc(url)
    title = esc(label)
    player = player_url(url) if kind in {"embed", "video"} else ""
    if player:
        view = (f'<iframe class="video-frame" src="{esc(player)}" title="{title}" '
                'loading="lazy" allow="fullscreen; picture-in-picture" allowfullscreen></iframe>')
    elif kind == "pdf" or suffix == ".pdf":
        view = f'<iframe class="pdf-frame" loading="lazy" title="{title}" src="{src}"></iframe>'
    elif suffix in VIDEO_TYPES or (kind == "video" and not Path(urlsplit(url).path).suffix):
        view = f'<video controls playsinline preload="metadata" src="{src}"></video>'
    elif kind == "image":
        view = f'<img loading="lazy" alt="{title}" src="{src}">'
    elif kind == "audio":
        view = f'<audio controls preload="none" src="{src}"></audio>'
    else:
        view = ""
    if kind == "image" and view:
        return f"<figure>{view}<figcaption>{caption}</figcaption></figure>"
    action = "打开 PDF 原件" if kind == "pdf" or suffix == ".pdf" else title
    return f"<figure>{view}<figcaption>{caption}</figcaption>{link(url, action)}</figure>"


def media(block, folder, published):
    kind = block["type"]
    data = block[kind]
    source = data.get("type")
    url = data.get(source, {}).get("url", "") if kind != "embed" else data.get("url", "")
    if not safe_url(url):
        if kind == "embed":
            return ""
        raise ValueError("无法读取附件 " + block["id"])
    filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    label = data.get("name") or filename or {"video": "打开视频", "pdf": "打开 PDF 原件"}.get(kind, "打开原件")
    caption = rich(data.get("caption", []), published)
    suffix = Path(label).suffix.lower()
    if suffix not in ATTACHMENT_TYPES:
        suffix = Path(filename).suffix.lower()
    if source == "external" or kind == "embed":
        return media_view(kind, url, label, caption, suffix)
    if source != "file" or urlsplit(url).scheme != "https":
        raise ValueError("未知附件类型 " + block["id"])
    area = "images" if kind == "image" else "downloads"
    version = block["id"] + block.get("last_edited_time", "") + urlsplit(url).path
    stem = hashlib.sha256(version.encode()).hexdigest()[:32]
    (folder / area).mkdir(exist_ok=True)
    with urlopen(url, timeout=60) as src:
        mime = src.headers.get("Content-Type", "").split(";")[0].lower().strip()
        suffix = MIME_SUFFIX.get(mime, suffix)
        if kind == "pdf":
            suffix = ".pdf"
        if suffix not in ATTACHMENT_TYPES:
            suffix = ".bin"
        path = area + "/" + stem + suffix
        with (folder / path).open("wb") as dst:
            shutil.copyfileobj(src, dst)
            if src.headers.get("Content-Length") and dst.tell() != int(src.headers["Content-Length"]):
                raise OSError("附件下载不完整")
    return media_view(kind, path, label, caption, suffix)


@lru_cache(maxsize=None)
def artwork(url, directory, trusted_icon=False):
    """将原始封面和图标缓存在本次站点输出中。禁止把无来源限制的 SVG 放到同源站点。"""
    if urlsplit(url).scheme != "https":
        raise ValueError("封面或图标需要 HTTPS 来源")
    ext_by_type = {"image/png":".png", "image/jpeg":".jpg", "image/webp":".webp",
                   "image/gif":".gif", "image/avif":".avif", "image/bmp":".bmp"}
    if trusted_icon:
        ext_by_type["image/svg+xml"] = ".svg"
    with urlopen(url, timeout=60) as response:
        suffix = ext_by_type.get(response.headers.get_content_type())
        if not suffix:
            # 对特殊的外部图片保留 HTTPS 原地址；临时上传地址不能直接发布。
            raise ValueError("封面或图标的媒体类型无法静态保存：" + response.headers.get_content_type())
        slug = hashlib.sha256(url.split("?")[0].encode()).hexdigest()[:32] + suffix
        directory.mkdir(exist_ok=True)
        with (directory / slug).open("wb") as f:
            shutil.copyfileobj(response, f)
            size = response.headers.get("Content-Length")
            if size and f.tell() != int(size):
                raise OSError("封面或图标下载不完整")
    return BASE + "/art/" + slug


def page_art(obj, folder, css="n-icon"):
    if not obj:
        return ""
    kind = obj["type"]
    if kind == "emoji":
        return esc(obj["emoji"])
    value = obj[kind]
    native = kind == "icon"
    if native:
        path = quote(value["name"], safe="") + "_" + quote(value["color"], safe="")
        url = "https://www.notion.so/icons/" + path + ".svg"
    else:
        url = value.get("url", "")
    if not url or urlsplit(url).scheme != "https":
        raise ValueError("无法读取图标或封面：" + kind)
    # 旧 API 有时将内置图标返回为 external；按 Notion 自有路径识别。
    builtin = urlsplit(url).hostname in {"www.notion.so","www.notion.com"} and urlsplit(url).path.startswith("/icons/")
    if kind != "external" or builtin:
        url = artwork(url, folder.parents[1] / "art", native or builtin)
    return f'<img class="{css}" alt="" src="{esc(url)}">'


def render(blocks, children, folder, pages, metadata, sync_path=()):
    out = []
    active_list = None
    for block in blocks:
        kind = block["type"]
        data = block[kind]
        list_tag = {"bulleted_list_item":"ul", "numbered_list_item":"ol"}.get(kind)
        if active_list != list_tag:
            if active_list:
                out.append(f"</{active_list}>")
            if list_tag:
                out.append(f"<{list_tag}>")
            active_list = list_tag
        key = identifier(block["id"])
        attrs = f' id="{key}"' + tone(data.get("color", ""))
        body = rich(data.get("rich_text", []), pages)
        nested = ""
        if block.get("has_children") and kind not in ("child_page", "child_database", "synced_block", "table"):
            nested = render(children[key], children, folder, pages, metadata, sync_path)
        if list_tag:
            markup = f"<li{attrs}>{body}{nested}</li>"
        elif kind in ("heading_1", "heading_2", "heading_3", "heading_4"):
            tag = "h" + str(1 + int(kind[-1]))
            if data.get("is_toggleable"):
                markup = (f"<details{attrs}><summary><{tag}>{body}</{tag}></summary>"
                          f'<div class="fold-content">{nested}</div></details>')
            else:
                markup = f"<{tag}{attrs}>{body}</{tag}>" + nested
        elif kind == "callout":
            icon = page_art(data.get("icon"), folder)
            markup = f'<aside class="callout"{attrs}><span>{icon}</span><div class="callout-body">{body}{nested}</div></aside>'
        elif kind in ("paragraph", "quote", "to_do", "code", "equation"):
            tag = {"quote":"blockquote", "callout":"aside", "code":"pre"}.get(kind, "p")
            if kind == "to_do":
                body = ("☑ " if data["checked"] else "☐ ") + body
            if kind == "equation":
                body = esc(data["expression"])
            markup = f"<{tag}{attrs}>{body}</{tag}>{nested}"
        elif kind == "toggle":
            markup = f'<details{attrs}><summary>{body}</summary><div class="fold-content">{nested}</div></details>' 
        elif kind in ("image", "pdf", "file", "video", "audio", "embed"):
            markup = f"<div{attrs}>" + media(block, folder, pages) + "</div>"
        elif kind == "table":
            rows = []
            for row_idx, row in enumerate(children.get(key, [])):
                cells = []
                for col_idx, cell in enumerate(row["table_row"]["cells"]):
                    header = (row_idx == 0 and data.get("has_column_header")) or (col_idx == 0 and data.get("has_row_header"))
                    tag = "th" if header else "td"
                    cells.append(f"<{tag}>" + rich(cell, pages) + f"</{tag}>")
                rows.append("<tr>" + "".join(cells) + "</tr>")
            markup = f'<div class="scroll"><table{attrs}>' + "".join(rows) + "</table></div>"
        elif kind == "table_row":
            markup = "<tr>" + "".join("<td>" + rich(cell, pages) + "</td>" for cell in data["cells"]) + "</tr>"
        elif kind == "synced_block":
            original = identifier((data.get("synced_from") or {}).get("block_id", key))
            if original in sync_path:
                raise ValueError("同步块出现循环引用：" + original)
            markup = render(children[original], children, folder, pages, metadata, (*sync_path, original))
        elif kind == "copy_indicator":
            markup = ""
        elif kind == "column_list":
            markup = f'<div class="columns"{attrs}>{nested}</div>'
        elif kind == "column":
            weight = data.get("width_ratio")
            flex = float(weight) if isinstance(weight, (int, float)) and weight > 0 else 1
            markup = f'<div class="column" id="{key}" style="flex:{flex} 1 0%">{nested}</div>'
        elif kind == "divider":
            markup = "<hr>"
        elif kind in ("bookmark", "link_preview"):
            url = safe_url(data.get("url"))
            markup = link(url, rich(data.get("caption", []), pages) or esc(url)) if url else ""
        elif kind in ("link_to_page", "child_page"):
            dest = data.get("page_id", key)
            markup = link(page_path(dest), page_art(metadata[identifier(dest)].get("icon"), folder) + esc(pages[identifier(dest)])) if identifier(dest) in pages else '<small>关联页面未列入公开讲义目录</small>'
        elif kind in ("breadcrumb", "table_of_contents"):
            markup = ""
        else:
            raise ValueError(f"未支持的内容块 {kind}，位置 {key}")
        out.append(markup)
    if active_list:
        out.append(f"</{active_list}>")
    return "".join(out)


def roots_from(text):
    roots = []
    for entry in re.split(r"[\s,，]+", text.strip()):
        path = urlsplit(entry).path.rstrip("/")
        match = re.search(r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$", path)
        if not match:
            raise ValueError("请填写授权的 Notion 页面链接或 ID")
        key = identifier(match[1])
        if key not in roots:
            roots.append(key)
    return roots


def collect(api, roots):
    pages, children, parents, metadata = {}, {}, {}, {}

    def blocks_for(key):
        if key not in children:
            children[key] = [b for b in api.children(key) if not b.get("archived") and not b.get("in_trash")]
        return children[key]

    walked = set()
    sync_uses = set()
    def visit(container, page, from_source=False, active=()):
        if container in active:
            raise ValueError("检测到循环引用：" + container)
        state = (container, from_source)
        if state in walked:
            return
        for b in blocks_for(container):
            key, kind = identifier(b["id"]), b["type"]
            if kind == "child_page":
                # 同步块可以显示页面链接，但不通过外部原件扩展课程公开范围。
                if not from_source:
                    pages[key] = b[kind]["title"]
                    parents[key] = page
                    visit(key, key, False, (*active, container))
            elif kind == "synced_block":
                source = b[kind].get("synced_from")
                original = identifier(source["block_id"]) if source else key
                sync_uses.add((page, original))
                try:
                    visit(original, page, from_source or bool(source), (*active, container))
                except HTTPError as exc:
                    if exc.code not in (403, 404):
                        raise
                    raise RuntimeError(f"同步块读取失败 HTTP {exc.code}，原块 {original}，引用课程页 {page}。"
                                       "请将 Strengths Lab Sync 连接到原块所在页。") from exc
                print(f"同步块 {original} → 课程页 {page}，直接子块 {len(children[original])} 个", flush=True)
            elif b.get("has_children") and kind != "child_database":
                visit(key, page, from_source, (*active, container))
        walked.add(state)

    for root in roots:
        data = api.get("pages/" + root)
        if data.get("in_trash") or data.get("archived"):
            continue
        metadata[root] = data
        prop = next((p for p in data["properties"].values() if p["type"] == "title"), {})
        pages[root] = "".join(t["plain_text"] for t in prop.get("title", [])) or "讲义"
        visit(root, root)
    for key in pages:
        if key not in metadata:
            metadata[key] = api.get("pages/" + key)
    # 防止 API 对无权读取的原件只返回空结果或省略副本，却被标记为成功。
    for course in SIGNATURE_COURSES.intersection(pages):
        if (course, SIGNATURE_SOURCE) not in sync_uses or not children.get(SIGNATURE_SOURCE):
            raise ValueError(f"课程 {course} 未读到预期的非空签名块。请检查 Signature 页授权及课程中的同步引用。")
    return pages, children, parents, metadata


def document(title, body, cover=""):
    return ('<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{esc(title)}</title><style>{STYLE}</style>{cover}<main>{body}</main></html>')


def build(api, roots, dest):
    if not BASE.startswith("https://"):
        raise ValueError("缺少有效的 GitHub Pages 网址")
    pages, children, parents, metadata = collect(api, roots)
    dest.mkdir(parents=True, exist_ok=False)
    for key, title in pages.items():
        directory = dest / "p" / key
        directory.mkdir(parents=True)
        content = render(children[key], children, directory, pages, metadata)
        up = link(page_path(parents[key]), "上一级") if key in parents else link(BASE + "/", "公开课程")
        nav = "<nav>" + up + link("qr.png", "查看二维码") + "</nav>"
        data = metadata[key]
        cover = page_art(data.get("cover"), directory, "page-cover")
        icon = page_art(data.get("icon"), directory)
        header = ('<header' + (' class="with-cover"' if cover else '') + '>'
                  + ('<div class="page-icon">' + icon + '</div>' if icon else '')
                  + '<h1 class="page-title">' + esc(title) + '</h1></header>')
        (directory / "index.html").write_text(document(title, header + content + nav, cover), encoding="utf-8")
        make_qr(page_path(key), directory / "qr.png")
    top = [key for key in roots if key in pages and key not in parents]
    menu = "".join("<li>" + link(page_path(key), esc(pages[key])) + "</li>" for key in top)
    (dest / "index.html").write_text(document("公开课程", '<nav>公开课程' + link("qr.png", "查看二维码") + '</nav><h1>课程与讲义</h1><ul>' + menu + '</ul>'))
    if len(top) == 1:
        # 保留共享主页地址和二维码，将访客直接带到 Notion 原主页对应的静态页。
        canonical = esc(page_path(top[0]))
        (dest / "index.html").write_text('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=' + canonical + '"><a href="' + canonical + '">' + esc(pages[top[0]]) + '</a>', encoding="utf-8")
    make_qr(BASE + "/", dest / "qr.png")


if __name__ == "__main__":
    try:
        build(Notion(os.environ["NOTION_TOKEN"]), roots_from(os.environ["NOTION_ROOTS"]), Path("public"))
    except HTTPError as exc:
        sys.exit(f"内容同步失败，HTTP {exc.code}。请检查页面访问授权和附件。")
