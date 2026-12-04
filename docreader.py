"""讀檔案 📄

把使用者丟進來的檔案變成「模型看得懂的文字」。純函式，不碰 Discord ——
attachments.py 負責下載與各種上限，這裡只負責「這包 bytes 裡面寫了什麼」。

## 支援哪些

    PDF              pypdf 抽文字；抽不到（掃描檔）→ 轉圖給 vision 看
    Word  .docx      段落 + 表格（表格轉成 TSV，模型讀得懂）
    Excel .xlsx .xlsm 每個工作表前幾列，**讀算完的值**不是公式
    PPT   .pptx      每張投影片的文字框 + 備忘稿
    RTF   .rtf       去掉控制碼留純文字
    Open­Document     .odt .ods .odp（zip 裡的 content.xml，不用額外套件）
    EPUB  .epub      章節文字
    Notebook .ipynb  程式碼格 + 輸出（只留文字輸出）
    壓縮檔 .zip      列出內容，順便讀裡面的小文字檔

舊版的 .doc/.xls/.ppt **不支援** —— 那是完全不同的二進位格式，要另外裝
LibreOffice 才讀得動。這種情況回一句話告訴使用者另存成新格式就好，
不要安靜地失敗。

## 兩條原則

  1. **缺套件不能炸。** 每個 reader 都在自己的 try 裡 import，
     沒裝就回一句「這個格式我這邊還沒裝好」，其他格式照常運作。
  2. **所有東西都有上限。** 頁數、列數、投影片數、字數、zip 裡的檔案數。
     使用者丟一個三百頁的 PDF 或一萬列的報表進來是日常，不設限的話
     送進模型的 context 會直接爆掉。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field

import config

logger = logging.getLogger("nana.doc")


@dataclass
class Doc:
    """一個檔案讀出來的東西。"""
    text: str = ""
    images: list[str] = field(default_factory=list)   # data URI（掃描檔用）
    error: str = ""                                   # 有值代表讀不了


#: 副檔名 → 給人看的格式名稱。也是「認不認這個檔」的唯一依據。
SUPPORTED: dict[str, str] = {
    ".pdf": "PDF",
    ".docx": "Word 文件", ".dotx": "Word 範本",
    ".xlsx": "Excel 試算表", ".xlsm": "Excel 試算表",
    ".pptx": "PowerPoint 簡報",
    ".rtf": "RTF 文件",
    ".odt": "ODF 文件", ".ods": "ODF 試算表", ".odp": "ODF 簡報",
    ".epub": "EPUB 電子書",
    ".ipynb": "Jupyter Notebook",
    ".zip": "壓縮檔",
}

#: 舊版 Office 的二進位格式 —— 認得出來，但要告訴使用者怎麼辦
LEGACY: dict[str, str] = {
    ".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx",
}


def ext_of(filename: str) -> str:
    name = (filename or "").lower()
    dot = name.rfind(".")
    return name[dot:] if dot > 0 else ""


def is_document(filename: str) -> bool:
    return ext_of(filename) in SUPPORTED


def is_legacy(filename: str) -> bool:
    return ext_of(filename) in LEGACY


def legacy_hint(filename: str) -> str:
    want = LEGACY.get(ext_of(filename), "")
    return (f"舊版的 {ext_of(filename)} 格式讀不了，"
            f"用 Word／Excel／PowerPoint 另存成 {want} 再傳一次就可以 🌸")


def read(filename: str, raw: bytes) -> Doc:
    """讀一個檔案。**這支是同步的、CPU 密集的** —— 呼叫端請丟 to_thread。"""
    ext = ext_of(filename)
    if ext in LEGACY:
        return Doc(error=legacy_hint(filename))
    fn = _READERS.get(ext)
    if fn is None:
        return Doc(error="不支援的檔案格式")
    try:
        return fn(filename, raw)
    except _MissingDep as e:
        logger.warning("讀 %s 需要的套件沒裝：%s", filename, e)
        return Doc(error=f"{SUPPORTED.get(ext, ext)} 我這邊還沒裝好對應的套件")
    except Exception as e:  # noqa: BLE001
        logger.warning("讀 %s 失敗：%s", filename, e)
        return Doc(error=f"這個檔案讀不出內容（{type(e).__name__}）")


class _MissingDep(Exception):
    pass


def _need(module: str, pip_name: str = ""):
    try:
        return __import__(module)
    except ImportError as e:
        raise _MissingDep(pip_name or module) from e


def _cap(text: str, limit: int, what: str = "內容") -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（{what}過長，只讀了前 {limit} 字）"


# ── PDF ────────────────────────────────────────────────

def _read_pdf(name: str, raw: bytes) -> Doc:
    """先抽文字；抽不到（掃描檔／純圖排版）就把前幾頁轉成圖交給 vision。"""
    text_parts: list[str] = []
    n_pages = 0
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            try:
                reader.decrypt("")       # 有些 PDF 只是空密碼加密
            except Exception:  # noqa: BLE001
                return Doc(error="PDF 有密碼保護")
        n_pages = len(reader.pages)
        for i, page in enumerate(reader.pages[:config.MAX_PDF_PAGES]):
            try:
                t = (page.extract_text() or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if t:
                text_parts.append(f"--- 第 {i + 1} 頁 ---\n{t}")
    except ImportError as e:
        raise _MissingDep("pypdf") from e
    except Exception as e:  # noqa: BLE001
        logger.warning("pypdf 解析 %s 失敗：%s", name, e)

    text = "\n\n".join(text_parts)
    if len(text) >= config.PDF_MIN_TEXT_CHARS:
        if n_pages > config.MAX_PDF_PAGES:
            text += f"\n\n（這份 PDF 共 {n_pages} 頁，只讀了前 {config.MAX_PDF_PAGES} 頁）"
        return Doc(text=text)

    # 抽不到足夠文字 → 多半是掃描檔，改用看圖的方式讀前幾頁
    try:
        import fitz          # PyMuPDF
        doc = fitz.open(stream=raw, filetype="pdf")
        uris: list[str] = []
        for page in doc[:config.MAX_PDF_RENDER_PAGES]:
            pix = page.get_pixmap(dpi=config.PDF_RENDER_DPI)
            uris.append("data:image/png;base64,"
                        + base64.b64encode(pix.tobytes("png")).decode())
        total = doc.page_count
        doc.close()
        if uris:
            note = (f"（{name} 看起來是掃描檔或圖片排版，抽不到文字，"
                    f"改用看圖的方式讀前 {len(uris)} 頁")
            note += f"，全文共 {total} 頁）" if total > len(uris) else "）"
            return Doc(text=note, images=uris)
    except ImportError:
        pass                 # 沒裝 PyMuPDF 就只能回報讀不出來
    except Exception as e:  # noqa: BLE001
        logger.warning("PyMuPDF 轉圖 %s 失敗：%s", name, e)

    return Doc(error="PDF 讀不出內容（可能是掃描檔或損毀）")


# ── Word ───────────────────────────────────────────────

def _read_docx(name: str, raw: bytes) -> Doc:
    """段落 + 表格。表格轉成 TSV —— 模型讀得懂，又不會像 Markdown 那樣爆字數。"""
    _need("docx", "python-docx")
    from docx import Document

    doc = Document(io.BytesIO(raw))
    parts: list[str] = []
    for p in doc.paragraphs:
        t = (p.text or "").strip()
        if not t:
            continue
        style = (getattr(p.style, "name", "") or "").lower()
        parts.append(f"## {t}" if style.startswith("heading") else t)

    for idx, table in enumerate(doc.tables[:config.MAX_DOC_TABLES], 1):
        rows = []
        for row in table.rows[:config.MAX_SHEET_ROWS]:
            rows.append("\t".join((c.text or "").strip().replace("\n", " ")
                                  for c in row.cells))
        if rows:
            parts.append(f"--- 表格 {idx} ---\n" + "\n".join(rows))

    if not parts:
        return Doc(error="這份 Word 文件裡沒有文字（可能整份都是圖片）")
    return Doc(text=_cap("\n\n".join(parts), config.MAX_DOC_CHARS))


# ── Excel ──────────────────────────────────────────────

def _read_xlsx(name: str, raw: bytes) -> Doc:
    """每個工作表前幾列。

    **data_only=True** —— 讀的是算完的值而不是 `=SUM(A1:A9)`。
    這很重要：使用者問的是「這張表的數字對不對」，不是公式長什麼樣。
    （代價是沒被 Excel 算過、從未開啟過的檔案會拿到 None。）
    """
    _need("openpyxl")
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for ws in wb.worksheets[:config.MAX_SHEETS]:
            rows: list[str] = []
            for row in ws.iter_rows(max_row=config.MAX_SHEET_ROWS,
                                    max_col=config.MAX_SHEET_COLS,
                                    values_only=True):
                cells = ["" if v is None else str(v).replace("\n", " ") for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append("\t".join(cells))
            if not rows:
                continue
            head = f"--- 工作表：{ws.title} ---"
            if ws.max_row and ws.max_row > config.MAX_SHEET_ROWS:
                head += f"（共 {ws.max_row} 列，只讀前 {config.MAX_SHEET_ROWS} 列）"
            parts.append(head + "\n" + "\n".join(rows))
    finally:
        wb.close()

    if not parts:
        return Doc(error="這個試算表是空的")
    return Doc(text=_cap("\n\n".join(parts), config.MAX_DOC_CHARS))


# ── PowerPoint ─────────────────────────────────────────

def _read_pptx(name: str, raw: bytes) -> Doc:
    """每張投影片的文字 + 備忘稿（講稿裡常常才是重點）。"""
    _need("pptx", "python-pptx")
    from pptx import Presentation

    prs = Presentation(io.BytesIO(raw))
    parts: list[str] = []
    slides = list(prs.slides)
    for i, slide in enumerate(slides[:config.MAX_SLIDES], 1):
        lines: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                t = (shape.text_frame.text or "").strip()
                if t:
                    lines.append(t)
            elif getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    lines.append("\t".join((c.text or "").strip()
                                           for c in row.cells))
        try:
            if slide.has_notes_slide:
                note = (slide.notes_slide.notes_text_frame.text or "").strip()
                if note:
                    lines.append(f"（備忘稿）{note}")
        except Exception:  # noqa: BLE001
            pass
        if lines:
            parts.append(f"--- 第 {i} 張 ---\n" + "\n".join(lines))

    if not parts:
        return Doc(error="這份簡報裡沒有文字（可能整份都是圖片）")
    text = "\n\n".join(parts)
    if len(slides) > config.MAX_SLIDES:
        text += f"\n\n（共 {len(slides)} 張，只讀了前 {config.MAX_SLIDES} 張）"
    return Doc(text=_cap(text, config.MAX_DOC_CHARS))


# ── RTF ────────────────────────────────────────────────

def _read_rtf(name: str, raw: bytes) -> Doc:
    _need("striprtf")
    from striprtf.striprtf import rtf_to_text

    text = rtf_to_text(raw.decode("utf-8", errors="replace"), errors="ignore")
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    if not text:
        return Doc(error="這份 RTF 裡沒有文字")
    return Doc(text=_cap(text, config.MAX_DOC_CHARS))


# ── OpenDocument（.odt / .ods / .odp）───────────────────

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_xml(xml: str, block_tags: tuple[str, ...]) -> str:
    """把 XML 轉成純文字：段落類的標籤換成換行，其餘標籤直接去掉。"""
    for tag in block_tags:
        xml = re.sub(rf"</{tag}>", "\n", xml)
    xml = xml.replace("<text:tab/>", "\t").replace("<text:s/>", " ")
    text = _TAG_RE.sub("", xml)
    for ent, ch in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"),
                    ("&quot;", '"'), ("&apos;", "'"), ("&#39;", "'")):
        text = text.replace(ent, ch)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _read_odf(name: str, raw: bytes) -> Doc:
    """ODF 其實就是 zip 裡的 content.xml —— 不用裝任何套件。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if "content.xml" not in z.namelist():
            return Doc(error="這個 ODF 檔讀不出內容")
        xml = z.read("content.xml").decode("utf-8", errors="replace")
    text = _strip_xml(xml, ("text:p", "text:h", "table:table-row",
                            "draw:frame", "table:table"))
    if not text:
        return Doc(error="這個檔案裡沒有文字")
    return Doc(text=_cap(text, config.MAX_DOC_CHARS))


