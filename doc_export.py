"""Download / Send buttons that give teachers a real PDF of their documents.

The PDF is built from the page the server has already produced, so login, class
access and print charges apply exactly as on screen: locked lessons are left
out and a locked record of work cannot be downloaded.
Needs the reportlab package; without it nothing changes.
"""
import base64
import io
import logging
import re
from html.parser import HTMLParser
from xml.sax.saxutils import escape

from fastapi.responses import HTMLResponse, Response

from shared import get_db_connection

log = logging.getLogger(__name__)
PAGES = re.compile(r"^/schemes/(?:print/(\d+)/(\d+)|documents/(\d+)/(\d+)/(lessons|record|notes))$")
PHOTO = re.compile(r"/schemes/documents/\d+/(\d+)/notes/photo/(\d+)$")
VOID = {"br", "img", "input", "meta", "link", "hr", "col", "area", "base", "embed", "source", "wbr"}
BLOCK = {"div", "p", "h1", "h2", "h3", "h4", "ul", "ol", "li", "table", "figure", "figcaption", "section", "form",
         "dl", "dt", "dd", "svg"}
SKIP_TAGS = {"script", "style", "button", "select", "details", "nav", "col", "colgroup"}
SKIP_CLASSES = {"bar", "no-print", "missing", "pagefoot", "eh-bar", "gap"}


class Node:
    def __init__(self, tag, attrs=()):
        self.tag, self.attrs, self.kids = tag, {k: v or "" for k, v in attrs}, []

    @property
    def classes(self):
        return set(self.attrs.get("class", "").split())

    def find(self, test):
        if test(self):
            yield self
        else:
            for kid in self.kids:
                if isinstance(kid, Node):
                    yield from kid.find(test)

    def text(self):
        return "".join(k if isinstance(k, str) else k.text() for k in self.kids)


class Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].kids.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].kids.append(Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].kids.append(data)


def _safe(text):
    """The built-in PDF fonts cover Western characters only."""
    text = text.replace("\u2192", "->").replace("\u2264", "<=").replace("\u2265", ">=")
    return text.encode("cp1252", "ignore").decode("cp1252")


def _skipped(node):
    return (node.tag in SKIP_TAGS or node.classes & SKIP_CLASSES
            or (node.tag == "input" and node.attrs.get("type") == "hidden"))


