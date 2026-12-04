"""版規守門：判誰、不判誰、刪之前備份、誤刪要救得回來（含圖片）。"""
import asyncio, json, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import guard                       # noqa: E402
import guild_config as g           # noqa: E402

tmp = Path(tempfile.mkdtemp())
guard._DB_PATH = tmp / "guard.db"
guard._MEDIA_DIR = tmp / "media"
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False

G = 111
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

class Att:
    def __init__(self, name, data=b"x" * 10):
        self.filename = name; self.size = len(data); self.url = f"http://x/{name}"
        self._d = data
    async def read(self): return self._d
class Perms:
    def __init__(self, **kw):
        self.administrator = kw.get("administrator", False)
        self.manage_guild = kw.get("manage_guild", False)
        self.manage_messages = kw.get("manage_messages", False)
class Member:
    def __init__(self, uid, name="某人", staff=False, bot=False):
        self.id = uid; self.display_name = name; self.bot = bot
        self.guild_permissions = Perms(manage_messages=staff)
class Chan:
    def __init__(self, cid, me_can=True):
        self.id = cid; self._me = me_can; self.sent = []
    def permissions_for(self, who): return Perms(manage_messages=self._me)
    async def send(self, *a, **kw): self.sent.append(a[0] if a else kw); return None
class Guild:
    def __init__(self, me_perms=True):
        self.id = G; self.name = "測試"
        self.me = Member(1, "奈奈")
        self._members = {}
    def get_member(self, uid): return self._members.get(uid)
class Msg:
    def __init__(self, author, content="", atts=(), channel=None, guild=None):
        self.id = 9001; self.author = author; self.content = content
        self.attachments = list(atts)
        self.channel = channel or Chan(700)
        self.guild = guild
        self.deleted = False
        self.created_at = __import__("datetime").datetime.now(
            __import__("datetime").UTC)
        self.jump_url = "http://j"
        self.reference = None
    async def delete(self): self.deleted = True

print("  ── 要不要花模型去判 ──")
guild = Guild(); user = Member(50, "阿明"); guild._members[50] = user
ck("提到自殺 → 要判", guard.worth_checking(Msg(user, "有點想自殺")))
ck("徵求方法 → 要判", guard.worth_checking(Msg(user, "誰有推薦的方法")))
ck("貼藥的照片配一句話 → 要判",
   guard.worth_checking(Msg(user, "這小小顆的很可愛想一次多吞幾排嗎",
                            atts=[Att("pills.png")])))
ck("一般閒聊 → 不用判", not guard.worth_checking(Msg(user, "今天天氣真好")))
ck("只有圖沒有關鍵字 → 不用判",
   not guard.worth_checking(Msg(user, "看我新買的鞋", atts=[Att("shoe.png")])))

print("  ── 同一則訊息只打一次模型 ──")
src = (ROOT / "main.py").read_text()
ck("版規判斷掛在情緒偵測那一次", "guard_system=guard_sys" in src
   and "images=guard_imgs" in src)
ck("**沒有另外呼叫模型**", "llm_client.judge_post" not in src)
llm = (ROOT / "llm_client.py").read_text()
ck("帶圖失敗會降級，而且標記起來", '"_downgraded"' in llm)
ck("巢狀 JSON 解析得出來（post 是巢狀的）",
   'r"\\{.*\\}"' in llm and "不能用" in llm)

print("  ── 從那一次的結果讀版規判斷 ──")
ck("沒有 post 區塊 → 什麼都不做", guard.read_verdict({"emotion": "中性"}) is None)
v = guard.read_verdict({"post": {"result": "violation", "confidence": 0.95,
                                 "category": "徵求方法", "reason": "在問方法"}})
ck("明確違規讀得出來", v.violating and v.category == "徵求方法")
v2 = guard.read_verdict({"post": {"result": "violation", "confidence": 0.6}})
ck("**信心不夠就改成交給人**（不拿剛開口的人去賭）", v2.result == guard.UNSURE)
v3 = guard.read_verdict({"post": {"result": "violation", "confidence": 0.99},
                         "_downgraded": True})
ck("**沒看到圖就不自動刪**（少掉最關鍵的證據）", v3.result == guard.UNSURE)
v4 = guard.read_verdict({"post": {"result": "ok", "confidence": 0.9}})
ck("求助類判 ok", v4.result == guard.OK)

print("  ── 能不能自己動手 ──")
g.set(G, "RULE_GUARD_ENABLED", True)
m = Msg(user, "誰有推薦的方法", channel=Chan(700), guild=guild)
ck("一般成員可以處理", guard.may_act(m).ok)
staff = Member(60, "版主", staff=True); guild._members[60] = staff
ck("**管理員的貼文不自動刪**",
   not guard.may_act(Msg(staff, "x", channel=Chan(700), guild=guild)).ok)
g.set(G, "TICKET_PROTECTED_CHANNELS", [700])
ck("受保護頻道不動", not guard.may_act(m).ok)
g.set(G, "TICKET_PROTECTED_CHANNELS", [])
ck("沒有管理訊息權限就不做",
   not guard.may_act(Msg(user, "x", channel=Chan(700, me_can=False),
                         guild=guild)).ok)
g.set(G, "RULE_GUARD_ENABLED", False)
ck("關掉就什麼都不做", not guard.may_act(m).ok)
g.set(G, "RULE_GUARD_ENABLED", True)

