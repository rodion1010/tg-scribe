import asyncio
import codecs
import html
import io
import re
import secrets
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from telethon.errors import FloodWaitError, RPCError
from telethon.tl.functions.messages import GetRichMessageRequest, TranscribeAudioRequest
from telethon.tl.types import MessageService
from telethon.utils import get_display_name, get_peer_id

ARCHIVE = Path(__file__).resolve().parent.parent / "archive"
BUDGET_S = 200  # MCP calls time out; a big chat is synced over several calls
MAX_AUTO_VOICE = 20
MAX_AUTO_MEDIA = 20  # photos and files each
MAX_FILE = 50_000_000
MAX_AUTO_FILE = 10_000_000  # sync_chat leaves bigger files to read_files: a sync stays within its time budget
MAX_OCR_PAGES = 50
WORD_BINARY = b"\xd0\xcf\x11\xe0"  # the OLE2 signature of a .doc from Word 97–2003
READABLE = {"txt", "md", "csv", "html", "htm", "pdf", "docx", "doc", "rtf", "xlsx", "pptx", "jpg", "jpeg", "png", "heic"}
FLUSH_EVERY = 200
HEADER = re.compile(r"^\[[^\]]+\] #(\d+) ", re.M)


# --- pure archive format -------------------------------------------------

def format_line(date, msg_id, sender, text, reply_to=None, tags=()):
    head = f"[{date:%Y-%m-%d %H:%M}] #{msg_id} {' '.join(sender.split())}"
    if reply_to:
        head += f" ↩{reply_to}"
    if tags:  # tags carry sender-chosen text (file names); a line break in it would forge a header
        head += " " + " ".join(" ".join(t.split()) for t in tags)
    lines = (text or "").splitlines() or [""]
    return f"{head}: {lines[0]}" + "".join(f"\n  {line}" for line in lines[1:]) + "\n"


def chat_dir(root: Path, chat_id: int, title: str) -> Path:
    """Found by id, so a renamed chat keeps its folder."""
    found = sorted(root.glob(f"*__{chat_id}"))
    if found:
        return found[0]
    path = root / f"{re.sub(r'[^\w.-]+', '-', title).strip('-')[:60] or 'chat'}__{chat_id}"
    path.mkdir(parents=True)
    return path


def topic_dir(root: Path, chat_id: int, chat_title: str, topic_id: int, topic_title: str) -> Path:
    """Папка топика внутри папки чата; как и чат, находится по id, а не по названию."""
    chat = chat_dir(root, chat_id, chat_title)
    found = sorted(chat.glob(f"*__{topic_id}"))
    if found:
        return found[0]
    path = chat / f"{re.sub(r'[^\w.-]+', '-', topic_title).strip('-')[:60] or 'topic'}__{topic_id}"
    path.mkdir(parents=True)
    return path


def month_files(path: Path):
    return sorted(path.glob("????-??.md"))


# --- archive access for agents that cannot read the disk -----------------

READ_CHARS = 40_000  # ~25k tokens of Cyrillic at worst: one archive_read answer stays under the client's tool-result cap
GREP_LIMIT = 100
GREP_WINDOW = 300  # a long line (a whole xlsx row, a file's text) is cut to this around the match


def archive_path(root: Path, path: str) -> Path:
    """A path inside the archive. Resolved first, so "..", a symlink or an absolute path cannot leave it."""
    p = (root / path).resolve()
    if not p.is_relative_to(root.resolve()):
        raise ValueError(f"{path}: вне архива")
    return p


def wrap(body: str) -> str:
    """Marks where archive data starts and ends; a hint for the model, not a guarantee: the data can contain anything."""
    tag = secrets.token_hex(3)
    return f"<archive-data id={tag}>\n{body}\n</archive-data id={tag}>"


def read_archive(root: Path, path: str, offset: int = 0) -> str:
    """Up to READ_CHARS characters of an archive file from offset (in characters); a long line goes on in the next call."""
    try:
        f = archive_path(root, path)
    except ValueError as e:
        return str(e)
    if not f.is_file():
        return f"{path}: нет такого файла"
    if f.suffix not in (".md", ".txt"):  # media/ holds downloaded files, often binary
        return f"{path}: не текст архива; текст файла — read_files, затем text/<id>.txt"
    text = f.read_text(encoding="utf-8", errors="replace")  # a .txt from the chat in media/ may be cp1251
    offset = max(0, offset)
    end = min(offset + READ_CHARS, len(text))
    if end < len(text):
        cut = text.rfind("\n", offset, end)
        end = cut + 1 if cut >= offset else end  # one line longer than the limit is cut inside, not skipped
    more = f"\nпродолжение: offset={end}" if end < len(text) else ""
    return wrap(text[offset:end]) + more


