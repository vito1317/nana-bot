"""用講的開投票：規格擋得住、席次算得對、該不做的時候不做。

最重要的是**投完之後那個自動任務**：平手不做、沒人投不做、
人數要算對（那個數字會變成真的訂位人數）。
"""
import sys, tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import polls                       # noqa: E402
import agent                       # noqa: E402

tmp = Path(tempfile.mkdtemp())
polls._DB_PATH = tmp / "polls.db"

ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

def spec(**kw):
    d = {"question": "週六去哪？", "options": ["鼎泰豐", "海底撈"]}
    d.update(kw)
    return polls.read_spec(d)


print("  ── 規格檢查 ──")
sp = spec()
ck("正常的收得下", sp.ok and len(sp.options) == 2)
ck("預設投一天", sp.hours == config.POLL_DEFAULT_HOURS)
ck("沒題目就不開", not spec(question="").ok)
ck("**選項少於兩個不開**", not spec(options=["好"]).ok)
ck("選項重複會去掉（不然會有兩顆一樣的按鈕）",
   spec(options=["A", "A", "B"]).options == ["A", "B"])
ck("選項最多 10 個",
   len(spec(options=[f"第{i}" for i in range(30)]).options)
   == config.POLL_MAX_OPTIONS)
ck("題目過長會截斷",
   len(spec(question="週" * 900).question) <= config.POLL_QUESTION_MAX)
ck("選項過長會截斷",
   all(len(o) <= config.POLL_OPTION_MAX
       for o in spec(options=["好" * 300, "不好" * 300]).options))
ck("**@everyone 拔掉**（不然等於借她的權限廣播）",
   "@everyone" not in spec(question="@everyone 週六去哪").question)
ck("@某人也拔掉", "<@123>" not in spec(options=["<@123> 說好", "B"]).options[0])
ck("時數有上限", spec(hours=99999).hours == config.POLL_MAX_HOURS)
ck("時數至少一小時", spec(hours=0).hours >= 1)
ck("看不懂的時數退回預設", spec(hours="很久").hours == config.POLL_DEFAULT_HOURS)


print("  ── 後續任務的佔位符 ──")
ck("{結果} 原地替換", polls.fill("去 {結果} 訂位", "鼎泰豐") == "去鼎泰豐訂位")
ck("【選項】也認", polls.fill("去【選項】訂位", "鼎泰豐") == "去鼎泰豐訂位")
ck("{winner} 也認", "鼎泰豐" in polls.fill("book {winner}", "鼎泰豐"))
ck("**沒寫佔位符就補在後面**，不要硬塞進句子",
   polls.fill("幫我訂位", "鼎泰豐") == "幫我訂位（投票結果是「鼎泰豐」）")
ck("預覽看得出佔位符會變什麼",
   polls.PLACEHOLDER_DEMO in polls.preview("去 {結果} 訂位"))
ck("沒佔位符的預覽就是原文", polls.preview("幫我訂位") == "幫我訂位")


print("  ── 席次：一個人代表幾位 ──")
ck("「站兩位」", polls.read_seats({"seats": 2})[0] == 2)
ck("「帶一位朋友」= 2 位（原本那票換掉，不是另外加）",
   polls.read_seats({"plus": 1})[0] == 2)
ck("「帶兩個」= 3 位", polls.read_seats({"plus": 2})[0] == 3)
ck("**看不懂就不要猜**", polls.read_seats({"seats": "幾個"})[0] is None)
ck("0 位＝不去了（不是錯誤）", polls.read_seats({"seats": 0})[0] == 0)
ck("有上限（聽岔成 50 位，餐廳就是 50 個空位）",
   polls.read_seats({"seats": 999})[0] is None)

polls.set_seats(1, 111, 2, by=9)
polls.set_seats(1, 222, 3, by=9)
ck("記得住", polls.seats_for(1) == {111: 2, 222: 3})
polls.set_seats(1, 111, 2, by=9)
ck("**同一個人講兩次不會愈加愈多**", polls.seats_for(1)[111] == 2)
polls.set_seats(1, 111, 1, by=9)
ck("設回 1 就等於取消", 111 not in polls.seats_for(1))
ck("不同投票互不影響", polls.seats_for(2) == {})


