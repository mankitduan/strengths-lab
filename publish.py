"""Publish explicitly selected course trees to GitHub Pages."""
import hashlib
import html
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from PIL import Image, ImageDraw
from reportlab.graphics.barcode.qrencoder import QRCode

esc = html.escape
STYLE = '*{box-sizing:border-box}html{font:17px/1.8 system-ui,"PingFang SC","Microsoft YaHei",sans-serif;color:#1d2d35;background:#fafbfa}main,footer{max-width:49rem;margin:auto;padding:2rem 1.25rem}main{min-height:70vh}a{color:#17624d;text-underline-offset:.2em;overflow-wrap:anywhere}nav{display:flex;justify-content:space-between;border-bottom:1px solid #cddbd3;padding:.4rem 0 .8rem;font-size:.9rem}h1{font:600 clamp(2rem,5vw,3.2rem)/1.28 Georgia,"Songti SC",serif;margin:2rem 0}h2,h3,h4,h5{line-height:1.4;margin:1.6em 0 .6em}p,li,aside,blockquote,td,summary{white-space:pre-line;overflow-wrap:anywhere}p{margin:.7em 0}blockquote,aside{border-left:3px solid #548574;padding:.55rem 1rem;margin:.8rem 0;background:#eff4f0}figure{margin:1rem 0}img{display:block;max-width:100%;height:auto}small,footer,figcaption{color:#4e5e56;font-size:.87rem}.scroll,pre{overflow-x:auto}table{border-collapse:collapse}td{border:1px solid #cddbd3;padding:.4rem .65rem}details{margin:1rem 0}summary{cursor:pointer}hr{border:0;border-top:1px solid #cddbd3}\n'
BASE = os.environ.get("PAGES_URL", "").rstrip("/")
COLORS = {"green": "#287241", "blue": "#2259a2", "red": "#a33032", "orange": "#975815",
          "purple": "#72499a", "pink": "#993d70", "gray": "#595e63", "brown": "#775740", "yellow": "#786000"}
BACKGROUNDS = {"green": "#e3f2e7", "blue": "#e3eff9", "red": "#f9e1df", "orange": "#fcebd7",
               "purple": "#f0e7f8", "pink": "#fae5ef", "gray": "#eee", "brown": "#f1e9e2", "yellow": "#faf1c9"}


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
        if (parts.hostname or "").endswith(".notion.site") or parts.hostname in ("notion.so", "www.notion.so", "notion.com", "www.notion.com") or url.startswith("/"):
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


def media(block, folder, published):
    kind = block["type"]
    data = block[kind]
    source = data.get("type")
    url = data.get(source, {}).get("url", "")
    if not safe_url(url):
        raise ValueError("无法读取附件 " + block["id"])
    label = data.get("name") or unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "附件"
    caption = rich(data.get("caption", []), published)
    if source == "external":
        return link(url, caption or esc(label))
    if source != "file" or urlsplit(url).scheme != "https":
        raise ValueError("未知附件类型 " + block["id"])
    suffix = Path(label).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".bin"
    if suffix not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".zip", ".mp4", ".mp3", ".txt", ".csv"}:
        suffix = ".bin"
    is_image = kind == "image" and suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")
    area = "images" if is_image else "downloads"
    version = block["id"] + block.get("last_edited_time", "") + urlsplit(url).path
    name = hashlib.sha256(version.encode()).hexdigest()[:32] + suffix
    target = folder / area / name
    target.parent.mkdir(exist_ok=True)
    with urlopen(url, timeout=60) as src, target.open("wb") as dst:
        shutil.copyfileobj(src, dst)
        if src.headers.get("Content-Length") and dst.tell() != int(src.headers["Content-Length"]):
            raise OSError("附件下载不完整")
    path = area + "/" + name
    if is_image:
        return f'<figure><img loading="lazy" alt="{esc(label)}" src="{path}"><figcaption>{caption}</figcaption></figure>'
    return link(path, caption or esc(label))