def grep_archive(root: Path, needle: str, base: Path | None = None) -> str:
    """Case-insensitive substring over month files and file texts, newest month first; stops at the 101st match."""
    needle = needle.lower()
    if not needle.strip():
        return "пустой запрос"
    base = base or root
    files = sorted((f for f in base.rglob("*") if f.is_file() and f.parent.name != "media" and (f.suffix == ".md" or f.parent.name == "text")), reverse=True)
    out = []
    for f in files:
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            i = line.lower().find(needle)
            if i < 0:
                continue
            if len(out) == GREP_LIMIT:
                return wrap("\n".join(out)) + f"\nнайдено больше {GREP_LIMIT}, уточни запрос"
            if len(line) > GREP_WINDOW:
                start = max(0, i - GREP_WINDOW // 2)
                line = ("…" if start else "") + line[start : start + GREP_WINDOW] + ("…" if start + GREP_WINDOW < len(line) else "")
            out.append(f"{f.relative_to(root)}:{n}: {line}")
    return wrap("\n".join(out)) if out else "ничего не найдено"


def id_range(path: Path) -> tuple[int, int]:
    """(oldest, newest) archived id, (0, 0) if none. Over all months: after a time zone change
    or a history import, the newest id can sit in an older file."""
    ids = []
    for f in month_files(path):
        text = f.read_text(encoding="utf-8")
        ids += map(int, HEADER.findall(text[: text.rfind("\n") + 1]))  # a line cut by a crash has no "\n"
    return (min(ids), max(ids)) if ids else (0, 0)


def append(path: Path, month: str, lines: list[str]):
    f = path / f"{month}.md"
    if f.exists():
        text = f.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):  # drop a line cut by a crash before appending
            f.write_text(text[: text.rfind("\n") + 1], encoding="utf-8")
    with open(f, "a", encoding="utf-8") as out:
        out.write("".join(lines))


def prepend(path: Path, month: str, lines: list[str]):
    f = path / f"{month}.md"
    tmp = f.with_suffix(".tmp")
    tmp.write_text("".join(lines) + (f.read_text(encoding="utf-8") if f.exists() else ""), encoding="utf-8")
    tmp.replace(f)


def update_block(path: Path, msg_id: int, fn) -> bool:
    """Rewrites one message (header plus continuation lines) with fn(block)."""
    block = re.compile(rf"^\[[^\]]+\] #{msg_id} .*\n(?:  .*\n)*", re.M)
    for f in reversed(month_files(path)):
        text = f.read_text(encoding="utf-8")
        m = block.search(text)
        if m:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(text[: m.start()] + fn(m.group()) + text[m.end():], encoding="utf-8")
            tmp.replace(f)
            return True
    return False


MEDIA_TAG = re.compile(r"\[(фото|файл)(?=[ ,:\]])[^\]]*\]")
STATE = re.compile(r"(, (?:с текстом|без текста|недоступно|не читается|слишком большой))?(: .*)?\]$")
# A described file is still read: its text goes to text/<id>.txt, so reading is safe to repeat. A described photo
# is not OCR'd: before descriptions kept the state, "[фото: …]" could already have "[на фото]" lines, and OCR would add them twice.
# The file name part has no ": ", so a description ending in ".pdf" does not look like a name.
PENDING = {"фото": r"\[фото\]", "файл": rf"\[файл (?:(?!: )[^\]])*\.(?i:{'|'.join(READABLE)})(?:, [\d.]+ [КМ]Б)?(?:: [^\]]*)?\]"}


def set_media(block: str, state: str, lines=()) -> str:
    """Sets the photo or file tag state (", с текстом"…) or description (": описание"), keeping the other one,
    and adds text lines below it."""
    head, _, rest = block.partition("\n")
    # Tags come before the text, so the first match is the tag even if the text says "[фото]".
    m = MEDIA_TAG.search(head)
    if not m:
        raise ValueError("not a photo or file")
    s = STATE.search(m.group())
    old_state, old_desc = s.group(1) or "", s.group(2) or ""
    tag = m.group()[: s.start()] + (old_state + state if state.startswith(": ") else state + old_desc) + "]"
    return head[: m.start()] + tag + head[m.end():] + "\n" + rest + "".join(f"  [на фото] {s}\n" for s in lines)


def pending_ids(path: Path, kind: str) -> list[int]:
    """Photos or readable files not yet processed, newest first."""
    ids = []
    for f in reversed(month_files(path)):
        # The tag followed only by other tags and then ": ", so a sender name may contain ": " too.
        ids += reversed([int(i) for i in re.findall(rf"^\[[^\]]+\] #(\d+) .*?{PENDING[kind]}(?: \[[^\]]*\])*: ", f.read_text(encoding="utf-8"), re.M)])
    return ids


