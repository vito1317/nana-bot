"""多伺服器設定：預設 = 目前狀態；改了只影響自己那一個伺服器。"""
import sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config, review                # noqa: E402
import guild_config as g             # noqa: E402

g._DB_PATH = Path(tempfile.mkdtemp()) / "t_gcfg.db"
g._cache.clear(); g._loaded = False

A, B = 111, 222      # 兩個伺服器
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

print("  ── 預設就是目前的狀態 ──")
ck("沒設過 → 拿全域預設", g.get(A, "ALERT_CHANNEL_ID") == config.ALERT_CHANNEL_ID)
ck("角色提示詞 = 現在跑的那份",
   "核心特質" in g.system_prompt(A) and "1925" in g.system_prompt(A))
ck("審核提示詞 = 現在跑的那份", g.review_prompt(A) == review.REVIEW_PROMPT)
ck("表單欄位 = 現在的那組", g.form_fields(A) == review.FORM_FIELDS)
ck("客服單開關沿用全域", g.get(A, "TICKET_ENABLED") == config.TICKET_ENABLED)

print("  ── 改了只影響自己 ──")
g.set(A, "ALERT_CHANNEL_ID", 999, by=1)
ck("A 改了 → A 生效", g.get(A, "ALERT_CHANNEL_ID") == 999)
ck("A 改了 → B 不受影響", g.get(B, "ALERT_CHANNEL_ID") == config.ALERT_CHANNEL_ID)
ck("is_set 分得出「設過」和「沒設過」",
   g.is_set(A, "ALERT_CHANNEL_ID") and not g.is_set(B, "ALERT_CHANNEL_ID"))

g.set(A, "PERSONA_PROMPT", "你是阿宅助手，只講電玩。", by=1)
pa, pb = g.system_prompt(A), g.system_prompt(B)
ck("A 的角色換掉了", "阿宅助手" in pa and "核心特質" not in pa)
ck("B 還是原本的奈奈", "核心特質" in pb and "阿宅助手" not in pb)
ck("**安全底線改不掉**（自訂後仍接上）", "1925" in pa and "不做診斷" in pa)
ck("訊息格式規則也還在", "[暱稱] 說：" in pa)

g.set(A, "REVIEW_RULES", "1. 只要說得出自己是誰就 approve。", by=1)
ra = g.review_prompt(A)
ck("A 的審核規則換掉了", "只要說得出自己是誰" in ra and "病友互助" not in ra)
ck("**JSON 格式改不掉**（自訂後仍接上）", '"decision"' in ra and "risk_level" in ra)
fu = g.followup_prompt(A, form_content="表單", conversation="對話")
ck("追問用的是同一份規則", "只要說得出自己是誰" in fu and '"decision"' in fu)
ck("追問帶得到表單與對話", "表單" in fu and "對話" in fu)

g.set(A, "REVIEW_FORM_FIELDS", ["暱稱", "從哪來", "想做什麼"], by=1)
ck("A 的表單欄位換掉了", g.form_fields(A) == ["暱稱", "從哪來", "想做什麼"])
ck("B 的表單欄位不變", g.form_fields(B) == review.FORM_FIELDS)
ck("A 認得出自己的表單",
   review.detect_form("暱稱：小明\n從哪來：台北\n想做什麼：聊天", A))
ck("A 不會把 B 的表單誤認",
   not review.detect_form("我叫：小明\n我從這裡來：台北\n我最近狀況如何：還好", A))
ck("B 認得出自己的表單",
   review.detect_form("我叫：小明\n我從這裡來：台北\n我最近狀況如何：還好", B))
parsed = review.parse_form("暱稱：小明\n從哪來：台北\n想做什麼：聊天", A)
ck("解析用的也是自訂欄位", parsed.get("暱稱") == "小明", f"｜{parsed}")

print("  ── 重設 ──")
g.clear(A, "PERSONA_PROMPT")
ck("重設後回到預設", "核心特質" in g.system_prompt(A))

print("  ── 白名單 ──")
ck("名單空的時候一律放行（升級當下不能把她踢出去）", g.is_allowed(A) and g.is_allowed(B))
g.allow_guild(A)
ck("有名單之後嚴格比對", g.is_allowed(A) and not g.is_allowed(B))
ck("私訊不受白名單影響", g.is_allowed(None))
g.disallow_guild(A)
ck("移除後名單變空 → 回到放行", g.is_allowed(B))

print("  ── 重新載入（模擬重啟）──")
g.set(B, "TICKET_THREAD_MODE", "always", by=1)
g._cache.clear(); g._loaded = False
ck("設定活得過重啟", g.get(B, "TICKET_THREAD_MODE") == "always")
ck("重啟後 A 仍是自己的值", g.get(A, "ALERT_CHANNEL_ID") == 999)

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
