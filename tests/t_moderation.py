"""警告與舉發：門檻自動執行、紅線、三方說法的收集。"""
import asyncio, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                          # noqa: E402
import guild_config as g               # noqa: E402
import moderation as m                 # noqa: E402

tmp = Path(tempfile.mkdtemp())
m._DB_PATH = tmp / "mod.db"
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False

G = 111
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

class Perms:
    def __init__(self, **kw):
        self.administrator = kw.get("administrator", False)
        self.manage_guild = kw.get("manage_guild", False)
        self.manage_messages = kw.get("manage_messages", False)
        self.moderate_members = kw.get("moderate_members", True)
        self.kick_members = kw.get("kick_members", True)
        self.ban_members = kw.get("ban_members", True)
class Role:
    def __init__(self, pos): self.position = pos
    def __ge__(self, o): return self.position >= o.position
class Member:
    def __init__(self, uid, name="某人", pos=1, staff=False, bot=False):
        self.id = uid; self.display_name = name; self.bot = bot
        self.top_role = Role(pos)
        self.guild_permissions = Perms(manage_messages=staff)
        self.acted = []
    async def timeout_for(self, until, reason=""): self.acted.append(("timeout", until))
    async def kick(self, reason=""): self.acted.append(("kick", None))
    async def ban(self, reason="", delete_message_days=0): self.acted.append(("ban", None))
class Guild:
    id = G
    def __init__(self, me): self.me = me; self.name = "測試伺服器"
    def get_member(self, uid): return None

me = Member(1, "奈奈", pos=9)
me.guild_permissions = Perms()
guild = Guild(me)

print("  ── 警告點數 ──")
w1 = m.warn(guild_id=G, user_id=50, user_name="阿明", reason="辱罵", points=1)
ck("記一次警告", m.points_of(G, 50) == 1)
m.warn(guild_id=G, user_id=50, user_name="阿明", reason="又來", points=2)
ck("點數會累加", m.points_of(G, 50) == 3)
m.revoke(w1.id, staff_id=9)
ck("撤銷會把點數退回去", m.points_of(G, 50) == 2)

print("  ── 門檻自動執行 ──")
ck("預設階梯有三階", len(m.ladder(G)) == 3, f"｜{m.ladder(G)}")
target = Member(50, "阿明")
out = asyncio.run(m.enforce(guild, target, points=2))
ck("沒踩到門檻就不動手", not out.done and out.why == "還沒踩到門檻")
out = asyncio.run(m.enforce(guild, target, points=3))
ck("剛好 3 點 → 自動禁言", out.done and out.action == m.ACT_TIMEOUT)
ck("禁言時長照設定", out.minutes == 60 and target.acted[-1][0] == "timeout")
out = asyncio.run(m.enforce(guild, target, points=4))
ck("**超過但沒剛好踩到就不重複罰**", not out.done, f"｜{out.why}")
out = asyncio.run(m.enforce(guild, target, points=8))
ck("8 點 → 踢出", out.done and out.action == m.ACT_KICK)

print("  ── 自訂階梯 ──")
g.set(G, "MOD_LADDER", [{"points": 2, "action": "ban", "minutes": 0}])
out = asyncio.run(m.enforce(guild, Member(51, "阿華"), points=2))
ck("換成自訂的就照自訂的跑", out.done and out.action == m.ACT_BAN)
ck("別的伺服器不受影響", len(m.ladder(999)) == 3)
g.set(G, "MOD_LADDER", [])

print("  ── 紅線 ──")
ck("管理員碰不到",
   not m.may_punish(Member(60, "管理員", staff=True), me, m.ACT_TIMEOUT).allowed)
ck("身分組比她高的碰不到",
   not m.may_punish(Member(61, "老大", pos=99), me, m.ACT_TIMEOUT).allowed)
ck("機器人不罰", not m.may_punish(Member(62, "bot", bot=True), me, m.ACT_TIMEOUT).allowed)
ck("找不到人就不罰", not m.may_punish(None, me, m.ACT_TIMEOUT).allowed)
no_perm = Member(1, "奈奈", pos=9)
no_perm.guild_permissions = Perms(moderate_members=False)
ck("沒有禁言權限就不做",
   not m.may_punish(Member(63), no_perm, m.ACT_TIMEOUT).allowed)
blocked = asyncio.run(m.enforce(guild, Member(64, "老大", pos=99), points=3))
ck("紅線擋下時不會真的動手", not blocked.done and "身分組" in blocked.why)

print("  ── 舉發流程 ──")
case, why = m.open_case(guild_id=G, reporter_id=70, reporter_name="小美",
                        target_id=50, target_name="阿明", subject="他一直嗆我")
ck("開得起來", case is not None and case.status == m.ASKING)
dup, why = m.open_case(guild_id=G, reporter_id=70, reporter_name="小美",
                       target_id=50, target_name="阿明", subject="再來一次")
ck("一小時內重複舉發同一個人 → 擋", dup is None and "已經舉發過" in why)
self_case, why = m.open_case(guild_id=G, reporter_id=70, reporter_name="小美",
                             target_id=70, target_name="小美", subject="x")
ck("不能舉發自己", self_case is None)

m.note_ask(case.id, m.ACCUSED, 50, "阿明")
m.note_ask(case.id, m.WITNESS, 80, "路人")
fresh = m.get_case(case.id)
ck("問過的人都記下來了", len(fresh.asks) == 2)
ck("還沒收齊", not m.all_answered(fresh))
ck("被問的人找得到自己那件", m.pending_answer_for(50) is not None)
ck("沒被問的人沒有待回覆", m.pending_answer_for(999) is None)

ck("收下說法", m.record_answer(case.id, 50, "我那天心情不好，講得太重了"))
ck("同一個人不會重複記", not m.record_answer(case.id, 50, "再講一次"))
m.note_ask(case.id, m.WITNESS, 81, "關私訊的人", failed="他關閉了私訊")
fresh = m.get_case(case.id)
ck("寄不出去的不會一直等", not m.all_answered(fresh))
m.record_answer(case.id, 80, "我有看到，他先罵人的")
ck("收齊了", m.all_answered(m.get_case(case.id)))

card = m.case_embed(m.get_case(case.id))
names = [f.name for f in card.fields]
values = " ".join(str(f.value) for f in card.fields)
ck("卡片上三方說法都在", "我那天心情不好" in values and "他先罵人的" in values)
ck("**問不到的人也寫出來**（不能讓人以為還在等）", "他關閉了私訊" in values)
ck("卡片顯示對方目前點數", any("警告" in n for n in names))

print("  ── 問話的措辭 ──")
text = m.ask_text(m.get_case(case.id), m.ACCUSED)
ck("有講還沒有任何處置", "還沒有任何處置" in text)
ck("有講可以不回答", "不回答" in text)
wit = m.ask_text(m.get_case(case.id), m.WITNESS)
ck("證人那份不會把說法轉給當事人", "不會轉給當事人" in wit)

m.set_status(case.id, m.UPHELD, verdict="成立")
ck("結案後就不是進行中", not m.get_case(case.id).open)
ck("結案後不再收說法", m.pending_answer_for(81) is None)

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
