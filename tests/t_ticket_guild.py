"""客服單的每一道硬規則都要看「訊息所在的那個伺服器」的設定。"""
import asyncio, datetime, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import tickets                        # noqa: E402
import guild_config as g              # noqa: E402

tmp = Path(tempfile.mkdtemp())
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False
tickets._DB_PATH = tmp / "tickets.db"

A, B = 111, 222
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

class Perms:
    manage_messages = False; manage_guild = False
    moderate_members = True; administrator = False
class BotPerms:
    manage_messages = True; manage_guild = False
    moderate_members = True; administrator = False
class Role:
    """身分組要能互相比較（禁言的規則會比高低）"""
    def __init__(self, pos=1): self.position = pos
    def __ge__(self, other): return self.position >= other.position
    def __lt__(self, other): return self.position < other.position
class Member:
    _next = [20]
    def __init__(self, gid):
        self._next[0] += 1
        self.id = self._next[0]
        self.guild = type("G", (), {"id": gid, "me": None})()
        self.guild_permissions = Perms(); self.top_role = Role(1)
        self.communication_disabled_until = None
        self.timed_out = False
        self.display_name = "某人"
class Ch:
    def __init__(self, cid): self.id = cid
    def permissions_for(self, who): return BotPerms()
class Msg:
    def __init__(self, gid, cid, author):
        self.id = 9; self.channel = Ch(cid); self.author = author
        self.created_at = datetime.datetime.now(datetime.UTC)
        self.guild = type("G", (), {"id": gid, "get_member": lambda s, u: author})()

me = type("Me", (), {"id": 1, "guild_permissions": BotPerms(), "top_role": Role(9)})()
reporter = Member(A); reporter.id = 1        # 開單的人 ≠ 被檢舉的人
msgA = Msg(A, 700, Member(A))
msgB = Msg(B, 800, Member(B))

t = tickets.create(user_id=1, user_name="我", subject="有人罵我",
                   guild_id=A, channel_id=700)

print("  ── 刪訊息的開關按伺服器 ──")
g.set(A, "TICKET_AI_CAN_DELETE", False)
g.set(B, "TICKET_AI_CAN_DELETE", True)
ck("A 關掉 → A 不能刪", not tickets.may_delete(t, msgA, reporter, me).allowed)
ck("B 開著 → B 的判斷不被 A 影響",
   "關閉了" not in tickets.may_delete(t, msgB, reporter, me).reason)
g.set(A, "TICKET_AI_CAN_DELETE", True)

print("  ── 受保護頻道按伺服器 ──")
g.set(A, "TICKET_PROTECTED_CHANNELS", [700])
vA = tickets.may_delete(t, msgA, reporter, me)
vB = tickets.may_delete(t, msgB, reporter, me)
ck("A 的 700 是保護頻道", not vA.allowed and "保護" in vA.reason, f"｜{vA.reason}")
ck("B 的 800 不受 A 的名單影響", "保護" not in vB.reason)

print("  ── 禁言開關按伺服器 ──")
g.set(A, "TICKET_AI_CAN_TIMEOUT", False)
g.set(B, "TICKET_AI_CAN_TIMEOUT", True)
ck("A 關掉 → 不能禁言", not tickets.may_timeout(t, Member(A), me).allowed)
ck("B 開著 → 沒被那條擋下",
   "關閉了" not in tickets.may_timeout(t, Member(B), me).reason)

print("  ── 討論串模式按伺服器 ──")
class Out:
    deleted = False; blocked_reason = ""
    decision = type("D", (), {"action": tickets.ACT_REPLY})()
g.set(A, "TICKET_THREAD_MODE", "off")
g.set(B, "TICKET_THREAD_MODE", "always")
tB = tickets.create(user_id=1, user_name="我", subject="x", guild_id=B, channel_id=800)
ck("A 設 off → 不開串", not tickets.wants_thread(t, Out()))
ck("B 設 always → 照開", tickets.wants_thread(tB, Out()))

print("  ── 管理頻道按伺服器 ──")
g.set(A, "TICKET_STAFF_CHANNEL_ID", 1001)
g.set(B, "TICKET_STAFF_CHANNEL_ID", 2002)
seen = []
class Bot:
    user = type("U", (), {"id": 1})()
    def get_channel(self, cid): seen.append(cid); return None
asyncio.run(tickets.notify_staff(Bot(), t, Out()))
asyncio.run(tickets.notify_staff(Bot(), tB, Out()))
ck("A 的單找 A 的頻道、B 的單找 B 的", seen == [1001, 2002], f"｜{seen}")

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