# ── EPUB ───────────────────────────────────────────────

def _read_epub(name: str, raw: bytes) -> Doc:
    """照 zip 裡的順序讀 xhtml 章節（不裝 ebooklib，epub 就是 zip + html）。"""
    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        pages = [n for n in z.namelist()
                 if n.lower().endswith((".xhtml", ".html", ".htm"))]
        for page in sorted(pages)[:config.MAX_EPUB_PAGES]:
            html = z.read(page).decode("utf-8", errors="replace")
            html = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
            body = _strip_xml(html, ("p", "div", "h1", "h2", "h3", "li", "br"))
            if body:
                parts.append(body)
            if sum(len(p) for p in parts) > config.MAX_DOC_CHARS:
                break
    if not parts:
        return Doc(error="這本電子書讀不出內容")
    return Doc(text=_cap("\n\n".join(parts), config.MAX_DOC_CHARS))


# ── Jupyter Notebook ───────────────────────────────────

def _read_ipynb(name: str, raw: bytes) -> Doc:
    """程式碼格 + Markdown 格 + **文字輸出**（錯誤訊息常常才是他要問的）。"""
    nb = json.loads(raw.decode("utf-8", errors="replace"))
    parts: list[str] = []
    for i, cell in enumerate(nb.get("cells", [])[:config.MAX_NOTEBOOK_CELLS], 1):
        src = "".join(cell.get("source") or []).strip()
        kind = cell.get("cell_type")
        if not src:
            continue
        if kind == "markdown":
            parts.append(src)
            continue
        parts.append(f"--- In[{i}] ---\n{src}")
        outs: list[str] = []
        for out in (cell.get("outputs") or []):
            if out.get("output_type") == "stream":
                outs.append("".join(out.get("text") or []))
            elif out.get("output_type") == "error":
                outs.append(f"{out.get('ename')}: {out.get('evalue')}")
            else:
                data = out.get("data") or {}
                if "text/plain" in data:
                    outs.append("".join(data["text/plain"]))
        joined = "\n".join(o.strip() for o in outs if o.strip())
        if joined:
            parts.append(f"（輸出）{joined[:config.MAX_NOTEBOOK_OUTPUT_CHARS]}")
    if not parts:
        return Doc(error="這份 notebook 是空的")
    return Doc(text=_cap("\n\n".join(parts), config.MAX_DOC_CHARS))


