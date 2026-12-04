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

print("  ── 和解 🤝 ──")
g.set(G, "MOD_SETTLE_ENABLED", True)
c2, _ = m.open_case(guild_id=G, reporter_id=90, reporter_name="小花",
                    target_id=91, target_name="小黑", subject="他講話很酸")
ck("一般案件可以談和解", m.may_settle(c2).allowed)

bad, _ = m.open_case(guild_id=G, reporter_id=92, reporter_name="A",
                     target_id=93, target_name="B", subject="他威脅要打我")
ck("**威脅這類不給和解**", not m.may_settle(bad).allowed,
   f"｜{m.may_settle(bad).reason}")
bad2, _ = m.open_case(guild_id=G, reporter_id=94, reporter_name="A",
                      target_id=95, target_name="B", subject="他一直傳自殘的照片")
ck("自傷相關不給和解", not m.may_settle(bad2).allowed)

for _ in range(5):
    m.warn(guild_id=G, user_id=96, user_name="慣犯", reason="x", points=1)
heavy, _ = m.open_case(guild_id=G, reporter_id=97, reporter_name="A",
                       target_id=96, target_name="慣犯", subject="又來了")
ck("累積太多點就不給和解", not m.may_settle(heavy).allowed,
   f"｜{m.may_settle(heavy).reason}")

g.set(G, "MOD_SETTLE_ENABLED", False)
ck("關掉就不提和解", not m.may_settle(c2).allowed)
g.set(G, "MOD_SETTLE_ENABLED", True)

m.note_offer(c2.id)
st = m.settlement_of(c2.id)
ck("問了但還沒寫 → 不會去打擾對方", st is not None and not st.waiting_reporter)
ck("當事人找得到自己那件", m.pending_settle_for(91) is not None)
ck("**對方還沒收到東西前不會被問**", m.awaiting_reply_from(90) is None)

ck("收下他寫的話", m.record_apology(c2.id, "對不起，我那時講太快了"))
ck("不能改寫第二次（避免反覆騷擾對方）", not m.record_apology(c2.id, "算了"))
ck("這時才輪到對方決定", m.awaiting_reply_from(90) is not None)
st = m.settlement_of(c2.id)
ck("狀態是等對方回", st.waiting_reporter)

card = m.case_embed(m.get_case(c2.id))
vals = " ".join(str(f.value) for f in card.fields)
ck("卡片上看得到和解進度與原話", "對不起，我那時講太快" in vals)

ck("接受", m.accept_settlement(c2.id))
ck("接受之後不能再改", not m.decline_settlement(c2.id))
st = m.settlement_of(c2.id)
ck("狀態是已接受", st.accepted and not st.declined)
ck("減免後記 0 點（預設減 1）", m.settle_points(G, 1) == 0)
ck("點數高的案件減 1 之後還是算得到", m.settle_points(G, 3) == 2)

m.set_status(c2.id, m.SETTLED, verdict="和解")
ck("和解結案後就不是進行中", not m.get_case(c2.id).open)
ck("最近和解過 → 短期內不再給",
   m.settled_recently(G, 91))

# 換一個舉發人 —— 同一個人一小時內重複舉發會先被 _spam_guard 擋掉
c3, _ = m.open_case(guild_id=G, reporter_id=98, reporter_name="別人",
                    target_id=91, target_name="小黑", subject="又酸我")
ck("同一個人短期內不能一直靠和解脫身", not m.may_settle(c3).allowed,
   f"｜{m.may_settle(c3).reason}")

print("  ── 和解的措辭 ──")
ask = m.settle_ask_text(m.get_case(c2.id))
ck("問當事人時不預設他有罪", "管理員還在看" in ask)
ck("有講不寫也不會加重", "不會因為你沒寫而加重" in ask)
offer = m.settle_offer_text(m.get_case(c2.id), "對不起")
ck("**明說不接受完全沒問題**", "不接受完全沒問題" in offer)
ck("有講不回覆就當作不和解", "當作不和解" in offer)



print("  ── 從內文認出當事人與受害者 ──")
class Mem:
    def __init__(self, i, n, h=None):
        self.id = i; self.display_name = n; self.name = h or n
        self.global_name = n; self.bot = False
class FakeGuild:
    me = Mem(1, "奈奈")
    members = [Mem(10, "小黑", "kuro"), Mem(11, "小黑貓", "kuroneko"),
               Mem(12, "小美", "mei"), Mem(13, "【晚睡幫】54", "fiftyfour")]
    def get_member(self, uid):
        return next((x for x in self.members if x.id == uid), None)

fg, caller = FakeGuild(), Mem(99, "路人")

def parties(text):
    t, v = m.find_parties(fg, text, caller)
    return [x.member.display_name for x in t], getattr(v, "display_name", None), t

names, victim, gs = parties("<@10> 一直洗版")
ck("@ 到的人是確定的，不用再問", names == ["小黑"] and gs[0].sure)
ck("他講自己的事 → 受害者是他", victim == "路人")

names, victim, gs = parties("小黑貓一直在罵小美")
# 第一個是判斷出來的當事人；「小黑」名字太像，跟著列出來讓他確認是哪一位
ck("認出第三方：誰做的", names[0] == "小黑貓" and "小美" not in names,
   f"｜{names}")
ck("**受害者不是來講的人**", victim == "小美")
ck("猜的一律要確認", not gs[0].sure)

