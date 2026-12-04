"""偶爾加入話題：什麼時候跟、什麼時候絕對不要跟、不會一直冒出來。"""
import asyncio, datetime, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config                      # noqa: E402
import chime                       # noqa: E402
import guild_config as g           # noqa: E402

tmp = Path(tempfile.mkdtemp())
g._DB_PATH = tmp / "gcfg.db"; g._cache.clear(); g._loaded = False

G = 222
ok = []
def ck(n, c, note=""):
    ok.append(bool(c)); print(f"  {'✅' if c else '❌'} {n} {note}")

def reset():
    chime._last_in_channel.clear()
    chime._last_for_user.clear()
    chime._day_hits.clear()


class Perms:
    def __init__(self, send=True): self.send_messages = send
class Member:
    def __init__(self, uid, name="某人", bot=False):
        self.id = uid; self.display_name = name; self.bot = bot
class Chan:
    def __init__(self, cid=700, can_send=True, past=()):
        self.id = cid; self.name = "輕鬆聊聊"; self._send = can_send
        self.past = list(past); self.sent = []
    def permissions_for(self, who): return Perms(self._send)
    async def send(self, content=None, **kw): self.sent.append(content); return None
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
_next_id = iter(range(9000, 99999))
class Msg:
    def __init__(self, author, content="", channel=None, guild=None, ago=0.0):
        self.id = next(_next_id)      # 一定要各自不同 —— recent_context 會用 id 跳過自己
        self.author = author; self.content = content
        self.channel = channel or Chan()
        self.guild = guild
        self.created_at = datetime.datetime.now(datetime.UTC) - \
            datetime.timedelta(seconds=ago)

guild = Guild()
amy = Member(50, "阿明")
bot_self = Member(1, "奈奈", bot=True)
g.set(G, "CHIME_ENABLED", True)

print("  ── 值不值得連這題一起問（本地過濾，不花模型）──")
ck("大家在祝生日快樂 → 要問", chime.worth_asking(Msg(amy, "<@9> 生日快樂🎂")))
ck("有人錄取了 → 要問", chime.worth_asking(Msg(amy, "我終於錄取了！！")))
ck("大家在笑 → 要問", chime.worth_asking(Msg(amy, "哈哈哈笑死")))
ck("一串表情 → 要問", chime.worth_asking(Msg(amy, "🎉🎉🎉")))
ck("平淡閒聊 → 不問", not chime.worth_asking(Msg(amy, "我等等去買晚餐")))
ck("空訊息 → 不問", not chime.worth_asking(Msg(amy, "   ")))
ck("太長的 → 不問", not chime.worth_asking(Msg(amy, "恭喜" + "啊" * 400)))

print("  ── 抱怨和負面的話題：連問都不問 ──")
for text in ("公司有夠煩死了", "今天跟人吵架", "我好累不想上班",
             "他過世了", "被裁員了好慘", "又在講政治", "我好難過"):
    ck(f"「{text}」→ 不問", not chime.worth_asking(Msg(amy, text)))
ck("好消息裡混了負面字眼 → 不問",
   not chime.worth_asking(Msg(amy, "他生日快樂啦不過我今天好難過")))

print("  ── 她現在能不能插話 ──")
reset()
ck("一般情況 → 可以", chime.may_chime(Msg(amy, "生日快樂", channel=Chan(), guild=guild)).ok)
ck("私訊 → 不插話", not chime.may_chime(Msg(amy, "生日快樂")).ok)
ck("機器人的訊息 → 不跟",
   not chime.may_chime(Msg(Member(77, "別的bot", bot=True), "生日快樂",
                           guild=guild)).ok)
ck("她在這個頻道不能發言 → 不插",
   not chime.may_chime(Msg(amy, "生日快樂", channel=Chan(can_send=False),
                           guild=guild)).ok)
g.set(G, "CHIME_ENABLED", False)
ck("伺服器關掉 → 不插", not chime.may_chime(Msg(amy, "生日快樂", guild=guild)).ok)
g.set(G, "CHIME_ENABLED", True)

print("  ── 讀那一次判斷的結果 ──")
ck("沒有 chime 這塊 → None（代表什麼都不做）",
   chime.read_verdict({"emotion": "開心"}) is None)
ck("不是 dict → None", chime.read_verdict(None) is None)
v = chime.read_verdict({"chime": {"join": True, "kind": "生日",
                                  "topic": "大家在幫阿強慶生",
                                  "confidence": 0.95}})
ck("讀得出場合與信心", v.join and v.kind == "生日" and v.confidence == 0.95)
ck("信心是壞值也不會炸",
   chime.read_verdict({"chime": {"join": True, "confidence": "？"}}).confidence == 0.0)

print("  ── 最後一道關卡（程式說了算）──")
def approve(text="生日快樂", kind="生日", conf=0.95, emo=None, chan=None, who=amy):
    m = Msg(who, text, channel=chan or Chan(), guild=guild)
    v = chime.Chime(join=True, kind=kind, topic="t", confidence=conf)
    return chime.approve(m, v, emo or {"emotion": "開心"}), m