def render(blocks, children, folder, pages):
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
        if block.get("has_children") and kind not in ("child_page", "child_database", "synced_block"):
            nested = render(children[key], children, folder, pages)
        if list_tag:
            markup = f"<li{attrs}>{body}{nested}</li>"
        elif kind in ("heading_1", "heading_2", "heading_3", "heading_4"):
            tag = "h" + str(1 + int(kind[-1]))
            markup = f"<{tag}{attrs}>{body}</{tag}>" + nested
        elif kind in ("paragraph", "quote", "callout", "to_do", "code", "equation"):
            tag = {"quote":"blockquote", "callout":"aside", "code":"pre"}.get(kind, "p")
            if kind == "to_do":
                body = ("☑ " if data["checked"] else "☐ ") + body
            if kind == "equation":
                body = esc(data["expression"])
            markup = f"<{tag}{attrs}>{body}</{tag}>{nested}"
        elif kind == "toggle":
            markup = f"<details{attrs}><summary>{body}</summary>{nested}</details>"
        elif kind in ("image", "pdf", "file", "video", "audio"):
            markup = f"<div{attrs}>" + media(block, folder, pages) + "</div>"
        elif kind == "table":
            markup = f'<div class="scroll"><table{attrs}>{nested}</table></div>'
        elif kind == "table_row":
            markup = "<tr>" + "".join("<td>" + rich(cell, pages) + "</td>" for cell in data["cells"]) + "</tr>"
        elif kind == "synced_block":
            original = identifier((data.get("synced_from") or {}).get("block_id", key))
            if original in children:
                markup = render(children[original], children, folder, pages)
            else:
                markup = "<small>此同步区块暂不可用</small>"
        elif kind in ("unsupported", "copy_indicator"):
            markup = ""
        elif kind in ("column", "column_list"):
            markup = nested
        elif kind == "divider":
            markup = "<hr>"
        elif kind in ("embed", "bookmark", "link_preview"):
            url = safe_url(data.get("url"))
            markup = link(url, rich(data.get("caption", []), pages) or esc(url)) if url else ""
        elif kind in ("link_to_page", "child_page"):
            dest = data.get("page_id", key)
            markup = link(page_path(dest), esc(pages[identifier(dest)])) if identifier(dest) in pages else '<small>关联页面未列入公开讲义目录</small>'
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
    pages, children, parents = {}, {}, {}
    def visit(container, page):
        if container in children:
            return
        blocks = [b for b in api.children(container) if not b.get("archived") and not b.get("in_trash")]
        children[container] = blocks
        for b in blocks:
            key, kind = identifier(b["id"]), b["type"]
            if kind == "child_page":
                pages[key] = b[kind]["title"]
                parents[key] = page
                visit(key, key)
            elif kind == "synced_block":
                original = identifier((b[kind].get("synced_from") or {}).get("block_id", key))
                try:
                    visit(original, page)
                except HTTPError as exc:
                    if exc.code not in (403, 404):
                        raise
            elif b.get("has_children") and kind != "child_database":
                visit(key, page)
    for root in roots:
        data = api.get("pages/" + root)
        if data.get("in_trash") or data.get("archived"):
            continue
        prop = next((p for p in data["properties"].values() if p["type"] == "title"), {})
        pages[root] = "".join(t["plain_text"] for t in prop.get("title", [])) or "讲义"
        visit(root, root)
    return pages, children, parents


def document(title, body):
    return ('<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{esc(title)}</title><style>{STYLE}</style><main>{body}</main></html>')


def build(api, roots, dest):
    if not BASE.startswith("https://"):
        raise ValueError("缺少有效的 GitHub Pages 网址")
    pages, children, parents = collect(api, roots)
    dest.mkdir(parents=True, exist_ok=False)
    for key, title in pages.items():
        directory = dest / "p" / key
        directory.mkdir(parents=True)
        content = render(children[key], children, directory, pages)
        up = link(page_path(parents[key]), "上一级") if key in parents else link(BASE + "/", "公开课程")
        nav = "<nav>" + up + link("qr.png", "查看二维码") + "</nav>"
        (directory / "index.html").write_text(document(title, nav + "<h1>" + esc(title) + "</h1>" + content))
        make_qr(page_path(key), directory / "qr.png")
    top = [key for key in roots if key in pages and key not in parents]
    menu = "".join("<li>" + link(page_path(key), esc(pages[key])) + "</li>" for key in top)
    (dest / "index.html").write_text(document("公开课程", '<nav>公开课程' + link("qr.png", "查看二维码") + '</nav><h1>课程与讲义</h1><ul>' + menu + '</ul>'))
    make_qr(BASE + "/", dest / "qr.png")


if __name__ == "__main__":
    try:
        build(Notion(os.environ["NOTION_TOKEN"]), roots_from(os.environ["NOTION_ROOTS"]), Path("public"))
    except HTTPError as exc:
        sys.exit(f"内容同步失败，HTTP {exc.code}。请检查页面访问授权和附件。")