names, victim, _ = parties("小黑一直酸我")
ck("名字像的會一起列出來問", set(names) == {"小黑", "小黑貓"}, f"｜{names}")

names, _, _ = parties("【晚睡幫】54 一直洗版")
ck("暱稱有裝飾也認得出", "【晚睡幫】54" in names, f"｜{names}")

names, _, _ = parties("請問這個伺服器有什麼規則")
ck("沒提到人就不亂認", names == [])

names, _, _ = parties("奈奈一直酸我")
ck("不會把奈奈自己認成當事人", names == [])

print("  ── 詢問對象要包含受害者 ──")
c4, _ = m.open_case(guild_id=G, reporter_id=200, reporter_name="路過的人",
                    target_id=201, target_name="做事的人",
                    victim_id=202, victim_name="被影響的人",
                    subject="他一直在酸另一個人")
ck("第三方代為舉發時記得住受害者是誰", c4.victim_id == 202)
ck("和解要問的是受害者，不是來反映的人", c4.harmed_id == 202)

m.note_ask(c4.id, m.ACCUSED, 201, "做事的人")
m.note_ask(c4.id, m.VICTIM, 202, "被影響的人")
m.note_ask(c4.id, m.WITNESS, 203, "旁邊的人")
full = m.get_case(c4.id)
ck("三種角色都問到了",
   {a.role for a in full.asks} == {m.ACCUSED, m.VICTIM, m.WITNESS})
ck("受害者的角色標籤正確",
   next(a for a in full.asks if a.role == m.VICTIM).label == "受害者")

m.record_answer(c4.id, 202, "對，我覺得很不舒服")
card = m.case_embed(m.get_case(c4.id))
names = [f.name for f in card.fields]
vals = " ".join(str(f.value) for f in card.fields)
ck("卡片上有受害者那一欄", any("受害者" in n for n in names), f"｜{names}")
ck("卡片上看得到他的說法", "我覺得很不舒服" in vals)

text = m.ask_text(m.get_case(c4.id), m.VICTIM)
ck("問受害者時先說明為什麼會來問他", "有人向管理員反映" in text)
ck("**明說可以說沒這回事**", "沒這回事" in text)
ck("明說只問一次", "只會問這一次" in text)

# 他自己來舉發的話就不該再問他一次（那句話他已經講過了）
c5, _ = m.open_case(guild_id=G, reporter_id=210, reporter_name="自己來的",
                    target_id=211, target_name="對方", subject="他酸我")
ck("自己來講的，受害者就是他", c5.harmed_id == 210)

print("  ── AI 判斷處分 ──")
g.set(G, "MOD_LADDER", [{"points": 3, "action": "timeout", "minutes": 60},
                        {"points": 8, "action": "kick", "minutes": 0}])
cj, _ = m.open_case(guild_id=G, reporter_id=300, reporter_name="A",
                    target_id=301, target_name="B", subject="他一直罵我")
m.note_ask(cj.id, m.ACCUSED, 301, "B")
m.record_answer(cj.id, 301, "我承認我講得太重")
cj = m.get_case(cj.id)

ctx = m.judge_context(cj)
ck("判斷材料含事由", "他一直罵我" in ctx)
ck("判斷材料含當事人說法", "我承認我講得太重" in ctx)
ck("判斷材料含目前點數", "累積" in ctx)

up = m.Judgement(verdict=m.VERDICT_UPHELD, points=1, confidence=0.95)
ck("成立 + 夠有把握 → 可以自動", m.may_auto_apply(cj, up).allowed)

low = m.Judgement(verdict=m.VERDICT_UPHELD, points=1, confidence=0.5)
ck("信心不夠 → 不自動", not m.may_auto_apply(cj, low).allowed)

rej = m.Judgement(verdict=m.VERDICT_REJECTED, points=0, confidence=0.99)
ck("**不成立一律不自動**（自動駁回救不回來）",
   not m.may_auto_apply(cj, rej).allowed, f"｜{m.may_auto_apply(cj, rej).reason}")

unc = m.Judgement(verdict=m.VERDICT_UNCLEAR, points=1, confidence=0.99)
ck("說不準也不自動", not m.may_auto_apply(cj, unc).allowed)

# 讓他快要踩到「踢出」那一階
for _ in range(7):
    m.warn(guild_id=G, user_id=301, user_name="B", reason="x", points=1)
heavy = m.Judgement(verdict=m.VERDICT_UPHELD, points=1, confidence=0.99)
v = m.may_auto_apply(m.get_case(cj.id), heavy)
ck("**會踢出／停權時不讓 AI 自己做**", not v.allowed and "不可逆" in v.reason,
   f"｜{v.reason}")

print("  ── 舉發人追蹤進度 ──")
cp, _ = m.open_case(guild_id=G, reporter_id=400, reporter_name="提出的人",
                    target_id=401, target_name="被舉發的",
                    victim_id=402, victim_name="受害者",
                    subject="他在群組裡罵人")
m.note_ask(cp.id, m.ACCUSED, 401, "被舉發的")
m.note_ask(cp.id, m.VICTIM, 402, "受害者")
m.note_ask(cp.id, m.WITNESS, 403, "某個證人")
m.record_answer(cp.id, 401, "我當時很生氣，對不起")
m.note_ask(cp.id, m.WITNESS, 404, "關私訊的證人", failed="他關閉了私訊")
cp = m.get_case(cp.id)