class Unreadable(Exception):
    pass


def recognize(data: bytes) -> list[str]:
    """Text on an image via Apple Vision (macOS only)."""
    import Vision
    from Foundation import NSData

    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setRecognitionLanguages_(["ru-RU", "en-US"])
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(NSData.dataWithBytes_length_(data, len(data)), None)
    ok, err = handler.performRequests_error_([req], None)
    if not ok:
        raise Unreadable(f"Vision: {err}")
    return [s for r in req.results() if (s := " ".join(r.topCandidates_(1)[0].string().split()))]


# Terminal escape codes, control characters and U+FFFC, PDFKit's placeholder for an image.
JUNK = re.compile(r"\x1b\[[\d;?=]*[A-Za-z]|[\x00-\x08\x0e-\x1f\x7f\ufffc]")


def pdf_text(data: bytes) -> tuple[str, str]:
    """(text, tag info such as ", 12 стр., скан") of a PDF via PDFKit (macOS only).
    A page without a text layer is a scan: it is rendered and read with Apple Vision."""
    from Foundation import NSData, NSMakeSize
    from Quartz import PDFDocument

    doc = PDFDocument.alloc().initWithData_(NSData.dataWithBytes_length_(data, len(data)))
    if doc is None or doc.isLocked():
        raise Unreadable("PDF")
    pages, ocr = [], 0
    for i in range(doc.pageCount()):
        page = doc.pageAtIndex_(i)
        text = JUNK.sub("", page.string() or "")
        # shortcut: pages past MAX_OCR_PAGES stay unread; raise it or OCR on demand if long scans show up.
        if not text.strip() and ocr < MAX_OCR_PAGES:
            size = page.boundsForBox_(0).size  # kPDFDisplayBoxMediaBox
            scale = min(3, 3000 / max(size.width, size.height, 1))  # ~200 dpi, but a huge page stays a sane image
            img = page.thumbnailOfSize_forBox_(NSMakeSize(size.width * scale, size.height * scale), 0)
            text = "\n".join(recognize(bytes(img.TIFFRepresentation())))
            ocr += 1
        pages.append(text)
    return "\n".join(pages), f", {doc.pageCount()} стр." + (", скан" if ocr else "")


