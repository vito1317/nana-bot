"""用講的改設定：對得到旋鈕、型別擋得住、編出來的 key 進不來。

這個模組讓一句話可以改掉整個伺服器的行為，所以測的重點是**擋下來的那些**：
模型回一個不存在的設定、回一個不在範圍內的值、指到一個不存在的頻道。
"""
import json, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import guild_config as g           # noqa: E402
import settings_nl as s            # noqa: E402

tmp = Path(tempfile.mkdtemp())
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False

G = 555
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")


class FakeLookup(s.Lookup):
    """假的伺服器：只有這幾個頻道和身分組存在。"""
    CH = {"大廳": 1, "閒聊": 2, "公告": 3, "管理員": 4, "管理員備用": 5}
    RO = {"成員": 10, "未審核": 11}

    def channel(self, raw):
        want = str(raw).strip().lstrip("#")
        if want in self.CH:
            return self.CH[want], ""
        near = [k for k in self.CH if want and want in k]
        if len(near) == 1:
            return self.CH[near[0]], ""
        if len(near) > 1:
            return None, "有好幾個對得上：" + "、".join(near)
        return None, f"找不到「{want}」"

    def role(self, raw):
        want = str(raw).strip().lstrip("@")
        return (self.RO[want], "") if want in self.RO else (None, "找不到")

L = FakeLookup()
def plan1(key, value):
    return s.plan(s.Intent(changes=[{"key": key, "value": value}]), G, L)[0]


print("  ── 前置過濾（不花模型的那一關）──")
for t in ("把自動科普關掉", "匯報改到晚上十一點", "每天十點匯報到 <#1>",
          "警告門檻改成 5 點", "幫我開啟客服單功能"):
    ck(f"認得出在調設定：{t}", s.looks_like(t))
for t in ("今天天氣真好", "我把窗戶關掉了", "奈奈你在嗎", "這部電影好看嗎",
          "我十點要出門"):
    ck(f"不誤判：{t}", not s.looks_like(t))


print("  ── 旋鈕是白名單 ──")
ks = s.knobs()
ck("旋鈕數量合理（SCHEMA + 全域）", len(ks) > 30)
ck("**編出來的 key 進不來**",
   s.read_intent(json.dumps(
       {"changes": [{"key": "DISCORD_TOKEN", "value": "x"}]})).changes == [])
ck("Token / 模型位址這種東西本來就不在清單裡",
   not any(k in ks for k in ("DISCORD_TOKEN", "LM_STUDIO_BASE_URL",
                             "OWNER_ID", "GEMMA4_BASE_URL")))
ck("**角色設定不開放用講的改**（整份文件，走 /prompt edit）",
   "PERSONA_PROMPT" not in ks and "REVIEW_RULES" not in ks)
ck("一次最多改幾個有上限",
   len(s.read_intent(json.dumps({"changes": [
       {"key": "CHIME_ENABLED", "value": "關"}] * 20})).changes)
   <= config.SETTINGS_NL_MAX_CHANGES)
ck("壞掉的 JSON 不會炸", s.read_intent("不是 json").none)
ck("空的不會炸", s.read_intent("").none and s.read_intent(None).none)
ck("ask 讀得出來", s.read_intent('{"changes":[],"ask":"要改到哪個頻道？"}').ask)


print("  ── 開關 ──")
g._cache.clear()
c = plan1("CHIME_ENABLED", "關")
ck("關得掉", c.ok and c.value is False)
ck("卡片上寫得出從什麼改成什麼", c.before == "開" and c.after == "關")
ck("聽不出開關就不寫", not plan1("CHIME_ENABLED", "藍色").ok)
g.set(G, "CHIME_ENABLED", False)
ck("**本來就是這樣就不要改**（免得發一張沒意義的確認卡）",
   plan1("CHIME_ENABLED", "關").error == "本來就是這樣了")


print("  ── 頻道 ──")
c = plan1("DIGEST_CHANNEL_ID", "大廳")
ck("名字對得到", c.ok and c.value == 1)
ck("帶 # 也可以", plan1("DIGEST_CHANNEL_ID", "#閒聊").value == 2)
ck("**找不到就不寫**", not plan1("DIGEST_CHANNEL_ID", "不存在的頻道").ok)
c = plan1("DIGEST_CHANNEL_ID", "管理員")
ck("有歧義時問清楚、不要猜", c.ok or "有好幾個" in c.error)
ck("清空講得通", plan1("ALERT_CHANNEL_ID", "清空").value == 0)
c = plan1("DIGEST_SOURCE_CHANNELS", "大廳、閒聊")
ck("一次指定好幾個", c.ok and c.value == [1, 2])
ck("裡面有一個找不到 → 整筆退回（不要只設一半）",
   not plan1("DIGEST_SOURCE_CHANNELS", "大廳、亂打的").ok)


print("  ── 用純文字講頻道名（不用真的打 # ）──")
class Ch:
    def __init__(self, n, i): self.name, self.id = n, i
REAL = [Ch("💬︱閒聊", 1), Ch("📢︱公告", 2), Ch("🏠 大 廳", 3),
        Ch("general-chat", 4), Ch("公告存檔", 5), Ch("ticket-工單", 6),
        Ch("【重要】規則", 7), Ch("・ 心情樹洞 ・", 8), Ch("閒聊-2", 9)]
def pick(q):
    cid, err = s.pick(q, REAL, "#")
    return (next((c.name for c in REAL if c.id == cid), None), err)

