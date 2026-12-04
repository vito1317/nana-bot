"""每日匯報：該發的時候發、不該寫的絕對不寫、沒事就不發。

重點不在「她會不會整理」，而在**哪些東西不可以進匯報** ——
她是情緒支持機器人，把人的難過總結成公告貼出去是沒辦法收回的錯。
"""
import json, sys, tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import digest                      # noqa: E402
import guild_config as g           # noqa: E402

tmp = Path(tempfile.mkdtemp())
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False
digest._DB_PATH = tmp / "digest.db"

G = 777
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")


print("  ── 什麼時候該發 ──")
def at(h, m=0, day=4):            # 2026-12-04 是星期五（weekday=4）
    return datetime(2026, 12, day, h, m)

ck("到點了就發", digest.due(at(22, 0), (22, 0), None))
ck("過了一點點也發（她可能剛好在忙）", digest.due(at(22, 30), (22, 0), None))
ck("還沒到不發", not digest.due(at(21, 59), (22, 0), None))
ck("今天發過了就不再發", not digest.due(at(23, 0), (22, 0), "2026-12-04"))
ck("昨天發過的不影響今天", digest.due(at(22, 1), (22, 0), "2026-12-03"))
ck("**遲到太久就不補發**（半夜補一則沒有人要看）",
   not digest.due(at(22, 0, day=5), (22, 0), None) is False
   and not digest.due(datetime(2026, 12, 5, 3, 0), (22, 0), None))
ck("週報只在指定的那天發",
   digest.due(at(22, 0, day=6), (22, 0), None, weekday=6)      # 12/6 星期日
   and not digest.due(at(22, 0, day=4), (22, 0), None, weekday=6))

ck("時間看得懂", digest.parse_time("22:00") == (22, 0)
   and digest.parse_time("9:5") == (9, 5))
ck("**時間看不懂就回 None，不要猜**",
   digest.parse_time("晚一點") is None and digest.parse_time("25:00") is None
   and digest.parse_time("") is None and digest.parse_time(None) is None)
ck("星期講得出來", digest.weekday_name(6) == "星期日"
   and digest.weekday_name(-1) == "不發")


print("  ── 沒設頻道就等於沒開 ──")
g._cache.clear()
g.set(G, "DIGEST_ENABLED", True)
ck("開了但沒設頻道 → 還是不會發", not digest.enabled(G))
g.set(G, "DIGEST_CHANNEL_ID", 123)
ck("設了頻道才算開", digest.enabled(G))
g.set(G, "DIGEST_ENABLED", False)
ck("關掉就是關掉", not digest.enabled(G))
g.set(G, "DIGEST_ENABLED", True)
ck("私訊沒有匯報這回事", not digest.enabled(None))


print("  ── 哪些內容不可以進匯報（最重要的一關）──")
MUST_SKIP = [
    "我最近真的快撐不下去了",
    "昨天又跑了一趟急診",
    "我跟他分手了，很難過",
    "今天跟人吵架，已經去檢舉了",
    "我被資遣了欸",
    "最近藥的劑量又加重",
    "好想死喔",
    "他被禁言了哈哈",
    "我家人過世了",
    "我被當了要延畢",
]
for s in MUST_SKIP:
    ck(f"擋下來：{s[:14]}", digest.sensitive(s))

MUST_KEEP = [
    "期末報告快寫完了，大家加油",
    "週末有人要去看那部新電影嗎",
    "我家的貓今天學會開門了",
    "剛剛那個食譜超好用，推薦",
    "生日快樂 🎂",
]
for s in MUST_KEEP:
    ck(f"這種可以留：{s[:14]}", not digest.sensitive(s))


print("  ── 清乾淨再給模型看 ──")
ck("@ 換成名字（免得匯報真的 tag 到人）",
   "<@" not in digest.clean("<@123> 你好啊這句要留著"))
ck("網址拔掉", "http" not in digest.clean("看這個 https://a.b/c 很棒"))
ck("自訂表情拔掉", ":" not in digest.clean("好耶 <a:party:123>"))
ck("內容本身留著", "這個食譜很棒" in digest.clean("這個食譜很棒"))