card = m.progress_embed(cp, 400)
text = card.description + " " + " ".join(
    f"{f.name} {f.value}" for f in card.fields)
ck("看得到目前走到哪", "我正在問相關的人" in text)
ck("看得到誰已經回覆（只講角色）", "當事人" in text)
ck("**看不到當事人說了什麼**", "我當時很生氣" not in text)
ck("**看不到證人是誰**", "某個證人" not in text and "關私訊的證人" not in text)
ck("問不到的人有交代", "聯絡不上" in text)

ck("提出的人看得到", m.may_view(cp, 400))
ck("受害者看得到", m.may_view(cp, 402))
ck("**被舉發的人看不到**（不然會變成報復的入口）", not m.may_view(cp, 401))
ck("路人看不到", not m.may_view(cp, 999))

ck("查得到自己提出的案子", [c.id for c in m.cases_for(400, G)] == [cp.id])
ck("受害者也查得到", [c.id for c in m.cases_for(402, G)] == [cp.id])
ck("被舉發的人查不到", m.cases_for(401, G) == [])

m.set_status(cp.id, m.UPHELD, verdict="判定成立，記 1 點")
done = m.progress_embed(m.get_case(cp.id), 400)
dtext = " ".join(f"{f.name} {f.value}" for f in done.fields)
ck("結案後看得到結果", "判定成立" in dtext and "已經處理" in dtext)

print("  ── 舉發的討論串 ──")
ct, _ = m.open_case(guild_id=G, reporter_id=500, reporter_name="提出的人",
                    target_id=501, target_name="對方", subject="他一直嗆我")
m.set_thread(ct.id, 9001, 9002)
ct = m.get_case(ct.id)
ck("串綁在案子上", ct.thread_id == 9001 and ct.progress_message_id == 9002)
ck("從串找得回案子", m.by_thread(9001).id == ct.id)
ck("別的串找不到", m.by_thread(9999) is None)

m.add_note(ct.id, 500, "提出的人", "剛剛他又講了一次")
full = m.get_case(ct.id)
note = next((a for a in full.asks if a.role == m.REPORTER), None)
ck("補充進得了案子", note is not None and "又講了一次" in note.answer)
m.add_note(ct.id, 500, "提出的人", "而且是在公開頻道")
note = next(a for a in m.get_case(ct.id).asks if a.role == m.REPORTER)
ck("多次補充會累積，不會蓋掉前一則",
   "又講了一次" in note.answer and "公開頻道" in note.answer)

card = m.case_embed(m.get_case(ct.id))
vals = " ".join(str(f.value) for f in card.fields)
ck("管理員看得到他的補充", "公開頻道" in vals)

# 補充不該讓案子卡在「還在等舉發人回覆」
ck("補充不會被當成待回覆", m.all_answered(m.get_case(ct.id)))

print("  ── 受害者／證人也要能選 ──")
class Mem2:
    def __init__(self, i, n, h=None):
        self.id=i; self.display_name=n; self.name=h or n
        self.global_name=n; self.bot=False
class G2:
    me = Mem2(1, "奈奈")
    members = [Mem2(10,"小黑","kuro"), Mem2(11,"小黑貓","kuroneko"),
               Mem2(12,"小美","mei"), Mem2(13,"阿明","ming")]
    def get_member(self, uid):
        return next((x for x in self.members if x.id == uid), None)

g2 = G2()
victim = g2.members[0]          # 小黑
opts = m.victim_options(g2, victim, exclude_ids=(99, 13))
names = [o.member.display_name for o in opts]
ck("受害者本人排第一", names[0] == "小黑", f"｜{names}")
ck("名字像的也列出來讓他選", "小黑貓" in names)
ck("排除的人不會出現", "阿明" not in names)
ck("沒有受害者就沒有選項", m.victim_options(g2, None) == [])

wit = m.witness_options(g2, "小美當時也在場，阿明有看到", exclude_ids=(10, 99))
wnames = [w.member.display_name for w in wit]
ck("事由裡提到的其他人可以當證人候選",
   "小美" in wnames and "阿明" in wnames, f"｜{wnames}")
ck("當事人不會被列成證人", "小黑" not in wnames)
ck("沒提到人就沒有證人候選", m.witness_options(g2, "他很過分", exclude_ids=(10,)) == [])

print("  ── 證人不能被片段比對亂抓 ──")
class M3:
    def __init__(self, i, n, h):
        self.id=i; self.display_name=n; self.name=h
        self.global_name=n; self.bot=False
class G3:
    me = M3(1, "奈奈", "nana")
    members = [M3(10,"[奇美拉] Observer","__tjwu__"), M3(13,"EchoBassman","logicb159357"),
               M3(14,"橋本","jobar1220"), M3(15,"性受挫的灰帽子","lowlifenowife"),
               M3(16,"小美","mei")]
    def get_member(self, uid):
        return next((x for x in self.members if x.id == uid), None)

g3 = G3()
noisy = "ob口頭性騷擾 蛤 說 蛤要去給帽帽幹"
hits = [x.member.display_name for x in m.find_target(g3, noisy, exclude_ids=(99,))]
ck("找當事人時片段比對照樣會命中（那是刻意的）", len(hits) >= 2, f"｜{hits}")
wit = [x.member.display_name for x in m.witness_options(g3, noisy, exclude_ids=(99,))]
ck("**證人候選不會出現那些帳號**（@logicb159357 那類）", wit == [], f"｜{wit}")
named = [x.member.display_name
         for x in m.witness_options(g3, "小美當時也在場", exclude_ids=(99,))]
