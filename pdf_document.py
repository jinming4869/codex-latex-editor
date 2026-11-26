"""Preview a local PDF and edit its selectable text when permitted."""

from collections import Counter
from contextlib import contextmanager
import hashlib
import math
import secrets
from statistics import median
import threading
import unicodedata

try:
    import pymupdf as pdf
except ImportError:
    pdf = None


PDF_AVAILABLE = pdf is not None and getattr(pdf, "pymupdf_version_tuple", ()) >= (1, 26)
NATIVE_ERRORS = (ValueError, RuntimeError)
if PDF_AVAILABLE:
    NATIVE_ERRORS += (pdf.mupdf.FzErrorBase,)


class PdfError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _text_spans(page):
    flags = pdf.TEXTFLAGS_RAWDICT & ~pdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        for line in block.get("lines", ()):
            horizontal = line["wmode"] == 0 and line["dir"][0] > 0.99999
            for span in line["spans"]:
                yield span, horizontal


def _ink_chars(span):
    return [char for char in span["chars"] if not char["c"].isspace()]


def _fingerprint(span, char):
    x, y = char["origin"]
    return (char["c"], round(x, 1), round(y, 1), span["font"], round(span["size"], 1), span["color"])


def _text_fingerprints(spans):
    return Counter(_fingerprint(span, char) for span, _ in spans for char in _ink_chars(span))


def _hit_rect(char):
    bounds = pdf.Rect(char["bbox"])
    x = (bounds.x0 + bounds.x1) / 2
    y = (bounds.y0 + bounds.y1) / 2
    return pdf.Rect(x - 0.025, y - 0.025, x + 0.025, y + 0.025)


def _editable_items(page, spans):
    links = [link["from"] * page.derotation_matrix for link in page.get_links()]
    for index, (span, horizontal) in enumerate(spans):
        chars = _ink_chars(span)
        if (not horizontal or not chars or span.get("bidi", 0) or not span.get("alpha", 255)
                or not math.isfinite(span["size"]) or span["size"] <= 0
                or not span.get("char_flags", 16) & 24 or any("\ufffd" in char["c"] for char in chars)):
            continue
        if any(not pdf.Rect(char["bbox"]).is_valid or pdf.Rect(char["bbox"]).is_empty for char in chars):
            continue
        if any(_hit_rect(char).intersects(link) for char in chars for link in links):
            continue
        text = "".join(char["c"] for char in span["chars"]).strip()
        bounds = pdf.Rect()
        for char in chars:
            bounds |= pdf.Rect(char["bbox"])
        visible = bounds * page.rotation_matrix & page.rect
        if visible.is_empty:
            continue
        yield {"id": str(index), "text": text, "x": visible.x0, "y": visible.y0,
               "w": visible.width, "h": visible.height}, span, chars


def _has_editable_text(document):
    return any(next(_editable_items(page, list(_text_spans(page))), None) for page in document)


def _face(face):
    return "".join(char.lower() for char in face.split("+")[-1] if char.isalnum())


def _can_render(font, text):
    return all(font.has_glyph(ord(char), fallback=0) for char in text)


def _replacement_font(page, span, text):
    face = _face(span["font"])
    for xref, _, _, name, *_ in page.get_fonts(full=True):
        if _face(name) == face:
            try:
                buffer = page.parent.extract_font(xref)[3]
                if not buffer:
                    continue
                font = pdf.Font(fontbuffer=buffer)
            except NATIVE_ERRORS:
                continue
            if _can_render(font, text):
                return font, buffer

    flags = span["flags"]
    bold = bool(flags & pdf.TEXT_FONT_BOLD)
    italic = bool(flags & pdf.TEXT_FONT_ITALIC)
    variant = 2 * bold + italic
    if flags & pdf.TEXT_FONT_MONOSPACED:
        names = ("cour", "coit", "cobo", "cobi")
    elif flags & pdf.TEXT_FONT_SERIFED:
        names = ("tiro", "tiit", "tibo", "tibi")
    else:
        names = ("helv", "heit", "hebo", "hebi")
    font = pdf.Font(names[variant])
    if not _can_render(font, text):
        font = pdf.Font("cjk")
    if not _can_render(font, text):
        raise PdfError(422, "当前 PDF 字体和备用字体无法显示这段文字中的部分字符。")
    return font, font.buffer