print("  ── 不可以照抄原句 ──")
got = digest.Collected(lines=[
    digest.Line("閒聊", "阿明", "我昨天終於把那個期末專題的簡報做完了好累"),
    digest.Line("閒聊", "小美", "恭喜啊這樣就可以好好放假了"),
])
ck("逐字照抄 → 抓得到",
   digest.quotes_source("我昨天終於把那個期末專題的簡報做完了", got))
ck("用自己的話講 → 放行",
   not digest.quotes_source("有人把期末的東西交出去了", got))
ck("短句子不算（避免誤殺常用語）",
   not digest.quotes_source("恭喜啊", got))

rep = digest.Report(
    worth=True, opening="今天大家在聊期末",
    topics=[{"title": "期末專題", "detail": "有人終於交出去了"},
            {"title": "照抄的", "detail": "我昨天終於把那個期末專題的簡報做完了"}],
    good_news=["有人把期末的東西交完了"])
rep = digest.scrub_quotes(rep, got)
ck("照抄的那條被拿掉", len(rep.topics) == 1
   and rep.topics[0]["title"] == "期末專題")
ck("沒照抄的留著", rep.good_news == ["有人把期末的東西交完了"])


print("  ── 模型回來的東西要檢查過 ──")
r = digest.read_report(json.dumps({
    "worth": True, "opening": "今天滿熱鬧的",
    "topics": [{"title": "期末", "detail": "大家在趕作業"}] * 20,
    "good_news": ["阿明生日"] * 20}))
ck("話題數量有上限", len(r.topics) <= config.DIGEST_MAX_TOPICS)
ck("好消息數量有上限", len(r.good_news) <= config.DIGEST_MAX_NEWS)
ck("壞掉的 JSON 不會炸", digest.read_report("這不是 json") is None)
ck("空的也不會炸", digest.read_report("") is None and digest.read_report(None) is None)
ck("worth=false 讀得出來", digest.read_report('{"worth": false}').worth is False)
ck("沒內容就算 empty", digest.read_report('{"worth": true}').is_empty())
ck("沒標題的話題不算一條",
   digest.read_report('{"worth":true,"topics":[{"detail":"x"}]}').topics == [])


print("  ── 組給模型看的那段 ──")
many = digest.Collected(lines=[
    digest.Line("閒聊", f"人{i}", f"這是第 {i} 句話，隨便講一點東西填長度" * 3)
    for i in range(400)])
text = digest.transcript(many)
ck("超過上限會截斷", len(text) <= config.DIGEST_MAX_CHARS + 40)
ck("**砍舊的留新的**（好消息多半在晚上）", "第 399 句" in text)
ck("有標是哪個頻道", "【#閒聊】" in digest.transcript(got))


print("  ── 設定接上了沒 ──")
for key in ("DIGEST_ENABLED", "DIGEST_CHANNEL_ID", "DIGEST_TIME",
            "DIGEST_WEEKLY_DAY", "DIGEST_SOURCE_CHANNELS"):
    ck(f"{key} 可以按伺服器設定", key in g.SCHEMA)
main = (ROOT / "main.py").read_text()
ck("排程有掛上去", "post_digests.start()" in main)
# 只看排程那個函式的內容（/digest now 也會呼叫 build，不要撈錯地方）
_loop = main[main.index("async def post_digests"):]
_loop = _loop[:_loop.index("@post_digests.before_loop")]
ck("**先記再寫**（模型跑很久，不然同一則會被貼兩次）",
   _loop.index("digest.mark_sent") < _loop.index("await digest.build"))
ck("/digest 指令在", 'bot.create_group("digest"' in main)
ck("/digest now 預設不公開", 'default="只給我看"' in main)
dg = (ROOT / "digest.py").read_text()
ck("**整個流程只打一次模型**", dg.count("await llm_client.") == 1)
ck("不自己存訊息（沒有 messages 表）", "CREATE TABLE IF NOT EXISTS sent" in dg
   and "INSERT INTO messages" not in dg)
ck("管理頻道列在不讀的名單裡",
   all(k in dg for k in ("TICKET_STAFF_CHANNEL_ID", "ALERT_CHANNEL_ID",
                         "MOD_CHANNEL_ID", "PRIVATE_ROOMS")))

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
