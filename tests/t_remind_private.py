"""提醒預設私訊：吃藥提醒不該廣播給一千個人看。

最重要的兩件事：
  • 既有的提醒**自動**轉成私訊（當事人不知道有這個選項，不能等他來改）
  • 私訊送不出去時，內容**絕對不會**掉到頻道裡
"""
import sqlite3, sys, tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import reminders                   # noqa: E402

ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

tmp = Path(tempfile.mkdtemp())
later = datetime.now() + timedelta(hours=3)


print("  ── 預設私訊，只有明講給一群人才公開 ──")
PRIVATE = ["吃藥", "記得吃藥", "去領藥", "回診", "量血壓", "打胰島素",
           "諮商", "倒垃圾", "繳房租", "交報告", "買牛奶"]
for t in PRIVATE:
    ck(f"私訊：{t}", reminders.should_be_private(t))
SHARED = ["提醒大家交報告", "我們十點開會", "各位記得簽到", "全體集合",
          "揪團吃飯", "everyone 記得更新"]
for t in SHARED:
    ck(f"貼頻道：{t}", not reminders.should_be_private(t))
ck("**空的也算私訊**（不確定一律私訊）", reminders.should_be_private(""))
ck("None 不會炸", reminders.should_be_private(None))


print("  ── 新建的提醒 ──")
st = reminders.ReminderStore(str(tmp / "a.db"))
rid, err = st.add(1, "阿明", 99, "吃藥", later, "daily")
ck("建得起來", rid and not err)
ck("吃藥 → 私訊", st.list_for(1)[0].private is True)
rid2, _ = st.add(1, "阿明", 99, "提醒大家開會", later, "none")
ck("提醒大家 → 貼頻道",
   [r for r in st.list_for(1) if r.id == rid2][0].private is False)
rid3, _ = st.add(1, "阿明", 99, "吃藥", later, "none", private=False)
ck("**他明講要公開就公開**（規則讓得過人的意思）",
   [r for r in st.list_for(1) if r.id == rid3][0].private is False)


print("  ── 改投遞方式 ──")
ck("改得動", st.set_private(1, rid, False))
ck("真的改了", [r for r in st.list_for(1) if r.id == rid][0].private is False)
ck("改得回來", st.set_private(1, rid, True)
   and [r for r in st.list_for(1) if r.id == rid][0].private is True)
ck("**別人改不動我的提醒**", not st.set_private(999, rid, False))
ck("不存在的改不動", not st.set_private(1, 99999, False))


print("  ── 舊資料庫會自動轉成私訊（這是重點）──")
old_db = tmp / "old.db"
c = sqlite3.connect(old_db)
c.execute("""CREATE TABLE reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL, user_name TEXT, text TEXT NOT NULL,
    due_at TEXT NOT NULL, repeat TEXT DEFAULT 'none', created_at TEXT,
    done INTEGER DEFAULT 0, fired_count INTEGER DEFAULT 0)""")
when = later.strftime(reminders.FMT)
for uid, text in ((11, "吃藥"), (12, "吃藥"), (13, "吃早上的藥"),
                  (14, "記得吃藥"), (15, "提醒大家週會")):
    c.execute("INSERT INTO reminders (user_id,channel_id,text,due_at,repeat)"
              " VALUES (?,?,?,?,'daily')", (uid, 99, text, when))
c.commit(); c.close()

st2 = reminders.ReminderStore(str(old_db))
got = {u: st2.list_for(u)[0].private for u in (11, 12, 13, 14, 15)}
ck("**四則吃藥提醒全部自動變成私訊，當事人什麼都不用做**",
   all(got[u] for u in (11, 12, 13, 14)))
ck("本來就是給大家看的維持公開", got[15] is False)
ck("升級不會弄丟提醒", len([r for u in (11,12,13,14,15) for r in st2.list_for(u)]) == 5)
ck("再開一次不會重跑遷移",
   reminders.ReminderStore(str(old_db)).list_for(11)[0].private is True)


print("  ── 投遞 ──")
main = (ROOT / "main.py").read_text()
deliver = main[main.index("async def _deliver_reminder"):]
deliver = deliver[:deliver.index("@tasks.loop(seconds=config.REMINDER_CHECK_SECONDS)")]
ck("私訊的走 DM", "create_dm()" in deliver)
ck("**私訊失敗時頻道那句不含提醒內容**",
   "rem.text" not in deliver.split("私訊送不出去")[1])
ck("私訊失敗有節流（不然每天在頻道提示一次）",
   "REMINDER_DM_NOTICE_COOLDOWN_H" in deliver)
ck("公開的照舊貼頻道", "channel.send(body)" in deliver)
ck("送成功就把失敗紀錄清掉（下次再壞才會再提示）",
   "_dm_notice_at.pop" in deliver)

print("  ── 接上去了沒 ──")
ag = (ROOT / "agent.py").read_text()
ck("有「只改投遞方式」的工具", '"remind_where"' in ag)
ck("建提醒時會講到時候私訊還是貼頻道", "不會貼在頻道" in ag)
ck("清單標得出來", "'私訊' if r.private else '貼頻道'" in ag)
ck("模型知道有這個 action", "remind_where" in (ROOT / "config.py").read_text())
ck("/reminders 標得出來", "🔒 只有你看得到" in main)

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
