"""讀檔案：Word／Excel／PPT／PDF／ODF／EPUB／Notebook／zip 真的讀得出內容。

這裡**真的產生檔案再讀回來**，不是用假資料 —— 這類程式的錯幾乎都出在
「套件版本換了、欄位名改了」，只有真檔案抓得到。
"""
import io, json, sys, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import docreader                   # noqa: E402

ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")


print("  ── 認不認得這個檔 ──")
for name in ("報告.pdf", "履歷.docx", "帳本.xlsx", "簡報.pptx",
             "筆記.odt", "小說.epub", "分析.ipynb", "專案.zip"):
    ck(f"{name} → 讀得了", docreader.is_document(name))
ck("圖片不歸這裡管", not docreader.is_document("photo.png"))
ck("純文字檔不歸這裡管", not docreader.is_document("note.txt"))
ck("舊版 .doc 認得出來", docreader.is_legacy("報告.doc"))
ck("舊版的提示講得出怎麼辦", ".docx" in docreader.legacy_hint("報告.doc"))
ck("舊版不會被當成讀得了", not docreader.is_document("報告.doc"))
ck("讀舊版 → 回建議而不是報錯",
   ".docx" in docreader.read("報告.doc", b"xx").error)
ck("不支援的格式 → 說不支援",
   docreader.read("影片.mp4", b"xx").error == "不支援的檔案格式")
ck("壞掉的檔案不會炸", bool(docreader.read("壞的.docx", b"not a zip").error))


print("  ── Word ──")
from docx import Document         # noqa: E402
buf = io.BytesIO()
d = Document()
d.add_heading("月報", level=1)
d.add_paragraph("這個月的重點是把客服單的流程修好。")
t = d.add_table(rows=2, cols=2)
t.cell(0, 0).text = "項目"; t.cell(0, 1).text = "數量"
t.cell(1, 0).text = "客服單"; t.cell(1, 1).text = "42"
d.save(buf)
got = docreader.read("月報.docx", buf.getvalue())
ck("讀得到段落", "客服單的流程" in got.text)
ck("標題標成標題", "## 月報" in got.text)
ck("表格也讀得到（轉成 TSV）", "客服單\t42" in got.text)
ck("沒有錯誤", not got.error)


print("  ── Excel ──")
from openpyxl import Workbook      # noqa: E402
buf = io.BytesIO()
wb = Workbook()
ws = wb.active; ws.title = "十一月"
ws.append(["日期", "品項", "金額"])
ws.append(["11/01", "便當", 120])
ws.append(["11/02", "咖啡", 85])
wb.create_sheet("十二月").append(["日期", "品項", "金額"])
wb.save(buf)
got = docreader.read("帳本.xlsx", buf.getvalue())
ck("讀得到工作表名稱", "工作表：十一月" in got.text)
ck("讀得到每一列", "11/01\t便當\t120" in got.text)
ck("多個工作表都讀", "十二月" in got.text)

buf = io.BytesIO()
wb = Workbook(); ws = wb.active
for i in range(config.MAX_SHEET_ROWS + 50):
    ws.append([f"第{i}列"])
wb.save(buf)
got = docreader.read("很長.xlsx", buf.getvalue())
ck("超長的表會截斷並講清楚", "只讀前" in got.text)
ck("截斷後不會把後面的列也塞進去",
   f"第{config.MAX_SHEET_ROWS + 10}列" not in got.text)


print("  ── PowerPoint ──")
from pptx import Presentation      # noqa: E402
from pptx.util import Inches       # noqa: E402
buf = io.BytesIO()
prs = Presentation()
slide = prs.slides.add_slide(prs.slide_layouts[5])
slide.shapes.title.text = "奈奈的近況"
box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(4), Inches(1))
box.text_frame.text = "這一季做了版規守門跟自動科普"
slide.notes_slide.notes_text_frame.text = "記得講一下誤判怎麼救回來"
prs.save(buf)
got = docreader.read("近況.pptx", buf.getvalue())
ck("讀得到標題", "奈奈的近況" in got.text)
ck("讀得到內文", "自動科普" in got.text)
ck("**備忘稿也讀**（講稿常常才是重點）", "誤判怎麼救回來" in got.text)
ck("標出第幾張", "--- 第 1 張 ---" in got.text)


print("  ── PDF ──")
import fitz                        # noqa: E402
doc = fitz.open()
page = doc.new_page()
# 字數要超過 PDF_MIN_TEXT_CHARS，不然會被當成掃描檔走轉圖那條（那是對的行為）
for i in range(12):
    page.insert_text((60, 80 + i * 20),
                     f"Line {i}: integration by parts, tabular DI method.",
                     fontsize=11)