ck("名字被明確講出來的還是找得到", named == ["小美"], f"｜{named}")

print("  ── 沒有特定受害者 ──")
cn, _ = m.open_case(guild_id=G, reporter_id=600, reporter_name="路過的",
                    target_id=601, target_name="洗版的", victim_id=0,
                    victim_name="（沒有特定受害者）", subject="他在洗版")
ck("記得住「沒有特定受害者」", cn.no_victim)
ck("沒有人是受害者", cn.harmed_id == 0)
g.set(G, "MOD_SETTLE_ENABLED", True)
v = m.may_settle(cn)
ck("**這種案子不提和解**", not v.allowed and "沒有特定的受害者" in v.reason,
   f"｜{v.reason}")
card = m.case_embed(cn)
vals = " ".join(f"{f.name} {f.value}" for f in card.fields)
ck("卡片上寫清楚", "沒有特定對象" in vals)

# 對照組：有受害者的照樣能談
cy, _ = m.open_case(guild_id=G, reporter_id=602, reporter_name="我",
                    target_id=603, target_name="對方", subject="他酸我")
ck("有受害者就談得成", m.may_settle(cy).allowed)
ck("預設受害者是舉發人", cy.harmed_id == 602 and not cy.no_victim)

print("  ── 事後把證人改成受害者 ──")
import asyncio as _aio

class Rm:
    def __init__(self, i, n):
        self.id=i; self.display_name=n; self.name=n; self.bot=False
        self.dm = []
    @property
    def dm_channel(self): return self
    async def send(self, *a, **kw): self.dm.append(a[0] if a else kw)
class FakeBot:
    user = type("U", (), {"id": 1})()
    def get_user(self, uid): return None

cr, _ = m.open_case(guild_id=G, reporter_id=700, reporter_name="舉發人",
                    target_id=701, target_name="被舉發",
                    victim_id=702, victim_name="原本的受害者",
                    subject="他在群組罵人")
m.note_ask(cr.id, m.ACCUSED, 701, "被舉發")
m.note_ask(cr.id, m.VICTIM, 702, "原本的受害者")
m.note_ask(cr.id, m.WITNESS, 703, "小證人")
m.record_answer(cr.id, 703, "我看到他先動手的")
cr = m.get_case(cr.id)
ck("角色查得到", m.role_of(cr, 703) == m.WITNESS)

witness = Rm(703, "小證人")
ok2, why = _aio.run(m.reassign(FakeBot(), cr, witness, m.VICTIM))
fresh = m.get_case(cr.id)
ck("改成受害者了", ok2 and fresh.victim_id == 703, f"｜{why}")
ck("**重新私訊了他**", len(witness.dm) == 1 and "被影響到" in str(witness.dm[0]))
ck("用的是受害者的問法", "跟你的感受一樣嗎" in str(witness.dm[0]))

answers = [(a.role, a.answer, a.answered_at) for a in fresh.asks if a.user_id == 703]
ck("**舊紀錄留著**（證人身分講過的話沒消失）",
   any(r == m.WITNESS and "先動手" in ans for r, ans, _ in answers),
   f"｜{[(r, ans[:12]) for r, ans, _ in answers]}")
ck("新角色是還沒回答的狀態",
   any(r == m.VICTIM and not at for r, ans, at in answers))
ck("原本的受害者降成證人（說法也留著）",
   m.role_of(fresh, 702) == m.WITNESS)

ck("同一個人不能既是當事人又是受害者",
   not _aio.run(m.reassign(FakeBot(), fresh, Rm(701, "被舉發"), m.VICTIM))[0])
ck("重複改同一個角色會擋下",
   not _aio.run(m.reassign(FakeBot(), m.get_case(cr.id), witness, m.VICTIM))[0])

card = m.case_embed(m.get_case(cr.id))
vals = " ".join(f"{f.name} {f.value}" for f in card.fields)
ck("卡片上兩種身分的紀錄都看得到", "先動手" in vals and "還在等" in vals)

print("  ── 換角色時，作廢的舊問話不能卡住案子 ──")
cq, _ = m.open_case(guild_id=G, reporter_id=800, reporter_name="舉發人",
                    target_id=801, target_name="被舉發", subject="他罵人")
m.note_ask(cq.id, m.ACCUSED, 801, "被舉發")
m.record_answer(cq.id, 801, "對不起")
m.note_ask(cq.id, m.WITNESS, 802, "還沒回的證人")      # ← 從頭到尾沒回答
cq = m.get_case(cq.id)
ck("換角色前：還在等他", not m.all_answered(cq))

w2 = Rm(802, "還沒回的證人")
_aio.run(m.reassign(FakeBot(), cq, w2, m.VICTIM))
fresh = m.get_case(cq.id)
roles = [(a.role, a.answered_at is not None) for a in fresh.asks if a.user_id == 802]
ck("**沒回答過的舊問話會作廢**（不然卡片永遠顯示「還在等證人」）",
   roles == [(m.VICTIM, False)], f"｜{roles}")

m.record_answer(cq.id, 802, "對，我是被講的那個")
ck("新角色回答之後案子就收齊了", m.all_answered(m.get_case(cq.id)))

# 對照：回答過的舊問話一定要留
cq2, _ = m.open_case(guild_id=G, reporter_id=810, reporter_name="舉發人",
                     target_id=811, target_name="被舉發", subject="他罵人")