print("  ── 開票 ──")
class FakeAnswer:
    def __init__(self, text, voters): self.text = text; self._v = voters
    @property
    def count(self): return len(self._v)
    def voters(self):
        class It:
            def __init__(s, v): s.v = list(v)
            def __aiter__(s): return s
            async def __anext__(s):
                if not s.v: raise StopAsyncIteration
                return type("U", (), {"id": s.v.pop(0)})()
        return It(self._v)
class FakePoll:
    def __init__(self, answers): self.answers = answers

import asyncio
def run(c): return asyncio.get_event_loop().run_until_complete(c)

poll = FakePoll([FakeAnswer("鼎泰豐", [1, 2]), FakeAnswer("海底撈", [3, 4, 5])])
t = run(polls.tally(poll))
ck("沒席次 → 純票數", t.winners == ["海底撈"] and t.total == 5)
ck("沒席次時不打任何一次 API（weighted=False）", not t.weighted)

# 毛毛(1) 帶一位朋友、vito(2) 站三位 → 鼎泰豐 2 票但 5 位，反超海底撈
t = run(polls.tally(poll, {1: 2, 2: 3}))
ck("**有人代表多位 → 用人數排名**", t.winners == ["鼎泰豐"])
ck("人數算得對（2+3=5）", t.head_count("鼎泰豐") == 5)
ck("沒設席次的人還是算一位", t.head_count("海底撈") == 3)
ck("票數本身不變", dict(t.counts)["鼎泰豐"] == 2)
ck("得票那邊的總人數", t.winner_heads == 5)
ck("結果文字會標人數", "5 位" in t.text() and "2 票" in t.text())

print("  ── 該不該接著做 ──")
go, why = polls.should_run(run(polls.tally(poll)))
ck("有贏家就做", go)
tie = FakePoll([FakeAnswer("A", [1, 2]), FakeAnswer("B", [3, 4])])
go, why = polls.should_run(run(polls.tally(tie)))
ck("**平手不做**（自動照擲硬幣的結果訂位，錯了是真的訂錯家）",
   not go and "平手" in why)
empty = FakePoll([FakeAnswer("A", []), FakeAnswer("B", [])])
tl = run(polls.tally(empty))
go, why = polls.should_run(tl)
ck("**沒人投不做**", not go and tl.nobody_voted)
ck("沒人投時文字講得清楚", "沒有人投票" in tl.text())


print("  ── 工單寫清楚了沒 ──")
order = polls.task_with_result("去 {結果} 訂位", "鼎泰豐", "週六去哪？", heads=6)
ck("佔位符填好了", "去鼎泰豐訂位" in order)
ck("**人數寫進去了**（不寫模型會自己猜一個）", "6" in order)
ck("**先查有沒有位**", "先查有沒有位子" in order)
ck("沒位不要硬訂", "不要硬訂" in order and "不要自己改日期" in order)
ck("個資要問本人、不能自己編", "問他本人" in order and "不要自己編" in order)
ck("送出前要確認", "送出之前一定要先問過他" in order)
ck("**不管成敗都要回報**", "不管最後有沒有訂成" in order)
ck("不知道人數時不要瞎填",
   "要問他" in polls.task_with_result("訂位", "A", "去哪", heads=0))


print("  ── 後續任務的待辦清單 ──")
ends = datetime.now() - timedelta(minutes=1)
polls.remember(77, 1, 2, 9, "週六去哪？", "去 {結果} 訂位", ends)
ck("到期的撈得到", [r["message_id"] for r in polls.watchlist()] == [77])
ck("**還沒到期的也要盯著**（投票可以被提前收掉）",
   (polls.remember(78, 1, 2, 9, "x", "y", datetime.now() + timedelta(hours=5))
    or 78 in [r["message_id"] for r in polls.watchlist()]))
ck("tracked 查得到", polls.tracked(77) is not None)
polls.settle(77, polls.DONE)
ck("處理完就不會再撈到", 77 not in [r["message_id"] for r in polls.watchlist()])
ck("清單有上限（每個都要一次 fetch_message）",
   len(polls.watchlist(limit=1)) <= 1)
polls.forget(78)
ck("**投票被刪掉 → 後續任務一起取消**", polls.tracked(78) is None)


print("  ── 誰開的、誰能動 ──")
mark = polls.OPENER_MARK.format(user_id=4242)
ck("誰開的記在訊息裡（不另外存）",
   polls.opener_of(type("M", (), {"content": mark})()) == 4242)