pdf_bytes = doc.tobytes(); doc.close()
got = docreader.read("講義.pdf", pdf_bytes)
ck("文字夠多就不轉圖（省掉一次 vision）", not got.images)
ck("抽得到文字", "tabular DI method" in got.text)
ck("標出頁碼", "第 1 頁" in got.text)

doc = fitz.open(); doc.new_page()          # 整份空白 = 抽不到文字
blank = doc.tobytes(); doc.close()
got = docreader.read("掃描檔.pdf", blank)
ck("抽不到文字 → 轉成圖給 vision 看", bool(got.images))
ck("並且說清楚是用看圖的", "看圖" in got.text)
ck("轉出來的是 data URI", got.images and got.images[0].startswith("data:image/png;base64,"))


print("  ── ODF（不用裝套件）──")
content = ('<?xml version="1.0"?><office:document-content>'
           '<text:p>第一段文字</text:p><text:p>第二段 &amp; 符號</text:p>'
           '</office:document-content>')
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
    z.writestr("content.xml", content)
got = docreader.read("筆記.odt", buf.getvalue())
ck("讀得到段落", "第一段文字" in got.text and "第二段" in got.text)
ck("XML 跳脫字元有還原", "&" in got.text and "&amp;" not in got.text)
ck("標籤有去掉", "<text:p>" not in got.text)


print("  ── EPUB ──")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("mimetype", "application/epub+zip")
    z.writestr("ch1.xhtml", "<html><head><style>p{}</style></head>"
                            "<body><h1>第一章</h1><p>很久很久以前</p></body></html>")
got = docreader.read("小說.epub", buf.getvalue())
ck("讀得到章節", "第一章" in got.text and "很久很久以前" in got.text)
ck("CSS/JS 不會跑進來", "p{}" not in got.text)


print("  ── Jupyter Notebook ──")
nb = {"cells": [
    {"cell_type": "markdown", "source": ["# 資料分析\n"]},
    {"cell_type": "code", "source": ["print(1/0)"],
     "outputs": [{"output_type": "error", "ename": "ZeroDivisionError",
                  "evalue": "division by zero"}]},
    {"cell_type": "code", "source": ["print('hi')"],
     "outputs": [{"output_type": "stream", "text": ["hi\n"]}]},
]}
got = docreader.read("分析.ipynb", json.dumps(nb).encode())
ck("讀得到 markdown", "資料分析" in got.text)
ck("讀得到程式碼", "print(1/0)" in got.text)
ck("**錯誤訊息也讀得到**（那常常才是他要問的）",
   "ZeroDivisionError" in got.text and "division by zero" in got.text)
ck("一般輸出也讀", "hi" in got.text)


print("  ── zip ──")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("readme.md", "# 專案說明\n這是一個測試")
    z.writestr("main.py", "print('hello')")
    z.writestr("photo.png", b"\x89PNG" + b"\x00" * 100)
got = docreader.read("專案.zip", buf.getvalue())
ck("列得出裡面有什麼", "readme.md" in got.text and "photo.png" in got.text)
ck("小的文字檔會讀進來", "這是一個測試" in got.text and "hello" in got.text)
ck("二進位檔只列名字不讀內容", "\\x89PNG" not in got.text)


print("  ── 上限 ──")
long_doc = Document()
for _ in range(4000):
    long_doc.add_paragraph("這是一段很長的內容用來測試截斷" * 3)
buf = io.BytesIO(); long_doc.save(buf)
got = docreader.read("超長.docx", buf.getvalue())
ck("超過上限會截斷", len(got.text) <= config.MAX_DOC_CHARS + 60)
ck("截斷時會講", "只讀了前" in got.text)


print("  ── 接到附件流程上 ──")
att = (ROOT / "attachments.py").read_text()
ck("附件流程改用 docreader", "docreader.read" in att and "_read_pdf" not in att)
ck("解析丟到 thread（不要卡住 event loop）",
   "asyncio.to_thread(docreader.read" in att)
ck("舊版 Office 有給建議", "docreader.is_legacy" in att)
web = (ROOT / "webfetch.py").read_text()
ck("網址指向文件時也讀得出來", "docreader.is_document" in web)
req = (ROOT / "requirements.txt").read_text()
for pkg in ("pypdf", "PyMuPDF", "python-docx", "openpyxl", "python-pptx", "striprtf"):
    ck(f"{pkg} 有寫進 requirements", pkg.lower() in req.lower())

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
