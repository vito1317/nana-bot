"""主動關心的開關：伺服器一層、使用者一層，兩層都要能擋。"""
import sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import guild_config as g           # noqa: E402

g._DB_PATH = Path(tempfile.mkdtemp()) / "gcfg.db"
g._cache.clear(); g._loaded = False

A, B = 111, 222
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

print("  ── 伺服器層 ──")
ck("預設沿用全域（目前是開的）",
   g.get(A, "AUTO_CHECKIN_ENABLED") == config.AUTO_CHECKIN_ENABLED)
g.set(A, "AUTO_CHECKIN_ENABLED", False)
ck("A 關掉了", not g.get(A, "AUTO_CHECKIN_ENABLED"))
ck("**B 不受影響**", g.get(B, "AUTO_CHECKIN_ENABLED"))
ck("私訊（沒有伺服器）沿用全域", g.get(None, "AUTO_CHECKIN_ENABLED"))

print("  ── 兩道閘門都要看 ──")
src = (ROOT / "main.py").read_text()
sched = src[src.index("async def schedule_auto_checkin"):
            src.index("async def handle_message") if "async def handle_message" in src
            else src.index("async def schedule_auto_checkin") + 2000]
ck("排程時看伺服器設定",
   'gconf.get(guild_id, "AUTO_CHECKIN_ENABLED")' in sched)
ck("**投遞時再看一次**（排的時候是開的，中間可能被關掉）",
   'gconf.get(_gid, "AUTO_CHECKIN_ENABLED")' in src)
ck("排程時帶得到是哪個伺服器",
   'guild_id=getattr(message.guild, "id", None)' in src)

print("  ── 使用者層 ──")
ck("有 /checkin off", 'name="off"' in src and "set_auto_checkin(ctx.author.id, False)" in src)
ck("有 /checkin on", "set_auto_checkin(ctx.author.id, True)" in src)
ck("關掉時**連已經排好的一起取消**（不然下次還是會被打擾）",
   "reminders.cancel(ctx.author.id, r.id)" in src)
ck("有管理員用的 /settings checkin",
   'name="checkin", description="這個伺服器要不要讓奈奈主動關心' in src)
ck("關掉的說明有講「傳訊息給她一樣會回」", "一樣會回" in src)

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
