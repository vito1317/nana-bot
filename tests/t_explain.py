"""自動科普：什麼時候補、什麼時候絕對不要補、不會變成百科機器人。"""
import asyncio, datetime, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import explain                     # noqa: E402
import guild_config as g           # noqa: E402

tmp = Path(tempfile.mkdtemp())
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False

G = 333
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

def reset():
    explain._last_in_channel.clear()
    explain._last_for_user.clear()
    explain._day_hits.clear()
    explain._recent_topics.clear()


class Perms:
    def __init__(self, send=True): self.send_messages = send
class Member:
    def __init__(self, uid, name="某人", bot=False):
        self.id = uid; self.display_name = name; self.bot = bot
class Att:
    def __init__(self, name="shot.png"): self.filename = name; self.size = 10
class Chan:
    def __init__(self, cid=800, can_send=True, past=()):
        self.id = cid; self.name = "認真聊聊"; self._send = can_send
        self.past = list(past); self.sent = []
    def permissions_for(self, who): return Perms(self._send)
    async def send(self, content=None, **kw): self.sent.append(content)
    def history(self, limit=10, before=None):
        past = self.past
        class _It:
            def __aiter__(self): self.i = 0; return self
            async def __anext__(self):
                if self.i >= min(limit, len(past)): raise StopAsyncIteration
                m = past[self.i]; self.i += 1; return m
        return _It()
class Guild:
    def __init__(self):
        self.id = G; self.name = "測試"; self.me = Member(1, "奈奈", bot=True)

_ids = iter(range(8000, 99999))
class Msg:
    def __init__(self, author, content="", channel=None, guild=None, ago=0.0, atts=()):
        self.id = next(_ids)
        self.author = author; self.content = content
        self.channel = channel or Chan(); self.guild = guild
        self.attachments = list(atts)
        self.created_at = datetime.datetime.now(datetime.UTC) - \
            datetime.timedelta(seconds=ago)

guild = Guild()
amy = Member(50, "Hasson")
bot_self = Member(1, "奈奈", bot=True)
g.set(G, "EXPLAIN_ENABLED", True)

print("  ── 值不值得連這題一起問 ──")
ck("直接問問題 → 要問", explain.worth_asking(Msg(amy, "為什麼天空是藍的啊")))
ck("問差別 → 要問", explain.worth_asking(Msg(amy, "RAM 跟 ROM 差在哪")))
ck("『第一次知道⋯』這種也要問（就是那則）",
   explain.worth_asking(Msg(amy, "第一次知道分部積分可以這樣速算的",
                            atts=[Att()])))
ck("『原來⋯』→ 要問", explain.worth_asking(Msg(amy, "原來極光是這樣來的")))
ck("平淡閒聊 → 不問", explain.worth_asking(Msg(amy, "我等等去買晚餐")) is False)
ck("純連結 → 不問", not explain.worth_asking(Msg(amy, "https://x.com/abc")))
ck("太長 → 不問", not explain.worth_asking(Msg(amy, "為什麼" + "啊" * 600)))

print("  ── 不能亂科普的題目：連問都不問 ──")
for text in ("這個藥一次可以吃幾顆", "副作用會怎樣", "這樣違法嗎會被告",
             "現在買什麼股票會賺", "為什麼要講政治"):
    ck(f"「{text}」→ 不問", not explain.worth_asking(Msg(amy, text)))

print("  ── 她現在能不能補充 ──")
reset()
ck("一般情況 → 可以",
   explain.may_explain(Msg(amy, "為什麼天空是藍的", guild=guild)).ok)
ck("私訊 → 不用自動科普", not explain.may_explain(Msg(amy, "為什麼")).ok)
ck("機器人的訊息 → 不理",
   not explain.may_explain(Msg(Member(9, "bot", bot=True), "為什麼",
                               guild=guild)).ok)
ck("不能發言的頻道 → 不補",
   not explain.may_explain(Msg(amy, "為什麼", channel=Chan(can_send=False),
                               guild=guild)).ok)
g.set(G, "EXPLAIN_ENABLED", False)
ck("伺服器關掉 → 不補", not explain.may_explain(Msg(amy, "為什麼", guild=guild)).ok)
g.set(G, "EXPLAIN_ENABLED", True)

print("  ── 讀那一次判斷的結果 ──")
ck("沒有 explain 這塊 → None", explain.read_verdict({"emotion": "中性"}) is None)
v = explain.read_verdict({"explain": {
    "worth": True, "topic": "分部積分的表格速算法（DI method）",
    "question": "為什麼成立", "kind": "數學", "need_source": True,
    "query": "tabular integration by parts", "confidence": 0.9}})
ck("讀得出題目", v.worth and "DI" in v.topic and v.confidence == 0.9)
ck("讀得出「我沒把握，要先查」", v.need_source and v.query)
ck("壞掉的信心值不會炸",
   explain.read_verdict({"explain": {"worth": True, "confidence": None}}).confidence == 0.0)

print("  ── 最後一道關卡（程式說了算）──")
def approve(topic="瑞利散射", conf=0.9, emo=None, chan=None, who=amy, **kw):
    m = Msg(who, "為什麼天空是藍的", channel=chan or Chan(), guild=guild)
    v = explain.Topic(worth=kw.pop("worth", True), topic=topic,
                      confidence=conf, **kw)
    return explain.approve(m, v, emo or {"emotion": "中性"}), m