print("  ── 刪之前要備份，圖片要救得回來 ──")
v = guard.Verdict(result=guard.VIOLATION, category="展示手段",
                  reason="貼藥並邀約", confidence=0.95,
                  to_author="我把那則收起來了", rewrite="講你的感受就好")
msg = Msg(user, "想一次多吞幾排嗎", atts=[Att("pills.png", b"IMGDATA")],
          channel=Chan(700), guild=guild)
aid, payload = asyncio.run(guard.take_down(None, msg, v))
ck("訊息被刪了", msg.deleted)
ck("原文留下來了", payload["content"] == "想一次多吞幾排嗎")
ck("**圖片本體存下來了**（網址刪完就失效，只存網址等於救不回來）",
   len(guard.media_of(payload)) == 1
   and Path(guard.media_of(payload)[0]).read_bytes() == b"IMGDATA")
row = guard.action_row(aid)
ck("紀錄查得到", row and row["verdict"] == guard.VIOLATION)

print("  ── 頻道留言與私訊的語氣 ──")
notice = guard.notice_text(v, user.id)
ck("頻道留言不重貼原文（不然等於幫忙傳播）", "多吞幾排" not in notice)
ck("有說明是哪一類", "展示手段" in notice)
ck("有給他申訴的路", "弄錯" in notice)
dm = guard.dm_text(v, "測試")
ck("**不用「違規」「警告」這種詞**",
   "違規" not in dm and "警告" not in dm and "處分" not in dm)
ck("有講怎麼改寫就能重發", "講你的感受就好" in dm)
ck("有附專線", "1925" in dm and "1995" in dm)

print("  ── 申訴 → 還原 → 學起來 ──")
guard.open_appeal(aid, user.id, "我是在說我撐過來了")
got = guard.appeal_of(aid)
ck("申訴記下來了", got and "撐過來" in got["reason"])
ck("學習清單一開始是空的", guard.allow_examples(G) == "")
guard.learn_allow(G, "想一次多吞幾排嗎", "管理員還原")
ck("**還原之後會學起來**（同一條規則不該擋他第二次）",
   "多吞幾排" in guard.allow_examples(G))

print("  ── 說不準 → 投票 ──")
vmsg = Msg(user, "有點想自殺，但我沒做", channel=Chan(700), guild=guild)
vmsg.id = 9002
vid = guard.open_vote(guild_id=G, message=vmsg,
                      verdict=guard.Verdict(result=guard.UNSURE, reason="看不準"))
ck("開得起來", vid > 0)
ck("同一則不會開兩張",
   guard.open_vote(guild_id=G, message=vmsg,
                   verdict=guard.Verdict(result=guard.UNSURE)) == vid)
guard.cast(vid, 11, "keep")
counts = guard.cast(vid, 12, "keep")
ck("票數算得出來", counts.get("keep") == 2)
counts = guard.cast(vid, 12, "remove")
ck("可以改票（不會變成兩票）",
   guard.tally(vid).get("keep") == 1 and guard.tally(vid).get("remove") == 1)
ck("投票中的撈得到（逾時用）", len(guard.stale_votes(hours=0)) == 1)
guard.close_vote(vid, guard.KEPT)
ck("結束後不再撈到", guard.stale_votes(hours=0) == [])

print("  ── 一筆處置綁好幾則訊息 ──")
aid2, payload2 = asyncio.run(guard.take_down(
    None, Msg(user, "有沒有人要一起自殺", channel=Chan(700), guild=guild), v))
guard.set_notice_message(aid2, 5001)       # 原頻道那則通知
guard.set_staff_message(aid2, 5002)        # 管理頻道第一張卡
guard.link_message(aid2, 5003, "appeal_card")   # 他申訴之後補的那張
for mid, who in ((5001, "頻道通知"), (5002, "管理卡"), (5003, "申訴後那張")):
    row = guard.action_by_message(mid)
    ck(f"{who}上的按鈕查得回紀錄", row is not None and row["id"] == aid2)
ck("沒綁過的訊息查不到", guard.action_by_message(9999) is None)
ck("綁了三則", len(guard.linked_messages(aid2)) == 3)

print("  ── 還原要連圖片一起回去 ──")
class RChan(Chan):
    def __init__(self, cid):
        super().__init__(cid); self.files = None
    async def send(self, content=None, files=None, **kw):
        self.sent.append(content); self.files = files
class RBot:
    def __init__(self, ch): self.ch = ch
    def get_channel(self, cid): return self.ch
rch = RChan(700)
msg3 = Msg(user, "我撐過來了", atts=[Att("proof.png", b"PNGDATA")],
           channel=Chan(700), guild=guild)
msg3.id = 9003
aid3, p3 = asyncio.run(guard.take_down(None, msg3, v))
out = asyncio.run(guard.restore(RBot(rch), aid3, by=7))
ck("放回去了", "放回原頻道" in out, f"｜{out}")
ck("**圖片一起重貼**", rch.files and len(rch.files) == 1)
ck("內容有回去", any("我撐過來了" in str(x) for x in rch.sent))
ck("標記成已還原", (guard.action_row(aid3) or {}).get("undone_at"))
ck("**學起來不再擋類似的**", "我撐過來了" in guard.allow_examples(G))
ck("重複還原會擋下", "已經放回去" in asyncio.run(guard.restore(RBot(rch), aid3, by=7)))
ck("還原後把備份檔清掉（那是別人的東西）",
   guard.media_of(p3) == [])

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