ck("沒有記號就是 None",
   polls.opener_of(type("M", (), {"content": "隨便一則訊息"})()) is None)

class P:
    def __init__(self, mm=False): self.manage_messages = mm
class Ch:
    def __init__(self, mm=False): self._p = P(mm)
    def permissions_for(self, _u): return self._p
me = type("U", (), {"id": 111})()
ck("本人改自己 → 可以", polls.may_set_seats(me, 111, 999, Ch()).ok)
ck("開投票的人改別人 → 可以", polls.may_set_seats(me, 222, 111, Ch()).ok)
ck("**路人改別人 → 不行**", not polls.may_set_seats(me, 222, 999, Ch()).ok)
ck("管理員改別人 → 可以", polls.may_set_seats(me, 222, 999, Ch(True)).ok)


print("  ── 問目前狀況 ──")
live = FakePoll([FakeAnswer("鼎泰豐", [1, 2]), FakeAnswer("海底撈", [3])])
t = run(polls.tally(live, {1: 2}))
ck("投票進行中也算得出人數", t.head_count("鼎泰豐") == 3)
ck("領先的是人數多的那個", t.winners == ["鼎泰豐"])
ck("總人數看得出來", t.winner_heads == 3)
t0 = run(polls.tally(FakePoll([FakeAnswer("A", []), FakeAnswer("B", [])])))
ck("還沒有人投的時候不會炸", t0.nobody_voted and t0.winner_heads == 0)


print("  ── 「我」是誰 ──")
import re as _re, discord as _d                                   # noqa: E402
_src = (ROOT / "main.py").read_text()
_i = _src.index("#: 「我」「你」這種代名詞")
_j = _src.index("async def _poll_voters")
_ns = {"re": _re, "discord": _d, "moderation": __import__("moderation")}
exec(_src[_i:_j], _ns)
who_is = _ns["_who_is"]

class M:
    def __init__(self, i, n, bot=False):
        self.id, self.display_name, self.name, self.bot = i, n, n, bot
    def __eq__(self, o): return getattr(o, "id", None) == self.id
me = M(1, "【窮鬼】vito.ipynb")
other = M(2, "超偉大的黑暗魔女毛毛")
class G:
    members = [me, other]
    def get_member(self, i): return next((m for m in self.members if m.id == i), None)

ck("**「我」＝講這句話的人**", who_is(G(), "我", set(), author=me)[0] is me)
ck("「本人」也是", who_is(G(), "本人", set(), author=me)[0] is me)
ck("「我自己」也是", who_is(G(), "我自己", set(), author=me)[0] is me)
ck("**「我」不會被拿去比對名單**（名字裡有「我」的人不會被誤中）",
   who_is(G(), "我", set(), author=me)[0] is me)
ck("「你」＝奈奈自己 → 擋掉（她不去吃飯）",
   who_is(G(), "你", set(), author=me)[0] is None)
ck("「他」沒有上下文時回去問",
   who_is(G(), "他", set(), author=me)[0] is None)
ck("「他」有回覆對象時就是那個人",
   who_is(G(), "他", set(), author=me, replied=other)[0] is other)
ck("「他」指到機器人時不算",
   who_is(G(), "他", set(), author=me, replied=M(9, "bot", bot=True))[0] is None)
ck("**「毛毛」對得到「超偉大的黑暗魔女毛毛」**",
   who_is(G(), "毛毛", set(), author=me)[0] is other)
ck("「vito」對得到「【窮鬼】vito.ipynb」",
   who_is(G(), "vito", set(), author=me)[0] is me)
ck("找不到的人會說找不到",
   who_is(G(), "不存在的人", set(), author=me)[0] is None)

main = (ROOT / "main.py").read_text()
ck("呼叫時有把「講話的人」帶進去", "author=message.author" in main)
ck("也會看被回覆的是誰", "replied=replied" in main)


print("  ── 接上去了沒 ──")
main = (ROOT / "main.py").read_text()
ck("開之前有確認卡（投票貼出去就不能改）", "class PollConfirmView" in main)
ck("確認卡只有本人按得動", "這是別人要開的投票" in main)
ck("按下去那一刻再檢查一次權限",
   main.count("polls.may_open") >= 2)