m.note_ask(cq2.id, m.WITNESS, 812, "有回的證人")
m.record_answer(cq2.id, 812, "我有看到")
w3 = Rm(812, "有回的證人")
_aio.run(m.reassign(FakeBot(), m.get_case(cq2.id), w3, m.VICTIM))
kept = [(a.role, a.answer) for a in m.get_case(cq2.id).asks if a.user_id == 812]
ck("回答過的就留著（兩種身分都在）", len(kept) == 2 and
   any(r == m.WITNESS and "我有看到" in a for r, a in kept), f"｜{kept}")

print("  ── 等太久就往下走 ──")
import sqlite3 as _sq

def _age(case_id, hours, table="case_asks", col="asked_at"):
    """把時間往前撥，模擬等了很久。cases 表的主鍵叫 id，不是 case_id。"""
    key = "id" if table == "cases" else "case_id"
    with _sq.connect(m._DB_PATH) as c:
        c.execute(f"UPDATE {table} SET {col}=? WHERE {key}=?",
                  (time.time() - hours * 3600, case_id))

ct1, _ = m.open_case(guild_id=G, reporter_id=900, reporter_name="等很久的人",
                     target_id=901, target_name="不回話的", subject="他罵我")
m.note_ask(ct1.id, m.ACCUSED, 901, "不回話的")
ck("剛問完不算超時", m.asks_timed_out(hours=24) == [])
_age(ct1.id, 30)
ck("超過 24 小時就撈得到", [c.id for c in m.asks_timed_out(hours=24)] == [ct1.id])

n = m.mark_unanswered(ct1.id, 24)
after = m.get_case(ct1.id)
ck("標成「沒有回應」而不是刪掉", n == 1 and after.asks[0].failed, f"｜{n}")
ck("**沒有回應本身是紀錄**（管理員看得出他被問了卻不理）",
   "沒有回應" in after.asks[0].failed)
ck("標記之後就算收齊了，案子跑得下去", m.all_answered(after))
ck("不會重複標", m.mark_unanswered(ct1.id, 24) == 0)

ct2, _ = m.open_case(guild_id=G, reporter_id=910, reporter_name="A",
                     target_id=911, target_name="B", subject="他酸我")
m.note_offer(ct2.id)
ck("和解剛問不算超時", m.settlements_timed_out(hours=24) == [])
_age(ct2.id, 30, table="settlements", col="offered_at")
ck("和解等太久撈得到", [c.id for c in m.settlements_timed_out(hours=24)] == [ct2.id])
m.decline_settlement(ct2.id, reply="超時")
ck("處理過就不再撈到", m.settlements_timed_out(hours=24) == [])

ct3, _ = m.open_case(guild_id=G, reporter_id=920, reporter_name="A",
                     target_id=921, target_name="B", subject="他洗版")
m.set_status(ct3.id, m.WAITING)
ck("剛交給管理員不算超時", m.staff_timed_out(hours=72) == [])
_age(ct3.id, 100, table="cases", col="updated_at")
ck("管理員放著超過 72 小時撈得到",
   [c.id for c in m.staff_timed_out(hours=72)] == [ct3.id])
m.set_status(ct3.id, m.CLOSED, verdict="超時自動結案")
ck("結案後不再撈到", m.staff_timed_out(hours=72) == [])
ck("**結案不等於判定不成立**", m.get_case(ct3.id).status == m.CLOSED)

print("  ── 申訴 ⚖️ ──")
ca, _ = m.open_case(guild_id=G, reporter_id=1000, reporter_name="舉發人",
                    target_id=1001, target_name="被罰的", subject="他罵人")
w = m.warn(guild_id=G, user_id=1001, user_name="被罰的", reason="他罵人",
           points=2, case_id=ca.id)
m.set_status(ca.id, m.UPHELD, verdict="我判定成立，記 2 點")
ca = m.get_case(ca.id)

ck("被處置的人可以申訴", m.may_appeal(ca, 1001).allowed)
ck("**舉發的人不能申訴**（那會變成反覆追打對方）",
   not m.may_appeal(ca, 1000).allowed, f"｜{m.may_appeal(ca, 1000).reason}")
ck("路人不能申訴", not m.may_appeal(ca, 9999).allowed)

ap = m.open_appeal(ca.id, 1001, "那句話是接在他先嗆我之後，前後文被截掉了")
ck("申訴記下來了", m.appeal_of(ca.id).id == ap.id)
ck("同一件不能申訴兩次", not m.may_appeal(m.get_case(ca.id), 1001).allowed)

ctx = m.appeal_context(ca, ap)
ck("複審材料含原本的處置", "記 2 點" in ctx)
ck("複審材料含他的說法", "前後文被截掉" in ctx)

ck("**維持原判不會自動生效**（等於沒有申訴管道）",
   not m.may_auto_appeal(ca, m.APPEAL_KEEP, 0.99).allowed)
ck("信心不夠不自動", not m.may_auto_appeal(ca, m.APPEAL_OVERTURN, 0.5).allowed)
ck("撤銷且夠有把握 → 自動生效",
   m.may_auto_appeal(ca, m.APPEAL_OVERTURN, 0.95).allowed)