reset(); ck("一般知識題 → 讓她講", approve()[0].ok)
reset(); ck("模型說不用 → 不講", not approve(worth=False)[0].ok)
reset(); ck("沒講出題目是什麼 → 不講", not approve(topic="")[0].ok)
reset(); ck("信心只有 50% → 不講", not approve(conf=0.5)[0].ok)
reset(); ck("**敏感題目（用藥／法律）→ 不講**", not approve(sensitive=True)[0].ok)
reset(); ck("題目本身踩到紅線 → 不講", not approve(topic="安眠藥的劑量")[0].ok)
reset(); ck("前面已經有人回答過 → 不插嘴", not approve(already_answered=True)[0].ok)
reset(); ck("**危險訊息 → 不講**", not approve(emo={"is_danger": True})[0].ok)
reset(); ck("對方需要的是陪伴不是知識 → 不講",
            not approve(emo={"needs_support": True, "emotion": "難過"})[0].ok)
reset(); ck("情緒是難過 → 先不補充", not approve(emo={"emotion": "難過"})[0].ok)

print("  ── 不會變成百科機器人 ──")
reset()
a1, _ = approve()
a2, _ = approve(topic="都卜勒效應")
ck("同頻道剛講過 → 第二題擋下來", a1.ok and not a2.ok, f"（{a2.why}）")
reset()
a, m = approve()
explain.release(m)
ck("沒送出去 → 名額和題目都還回去",
   a.ok and not explain.said_before(m.channel.id, "瑞利散射")
   and approve(chan=m.channel)[0].ok)

reset()
ch = Chan(801)
approve(chan=ch)
explain._last_in_channel[801] = 0.0; explain._last_for_user.clear()
ck("最近講過同一題 → 不重講", not approve(chan=ch)[0].ok)
ck("換一題就可以", approve(chan=ch, topic="都卜勒效應")[0].ok)

reset()
ch = Chan(802)
for i in range(config.EXPLAIN_MAX_PER_DAY):
    approve(chan=ch, topic=f"題目{i}", who=Member(200 + i, f"人{i}"))
    explain._last_in_channel[802] = 0.0
ck("一天的次數用完 → 不再講",
   not approve(chan=ch, topic="新題目", who=Member(999, "又一個"))[0].ok)

print("  ── 她剛講過話就先別貼 ──")
reset()
spoke = Chan(803, past=[Msg(bot_self, "剛剛回別人的", ago=5)])
ck("她五秒前才講過 → 連問都不問",
   asyncio.run(explain.explain_system(
       Msg(amy, "為什麼天空是藍的", channel=spoke, guild=guild))) == "")
reset()
quiet = Chan(804, past=[Msg(Member(60, "小美"), "我也想知道", ago=20)])
sysmsg = asyncio.run(explain.explain_system(
    Msg(amy, "為什麼天空是藍的", channel=quiet, guild=guild, atts=[Att()])))
ck("正常情況 → 會問", sysmsg != "")
ck("帶著前面那幾句（才知道有沒有人答過）", "小美：我也想知道" in sysmsg)
ck("有附圖時會交代要看圖", "附圖" in sysmsg)
ck("帶著輸出格式", '"explain"' in sysmsg and "need_source" in sysmsg)

print("  ── 沒把握才上網查 ──")
ck("模型說有把握 → 不查",
   asyncio.run(explain.sources(explain.Topic(need_source=False, query="x"))) == "")
import websearch                   # noqa: E402
async def _fake(q):
    return [websearch.Result("維基百科：瑞利散射", "https://zh.wikipedia.org/x", "光的散射")]
websearch.search = _fake
block = asyncio.run(explain.sources(
    explain.Topic(need_source=True, query="瑞利散射")))
ck("模型說沒把握 → 查過，結果塞進提示詞",
   "瑞利散射" in block and "wikipedia" in block.lower())
ck("查到的東西要求她講出處", "來源" in block or "編造" in block)

print("  ── 她貼出去的那一段 ──")
ck("砍掉 @everyone", "@everyone" not in explain.clean_note("@everyone 這個是瑞利散射"))
ck("砍掉「奈奈：」開頭", explain.clean_note("奈奈：這叫瑞利散射。") == "這叫瑞利散射。")
ck("空的就是空的", explain.clean_note("  ") == "")
long_note = "這叫瑞利散射。" + "短波長的光比較容易被散射。" * 60
cut = explain.clean_note(long_note)
ck("太長 → 砍到完整句子", 0 < len(cut) <= config.EXPLAIN_MAX_CHARS + 1
   and cut.endswith(("。", "…")))

print("  ── 同一則訊息只打一次模型 ──")
src = (ROOT / "main.py").read_text()
ck("科普判斷掛在情緒偵測那一次", "explain_system=explain_sys" in src)
ck("圖片只收一次，兩邊共用", "not guard_imgs and explain_sys" in src)
ck("**加入話題和科普互斥**", "handle_sidenote" in src
   and "if explain_sys and not spoke" in src)
exp = (ROOT / "explain.py").read_text()
ck("判斷本身不另外打模型（只有寫那段時才打）",
   exp.count("await llm_client.") == 2        # 寫那段 + 帶圖失敗的重試
   and "decide_search" not in exp)
ck("要不要查資料也是搭便車判斷的（不另外問模型）",
   "need_source" in exp and "llm_client.decide_search" not in exp)
llm = (ROOT / "llm_client.py").read_text()
ck("多一塊判斷就多留輸出空間", "explain_system" in llm and "760" in llm)

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