# ── zip ────────────────────────────────────────────────

_ZIP_TEXT_EXTS = (
    ".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".log", ".py", ".js", ".ts", ".html", ".css", ".sql",
    ".sh", ".java", ".c", ".h", ".cpp", ".go", ".rs", ".php", ".rb",
)


def _read_zip(name: str, raw: bytes) -> Doc:
    """列出裡面有什麼，順便把小的文字檔讀出來。

    **不解壓到磁碟**，只在記憶體裡讀，而且每一項都看解壓後的宣告大小 ——
    壓縮炸彈（幾 KB 解出來幾 GB）就是這樣擋掉的。
    """
    parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        listing = "\n".join(
            f"  {i.filename}（{i.file_size // 1024} KB）"
            for i in infos[:config.MAX_ZIP_LIST])
        more = (f"\n  …共 {len(infos)} 個檔案"
                if len(infos) > config.MAX_ZIP_LIST else "")
        parts.append(f"壓縮檔 {name} 裡面有：\n{listing}{more}")

        budget = config.MAX_DOC_CHARS
        read_n = 0
        for info in infos:
            if read_n >= config.MAX_ZIP_READ or budget <= 0:
                break
            if not info.filename.lower().endswith(_ZIP_TEXT_EXTS):
                continue
            if info.file_size > config.MAX_TEXT_FILE_KB * 1024:
                continue
            try:
                body = z.read(info).decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001
                continue
            if not body:
                continue
            body = body[:budget]
            budget -= len(body)
            read_n += 1
            parts.append(f"--- {info.filename} ---\n{body}")
    return Doc(text="\n\n".join(parts))


_READERS = {
    ".pdf": _read_pdf,
    ".docx": _read_docx, ".dotx": _read_docx,
    ".xlsx": _read_xlsx, ".xlsm": _read_xlsx,
    ".pptx": _read_pptx,
    ".rtf": _read_rtf,
    ".odt": _read_odf, ".ods": _read_odf, ".odp": _read_odf,
    ".epub": _read_epub,
    ".ipynb": _read_ipynb,
    ".zip": _read_zip,
}