human = m.get_case(ca.id)
m.set_status(human.id, m.UPHELD, verdict="由 <@123> 判定成立，記 2 點")
human = m.get_case(human.id)
ck("**原本是管理員判的就不自動改**（AI 不能推翻人）",
   not m.may_auto_appeal(human, m.APPEAL_OVERTURN, 0.99).allowed,
   f"｜{m.may_auto_appeal(human, m.APPEAL_OVERTURN, 0.99).reason}")

class B2:
    def get_guild(self, gid): return None
before = m.points_of(G, 1001)
did = _aio.run(m.apply_appeal(B2(), m.get_case(ca.id), m.APPEAL_OVERTURN, by=0))
ck("撤銷會把點數退回去", m.points_of(G, 1001) == before - 2, f"｜{did}")
ck("案件狀態改成不成立", m.get_case(ca.id).status == m.REJECTED)

cb, _ = m.open_case(guild_id=G, reporter_id=1010, reporter_name="A",
                    target_id=1011, target_name="B", subject="他酸人")
m.warn(guild_id=G, user_id=1011, user_name="B", reason="x", points=3, case_id=cb.id)
m.set_status(cb.id, m.UPHELD, verdict="記 3 點")
_aio.run(m.apply_appeal(B2(), m.get_case(cb.id), m.APPEAL_REDUCE, by=0))
ck("減輕會少一點但紀錄還在", m.points_of(G, 1011) == 2,
   f"｜{m.points_of(G, 1011)}")

print("  ── 自然語言申訴 ──")
cx, _ = m.open_case(guild_id=G, reporter_id=1100, reporter_name="A",
                    target_id=1101, target_name="被罰的", subject="他罵人")
m.warn(guild_id=G, user_id=1101, user_name="被罰的", reason="他罵人",
       points=1, case_id=cx.id)
m.set_status(cx.id, m.UPHELD, verdict="記 1 點")
ck("找得到他可以申訴的那件", m.appealable_for(1101) is not None)
ck("沒被處置的人找不到", m.appealable_for(1102) is None)

m.open_appeal(cx.id, 1101, "我覺得很冤")
ck("申訴過之後就不再提示", m.appealable_for(1101) is None)

# 私訊偵測用的字詞（從 main 挖出來，避免 import main 連 Discord）
src = (ROOT / "main.py").read_text()
ns = {}
exec(src[src.index("_APPEAL_HINTS = ("):src.index("class AppealConfirmView")], ns)
hints = ns["_APPEAL_HINTS"]
def looks(t): return any(h in t for h in hints)

for t in ["為什麼我被禁言", "我覺得很冤枉", "這個處罰不公平", "那不是我發的",
          "可以解除禁言嗎", "我要申訴", "你們搞錯了"]:
    ck(f"認得出：「{t}」", looks(t))
for t in ["今天好累喔", "奈奈你在嗎", "晚安"]:
    ck(f"不會誤認：「{t}」", not looks(t))

print("  ── 申訴時加證人 ──")
cw, _ = m.open_case(guild_id=G, reporter_id=1200, reporter_name="舉發人",
                    target_id=1201, target_name="被罰的", subject="他罵人")
m.note_ask(cw.id, m.ACCUSED, 1201, "被罰的")
m.record_answer(cw.id, 1201, "我當時很生氣")
m.warn(guild_id=G, user_id=1201, user_name="被罰的", reason="他罵人",
       points=1, case_id=cw.id)
m.set_status(cw.id, m.UPHELD, verdict="記 1 點")
apw = m.open_appeal(cw.id, 1201, "他先嗆我的，阿明看到了")

ck("還沒加證人 → 可以直接複審", m.appeal_ready(m.get_case(cw.id)))
m.note_ask(cw.id, m.APPEAL_WITNESS, 1202, "阿明")
ck("加了證人就要等他", not m.appeal_ready(m.get_case(cw.id)))
ck("角色標籤是申訴證人",
   m.get_case(cw.id).asks[-1].label == "申訴證人")

text = m.ask_text(m.get_case(cw.id), m.APPEAL_WITNESS)
ck("問法要說明是在複查已經處置過的事", "已經處置過的事提出申訴" in text)
ck("有問到前後文", "前後發生了什麼" in text)

m.record_answer(cw.id, 1202, "對，是另一個人先嗆他的")
cw2 = m.get_case(cw.id)
ck("證人回了就可以複審", m.appeal_ready(cw2))
ctx = m.appeal_context(cw2, apw)
ck("**證人的說法會進複審材料**", "先嗆他的" in ctx)

card = m.appeal_embed(cw2, apw)
vals = " ".join(f"{f.name} {f.value}" for f in card.fields)
ck("申訴卡上看得到證人說法", "申訴證人" in vals and "先嗆他的" in vals)

# 證人不回 → 超時後照樣複審
cw3, _ = m.open_case(guild_id=G, reporter_id=1210, reporter_name="A",
                     target_id=1211, target_name="B", subject="他酸人")
m.set_status(cw3.id, m.UPHELD, verdict="記 1 點")
m.open_appeal(cw3.id, 1211, "我沒有")
m.note_ask(cw3.id, m.APPEAL_WITNESS, 1212, "不回的證人")
ck("剛問不算超時", m.appeal_asks_timed_out(hours=24) == [])
_age(cw3.id, 30)
ck("超時撈得到", [c.id for c in m.appeal_asks_timed_out(hours=24)] == [cw3.id])
m.mark_unanswered(cw3.id, 24)
ck("標記之後就能複審", m.appeal_ready(m.get_case(cw3.id)))
ck("處理過就不再撈到", m.appeal_asks_timed_out(hours=24) == [])