def _right_limit(page, spans, target, chars):
    x, y = chars[-1]["origin"]
    room = (page.rect * page.derotation_matrix).x1
    for span, _ in spans:
        if span is target:
            continue
        if abs(span["origin"][1] - y) < max(1.0, target["size"] * 0.28):
            for char in _ink_chars(span):
                start = char["origin"][0]
                if start > x:
                    room = min(room, start)
    return room


def _write_replacement(page, span, chars, text, limit, resource_prefix):
    if not text:
        return
    font, buffer = _replacement_font(page, span, text)
    size = span["size"]
    color = tuple(component / 255 for component in pdf.sRGB_to_rgb(span["color"]))
    opacity = span.get("alpha", 255) / 255
    origin = pdf.Point(chars[0]["origin"])
    original_width = chars[-1]["bbox"][2] - origin.x
    original_text_width = font.text_length("".join(char["c"] for char in span["chars"]).strip(), fontsize=size)
    replacement_width = font.text_length(text, fontsize=size)
    # Account for loose or tight original tracking without forcing new text into the old width.
    spacing = median([0.0, (original_width - original_text_width) / max(len(chars) - 1, 1), size * 0.45])
    estimated = replacement_width + max(0, len(text) - 1) * spacing
    free = limit - origin.x
    if estimated > free and replacement_width <= free + 0.05:
        spacing = max(0, (free - replacement_width) / max(len(text) - 1, 1))
        estimated = replacement_width + max(0, len(text) - 1) * spacing
    if free <= 0 or estimated > free + 0.10:
        raise PdfError(422, "这一行剩余空间不足，请缩短文字或分段修改。")

    resource = f"{resource_prefix}{hashlib.sha256(buffer).hexdigest()[:12]}"
    page.insert_font(fontname=resource, fontbuffer=buffer)
    bold = bool(span["flags"] & pdf.TEXT_FONT_BOLD) and not font.is_bold
    prior_contents = set(page.get_contents())
    written = page.insert_text(origin, text, fontname=resource, fontsize=size, color=color, fill=color,
                               fill_opacity=opacity, stroke_opacity=opacity,
                               render_mode=2 if bold else 0, border_width=0.025)
    if written != 1:
        raise PdfError(422, "无法在原位置写入这段文字。")
    if spacing >= 0.01 and len(text) > 1:
        # Set letter spacing only on the new content stream created by insert_text.
        contents = [xref for xref in page.get_contents() if xref not in prior_contents]
        if len(contents) != 1:
            raise PdfError(422, "无法保留这段文字的原版式。")
        stream = page.parent.xref_stream(contents[0])
        page.parent.update_stream(contents[0], stream.replace(b"BT\n", f"BT\n{spacing:.5f} Tc\n".encode(), 1))