ck("**名字比對重用舉發那一套**", "moderation.find_target" in main)
ck("比到好幾個人時先選投過票的", "voted = [g for g in guesses" in main)
ck("排程有掛上去", "close_polls.start()" in main)
ck("**後續任務在私訊裡跑**（個資不在公開頻道問）",
   "create_dm()" in main[main.index("async def _announce_poll"):])
ck("私訊不通就不做，也不在頻道問個資",
   "沒有在公開頻道問個資" in main)
ck("**任務整個掛掉也要回報**", "async def _run_poll_followup" in main)
pl = (ROOT / "polls.py").read_text()
ck("polls.py 不碰模型（判斷都在 agent/main）",
   "llm_client" not in pl)
ag = (ROOT / "agent.py").read_text()
for act in ("poll_create", "poll_end", "poll_seats", "poll_status"):
    ck(f"{act} 有註冊", f'"{act}"' in ag)
ck("模型知道這些 action", "poll_seats" in (ROOT / "config.py").read_text())
ck("問得到目前人數", "async def handle_poll_status" in main)
ck("問狀況時不會真的 tag 到人",
   "AllowedMentions.none()" in main[main.index("async def handle_poll_status"):])
ck("投票剛結束也問得到", "only_live=False" in main)

# ── 佔位符：模型愛補空格，中文不該被撐開 ──
ck("{結果} 換成店名", polls.fill("去{結果}的官網訂位", "鼎泰豐") == "去鼎泰豐的官網訂位")
ck("模型補的空格要收掉",
   polls.fill("去 {結果} 的官網訂位", "鼎泰豐") == "去鼎泰豐的官網訂位")
ck("英文店名的空格要留著",
   polls.fill("去 {結果} 的官網訂位", "Din Tai Fung")
   == "去 Din Tai Fung 的官網訂位")
ck("沒寫佔位符就補在後面，不硬塞進句子",
   "投票結果是" in polls.fill("幫我訂位", "鼎泰豐"))
ck("**給人看的地方不准露出 {結果}**（開好了那則漏過一次）",
   "「{sp.after}」" not in main)
ck("開投票的確認訊息走 preview()",
   "polls.preview(sp.after)" in main)
ck("結算的私訊填的是真的店名", "polls.fill(task, winner)" in main)

# ── 開投票那一刻就報的名單，不要丟掉 ──
sp2 = polls.read_spec({
    "question": "12/19 去鼎泰豐？", "options": ["我要去", "不了"],
    "after": "去鼎泰豐的官網訂位",
    "people": [{"who": "橋本", "seats": 1}, {"who": "我", "seats": 1},
               {"who": "毛毛", "plus": 1}]})
ck("**開的時候報的名單收得到**", len(sp2.people) == 3)
ck("括號裡的「再帶一位」算在他頭上",
   sp2.people[2] == {"who": "毛毛", "seats": 2})
ck("「我」原樣留著給程式解", sp2.people[1]["who"] == "我")
ck("沒報名單就是空的",
   polls.read_spec({"question": "a?", "options": ["x", "y"]}).people == [])
ck("名單有上限", len(polls.read_spec(
    {"question": "a?", "options": ["x", "y"],
     "people": [{"who": f"p{i}", "seats": 1}
                for i in range(config.POLL_MAX_SEAT_ROWS + 5)]}).people)
   <= config.POLL_MAX_SEAT_ROWS)
ck("**預覽卡上要看得到人數**", "先記下來的人數" in main)
ck("對不到的人要講，不要默默少算", "這幾個我對不到人" in main)
go_body = main[main.index("🗳️ 開下去"):main.index("label=\"算了\"")]
ck("名字在出預覽卡時就對好（按下去那一刻不再比對一次）",
   "_who_is" not in go_body and "seats, unknown = [], []" in main)
ck("有名單就算沒後續任務也要追蹤", "if sp.after or seat_lines:" in main)
ck("模型知道開投票可以帶 people", "people 也要一起帶" in
   (ROOT / "config.py").read_text())

print("  ── 先查位子 → 問資料 → 才開投票 ──")
pre = polls.precheck_task("去鼎泰豐的官網訂位", "12/19 去鼎泰豐？", 4)
ck("**這一趟只准查**", "只要查有沒有位子" in pre)
ck("**先用搜尋找訂位連結，不要猜官網路徑**",
   "先用搜尋找到訂位的連結" in pre and "不要自己猜官網的網址" in pre)