print("  ── 通知管理員 ──")
g.set(G, "MOD_PING_ROLE_ID", 555)
ck("有設身分組就 @ 得出來", m.ping_staff(G) == "<@&555>")
g.clear(G, "MOD_PING_ROLE_ID")
ck("沒設就不 @（安靜貼卡片）", m.ping_staff(G) == "")
ck("別的伺服器互不影響", m.ping_staff(999) == "")

print("  ── 申訴只能解除「這件案子」的處置 ──")
ca1, _ = m.open_case(guild_id=G, reporter_id=1300, reporter_name="A",
                     target_id=1301, target_name="同一個人", subject="第一件")
ca2, _ = m.open_case(guild_id=G, reporter_id=1302, reporter_name="B",
                     target_id=1301, target_name="同一個人", subject="第二件")
a1 = m.log_action(guild_id=G, user_id=1301, action=m.ACT_TIMEOUT, minutes=60,
                  actor="auto", case_id=ca1.id)
a2 = m.log_action(guild_id=G, user_id=1301, action=m.ACT_TIMEOUT, minutes=60,
                  actor="auto", case_id=ca2.id)
ck("不指定案子 → 拿到最新那筆", m.last_action(G, 1301) == a2)
ck("指定第一件 → 拿到第一件的", m.last_action(G, 1301, case_id=ca1.id) == a1)
ck("**不會拿到別件的**（A 案申訴不能解掉 B 案的禁言）",
   m.last_action(G, 1301, case_id=ca1.id) != a2)
ck("那件沒有處置就回 None",
   m.last_action(G, 1301, case_id=999999) is None)

print("  ── 申訴用字（快速通道）──")
src2 = (ROOT / "main.py").read_text()
ns2 = {}
exec(src2[src2.index("_APPEAL_HINTS = ("):src2.index("class AppealConfirmView")], ns2)
hints2 = ns2["_APPEAL_HINTS"]
def fast(t): return any(h in t for h in hints2)

# 他真的打過的那幾句（之前一句都沒收到，整條路徑沒被觸發）
for t in ["我想申請人工複核", "你好 我想上訴", "希望有真人再次審閱"]:
    ck(f"快速通道認得出：「{t}」", fast(t))
for t in ["今天好累喔", "晚安"]:
    ck(f"不會誤認：「{t}」", not fast(t))
ck("沒命中的句子會交給模型判斷（見 handle_appeal_dm）",
   "detect_appeal" in src2)
ck("**先查有沒有可申訴的處置，沒有就不花模型**",
   src2.index("appealable_for(message.author.id)")
   < src2.index("await llm_client.detect_appeal"))

print("  ── 私訊裡也要找得到證人 ──")
class M4:
    def __init__(self, i, n, h=None):
        self.id=i; self.display_name=n; self.name=h or n
        self.global_name=n; self.bot=False
class G4:
    me = M4(1, "奈奈")
    members = [M4(10,"阿明","ming"), M4(11,"小美","mei")]
    def get_member(self, uid):
        return next((x for x in self.members if x.id == uid), None)

# 私訊裡 interaction.guild 是 None，所以一定要用「案子所在的伺服器」
src3 = (ROOT / "main.py").read_text()
ck("**用案子的伺服器，不是 interaction.guild**",
   "guild = bot.get_guild(case.guild_id)" in src3)
ck("私訊裡不顯示成員選單（只挑得到自己和奈奈）",
   "self.remove_item(self.pick)" in src3)
ck("私訊裡改成打名字", "class WitnessNameModal" in src3)

got = _aio.run(m.find_witnesses_ai(G4(), None, "阿明跟小美當時都在", M4(99, "我")))
ck("沒有頻道也找得到（私訊沒有頻道可以撈發言者）",
   {g.member.display_name for g in got} == {"阿明", "小美"},
   f"｜{[g.member.display_name for g in got]}")
ck("連伺服器都沒有時回空的、不會炸",
   _aio.run(m.find_witnesses_ai(None, None, "阿明在", M4(99, "我"))) == [])

print("  ── 回覆通知就算申訴 ──")
src4 = (ROOT / "main.py").read_text()
seg = src4[src4.index("async def handle_appeal_dm"):src4.index("class AppealModal")]
ck("認得出「回覆的是奈奈的通知」", "replied_to_notice" in seg)
ck("比對的是通知裡的句子",
   "你覺得這個判斷有誤嗎" in seg and "判定成立了" in seg)
ck("**回覆通知時不再問模型**（他可能只打「是」）",
   "if not replied_to_notice and not any(h in text for h in _APPEAL_HINTS):" in seg)
ck("只認奈奈自己發的那則", "quoted.author.id == bot.user.id" in seg)

print("  ── 申訴不能因為畫面死掉就消失 ──")
cz, _ = m.open_case(guild_id=G, reporter_id=1400, reporter_name="A",
                    target_id=1401, target_name="被罰的", subject="他罵人")
m.warn(guild_id=G, user_id=1401, user_name="被罰的", reason="x",
       points=1, case_id=cz.id)
m.set_status(cz.id, m.UPHELD, verdict="記 1 點")
apz = m.open_appeal(cz.id, 1401, "我覺得判錯了")

ck("剛寫完不會馬上被掃到（他可能正在加證人）",
   m.appeals_awaiting_review(minutes=10) == [])