class Writer:
    def __init__(self, width, copy_id, split=0):
        from reportlab.lib.styles import ParagraphStyle
        self.width, self.copy_id, self.split = width, copy_id, split
        base = ParagraphStyle("body", fontName="Times-Roman", fontSize=10.5, leading=13.5, spaceAfter=3)
        self.styles = {"body": base, "cell": ParagraphStyle("cell", base, fontSize=8.5, leading=10.5, spaceAfter=1)}
        for name, size, align in (("h1", 16, 1), ("h2", 13, 1), ("h3", 11, 0), ("h4", 11, 0)):
            self.styles[name] = ParagraphStyle(name, base, fontName="Times-Bold", fontSize=size, leading=size * 1.25,
                                               alignment=align, spaceBefore=6, spaceAfter=4)

    def para(self, markup, style):
        from reportlab.platypus import Paragraph
        markup = re.sub(r"^(\s|<br/>)+|(\s|<br/>)+$", "", markup)
        return [Paragraph(markup, self.styles[style])] if re.sub(r"<[^>]*>", "", markup).strip() else []

    def inline(self, node, pre):
        if isinstance(node, str):
            text = escape(_safe(node))
            return text.replace("\n", "<br/>") if pre else re.sub(r"\s+", " ", text)
        if _skipped(node):
            return ""
        if node.tag == "br":
            return "<br/>"
        if node.tag == "input":
            value = node.attrs.get("value", "")
            if node.attrs.get("type") == "date" and re.match(r"\d{4}-\d\d-\d\d$", value):
                value = "/".join(reversed(value.split("-")))
            return escape(_safe(value))
        pre = pre or node.tag == "textarea" or "pre-line" in node.attrs.get("style", "")
        inner = "".join(self.inline(k, pre) for k in node.kids)
        return f"<b>{inner}</b>" if node.tag in ("b", "strong", "th") and inner else inner

    def blocks(self, node, style="body", pre=False):
        out, run = [], []
        pre = pre or "pre-line" in node.attrs.get("style", "")

        def flush():
            out.extend(self.para("".join(run), style))
            run.clear()

        for kid in node.kids:
            if isinstance(kid, Node) and _skipped(kid):
                continue
            if isinstance(kid, Node) and kid.tag == "img":
                flush()
                out.extend(self.image(kid))
            elif isinstance(kid, Node) and (kid.tag in BLOCK or kid.tag in ("thead", "tbody")):
                flush()
                if kid.tag == "table":
                    out.extend(self.table(kid))
                elif kid.tag == "svg":  # charts: keep their labels and figures
                    labels = " | ".join(t.text().strip() for t in kid.find(lambda n: n.tag == "text"))
                    out.extend(self.para(escape(_safe("Chart: " + labels)), style))
                elif kid.tag == "li":
                    out.extend(self.para("\u2022 " + "".join(self.inline(k, pre) for k in kid.kids), style))
                else:
                    own = kid.tag if kid.tag in self.styles and style != "cell" else style
                    out.extend(self.blocks(kid, own, pre))
            else:
                run.append(self.inline(kid, pre))
        flush()
        return out

    def image(self, node):
        from reportlab.lib.utils import ImageReader
        from reportlab.platypus import Image
        src, data = node.attrs.get("src", ""), None
        try:
            match = PHOTO.search(src)
            if src.startswith("data:image/") and ";base64," in src:
                data = base64.b64decode(src.split(",", 1)[1])
            elif match and int(match[1]) == self.copy_id:
                with get_db_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT data FROM lesson_note_images WHERE id = %s AND copy_id = %s;",
                                    (int(match[2]), self.copy_id))
                        row = cur.fetchone()
                data = bytes(row[0]) if row else None
            if not data:
                return []
            w, h = ImageReader(io.BytesIO(data)).getSize()
            scale = min(self.width * 0.6 / w, 220 / h, 1)
            return [Image(io.BytesIO(data), width=w * scale, height=h * scale)]
        except Exception:  # a broken picture must not stop the document
            return []

    def table(self, node):
        from reportlab.lib import colors
        from reportlab.platypus import Table
        rows = [r for r in node.find(lambda n: n.tag == "tr") if "gap" not in r.classes]
        grid, spans, weights = [], [], {}
        for y, row in enumerate(rows):
            line = []
            for cell in [c for c in row.kids if isinstance(c, Node) and c.tag in ("td", "th")]:
                span = int(cell.attrs.get("colspan") or 1)
                x = len(line)
                content = self.blocks(cell, "cell")
                if cell.tag == "th":
                    content = self.para(f"<b>{self.inline(cell, False)}</b>", "cell")
                line.append(content or "")
                line.extend([""] * (span - 1))
                if span > 1:
                    spans.append(("SPAN", (x, y), (x + span - 1, y)))
                else:
                    weights[x] = max(weights.get(x, 4), min(len(cell.text().strip()), 220))
            grid.append(line)
        if not grid:
            return []
        columns = max(map(len, grid))
        grid = [line + [""] * (columns - len(line)) for line in grid]
        share = [max(weights.get(x, 4), 9) ** 0.5 for x in range(columns)]
        widths = [self.width * s / sum(share) for s in share]
        header = 1 if any(isinstance(c, Node) and c.tag == "th" for c in rows[0].kids) else 0
        table = Table(grid, colWidths=widths, repeatRows=header, splitInRow=self.split)
        table.setStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3), *spans])
        return [table]


def build_pdf(page: str, copy_id: int, landscape_page: bool, split: int = 0):
    """PDF bytes, or None when the page is locked or has nothing printable."""
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import PageBreak, SimpleDocTemplate, Spacer
    from reportlab.platypus.doctemplate import LayoutError
    if re.search(r"@media print\s*\{\s*main\s*\{\s*display:none", page):
        return None
    tree = Tree()
    tree.feed(page)
    parts = list(tree.root.find(lambda n: bool(n.classes & {"sheet", "doc"})))
    parts = [p for p in parts if "locked" not in p.classes]
    if not parts:
        return None
    feet = list(tree.root.find(lambda n: "pagefoot" in n.classes))
    foot = _safe(" ".join(feet[0].text().split())) if feet else ""
    size = landscape(A4) if landscape_page else A4
    margin = 34
    writer = Writer(size[0] - 2 * margin, copy_id, split)
    story = []
    for part in parts:
        if story:
            story.append(PageBreak())
        for cover in [k for k in part.kids if isinstance(k, Node) and "cover" in k.classes]:
            story.append(Spacer(1, size[1] * 0.18))
            story.extend(writer.blocks(cover, "h2"))
            story.append(PageBreak())
            part.kids.remove(cover)
        story.extend(writer.blocks(part))

    def footer(canvas, doc):
        canvas.setFont("Times-Roman", 8)
        canvas.drawCentredString(size[0] / 2, 16, f"{foot}   |   Page {doc.page}")

    out = io.BytesIO()
    try:
        SimpleDocTemplate(out, pagesize=size, leftMargin=margin, rightMargin=margin, topMargin=margin,
                          bottomMargin=margin).build(story, onFirstPage=footer, onLaterPages=footer)
    except LayoutError:  # one table row is taller than a page: let rows break across pages
        if split:
            raise
        return build_pdf(page, copy_id, landscape_page, split=1)
    return out.getvalue()