ck("講清楚為什麼不能猜（會被踢回首頁然後來回跳）",
   "來回跳" in pre)
ck("找不到就說找不到，不要在同幾頁繞", "不要一直在同幾頁之間繞" in pre)
ck("**優先點訂位系統，不要點部落格**",
   "優先點訂位系統本身" in pre and "部落格、食記、新聞先跳過" in pre)
ck("真的找不到訂位系統才看文章（而且看完就回報）",
   "完全找不到訂位系統" in pre and "不要在文章裡繼續翻" in pre)
ck("訂位工單也一樣", "優先點訂位系統本身" in
   polls.task_with_result("訂位", "A", "去哪", 2))

br0 = (ROOT / "browser.py").read_text()
ck("**模型輸出退化不要直接判死**（再問一次）",
   "self._blank" in br0 and "config.BROWSER_PARSE_RETRY" in br0)
ck("問到了就把計數歸零", "self._blank = 0" in br0)

import browser                   # noqa: E402
cfg0 = (ROOT / "config.py").read_text()
ck("**退化成重複字的網址直接回絕**",
   bool(browser._junk_url("https://www.google.com/search?q="
                          + "%E5%9C%B0" * 9)))
ck("不准自己跑去 Google 重搜（會被擋，而且一開始就搜過了）",
   bool(browser._junk_url("https://www.google.com/search?q=abc")))
ck("Bing、Yahoo 一樣", bool(browser._junk_url(
    "https://www.bing.com/search?q=abc")))
ck("正常網址放行", browser._junk_url("https://inline.app/booking/x") == "")
ck("我們自己的 DDG 搜尋要放行",
   browser._junk_url("https://html.duckduckgo.com/html/?q=a") == "")
ck("回絕的時候要告訴它改怎麼做", "回上一頁用搜尋結果裡的連結" in br0)

print("  ── 搜尋結果要先標好是什麼 ──")
ck("元素有帶 href（不然程式分不出網域）", '"href"' in br0 or "href:" in br0)
els = [{"i": 0, "label": "鼎泰豐可以訂位嗎？完整攻略",
        "href": "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fpicnicstory.tw%2Fx"},
       {"i": 1, "label": "線上訂位",
        "href": "https://duckduckgo.com/l/?uddg=https%3A%2F%2Finline.app%2Fb%2Fx"},
       {"i": 2, "label": "官方網站", "href": "https://www.dintaifung.com.tw/"}]
hit = browser._tag_results(els, "https://html.duckduckgo.com/html/?q=x")
ck("**訂位系統標出來**", els[1]["label"].startswith("〔可以線上訂的系統〕"))
ck("**部落格標出來**", "不是訂位頁" in els[0]["label"])
ck("其他的標網域（讓它自己判斷）", els[2]["label"].startswith("〔www.dintaifung"))
ck("清單外的部落格至少看得到網域（標不出來也不要騙它）",
   browser._tag_results(
       [{"i": 0, "label": "食記", "href": "https://不認得.example/x"}],
       "https://html.duckduckgo.com/html/?q=x") == []
   )
ck("回報訂位系統在第幾項", hit == [1])
ck("DDG 的跳轉連結要解開才看得到真網域",
   "uddg" in br0 and "unquote" in br0)
ck("**把該點哪一個寫進頁面文字最前面**（標籤還不夠）",
   "要訂位／報名的話**先點那個**" in br0)
print("  ── 人機驗證：交回給使用者，不要自己繞 ──")
ck("**偵測得到**（滑動、拼圖、我不是機器人）",
   bool(browser._verify_hint("請完成驗證", []))
   and bool(browser._verify_hint("", [{"label": "我不是機器人"}])))
ck("recaptcha / turnstile / geetest 也算",
   all(browser._verify_hint(m, []) for m in
       ("recaptcha", "cf-turnstile", "geetest")))
ck("一般頁面不要誤判", browser._verify_hint("今日訂位已滿", [{"label": "選日期"}]) == "")
ck("**叫它停下來問使用者，不要自己過**",
   "不要自己想辦法過" in browser._verify_hint("captcha", []))
ck("模型的動作說明裡也寫死了這條",
   "不要自己想辦法滑過去" in cfg0 and "不要去點那個勾" in cfg0)
ck("走的是既有的 ask（截圖會一起傳給他）", "用 ask 停下來問他" in br0)