reset(); ck("慶生、信心夠 → 讓她講", approve()[0].ok)
reset(); ck("模型說不用 → 不講",
            not chime.approve(Msg(amy, "x", guild=guild),
                              chime.Chime(join=False), {}).ok)
reset(); ck("場合不在白名單（吵架）→ 不講", not approve(kind="吵架")[0].ok)
reset(); ck("信心只有 60% → 不講", not approve(conf=0.6)[0].ok)
reset(); ck("**危險訊息 → 絕對不插話**",
            not approve(emo={"is_danger": True, "emotion": "絕望"})[0].ok)
reset(); ck("對方需要關心 → 走關心那條線，不湊熱鬧",
            not approve(emo={"needs_support": True, "emotion": "難過"})[0].ok)
for bad in ("難過", "憤怒", "焦慮", "疲累", "絕望"):
    reset()
    ck(f"情緒是「{bad}」→ 不講", not approve(emo={"emotion": bad})[0].ok)

print("  ── 不會一直冒出來 ──")
reset()
a1, _ = approve()
a2, _ = approve()
ck("同一個頻道剛講過 → 第二則擋下來", a1.ok and not a2.ok, f"（{a2.why}）")
reset()
ok1, m1 = approve()
chime.release(m1)
ck("沒送出去 → 名額還回去", ok1.ok and chime.approve(
    Msg(amy, "生日快樂", channel=m1.channel, guild=guild),
    chime.Chime(join=True, kind="生日", confidence=0.95), {"emotion": "開心"}).ok)

reset()
ch = Chan(701)
for i in range(config.CHIME_MAX_PER_DAY):
    approve(chan=ch, who=Member(100 + i, f"人{i}"))
    chime._last_in_channel[701] = 0.0          # 把冷卻推開，只測「一天幾次」
ck("一天的次數用完 → 不再講",
   not approve(chan=ch, who=Member(999, "又一個人"))[0].ok)

reset()
ch = Chan(702)
approve(chan=ch)
chime._last_in_channel[702] = 0.0              # 頻道冷卻過了
ck("同一個人的話題剛跟過 → 先不要再跟他",
   not approve(chan=ch)[0].ok)
ck("換個人就可以", approve(chan=ch, who=Member(51, "小美"))[0].ok)

print("  ── 她剛講過話就先別出現 ──")
reset()
spoke = Chan(703, past=[Msg(bot_self, "剛剛回別人的話", ago=10)])
sys_prompt = asyncio.run(chime.chime_system(
    Msg(amy, "生日快樂🎂", channel=spoke, guild=guild)))
ck("十秒前才講過 → 連問都不問", sys_prompt == "")

reset()
quiet = Chan(704, past=[Msg(bot_self, "很久以前講的",
                            ago=config.CHIME_QUIET_AFTER_BOT_S + 60),
                        Msg(Member(60, "小美"), "生日快樂！", ago=30)])
sys_prompt = asyncio.run(chime.chime_system(
    Msg(amy, "生日快樂🎂", channel=quiet, guild=guild)))
ck("很久以前講的不算 → 會問", sys_prompt != "")
ck("提示詞帶著前面那幾句（才知道大家在一起慶祝）", "小美：生日快樂！" in sys_prompt)
ck("提示詞帶著輸出格式", '"chime"' in sys_prompt and "join" in sys_prompt)
reset()
ck("平淡的訊息 → 空字串（那一次呼叫維持原樣）",
   asyncio.run(chime.chime_system(
       Msg(amy, "我等等去買晚餐", channel=Chan(705), guild=guild))) == "")

print("  ── 她要講的那句話 ──")
ck("砍掉 @everyone", "@everyone" not in chime.clean_line("@everyone 生日快樂！"))
ck("砍掉 @某人", "<@123>" not in chime.clean_line("<@123> 生日快樂！"))
ck("砍掉「奈奈：」開頭", chime.clean_line("奈奈：生日快樂！") == "生日快樂！")
ck("砍掉引號", chime.clean_line("「生日快樂！」") == "生日快樂！")
ck("換行變成一句", "\n" not in chime.clean_line("生日快樂！\n希望你今年順順的"))
ck("空的就是空的", chime.clean_line("   ") == "")
long_line = "生日快樂！" + "希望你今年一切順利平安健康" * 10
ck("太長 → 砍到第一句",
   0 < len(chime.clean_line(long_line)) <= config.CHIME_MAX_CHARS)
ck("太長又沒有標點 → 乾脆不送", chime.clean_line("啊" * 300) == "")

print("  ── 同一則訊息只打一次模型 ──")
src = (ROOT / "main.py").read_text()
ck("加入話題掛在情緒偵測那一次", "chime_system=chime_sys" in src)
ck("判斷本身沒有另外呼叫模型", "chime.judge" not in src
   and "decide_chime" not in src)
llm = (ROOT / "llm_client.py").read_text()
ck("多一塊判斷就多留一點輸出空間（不然 JSON 會被截斷）",
   "_detect_budget" in llm)
chm = (ROOT / "chime.py").read_text()
ck("只有真的要講話時才會再打一次模型（寫那句話）",
   chm.count("await llm_client.") == 1
   and "await llm_client.generate_support_response" in chm)
ck("送出去時不 @ 任何人", "AllowedMentions.none()" in src)

print(f"\n（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