ck("純文字就對得到（名字上有表情符號和分隔線）", pick("閒聊")[0] == "💬︱閒聊")
ck("多打「頻道」兩個字也認", pick("閒聊頻道")[0] == "💬︱閒聊")
ck("打 # 也認", pick("#閒聊")[0] == "💬︱閒聊")
ck("名字中間有空格也對得到", pick("大廳")[0] == "🏠 大 廳")
ck("【】裝飾洗得掉", pick("規則")[0] == "【重要】規則")
ck("・ 分隔也洗得掉", pick("心情樹洞")[0] == "・ 心情樹洞 ・")
ck("只講一部分也行", pick("樹洞")[0] == "・ 心情樹洞 ・")
ck("英文不分大小寫", pick("GENERAL")[0] == "general-chat")
ck("**完全一樣的優先**（「公告」不會被「公告存檔」搶走）",
   pick("公告")[0] == "📢︱公告")
ck("「閒聊」不會被「閒聊-2」弄成有歧義", pick("閒聊")[0] == "💬︱閒聊")
ck("真的有歧義時**回去問，不要猜**",
   pick("ticket")[0] is not None and pick("聊")[0] is None)
ck("有歧義時把候選列出來", "哪一個" in pick("聊")[1])
ck("頻道提及也認", pick("<#2>")[0] == "📢︱公告")
ck("找不到就說找不到", pick("不存在的頻道")[0] is None)
ck("空的不會炸", s.pick("", REAL, "#")[0] is None)
ck("U+FE31 那個直式分隔線有洗掉（不是鍵盤上的｜）",
   s.norm_label("📢︱公告") == "公告")


print("  ── 身分組 ──")
ck("名字對得到", plan1("REVIEW_ADD_ROLE_ID", "成員").value == 10)
ck("找不到就不寫", not plan1("REVIEW_ADD_ROLE_ID", "路人").ok)


print("  ── 數字、百分比 ──")
ck("數字寫得進去", plan1("MOD_WARN_EXPIRE_DAYS", "90").value == 90)
ck("句子裡的數字也抓得到", plan1("MOD_WARN_EXPIRE_DAYS", "90 天").value == 90)
ck("**超出範圍就不寫**", not plan1("MOD_WARN_EXPIRE_DAYS", "99999").ok)
ck("不是數字就不寫", not plan1("MOD_WARN_EXPIRE_DAYS", "很久").ok)
ck("50% → 0.5", plan1("REACTION_PROBABILITY", "50").value == 0.5)
ck("0.5 也是 0.5", plan1("REACTION_PROBABILITY", "0.5").value == 0.5)
ck("門檻有上下限", not plan1("EMOTION_THRESHOLD", "99").ok)


print("  ── 時間、星期 ──")
ck("22:00", plan1("DIGEST_TIME", "22:00").value == "22:00")
ck("晚上十點 → 22:00", plan1("DIGEST_TIME", "晚上十點").value == "22:00")
ck("十點半 → 10:30", plan1("DIGEST_TIME", "十點半").value == "10:30")
ck("**看不懂就不寫**", not plan1("DIGEST_TIME", "晚一點").ok)
ck("不合法的時間不寫", not plan1("DIGEST_TIME", "99:99").ok)
ck("星期日 → 6", plan1("DIGEST_WEEKLY_DAY", "星期日").value == 6)
ck("不發 → -1", plan1("DIGEST_WEEKLY_DAY", "不發").value == -1)
ck("超出範圍不寫", not plan1("DIGEST_WEEKLY_DAY", "9").ok)


print("  ── 選項 ──")
c = plan1("TICKET_THREAD_MODE", "always")
ck("清單裡的選項可以", c.ok and c.value == "always")
ck("**不在清單裡就不寫**", not plan1("TICKET_THREAD_MODE", "隨便").ok)


print("  ── 警告門檻 ──")
c = plan1("MOD_LADDER", [{"points": 5, "action": "timeout", "minutes": 1440}])
ck("結構對就收", c.ok and c.value[0]["points"] == 5)
ck("點數由小到大排好",
   plan1("MOD_LADDER", [{"points": 8, "action": "kick"},
                        {"points": 3, "action": "timeout", "minutes": 60}]
         ).value[0]["points"] == 3)
ck("**沒聽過的處置不寫**",
   not plan1("MOD_LADDER", [{"points": 5, "action": "刪號"}]).ok)
ck("禁言時間不合理不寫",
   not plan1("MOD_LADDER", [{"points": 5, "action": "timeout",
                             "minutes": 999999}]).ok)
ck("格式不對不寫", not plan1("MOD_LADDER", "五點禁言").ok)


print("  ── 全域開關要標出來 ──")
ck("全域的有警語", ks["REACTION_ENABLED"].warn
   and "全域" in ks["REACTION_ENABLED"].warn)
ck("伺服器自己的不會誤標成全域",
   not ks["CHIME_ENABLED"].warn)
ck("會自己動別人訊息的有特別提醒",
   "刪" in ks["TICKET_AI_CAN_DELETE"].warn
   and "禁言" in ks["TICKET_AI_CAN_TIMEOUT"].warn)


print("  ── 接上主程式了沒 ──")
main = (ROOT / "main.py").read_text()
ck("聊天的路上有接", "await handle_settings_talk(" in main)
ck("**權限在呼叫模型之前就檢查**",
   main.index("perms.administrator") < main.index("await settings_nl.read("))
ck("寫入之前一定有確認卡", "class SettingsConfirmView" in main
   and "settings_nl.apply" in main)
ck("確認按鈕只有本人按得動",
   "interaction.user.id != self.author_id" in main)
ck("確認卡會過期", "SETTINGS_NL_CONFIRM_TTL" in main)
ck("非管理員不另外打模型（搭聊天那次的便車）",
   "settings_note" in main and "not is_admin_full" in main)
snl = (ROOT / "settings_nl.py").read_text()
ck("**判斷只打一次模型**", snl.count("await llm_client.") == 1)
ck("每一筆都記得下來是誰改的", "by=by" in snl and "logger.info" in snl)

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