print("  ── 按著不放 ──")
ck("**有 hold 這個動作**（「按住 3 秒確認」那種按鈕）",
   'kind == "hold"' in br0)
ck("是真的 mouse down → 等 → up，不是連點",
   "mouse.down()" in br0 and "mouse.up()" in br0)
ck("**出錯也要把滑鼠放開**（不然整頁卡在按著的狀態）",
   br0.count("mouse.up()") >= 2)
ck("按住有上限", "BROWSER_HOLD_MAX_SEC" in br0)
ck("模型知道有這個動作", '"click|hold|type' in cfg0)
ck("也知道什麼時候該用", "一般的按鈕用 click 就好" in cfg0)
ck("按完也要驗落地網域", br0.count("按完之後跑到不該去的地方") == 1)

ck("只在搜尋結果頁做（別的頁標了只是雜訊）",
   browser._tag_results([{"i": 0, "label": "x", "href": "https://a.com/"}],
                        "https://a.com/") == [])
ck("不准送出、不准填個資、不准真的訂",
   "不要送出任何表單" in pre and "不要填他的個人資料" in pre)
ck("查不到就說查不到，不要猜", "不要自己亂猜" in pre)
ck("先講好的人數要帶進去（但說清楚只是估）",
   "4 位" in pre and "實際人數要等投票結果" in pre)
ck("有後續任務才先查", "if self.sp.after and not polls.has_placeholder" in main)
ck("**查的過程公開在頻道跑**（不是私訊）",
   "dest = view.channel" in main and "run_browse_task(dest" in main)
ck("沒位就不開投票", "投票我先**沒有開**" in main)
ck("沒位也要問他要不要照開", "class PollPrecheckView" in main)
ck("查不出來不要當成有位", 'if verdict != "ok":' in main)

print("  ── 訂位資料：存得住，也刪得掉 ──")
ck("**填的表單只有他看得到**（Modal，不是叫他回訊息）",
   "class BookingIdentityModal" in main
   and "send_modal" in main)
polls.save_identity(991, 7, "訂位人：王小明\n電話：0912345678")
ck("存得起來", "王小明" in polls.identity_for(991))
ck("存完要刪得掉", (polls.drop_identity(991) or polls.identity_for(991)) == "")
polls.save_identity(992, 7, "訂位人：A")
polls.remember(992, 1, 2, 7, "q", "t", datetime.now() + timedelta(hours=1))
polls.forget(992)
ck("**投票被刪 → 個資一起刪**", polls.identity_for(992) == "")
polls.save_identity(993, 7, "訂位人：B")
polls.settle(993, polls.SKIPPED, "不做了")
ck("**不做了 → 個資一起刪**", polls.identity_for(993) == "")
ck("訂完也要刪", "polls.drop_identity(mid)" in main)
ck("空的不要存", polls.save_identity(994, 7, "   ") is False)
ck("有資料就直接寫進工單，不用再問他一次",
   "照抄就好" in polls.task_with_result("訂位", "A", "去哪", 2, "電話：09xx"))
ck("沒資料就維持「問他本人」",
   "問他本人" in polls.task_with_result("訂位", "A", "去哪", 2))
mod = main[main.index("class BookingIdentityModal"):
           main.index("class BookingIdentityView")]
ck("**個資不准進 log**", "logger" in mod and "data" not in
   mod[mod.index("logger.info"):mod.index("logger.info") + 160])
ck("帶個資的瀏覽任務不寫進對話歷史",
   "secret=f" in main and "細節不留在聊天記錄裡" in main)

print("  ── 訂位那趟公開跑，但個資不跟著出去 ──")
ck("**資料給過了就公開在頻道跑**", "if identity:" in main
   and "_run_poll_followup(\n            channel," in main)
ck("還沒給資料就整趟回私訊（她要開口問）",
   "還沒有資料 → 整趟回私訊跑" in main)
ck("**模型寫的 summary 要再塗一次**", "redact: tuple" in main
   and "（他給的資料）" in main)
ck("塗的是他真的填的那幾行",
   "redact=tuple(identity.splitlines())" in main)