class PdfDocument:
    MAX_PAGES = 200
    MAX_TEXT = 1000
    NO_EDITABLE_TEXT = "这个 PDF 没有可编辑的文字。扫描版可先进行 OCR。"

    def __init__(self, raw, name):
        if not PDF_AVAILABLE:
            raise PdfError(501, "本机需要安装 PyMuPDF 才能打开 PDF。")
        if b"%PDF-" not in raw[:1024]:
            raise PdfError(422, "请选择有效的 PDF 文件。")
        self._lock = threading.RLock()
        self._name = name
        self._data = raw
        self._version = self._digest(raw)
        self._resource_prefix = "CLE" + secrets.token_hex(6)
        self._edit_block = None
        with self._open() as doc:
            self._pages = doc.page_count
            if not 0 < self._pages <= self.MAX_PAGES:
                raise PdfError(422, f"PDF 的页数须为 1 至 {self.MAX_PAGES} 页。")
            if doc.get_sigflags() > 0:
                self._edit_block = "这个 PDF 含数字签名，只能预览和下载。"
            elif not doc.permissions & pdf.PDF_PERM_MODIFY or (doc.metadata or {}).get("encryption"):
                self._edit_block = "这个 PDF 受保护，只能预览和下载。"
            elif not _has_editable_text(doc):
                self._edit_block = self.NO_EDITABLE_TEXT

    @staticmethod
    def _digest(raw):
        return hashlib.sha256(raw).hexdigest()

    @contextmanager
    def _open(self):
        try:
            with pdf.open(stream=self._data, filetype="pdf") as doc:
                if not doc.is_pdf:
                    raise PdfError(422, "请选择有效的 PDF 文件。")
                if doc.is_encrypted and not doc.authenticate(""):
                    raise PdfError(422, "打开这个 PDF 需要密码。")
                yield doc
        except NATIVE_ERRORS as exc:
            raise PdfError(422, "无法安全读取或修改这个 PDF 的内容。") from exc

    def _check(self, version, page=None):
        if version != self._version:
            raise PdfError(409, "PDF 已有更新，请重新载入当前页。")
        if page is not None and (type(page) is not int or not 1 <= page <= self._pages):
            raise PdfError(404, "PDF 中没有这一页。")

    def info(self):
        with self._lock:
            return {"version": self._version, "name": self._name, "pages": self._pages,
                    "editable": self._edit_block is None}

    def page(self, page, version):
        with self._lock:
            self._check(version, page)
            with self._open() as doc:
                current = doc[page - 1]
                items = [] if self._edit_block else [
                    item for item, _, _ in _editable_items(current, list(_text_spans(current)))
                ]
                return {"width": current.rect.width, "height": current.rect.height, "items": items}

    def image(self, page, version):
        with self._lock:
            self._check(version, page)
            with self._open() as doc:
                current = doc[page - 1]
                edge = max(current.rect.width, current.rect.height)
                if not math.isfinite(edge) or edge <= 0:
                    raise PdfError(422, "PDF 页面的尺寸无效。")
                scale = min(2, 2600 / edge)
                return current.get_pixmap(matrix=pdf.Matrix(scale, scale)).tobytes("png")

    def edit(self, page, item, text, version):
        if (not isinstance(text, str) or len(text) > self.MAX_TEXT
                or any(unicodedata.category(char)[0] in "CMZ" and char != " "
                       or unicodedata.bidirectional(char) in ("R", "AL", "AN") for char in text)):
            raise PdfError(422, "请输入单行文字，最多 1000 个字符。")
        with self._lock:
            self._check(version, page)
            if self._edit_block:
                raise PdfError(422, self._edit_block)
            with self._open() as doc:
                current = doc[page - 1]
                spans = list(_text_spans(current))
                target = next(((meta, span, chars) for meta, span, chars in _editable_items(current, spans)
                               if meta["id"] == item), None)
                if target is None:
                    raise PdfError(404, "没有找到这段可编辑文字。")
                meta, span, chars = target
                if text == meta["text"]:
                    return self.info()
                if any(annot.type[0] == pdf.PDF_ANNOT_REDACT for annot in current.annots()):
                    raise PdfError(422, "这一页有未应用的删节标注，请先处理后再修改。")

                limit = _right_limit(current, spans, span, chars)
                expected = _text_fingerprints(spans) - Counter(_fingerprint(span, char) for char in chars)
                for char in chars:
                    current.add_redact_annot(_hit_rect(char), fill=False, cross_out=False)
                current.apply_redactions(images=pdf.PDF_REDACT_IMAGE_NONE,
                                         graphics=pdf.PDF_REDACT_LINE_ART_NONE,
                                         text=pdf.PDF_REDACT_TEXT_REMOVE)
                if _text_fingerprints(_text_spans(current)) != expected:
                    raise PdfError(422, "这段文字与相邻内容叠在一起，无法安全地单独替换。")
                _write_replacement(current, span, chars, text, limit, self._resource_prefix)
                after = _text_fingerprints(_text_spans(current))
                added_chars = Counter()
                for fingerprint, count in (after - expected).items():
                    added_chars[fingerprint[0]] += count
                if expected - after or added_chars != Counter(char for char in text if not char.isspace()):
                    raise PdfError(422, "写入结果无法保留原有内容，请尝试更短的文字。")
                updated = doc.tobytes(garbage=3, deflate=True)
                if not text.strip() and not _has_editable_text(doc):
                    self._edit_block = self.NO_EDITABLE_TEXT
                self._data, self._version = updated, self._digest(updated)
                return self.info()

    def download(self, version):
        with self._lock:
            self._check(version)
            return self._data