_age(cz.id, 1, table="appeals", col="created_at")
pend = m.appeals_awaiting_review(minutes=10)
ck("**過幾分鐘沒動靜就自己複審**（畫面死掉不能吃掉他的申訴）",
   [c.id for c, _a in pend] == [cz.id], f"｜{[c.id for c, _a in pend]}")

# 還在等證人的不該被搶著複審
m.note_ask(cz.id, m.APPEAL_WITNESS, 1402, "證人")
ck("還在等證人時不會提前複審", m.appeals_awaiting_review(minutes=10) == [])
m.record_answer(cz.id, 1402, "我有看到")
ck("證人回了就可以複審", len(m.appeals_awaiting_review(minutes=10)) == 1)

m.save_review(apz.id, m.APPEAL_KEEP, "沒有新理由", 0.9)
ck("複審過就不再撈到", m.appeals_awaiting_review(minutes=10) == [])

src5 = (ROOT / "main.py").read_text()
seg5 = src5[src5.index("class AppealModal"):src5.index("class WitnessNameModal")]
ck("**Modal 送出當下就把申訴存下來**", "moderation.open_appeal(case.id" in seg5)
ck("私訊判斷改看這次互動在不在私訊",
   "in_dm=interaction.guild is None" in seg5)

print("  ── 「我要申訴」的三種回答 ──")
cs1, _ = m.open_case(guild_id=G, reporter_id=1500, reporter_name="A",
                     target_id=1501, target_name="還沒申訴的", subject="x")
m.set_status(cs1.id, m.UPHELD, verdict="記 1 點")
ck("還沒申訴 → 找得到可申訴的案子", m.appealable_for(1501) is not None)
ck("還沒申訴 → 沒有申訴紀錄", m.appeal_status_for(1501) is None)

ap1 = m.open_appeal(cs1.id, 1501, "我覺得判錯了")
ck("申訴中 → 不能再申訴一次", m.appealable_for(1501) is None)
got = m.appeal_status_for(1501)
ck("**申訴中 → 查得到那件申訴**（不能回「你沒有可申訴的處置」）",
   got is not None and got[1].id == ap1.id)
ck("狀態說「正在重新看」", "重新看一次" in m.appeal_progress(*got))

m.note_ask(cs1.id, m.APPEAL_WITNESS, 1502, "證人小明")
got = m.appeal_status_for(1501)
ck("有證人未回 → 狀態說在等證人", "在等你找的證人" in m.appeal_progress(*got))
m.record_answer(cs1.id, 1502, "我有看到")
m.save_review(ap1.id, m.APPEAL_KEEP, "沒有新理由", 0.9)
got = m.appeal_status_for(1501)
ck("複審完但還沒裁決 → 說等管理員", "等管理員" in m.appeal_progress(*got))

m.decide_appeal(ap1.id, m.APPEAL_REDUCE, by=7)
got = m.appeal_status_for(1501)
ck("有結果 → 講結果", "減輕" in m.appeal_progress(*got))

src6 = (ROOT / "main.py").read_text()
ck("入口有分流", "_appeal_entry" in src6 and "appeal_status_for" in src6)

print("  ── 事後補充證人 ──")
cb2, _ = m.open_case(guild_id=G, reporter_id=1600, reporter_name="A",
                     target_id=1601, target_name="被罰的", subject="他罵人")
m.warn(guild_id=G, user_id=1601, user_name="被罰的", reason="x",
       points=1, case_id=cb2.id)
m.set_status(cb2.id, m.UPHELD, verdict="記 1 點")
apb = m.open_appeal(cb2.id, 1601, "我覺得判錯了")
m.save_review(apb.id, m.APPEAL_KEEP, "沒有新理由", 0.9)

got = m.appeal_status_for(1601)
ck("複審完但還沒裁決 → 還找得到那件申訴", got is not None and not got[1].decided)

m.note_ask(cb2.id, m.APPEAL_WITNESS, 1602, "後來想到的證人")
ck("補進來的證人算在申訴上", len(m.appeal_witnesses(m.get_case(cb2.id))) == 1)
ck("還在等他 → 申訴還沒準備好", not m.appeal_ready(m.get_case(cb2.id)))
ck("等證人期間不會被掃去重複複審",
   [c.id for c, _a in m.appeals_awaiting_review(minutes=0)] != [cb2.id])
m.record_answer(cb2.id, 1602, "我看到他先被嗆")
ck("證人回了 → 可以重新看一次", m.appeal_ready(m.get_case(cb2.id)))
ctx2 = m.appeal_context(m.get_case(cb2.id), m.appeal_of(cb2.id))
ck("**新證人的說法會進第二次複審**", "先被嗆" in ctx2)

m.decide_appeal(apb.id, m.APPEAL_KEEP, by=9)
got = m.appeal_status_for(1601)
ck("已經裁決的就不能再補", got[1].decided)

src7 = (ROOT / "main.py").read_text()
ck("補充證人的按鈕是持久化的（他可能隔天才想到）",
   'custom_id="mod:appeal:addwit"' in src7
   and "bot.add_view(AppealAddWitnessView())" in src7)
ck("已經問過的人不會被重複打擾",
   "我已經問過了" in src7 and "APPEAL_WITNESS" in src7)

print()
print(f"  {'全部通過 ✅' if all(ok) else '有失敗 ❌'}（{sum(ok)}/{len(ok)}）")
sys.exit(0 if all(ok) else 1)