def _filename(copy_id, kind):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT subject_name, grade_name, term, year FROM scheme_copies WHERE id = %s;", (copy_id,))
            row = cur.fetchone() or ()
    name = "_".join([kind, *map(str, row)])
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:90] + ".pdf"


_BUTTONS = """<div class="bar no-print" id="eh-share" style="display:flex;flex-wrap:wrap;gap:8px;margin:0 0 12px">
<style>#eh-share button{min-height:44px;padding:10px 16px;border:0;border-radius:10px;background:#047857;color:#fff;
font:bold 14px Arial,sans-serif;cursor:pointer}.eh-dl,button[onclick="window.print()"]{display:none!important}@media print{#eh-share{display:none!important}}</style>
<button type="button" data-do="get">&#11015; Download PDF</button><button type="button" data-do="send">&#128228; Send</button>
<button type="button" data-do="print">&#128424; Print</button><span role="status" style="align-self:center"></span></div>
<script>(function(){
var bar=document.getElementById('eh-share'),note=bar.querySelector('span'),ready=null,changed=false;
addEventListener('input',function(e){if(!bar.contains(e.target)&&e.target.tagName!=='SELECT'){changed=true;ready=null}});
var url=new URL(location.href);url.searchParams.set('pdf','1');
function save(f){var a=document.createElement('a');a.href=URL.createObjectURL(f);a.download=f.name;document.body.appendChild(a);a.click();a.remove()}
async function file(){
  if(ready)return ready;
  note.textContent='Preparing\u2026';
  var r=await fetch(url,{credentials:'same-origin'});
  if(!r.ok||(r.headers.get('content-type')||'').indexOf('pdf')<0)throw new Error();
  var name=(/filename="([^"]+)"/.exec(r.headers.get('content-disposition')||'')||[0,'document.pdf'])[1];
  ready=new File([await r.blob()],name,{type:'application/pdf'});return ready;
}
bar.addEventListener('click',async function(e){
  var what=e.target.dataset.do;if(!what)return;
  if(what==='print'){window.print();return}
  var warn=changed?' Unsaved typing is not included: save first.':'';
  try{
    var f=await file();
    if(what==='send'&&navigator.canShare&&navigator.canShare({files:[f]})){
      try{await navigator.share({files:[f],title:f.name});note.textContent=warn}
      catch(x){note.textContent=x.name==='AbortError'?'':'Ready. Tap Send again.'}
    }else{save(f);note.textContent=(what==='send'?'Saved to your phone. Attach it from Downloads.':'Downloaded.')+warn}
  }catch(x){note.textContent='Could not prepare the PDF. Check your network and that you are still logged in.'}
});
})();</script>"""


async def _export(request, call_next):
    match = PAGES.match(request.url.path)
    response = await call_next(request)
    if (not match or request.method != "GET" or response.status_code != 200
            or "text/html" not in response.headers.get("content-type", "")):
        return response
    copy_id = int(match[2] or match[4])
    kind = match[5] or "scheme"
    body = b"".join([chunk async for chunk in response.body_iterator])
    headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"]

    def same(content):
        new = Response(content, status_code=200)
        new.raw_headers = headers + [(b"content-length", str(len(content)).encode())]
        return new

    page = body.decode("utf-8", "replace")
    if re.search(r"@media print\s*\{\s*main\s*\{\s*display:none", page):
        return same(body)  # not paid for: the page already offers the unlock link
    if request.query_params.get("pdf") != "1":
        return same(re.sub(r"(<body[^>]*>)", lambda m: m[1] + _BUTTONS, page, count=1).encode())
    try:
        from starlette.concurrency import run_in_threadpool
        pdf = await run_in_threadpool(build_pdf, page, copy_id, kind in ("scheme", "record"))
    except Exception:
        log.exception("PDF export failed for %s", request.url.path)
        pdf = None
    if not pdf:
        return HTMLResponse('<p style="font:16px system-ui;padding:24px">This PDF could not be made. Unlock the '
                            'document first, or use Print. <a href="javascript:history.back()">Go back</a></p>', 422)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{_filename(copy_id, kind)}"', "Cache-Control": "private, no-store"})


def install_doc_export(app):
    try:
        import reportlab  # noqa: F401
    except ImportError:
        log.warning("reportlab is not installed: PDF download buttons are off. Add it to requirements.txt.")
        return
    app.middleware("http")(_export)