def textutil(data: bytes, ext: str) -> str:
    """doc and rtf via macOS textutil; it reads files only, so the data goes to a temp file."""
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / f"in.{ext}"
        src.write_bytes(data)
        # A Word binary must parse as one: unforced, textutil falls back to plain text and returns mojibake.
        fmt = ["-format", "doc"] if data.startswith(WORD_BINARY) else []
        try:
            r = subprocess.run(["textutil", *fmt, "-convert", "txt", "-stdout", str(src)], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired as e:  # a file that hangs textutil would hang every retry too
            raise Unreadable("textutil: timeout") from e
    if r.returncode or (r.stderr.strip() and not r.stdout.strip()):  # textutil can exit 0 on a read error
        raise Unreadable(f"textutil: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


# --- the same readers on Linux -------------------------------------------

MAX_PIXELS = 40_000_000  # a decoded image above this is refused: a small file can unpack into gigabytes
TOOL_TIMEOUT_S = 60
OCR_BUDGET_S = 120  # scanned pages of one PDF; leaves room in the 200 s call budget


def tesseract_text(data: bytes) -> list[str]:
    """Text on an image via tesseract. HEIC and any other Pillow format is turned into PNG first."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    from pillow_heif import register_heif_opener

    register_heif_opener()
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_PIXELS:
            raise Unreadable(f"image: {img.width}x{img.height} px")
        img = ImageOps.exif_transpose(img).convert("L")  # a phone photo lies on its side until EXIF turns it
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        raise Unreadable(f"image: {e}") from e
    png = io.BytesIO()
    img.save(png, "PNG")
    try:  # no tesseract installed is not a broken file: FileNotFoundError leaves it for a retry
        r = subprocess.run(["tesseract", "stdin", "stdout", "-l", "rus+eng"], input=png.getvalue(), capture_output=True,
                           timeout=TOOL_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise Unreadable("tesseract: timeout") from e
    if r.returncode:
        raise Unreadable(f"tesseract: {r.stderr.decode('utf-8', 'replace').strip()}")
    return [s for line in r.stdout.decode("utf-8", "replace").splitlines() if (s := " ".join(line.split()))]


def pdfium_text(data: bytes) -> tuple[str, str]:
    """pdf_text via pdfium: the text layer, and a page without one rendered and read with tesseract."""
    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as e:  # broken or password-protected
        raise Unreadable("PDF") from e
    try:
        pages, ocr, deadline = [], 0, time.monotonic() + OCR_BUDGET_S
        for i in range(len(doc)):
            page = doc[i]
            text = JUNK.sub("", page.get_textpage().get_text_range())
            # shortcut: scanned pages past MAX_OCR_PAGES or OCR_BUDGET_S stay unread; OCR on demand if long scans show up.
            if not text.strip() and ocr < MAX_OCR_PAGES and time.monotonic() < deadline:
                w, h = page.get_size()
                png = io.BytesIO()
                page.render(scale=min(3, 3000 / max(w, h, 1))).to_pil().save(png, "PNG")  # as on macOS: ~200 dpi, ≤ 3000 px
                text = "\n".join(tesseract_text(png.getvalue()))
                ocr += 1
            pages.append(text)
        return "\n".join(pages), f", {len(doc)} стр." + (", скан" if ocr else "")
    finally:
        doc.close()


def linux_word_text(data: bytes, ext: str) -> str:
    """textutil's job on Linux: doc via antiword, rtf via striprtf (unrtf garbles Cyrillic)."""
    if ext == "rtf":
        from striprtf.striprtf import rtf_to_text

        if not data.lstrip().startswith(b"{\\rtf"):
            raise Unreadable("rtf: no RTF header")
        cp = re.search(rb"\\ansicpg(\d+)", data[:4096])
        enc = f"cp{int(cp.group(1))}" if cp else "cp1252"
        try:
            codecs.lookup(enc)
        except LookupError:
            enc = "cp1252"
        return rtf_to_text(data.decode("latin-1"), encoding=enc, errors="replace")
    if not data.startswith(WORD_BINARY):  # plain text saved as .doc: textutil reads it, antiword refuses it
        return decode(data)
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "in.doc"
        src.write_bytes(data)
        try:
            r = subprocess.run(["antiword", "-m", "UTF-8.txt", str(src)], capture_output=True, timeout=TOOL_TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            raise Unreadable("antiword: timeout") from e
    if r.returncode:
        raise Unreadable(f"antiword: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace")


if sys.platform == "linux":  # same names, Linux tools: callers do not care which OS reads the file
    recognize, pdf_text, textutil = tesseract_text, pdfium_text, linux_word_text


def zip_part(z: zipfile.ZipFile, name: str) -> str:
    with z.open(name) as f:
        return f.read(20_000_000).decode("utf-8", "replace")  # a capped read: a zip bomb stays small


def runs(el) -> str:
    """Text of an Office XML paragraph or cell; a line break becomes a space."""
    return "".join((t.text or "") if t.tag.endswith("}t") else " " for t in el.iter() if t.tag.endswith(("}t", "}br")))


def linked_parts(z: zipfile.ZipFile, main: str, tag: str) -> list[tuple[str, str]]:
    """(name, part path) of the sheets of a workbook or the slides of a deck, in their order."""
    folder, _, file = main.rpartition("/")
    targets = {r.get("Id"): r.get("Target") for r in ET.fromstring(zip_part(z, f"{folder}/_rels/{file}.rels"))}
    out = []
    for el in ET.fromstring(zip_part(z, main)).iterfind(f".//{{*}}{tag}"):
        target = targets[next(v for k, v in el.attrib.items() if k.endswith("}id"))]
        path = target[1:] if target.startswith("/") else f"{folder}/{target}"
        out.append((el.get("name"), str(PurePosixPath(*[p for p in path.split("/") if p != "."]))))
    return out


def xlsx_text(z: zipfile.ZipFile) -> str:
    """One line per row, cells joined with " | ".
    shortcut: dates come out as Excel day numbers and empty cells are dropped; read styles if that matters."""
    try:
        shared = [runs(si) for si in ET.fromstring(zip_part(z, "xl/sharedStrings.xml")).iterfind(".//{*}si")]
    except KeyError:  # a workbook with no text cells has no shared strings
        shared = []
    out = []
    for name, part in linked_parts(z, "xl/workbook.xml", "sheet"):
        out.append(f"## Лист «{name}»")
        for row in ET.fromstring(zip_part(z, part)).iterfind(".//{*}row"):
            cells = []
            for c in row.iterfind(".//{*}c"):
                v = c.find("{*}v")
                if c.get("t") == "inlineStr":
                    cells.append(runs(c))
                elif v is not None:
                    cells.append(shared[int(v.text)] if c.get("t") == "s" else v.text or "")
            out.append(" | ".join(s for c in cells if (s := " ".join(c.split()))))
    return "\n".join(out)


def pptx_text(z: zipfile.ZipFile) -> str:
    out = []
    for i, (_, part) in enumerate(linked_parts(z, "ppt/presentation.xml", "sldId"), 1):
        out.append(f"## Слайд {i}")
        out += [runs(p) for p in ET.fromstring(zip_part(z, part)).iterfind(".//{*}p")]
    return "\n".join(out)


def office_text(ext: str, data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if ext == "xlsx":
                return xlsx_text(z)
            if ext == "pptx":
                return pptx_text(z)
            xml = zip_part(z, "word/document.xml")
    except (zipfile.BadZipFile, KeyError, StopIteration, ValueError, IndexError, ET.ParseError) as e:
        raise Unreadable(f"{ext}: {e!r}") from e
    return "\n".join(html.unescape("".join(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", p))) for p in xml.split("</w:p>"))


class HTMLText(HTMLParser):
    """Visible text of an HTML page; parsed, not rendered, so nothing is loaded from the network."""
    SKIP = {"script", "style", "noscript", "template", "svg"}
    BLOCK = {"br", "p", "div", "li", "tr", "title", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article",
             "header", "footer", "pre", "blockquote", "dt", "dd"}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        self.skip += tag in self.SKIP
        self.out.append("\n" if tag in self.BLOCK else " | " if tag in ("td", "th") else "")

    def handle_endtag(self, tag):
        self.skip -= tag in self.SKIP and self.skip > 0
        self.out.append("\n" if tag in self.BLOCK else "")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_text(text: str) -> str:
    parser = HTMLText()
    parser.feed(text)
    parser.close()
    return "".join(parser.out)


def decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16, as Windows tools and Excel export "Unicode text"
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251", "replace")


def extract_text(name: str, data: bytes) -> tuple[list[str], str]:
    """(non-empty lines of a file's text, read locally; extra tag info such as ", 12 стр.")."""
    ext, info = Path(name).suffix.lower()[1:], ""
    if ext in ("jpg", "jpeg", "png", "heic"):
        return recognize(data), info
    if ext == "pdf":
        text, info = pdf_text(data)
    # A .doc is often something else: Word saves docx, web pages and plain text under that name too.
    elif ext == "doc" and data.startswith(b"PK"):
        text = office_text("docx", data)
    elif ext == "doc" and data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<":  # textutil guesses its charset wrong
        text = html_text(decode(data))
    elif ext == "doc" and not data.startswith(WORD_BINARY) and b"\x00" in data[:8192]:
        raise Unreadable("doc: binary, but not a Word file")  # textutil would read it as text: mojibake
    elif ext in ("doc", "rtf"):
        text = textutil(data, ext)
    elif ext in ("docx", "xlsx", "pptx"):
        text = office_text(ext, data)
    elif ext in ("html", "htm"):
        text = html_text(decode(data))
    else:
        text = decode(data)
    return [s for line in JUNK.sub("", text).splitlines() if (s := " ".join(line.split()))], info


def size_str(n: int) -> str:
    return f"{n / 1e6:.1f} МБ" if n >= 1e6 else f"{max(1, round(n / 1e3))} КБ"


# --- Telegram messages ---------------------------------------------------

def is_voice(msg):
    return bool(msg.voice or msg.video_note)


def is_file(msg):
    """A document that is not a sticker, gif, video or audio."""
    return bool(msg.document and not (msg.sticker or msg.gif or msg.video or msg.audio or is_voice(msg)))


def media_kind(msg):
    """"фото", "файл" for a file whose text can be read locally, else None."""
    if msg.photo:
        return "фото"
    if is_file(msg) and Path(msg.file.name or "").suffix.lower()[1:] in READABLE:
        return "файл"
    return None


# Rich messages (Telegram's rich editor) carry no plain text: their blocks are written out as markdown.
WRAP = {"TextBold": "**", "TextItalic": "_", "TextStrike": "~~", "TextFixed": "`", "TextSpoiler": "||", "TextMarked": "=="}
MEDIA = {"PageBlockPhoto": "фото", "PageBlockVideo": "видео", "PageBlockAudio": "аудио", "PageBlockDocument": "файл",
         "PageBlockCollage": "коллаж", "PageBlockSlideshow": "слайдшоу", "PageBlockMap": "карта", "PageBlockEmbed": "встройка"}


def rich_text(t):
    """RichText -> one markdown string; an unknown kind falls back to its inner text."""
    if t is None or isinstance(t, str):
        return t or ""
    kind = type(t).__name__
    if kind == "TextConcat":
        return "".join(map(rich_text, t.texts))
    if kind == "TextMath":
        return f"${t.source}$"
    if kind == "TextCustomEmoji":
        return t.alt or ""
    inner = rich_text(getattr(t, "text", None))
    if kind == "TextUrl":
        return f"[{inner}]({t.url})"
    if kind in WRAP and inner:
        return f"{WRAP[kind]}{inner}{WRAP[kind]}"
    return inner


def rich_lines(blocks):
    """PageBlocks -> markdown lines."""
    out = []
    for b in blocks:
        kind = type(b).__name__
        if kind.startswith("PageBlockHeading") or kind in ("PageBlockTitle", "PageBlockHeader", "PageBlockSubtitle", "PageBlockSubheader"):
            level = int(kind[-1]) if kind[-1].isdigit() else 1 if kind == "PageBlockTitle" else 2
            out.append(f"{'#' * level} {rich_text(b.text)}")
        elif kind == "PageBlockTable":
            if title := rich_text(b.title):  # an untitled table carries TextEmpty
                out.append(title)
            for i, row in enumerate(b.rows):
                out.append("| " + " | ".join(" ".join(rich_text(c.text).split()).replace("|", "\\|") for c in row.cells) + " |")
                if i == 0:
                    out.append("|" + "---|" * len(row.cells))
        elif kind in ("PageBlockList", "PageBlockOrderedList"):
            for n, item in enumerate(b.items, (getattr(b, "start", None) or 1)):
                mark = "-" if kind == "PageBlockList" else f"{getattr(item, 'num', None) or n}."
                if item.checkbox:
                    mark += " [x]" if item.checked else " [ ]"
                body = rich_text(item.text).splitlines() if hasattr(item, "text") else rich_lines(item.blocks)
                out += [f"{mark} {body[0] if body else ''}"] + [f"  {line}" for line in body[1:]]
        elif kind in ("PageBlockBlockquote", "PageBlockPullquote"):
            out += [f"> {line}" for line in rich_text(b.text).splitlines()]
        elif kind == "PageBlockBlockquoteBlocks":
            out += [f"> {line}" for line in rich_lines(b.blocks)]
        elif kind == "PageBlockDetails":
            out += [f"▸ {rich_text(b.title)}"] + [f"  {line}" for line in rich_lines(b.blocks)]
        elif kind == "PageBlockPreformatted":
            out += [f"```{b.language or ''}", *rich_text(b.text).splitlines(), "```"]
        elif kind == "PageBlockMath":
            out.append(f"$${b.source}$$")
        elif kind == "PageBlockDivider":
            out.append("---")
        elif kind in MEDIA:
            caption = rich_text(getattr(getattr(b, "caption", None), "text", None))
            out.append(f"[{MEDIA[kind]}{': ' + caption if caption else ''}]")
        elif hasattr(b, "blocks"):
            out += rich_lines(b.blocks)
        elif hasattr(b, "text"):
            out += rich_text(b.text).splitlines()
    return out


async def full_rich(client, entity, msg):
    """A long rich message arrives cut (part); the whole one is fetched separately."""
    rich = getattr(msg, "rich_message", None)
    if not (rich and rich.part):
        return
    try:
        r = await client(GetRichMessageRequest(entity, msg.id))
    except FloodWaitError:
        raise
    except RPCError:  # the cut message is still archived, marked as cut
        return
    msg.rich_message = next((m.rich_message for m in r.messages if m.id == msg.id and getattr(m, "rich_message", None)), rich)


def describe(msg, transcript=None):
    tags, text = [], msg.message or ""
    rich = getattr(msg, "rich_message", None)
    if rich and not text:
        text = "\n".join(rich_lines(rich.blocks) + (["[сообщение обрезано Telegram]"] if rich.part else []))
    if is_voice(msg):
        dur = int(msg.file.duration or 0)
        label = f"{'голосовое' if msg.voice else 'кружок'} {dur // 60}:{dur % 60:02}"
        voice = f"[{label}] «{transcript}»" if transcript is not None else f"[{label}, не расшифровано]"
        text = f"{voice} {text}".strip()
    elif msg.photo:
        tags.append("[фото]")
    elif msg.sticker:
        tags.append(f"[стикер {msg.file.emoji or ''}]".replace(" ]", "]"))
    elif msg.gif:
        tags.append("[gif]")
    elif msg.video:
        tags.append("[видео]")
    elif msg.poll:
        tags.append("[опрос]")
    elif msg.geo:
        tags.append("[геопозиция]")
    elif msg.contact:
        tags.append("[контакт]")
    elif msg.document:
        # "]" and ": " in a sender-chosen name would end the tag or fake a description.
        name = (msg.file.name or "").replace("]", ")").replace(": ", " - ")
        tags.append(f"[файл {', '.join(filter(None, [name, size_str(msg.file.size)]))}]")
    if msg.fwd_from:
        src = msg.forward and (msg.forward.chat or msg.forward.sender)
        tags.append(f"[переслано из «{get_display_name(src) if src else msg.fwd_from.from_name or '?'}»]")
    sender = "Я" if msg.out or getattr(msg.sender, "is_self", False) else get_display_name(msg.sender) or msg.post_author or "?"
    return format_line(msg.date.astimezone(), msg.id, sender, text, msg.reply_to_msg_id, tags)


async def transcribe_one(client, peer, msg_id):
    """Telegram Premium transcription; None if it is still not ready."""
    for _ in range(5):
        r = await client(TranscribeAudioRequest(peer, msg_id))
        if not r.pending:
            return r.text
        await asyncio.sleep(2)
    return None


async def read_media(client, msg, path):
    """(state, lines) for a photo or a readable file; downloaded to memory only.
    A file's text goes to text/<id>.txt, not to the archive: the agent reads the archive on every task."""
    if msg.document and msg.file.size > MAX_FILE:
        return ", слишком большой", []
    data = await client.download_media(msg, file=bytes)
    try:
        if msg.photo:
            lines = await asyncio.to_thread(recognize, data)
            return (", с текстом", lines) if lines else (", без текста", [])
        lines, info = await asyncio.to_thread(extract_text, msg.file.name, data)
    except Unreadable:  # broken file; retrying won't help
        return ", не читается", []
    if not lines:
        return f"{info}, без текста", []
    (path / "text").mkdir(exist_ok=True)
    (path / "text" / f"{msg.id}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"{info}, с текстом", []


async def process_media(client, entity, kind, ids=None, root=ARCHIVE, topic=None):
    start = time.monotonic()
    tool, what = ("ocr_photos", "фото") if kind == "фото" else ("read_files", "файлов")
    path = topic_dir(root, get_peer_id(entity), get_display_name(entity), *topic) if topic else chat_dir(root, get_peer_id(entity), get_display_name(entity))
    pending = pending_ids(path, kind)
    # Already processed ones are skipped: processing again would duplicate the text lines.
    ids = [i for i in ids if i in pending] if ids else pending
    done = failed = 0
    status = "готово"
    try:
        for i in range(0, len(ids), 100):
            batch = ids[i : i + 100]
            for msg_id, msg in zip(batch, await client.get_messages(entity, ids=batch)):
                if time.monotonic() - start > BUDGET_S:
                    raise TimeoutError
                if not msg:
                    update_block(path, msg_id, lambda b: set_media(b, ", недоступно"))
                    continue
                if media_kind(msg) != kind:
                    continue
                try:
                    state, lines = await read_media(client, msg, path)
                except FloodWaitError:
                    raise
                except Exception:  # left unprocessed, retried on the next call
                    failed += 1
                    continue
                update_block(path, msg_id, lambda b: set_media(b, state, lines))
                done += 1
    except TimeoutError:
        status = f"не всё, вызови {tool} ещё раз"
    except FloodWaitError as e:
        status = f"Telegram просит подождать {e.seconds} с, потом вызови {tool} ещё раз"
    left = len(pending_ids(path, kind))
    return f"{status}: обработано {done}, ошибок {failed}, осталось необработанных {what} {left}. Папка: {path}"


async def ocr_photos(client, entity, ids=None, root=ARCHIVE, topic=None):
    return await process_media(client, entity, "фото", ids, root, topic)


async def read_files(client, entity, ids=None, root=ARCHIVE, topic=None):
    return await process_media(client, entity, "файл", ids, root, topic)


def media_file(folder: Path, msg) -> Path:
    """<id>_<original name>: the id keeps names unique, the name tells the user which file it is."""
    name = Path((msg.file.name or "").replace("\\", "/")).name.lstrip(".")[-100:]  # 100 chars stay under 255 bytes
    return folder / (f"{msg.id}_{name}" if name else f"{msg.id}{msg.file.ext or ''}")


async def download_large(client, msg, folder: Path) -> str:
    """Downloads a file of any size to disk over several calls: each one resumes the .part file."""
    start = time.monotonic()
    dest = media_file(folder, msg)
    if dest.exists():
        return f"#{msg.id}: {dest}"
    part = dest.with_name(dest.name + ".part")
    done = part.stat().st_size if part.exists() else 0
    with open(part, "ab") as f:
        async for chunk in client.iter_download(msg.media, offset=done):
            f.write(chunk)
            done += len(chunk)
            if done < msg.file.size and time.monotonic() - start > BUDGET_S:
                return f"#{msg.id}: скачано {size_str(done)} из {size_str(msg.file.size)}, вызови fetch_large_file ещё раз"
    part.rename(dest)
    return f"#{msg.id}: {dest}"


async def sync_chat(client, entity, days=None, topic=None, root=ARCHIVE):
    """New messages first, then older history down to the target depth, newest first:
    an interrupted load leaves a gap-free archive that ends at the present.
    topic — (id, название) топика форума: выгружаются только его сообщения, в папку топика."""
    start = time.monotonic()
    path = topic_dir(root, get_peer_id(entity), get_display_name(entity), *topic) if topic else chat_dir(root, get_peer_id(entity), get_display_name(entity))
    first_id, last_id = id_range(path)
    # The depth (unix time, 0 = the whole history) is kept on disk: a big load spans several calls.
    depth = path / ".depth"
    target = float(depth.read_text(encoding="utf-8")) if depth.exists() else None
    if days:
        since = time.time() - days * 86400
        target = since if target is None else min(target, since)
    elif target is None and last_id == 0:
        target = 0.0
    if target is not None:
        depth.write_text(str(target), encoding="utf-8")
    buf: dict[str, list[str]] = {}
    new = old = voiced = unvoiced = 0
    auto = {"фото": 0, "файл": 0}
    status = "готово"

    def check_budget():
        if time.monotonic() - start > BUDGET_S:
            raise TimeoutError

    def flush(write, newest_first=False):
        for month in sorted(buf, reverse=newest_first):
            write(path, month, buf[month][::-1] if newest_first else buf[month])
        buf.clear()

    try:
        if last_id:
            try:
                async for msg in client.iter_messages(entity, min_id=last_id, reply_to=topic[0] if topic else None, reverse=True, wait_time=1):
                    if isinstance(msg, MessageService):
                        continue
                    transcript = None
                    if is_voice(msg):
                        if voiced < MAX_AUTO_VOICE and time.monotonic() - start < BUDGET_S:
                            try:
                                transcript = await transcribe_one(client, entity, msg.id)
                                await asyncio.sleep(1)
                            except FloodWaitError:
                                raise
                            except RPCError:
                                pass
                        voiced += transcript is not None
                        unvoiced += transcript is None
                    await full_rich(client, entity, msg)
                    line = describe(msg, transcript)
                    kind = media_kind(msg)
                    later = msg.document and MAX_AUTO_FILE < msg.file.size <= MAX_FILE  # left for read_files
                    if kind and not later and auto[kind] < MAX_AUTO_MEDIA and time.monotonic() - start < BUDGET_S:
                        try:
                            state, lines = await read_media(client, msg, path)
                            line = set_media(line, state, lines)
                            auto[kind] += state != ", слишком большой"  # not downloaded, so not read
                        except FloodWaitError:
                            raise
                        except Exception:  # left unprocessed for ocr_photos / read_files
                            pass
                    buf.setdefault(f"{msg.date.astimezone():%Y-%m}", []).append(line)
                    new += 1
                    if new % FLUSH_EVERY == 0:
                        flush(append)
                    check_budget()
            finally:
                flush(append)
        if target is not None:
            # Old history is not transcribed, OCR'd or read: that is done lazily, when a task needs it.
            try:
                async for msg in client.iter_messages(entity, max_id=first_id, reply_to=topic[0] if topic else None, wait_time=1):
                    if msg.date.timestamp() < target:
                        break
                    if isinstance(msg, MessageService):
                        continue
                    await full_rich(client, entity, msg)
                    buf.setdefault(f"{msg.date.astimezone():%Y-%m}", []).append(describe(msg))
                    old += 1
                    if old % FLUSH_EVERY == 0:
                        flush(prepend, newest_first=True)  # the month next to the archive goes first
                    check_budget()
            finally:
                flush(prepend, newest_first=True)
            depth.unlink()
    except TimeoutError:
        status = "не всё загружено, вызови sync_chat ещё раз"
    except FloodWaitError as e:
        status = f"Telegram просит подождать {e.seconds} с, потом вызови sync_chat ещё раз"

    voice = f", голосовых расшифровано {voiced}, не расшифровано {unvoiced}" if voiced or unvoiced else ""
    ocr = f", фото распознано {auto['фото']}" if auto["фото"] else ""
    ocr += f", файлов прочитано {auto['файл']}" if auto["файл"] else ""
    older = f", старых {old}" if old else ""
    return f"{status}: новых сообщений {new}{older}{voice}{ocr}. Папка: {path}"