ck("太短的字串不塗（會把整句話塗爛）", "if len(word) < 2:" in main)
pub = polls.task_with_result("訂位", "A", "去哪", 2, "電話：09xx", public=True)
ck("公開跑的時候叫它不要念出個資", "不要在回報裡把它們念出來" in pub)
ck("缺資料要私訊問，不要在頻道問", "**私訊**問他" in pub)
ck("私訊跑的時候不用加這段",
   "不要在回報裡把它們念出來" not in
   polls.task_with_result("訂位", "A", "去哪", 2, "電話：09xx"))

print("  ── 丟給搜尋引擎的字 ──")
ck("**不要拿整張工單去搜**", "search_hint=polls.search_hint" in main)
ck("**搜的是訂位連結不是官網**",
   polls.search_hint("去鼎泰豐的官網訂位") == "鼎泰豐 線上訂位")
ck("掛號、報名也認得",
   polls.search_hint("去台大醫院掛號") == "台大醫院 線上掛號")
ck("「幫我」「去」這種開頭要刮掉",
   polls.search_hint("幫我去海底撈的官網訂位").startswith("海底撈"))
ck("「官網」兩個字要刮掉（搜它只會搜到首頁）",
   "官網" not in polls.search_hint("到某某官方網站訂位"))
ck("不會長到爆", len(polls.search_hint("去" + "長" * 200 + "的官網訂位")) <= 60)
ck("**還不知道要查哪一家就不先查**",
   "if self.sp.after and not polls.has_placeholder(self.sp.after):" in main)
ck("訂位那趟也要給關鍵字", "hint=polls.search_hint(polls.fill(" in main)
ck("訂位工單也叫它先搜連結",
   "先用搜尋找到訂位連結" in polls.task_with_result("訂位", "A", "去哪", 2))

print("  ── 來回跳要停手 ──")
br = (ROOT / "browser.py").read_text()
ck("**撞牆偵測擋不到來回跳**，所以要記來過幾次", "self._seen" in br)
ck("在同一頁捲來捲去不算重訪", "if not same_page and here:" in br)
ck("超過上限就停，不要跳到天荒地老",
   "config.BROWSER_REVISIT_LIMIT" in br and 'status="blocked"' in br)
ck("還沒到上限先提醒模型換做法", "你已經來過第" in br)
ck("網址的 #錨點不算不同頁", 'split("#")[0]' in br)

# ── 工單：查位子、問本人、送出前確認，一條都不能少 ──
wo = polls.task_with_result("去{結果}的官網訂位", "鼎泰豐", "週六吃哪間？", 7)
ck("**工單第一步是先查有沒有位**", "先查有沒有位子" in wo)
ck("人數要寫進工單（不然模型自己猜）", "7 位" in wo)
ck("**個資問本人、不自己編**", "問他本人" in wo and "不要自己編" in wo)
ck("送出前一定要本人按", "送出之前一定要先問過他" in wo)
ck("沒位不硬訂、不自己改日期人數",
   "不要硬訂" in wo and "不要自己改日期" in wo)
ck("不管成不成功都回報", "都要跟他講結果" in wo)

# ── 退出：「我不去了」＝ 0 位 ──
ck("0 位是合法的（票留著但不算人數）", polls.read_seats({"seats": 0})[0] == 0)
ck("負數還是擋掉", polls.read_seats({"seats": -1})[0] is None)
ck("0 位顯示成「不算人數」", "不算人數" in main)
ck("0 位不用再催他投票", 'row["seats"] > 0' in main)
ck("模型知道「不去了」是 0 位", '"seats":0' in (ROOT / "config.py").read_text())

# ── 閘門：動詞和數字中間會夾人名，而且「不去」要收尾 ──
for t in ("算我兩位", "我不去了", "他去不了", "毛毛（會再帶一位朋友）", "毛毛(帶一位朋友)"):
    ck(f"閘門收得到「{t}」", agent._looks_like_seats(t))
for t in ("我不去買了", "我今天不去學校了", "他有三個小孩"):
    ck(f"閘門不會誤收「{t}」", not agent._looks_like_seats(t))

# ── 沒投票的時候不要插嘴 ──
seats_fn = main[main.index("async def handle_poll_seats"):
                main.index("async def handle_poll_status")]
ck("**沒投票就讓給一般聊天**，不要回「找不到投票」",
   "return False" in seats_fn and '"投票" not in' in seats_fn)
ck("沒接手的時候不吃掉這則訊息",
   "if await handle_poll_seats(" in main)

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
