"""進度清單的顯示（比照 ntnu-gdg 的 AgentTodoList）與計畫的收斂規則。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config, browser          # noqa: E402

ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

# render_todo 住在 main.py 裡，而 import main 會連上 Discord ——
# 只把那一段原始碼挖出來執行，測試才不需要一個真的 bot。
src = (ROOT / "main.py").read_text()
ns: dict = {}
exec(src[src.index("def render_todo("):src.index("class BrowseProgress")], ns)
render_todo = ns["render_todo"]

ITEMS = ["打開訂票頁", "填起訖站和日期", "挑車次", "送出並確認"]

print("  ── 進行中 ──")
out = render_todo(ITEMS, 2)
print("\n".join("      " + l for l in out.split("\n")))
ck("標題是進行中", out.startswith("**進行中…**"))
ck("計數是「已完成/總數」", "`1/4`" in out)
ck("做完的打勾並刪節", out.count("✅") == 1 and "~~打開訂票頁~~" in out)
ck("正在做的是轉圈", "🔄 填起訖站和日期" in out)
ck("還沒做的是空圈", out.count("⚪") == 2)

print("  ── 做完 ──")
done = render_todo(ITEMS, 4, done=True)
ck("標題是完成", done.startswith("**完成**"))
ck("全部打勾", done.count("✅") == 4 and "`4/4`" in done)
ck("沒有轉圈或空圈", "🔄" not in done and "⚪" not in done)

print("  ── 中止 ──")
fail = render_todo(ITEMS, 3, done=True, failed=True)
ck("標題是已中止", fail.startswith("**已中止**"))
ck("做到的留勾", fail.count("✅") == 2, f"｜{fail.count('✅')}")
ck("沒做到的標叉", fail.count("✖") == 2)
ck("計數只算真的做完的", "`2/4`" in fail)

print("  ── 邊界 ──")
ck("沒有清單就不顯示（不佔版面）", render_todo([], 0) == "")
ck("超出範圍的 at 不會爆", render_todo(ITEMS, 99).count("✅") == 3)
ck("at=0（還沒開始）不會誤標完成", render_todo(ITEMS, 0).count("✅") == 0)

print("  ── 模型回的 plan 怎麼收 ──")
class S:
    plan: list = []
    plan_at = 0
    _absorb_plan = browser.Session._absorb_plan

s = S()
s._absorb_plan({"plan": ["A", "B", "C"], "plan_at": 1})
ck("第一次給清單就收下", s.plan == ["A", "B", "C"] and s.plan_at == 1)
s._absorb_plan({"plan_at": 3})
ck("只給 plan_at 也會前進", s.plan_at == 3)
s._absorb_plan({"plan_at": 1})
ck("**不准倒退**（進度條往回跳看起來就像壞了）", s.plan_at == 3)
s._absorb_plan({"plan_at": 99})
ck("超出清單長度會夾住", s.plan_at == 3)
s._absorb_plan({"plan": "亂給的字串"})
ck("清單型別不對就不理", s.plan == ["A", "B", "C"])
s._absorb_plan({"plan": ["  ", ""]})
ck("整份空白也不理", s.plan == ["A", "B", "C"])
s._absorb_plan({"plan_at": "不是數字"})
ck("plan_at 不是數字不會爆", s.plan_at == 3)
s._absorb_plan({"plan": ["新一", "新二"]})
ck("中途換計畫會整份換掉", s.plan == ["新一", "新二"])
ck("換掉後進度夾回新長度", s.plan_at == 2)
s._absorb_plan({"plan": [f"第{i}項" for i in range(20)]})
ck(f"最多留 {config.BROWSER_PLAN_MAX_ITEMS} 項",
   len(s.plan) == config.BROWSER_PLAN_MAX_ITEMS)
s2 = S(); s2.plan = []; s2.plan_at = 0
s2._absorb_plan({"plan_at": 2})
ck("沒有清單時 plan_at 不生效", s2.plan_at == 0)

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
