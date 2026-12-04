"""用講的開投票 🗳️

    「幫我在 #閒聊 開個投票，問大家週末要不要去看電影，選去、不去、再說」

開出來的是 **Discord 原生投票**（`discord.Poll`），不是自己刻的按鈕 ——
計票、進度條、到期自動結算、誰投了什麼都由 Discord 處理。自己刻一套
就要自己存票、自己防重複投、重開機還要記得把 View 掛回去，而且長得比較醜。

## 奈奈不該變成繞過權限的管道

這是這個模組最重要的一條規則：**你自己在那個頻道發得了言，才能請她在那裡
開投票。** 不然就變成「我進不去 #公告，但我可以叫奈奈幫我在裡面貼東西」——
她有的權限會變成每個人的權限。

所以 `may_open()` 檢查的是**開投票那個人**在目標頻道的權限，不是奈奈的。
奈奈自己發不出去是另一回事，那個也要檢查，但兩個都要過。

## 為什麼要先確認

Discord 的投票**貼出去就不能改**（只能結束或刪掉）。題目或選項被聽岔了，
就是在那個頻道留一則錯的投票，而且所有人都收到通知了。
所以先給他看一張預覽卡，按了才真的貼 —— 跟改設定同一個道理。

## 投完之後自動接著做 🤖

    「開投票問大家週六要去哪間餐廳，投完之後幫我去訂位」

投票到期 → 她算出票最高的那個 → 把結果貼出來 → **自動接著去開瀏覽器做那件事**，
而且會把投票結果填進任務裡（「幫我訂位」會變成「幫我訂位（大家投的是：XX 餐廳）」）。

幾件刻意的事：

  • **平手不做。** 兩個選項一樣高票就只公布結果，問開投票的人要哪一個。
    自動照著擲硬幣的結果去訂位，錯了是真的訂到別家餐廳。
  • **沒人投也不做。**
  • **最後送出那一下還是要人按。** browser.py 本來就有這條紅線
    （「送出前一定要本人確認」），不會因為這次是投票觸發的就跳過 ——
    她會一路開到填好表單、停在送出那一步 tag 開投票的人。
    無人看管的機器人拿別人的姓名電話去送真的訂位，不是自動化，是意外產生器。
  • **只有開投票的人能掛後續任務**，而且那個任務是用他的身分跑的。

## 一個人代表幾位 🪑

    「毛毛會帶一位朋友一起去」 → 毛毛那一票算 **2 位**
    「Kt 站三位」             → Kt 那一票算 **3 位**

做法是**換掉**而不是另外加：原本他那一票的 1 位扣掉，換成 2 位。
所以同一個人講兩次不會愈加愈多，而且設回 1 就等於取消。

**他沒投票就不算。** 「毛毛帶一個朋友」的前提是毛毛自己要去 ——
他連投都沒投，那一位朋友也不知道要算到哪個選項上。
這種時候先記著，等他投了自動生效（並且會跟你講一聲他還沒投）。

排名用**人數**排不是票數排：這個功能存在的理由就是「要訂幾個位子」，
人多的那一家才是該訂的那一家。

## 存什麼、不存什麼

**哪些投票是誰開的，記在投票訊息本身**（內容裡那行「某某開的投票」），
不另外存 —— Discord 已經存了，多存一份就多一個會不一致的地方。

**只有「掛了後續任務」的投票才進資料庫。** 那種必須有一份待辦清單：
排程每幾分鐘要知道「有沒有哪個投票到期了該接著做事」，
總不能每次去掃所有頻道的歷史。沒掛任務的投票一個位元組都不存。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import discord

import config

logger = logging.getLogger("nana.polls")

_DB_PATH = Path(__file__).parent / "nana_polls.db"

PENDING, DONE, SKIPPED = "pending", "done", "skipped"

#: 貼在投票訊息裡的那行小字，同時也是「誰開的」這筆紀錄。
#: 用 Discord 的 `-#` 小字語法，看得到但不搶戲。
OPENER_MARK = "-# 🗳️ <@{user_id}> 請我開的投票"
_OPENER_RE = re.compile(r"-# 🗳️ <@!?(\d+)> 請我開的投票")


# ── 後續任務的待辦清單 ──────────────────────────────────
# **只有掛了後續任務的投票才會進來。** 排程每幾分鐘要知道「有沒有哪個投票
# 到期了該接著做事」，總不能每次去掃所有頻道的歷史。

def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(_DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE IF NOT EXISTS followups (
            message_id INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL,
            guild_id   INTEGER NOT NULL,
            opener_id  INTEGER NOT NULL,
            question   TEXT NOT NULL,
            task       TEXT NOT NULL,
            ends_at    TEXT NOT NULL,     -- ISO8601，本機時間
            status     TEXT NOT NULL DEFAULT 'pending',
            note       TEXT,
            created_at TEXT
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_poll_due "
              "ON followups(status, ends_at)")
    return c


def _ensure_seats(c: sqlite3.Connection) -> None:
    c.execute("""
        CREATE TABLE IF NOT EXISTS seats (
            message_id INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            seats      INTEGER NOT NULL,
            set_by     INTEGER,
            set_at     TEXT,
            PRIMARY KEY (message_id, user_id)
        )""")


# ── 訂位要用的個資 ─────────────────────────────────────
# **這張表裡是真人的姓名電話。** 幾條紅線寫在程式裡，不是寫在 prompt：
#   • 只在**私訊**裡收（公開頻道問個資本身就是外洩）
#   • **永遠不進 log**（連長度都不記）
#   • 一用完就刪：訂位跑完、投票取消、投票被刪，任何一個都刪
#   • 不寫進對話歷史，所以模型下一輪不會自己複述出來

def _ensure_identity(c: sqlite3.Connection) -> None:
    c.execute("""
        CREATE TABLE IF NOT EXISTS identities (
            message_id INTEGER PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            data       TEXT NOT NULL,
            created_at TEXT
        )""")


def save_identity(message_id: int, user_id: int, data: str) -> bool:
    """記下訂位要填的資料。回 False 代表沒存成（呼叫端要自己再問一次）。"""
    data = (data or "").strip()[:config.POLL_IDENTITY_MAX]
    if not data:
        return False
    try:
        with _connect() as c:
            _ensure_identity(c)
            c.execute(
                "INSERT OR REPLACE INTO identities"
                " (message_id, user_id, data, created_at) VALUES (?,?,?,?)",
                (message_id, user_id, data,
                 datetime.now().isoformat(timespec="seconds")))
        return True
    except sqlite3.Error as e:
        # 連錯誤訊息都不要帶到 data
        logger.warning("存訂位資料失敗：%s", type(e).__name__)
        return False


def identity_for(message_id: int) -> str:
    try:
        with _connect() as c:
            _ensure_identity(c)
            row = c.execute("SELECT data FROM identities WHERE message_id=?",
                            (message_id,)).fetchone()
            return row["data"] if row else ""
    except sqlite3.Error:
        return ""


def drop_identity(message_id: int) -> None:
    """用完就刪。訂完、取消、投票被刪都要走這裡。"""
    try:
        with _connect() as c:
            _ensure_identity(c)
            c.execute("DELETE FROM identities WHERE message_id=?",
                      (message_id,))
    except sqlite3.Error as e:
        logger.warning("刪訂位資料失敗：%s", type(e).__name__)


def set_seats(message_id: int, user_id: int, seats: int,
              by: int | None = None) -> None:
    """某個人在這場投票裡代表幾個人。

    「毛毛站兩位」= 毛毛那一票算兩個人（他帶一個人來）。
    1 就是一般情況，所以設成 1 等於把加權拿掉。
    """
    seats = max(0, min(int(seats), config.POLL_MAX_SEATS))
    try:
        with _connect() as c:
            _ensure_seats(c)
            if seats == 1:
                c.execute("DELETE FROM seats WHERE message_id=? AND user_id=?",
                          (message_id, user_id))
            else:
                c.execute(
                    "INSERT OR REPLACE INTO seats"
                    " (message_id,user_id,seats,set_by,set_at) VALUES (?,?,?,?,?)",
                    (message_id, user_id, seats, by,
                     datetime.now().isoformat(timespec="seconds")))
    except sqlite3.Error as e:
        logger.warning("記不住席次：%s", e)


def seats_for(message_id: int) -> dict[int, int]:
    """這場投票裡所有「一個人代表多個人」的設定。沒有就是空的。"""
    try:
        with _connect() as c:
            _ensure_seats(c)
            rows = c.execute(
                "SELECT user_id, seats FROM seats WHERE message_id=?",
                (message_id,)).fetchall()
        return {r["user_id"]: r["seats"] for r in rows}
    except sqlite3.Error as e:
        logger.warning("讀席次失敗：%s", e)
        return {}


def remember(message_id: int, channel_id: int, guild_id: int, opener_id: int,
             question: str, task: str, ends_at: datetime) -> None:
    try:
        with _connect() as c:
            c.execute(
                "INSERT OR REPLACE INTO followups"
                " (message_id,channel_id,guild_id,opener_id,question,task,"
                "  ends_at,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (message_id, channel_id, guild_id, opener_id, question, task,
                 ends_at.isoformat(timespec="seconds"), PENDING,
                 datetime.now().isoformat(timespec="seconds")))
    except sqlite3.Error as e:
        logger.warning("記不住投票的後續任務：%s", e)


def tracked(message_id: int):
    """這場投票有沒有在追蹤（有後續任務、或有人設過席次）。"""
    try:
        with _connect() as c:
            return c.execute("SELECT * FROM followups WHERE message_id=?",
                             (message_id,)).fetchone()
    except sqlite3.Error:
        return None


def watchlist(limit: int | None = None) -> list[sqlite3.Row]:
    """還沒處理掉的後續任務 —— **包含還沒到期的**。

    不能只撈 `ends_at <= now`：投票可以被提前收掉（用講的、或在 Discord
    介面上自己按結束），那一刻後續任務就該動了，不是等到原本的截止時間。
    py-cord 2.8 沒有「投票結束」這個事件可以聽，所以只能每一輪自己去看。

    清單很短 —— 只有掛了後續任務或設過席次的投票才會進來。
    """
    try:
        with _connect() as c:
            return c.execute(
                "SELECT * FROM followups WHERE status=? ORDER BY ends_at"
                " LIMIT ?",
                (PENDING, int(limit or config.POLL_WATCH_MAX))).fetchall()
    except sqlite3.Error as e:
        logger.warning("讀投票的後續任務失敗：%s", e)
        return []


def settle(message_id: int, status: str, note: str = "") -> None:
    # 不是 DONE 就表示這件事不會做了 —— 個資立刻刪。
    # DONE 的要等任務真的跑完才刪（訂位正要用到它），見 _run_poll_followup
    if status != DONE:
        drop_identity(message_id)
    try:
        with _connect() as c:
            c.execute("UPDATE followups SET status=?, note=? WHERE message_id=?",
                      (status, note[:300], message_id))
    except sqlite3.Error as e:
        logger.warning("更新投票的後續任務失敗：%s", e)


def forget(message_id: int) -> None:
    """投票被刪掉了 —— 後續任務跟著取消，**他的個資也一起刪**。"""
    drop_identity(message_id)
    try:
        with _connect() as c:
            c.execute("DELETE FROM followups WHERE message_id=?", (message_id,))
    except sqlite3.Error as e:
        logger.warning("刪投票的後續任務失敗：%s", e)


# ── 記帳（純記憶體，跟 chime.py 一樣）──────────────────
_user_hits: dict[int, deque[float]] = {}
_channel_hits: dict[int, deque[float]] = {}


def _recent(table: dict[int, deque[float]], key: int, window: int) -> int:
    hits = table.get(key)
    if not hits:
        return 0
    cutoff = time.time() - window
    while hits and hits[0] < cutoff:
        hits.popleft()
    return len(hits)


def take_slot(user_id: int, channel_id: int) -> None:
    """真的貼出去之後才呼叫 —— 取消掉的不該算進額度。"""
    _user_hits.setdefault(user_id, deque()).append(time.time())
    _channel_hits.setdefault(channel_id, deque()).append(time.time())


# ── 把模型回的東西整理成能用的樣子 ──────────────────────

@dataclass
class Spec:
    question: str = ""
    options: list[str] = field(default_factory=list)
    hours: int = 24
    multi: bool = False
    channel: str = ""        # 他講的頻道名字（還沒對應成 id）
    after: str = ""          # 投完之後要接著做的事（空的就是沒有）
    #: 開投票那一刻就講好的席次：[{"who": "毛毛", "seats": 2}, ...]
    #: 名字還沒對應成 member（那要 guild，這個模組連 discord 都沒 import）
    people: list[dict] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


_MENTION = re.compile(r"@everyone|@here|<@!?\d+>|<@&\d+>")


def clean(text: str, limit: int) -> str:
    """拔掉 @ 再截斷。

    **一定要拔 @everyone**：投票的題目是模型從使用者的話裡抄出來的，
    他只要在句子裡寫個 @everyone，就等於借奈奈的權限對全伺服器廣播。
    """
    t = _MENTION.sub("", str(text or ""))
    t = " ".join(t.split())
    return t[:limit].strip()


def read_spec(d: dict) -> Spec:
    """模型回的 JSON → 能貼出去的投票。**所有長度與數量檢查都在這裡。**"""
    sp = Spec()
    sp.question = clean(d.get("question"), config.POLL_QUESTION_MAX)
    if len(sp.question) < 2:
        sp.error = "沒聽出要問什麼"
        return sp

    seen: list[str] = []
    for raw in (d.get("options") or []):
        opt = clean(raw, config.POLL_OPTION_MAX)
        # 去重：模型偶爾會把同一個選項寫兩次，貼出去會變成兩個一樣的按鈕
        if opt and opt not in seen:
            seen.append(opt)
        if len(seen) >= config.POLL_MAX_OPTIONS:
            break
    if len(seen) < 2:
        sp.error = "選項至少要兩個"
        return sp
    sp.options = seen

    # 「目前的人有橋本、我、毛毛（會再帶一位朋友）」—— 開的時候就講好了，
    # 不要丟掉讓他投完再講一次
    for row in (d.get("people") or [])[:config.POLL_MAX_SEAT_ROWS]:
        if not isinstance(row, dict):
            continue
        who = clean(row.get("who"), 60)
        n, _why = read_seats(row)
        if who and n is not None:
            sp.people.append({"who": who, "seats": n})

    try:
        hours = int(float(d.get("hours") or config.POLL_DEFAULT_HOURS))
    except (TypeError, ValueError):
        hours = config.POLL_DEFAULT_HOURS
    sp.hours = max(1, min(hours, config.POLL_MAX_HOURS))
    sp.multi = bool(d.get("multi"))
    sp.channel = str(d.get("channel") or "").strip()
    sp.after = clean(d.get("after"), config.POLL_AFTER_MAX)
    return sp


def build(sp: Spec) -> discord.Poll:
    poll = discord.Poll(question=sp.question, duration=sp.hours,
                        allow_multiselect=sp.multi)
    for opt in sp.options:
        poll.add_answer(opt)
    return poll


def duration_text(hours: int) -> str:
    if hours % 24 == 0 and hours >= 24:
        return f"{hours // 24} 天"
    return f"{hours} 小時"


# ── 能不能開 ────────────────────────────────────────────

@dataclass
class Allowed:
    ok: bool
    why: str = ""


def may_open(author, channel, me) -> Allowed:
    """這個人能不能請奈奈在這個頻道開投票。

    兩邊都要過：**他自己在那裡講得了話**（不然就是借她的權限），
    而且**她在那裡也發得出東西**。
    """
    if not config.POLL_ENABLED:
        return Allowed(False, "投票功能目前是關的")
    if channel is None:
        return Allowed(False, "找不到那個頻道")
    guild = getattr(channel, "guild", None)
    if guild is None:
        return Allowed(False, "投票只能開在伺服器的頻道裡，私訊沒辦法")

    try:
        his = channel.permissions_for(author)
    except Exception:  # noqa: BLE001
        return Allowed(False, "看不出你在那個頻道的權限")
    if not (his.view_channel and his.send_messages):
        # 講法刻意不講「你沒權限」——他可能根本不知道有那個頻道，
        # 確認一個私密頻道存不存在，本身就是洩漏。
        return Allowed(False, "那個頻道我沒辦法幫你開投票")

    mine = channel.permissions_for(me)
    if not (mine.view_channel and mine.send_messages):
        return Allowed(False, "我在那個頻道沒辦法發言")

    if _recent(_user_hits, author.id, config.POLL_USER_WINDOW_S) \
            >= config.POLL_MAX_PER_USER:
        return Allowed(False, "你剛剛開過投票了，等一下再開")
    if _recent(_channel_hits, channel.id, config.POLL_CHANNEL_WINDOW_S) \
            >= config.POLL_MAX_PER_CHANNEL:
        return Allowed(False, "那個頻道最近的投票有點多了")
    return Allowed(True)


# ── 結束投票 ────────────────────────────────────────────

def opener_of(message: discord.Message) -> int | None:
    """這則投票是誰請她開的（從訊息內容讀回來，不另外存）。"""
    m = _OPENER_RE.search(message.content or "")
    return int(m.group(1)) if m else None


def may_end(message: discord.Message, user, me_id: int) -> Allowed:
    """誰能結束一個投票：**開的人本人，或那個頻道的管理員。**

    路人不行 —— 投票進行到一半被不相干的人關掉，跟刪別人的貼文差不多。
    """
    if message.author.id != me_id or message.poll is None:
        return Allowed(False, "那不是我開的投票")
    if getattr(message.poll, "is_finalized", lambda: False)():
        return Allowed(False, "那個投票已經結束了")
    if opener_of(message) == user.id:
        return Allowed(True)
    perms = message.channel.permissions_for(user)
    if perms.manage_messages:
        return Allowed(True)
    return Allowed(False, "那是別人開的投票，只有他本人或管理員能結束")


# ── 一個人代表幾位 ──────────────────────────────────────

def read_seats(d: dict) -> tuple[int | None, str]:
    """模型回的東西 → 這個人算幾位。

    兩種講法都要認：
      • **絕對**「站兩位」「算三個」      → seats: 2 / 3
      • **相對**「帶一位朋友」「+1」      → plus: 1 → 等於 2 位
      • **退出**「我不去了」              → seats: 0（票留著但不算人數）
    """
    raw_seats, raw_plus = d.get("seats"), d.get("plus")
    try:
        if raw_plus not in (None, ""):
            n = 1 + int(float(raw_plus))
        elif raw_seats not in (None, ""):
            n = int(float(raw_seats))
        else:
            return None, "沒聽出是幾位"
    except (TypeError, ValueError):
        return None, "沒聽出是幾位"
    # 0 是合法的：「我不去了」—— 票留著但不算人數。
    # 直接把票刪掉是做不到的（那是他自己的投票），所以用 0 位表達。
    if n < 0:
        return None, "不能是負的"
    if n > config.POLL_MAX_SEATS:
        return None, f"一個人最多算 {config.POLL_MAX_SEATS} 位"
    return n, ""


def may_set_seats(actor, target_id: int, opener_id: int | None,
                  channel) -> Allowed:
    """誰能說「某某代表幾位」。

    開投票的人、管理員、或**他本人講自己**。
    路人不行 —— 這個數字會變成真的訂位人數，不該讓不相干的人改。
    """
    if actor.id == target_id:
        return Allowed(True)
    if opener_id is not None and actor.id == opener_id:
        return Allowed(True)
    try:
        if channel.permissions_for(actor).manage_messages:
            return Allowed(True)
    except Exception:  # noqa: BLE001
        pass
    return Allowed(False, "這個投票不是你開的，只有開的人、管理員或他本人能改")


async def has_voted(poll, user_id: int) -> bool | None:
    """他投了沒。撈不到就回 None（不知道），不要猜成 False。"""
    try:
        for a in getattr(poll, "answers", []) or []:
            async for voter in a.voters():
                if voter.id == user_id:
                    return True
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("🗳️ 查不到誰投過票：%s", e)
        return None


# ── 開票 ────────────────────────────────────────────────

@dataclass
class Tally:
    winners: list[str] = field(default_factory=list)   # 最高票的（可能不只一個）
    counts: list[tuple[str, int]] = field(default_factory=list)   # (選項, 票數)
    heads: dict[str, int] = field(default_factory=dict)           # 選項 → 人數
    total: int = 0            # 總票數
    weighted: bool = False    # 有沒有人代表多個人

    @property
    def tied(self) -> bool:
        return len(self.winners) > 1

    @property
    def nobody_voted(self) -> bool:
        return self.total == 0 or not self.winners

    def head_count(self, option: str) -> int:
        """這個選項代表幾個人（沒有加權的話就等於票數）。"""
        return self.heads.get(option, dict(self.counts).get(option, 0))

    @property
    def winner_heads(self) -> int:
        return sum(self.head_count(w) for w in self.winners)

    def text(self) -> str:
        if self.nobody_voted:
            return "（沒有人投票）"
        lines = []
        for t, n in self.counts:
            mark = "🏆" if t in self.winners else "・"
            heads = self.head_count(t)
            # 人數跟票數一樣的時候不要重複講，那只是噪音
            extra = f"（{heads} 位）" if self.weighted and heads != n else ""
            lines.append(f"{mark} **{t}** — {n} 票{extra}")
        return "\n".join(lines)


def _rank(out: "Tally") -> None:
    """排名用**人數**排，不是票數。

    有人代表兩位的時候，兩者會不一樣 —— 而這個功能存在的理由就是
    「要訂幾個位子」，所以人多的那個才是該訂的那一家。
    """
    out.counts.sort(key=lambda x: (-out.head_count(x[0]), -x[1]))
    out.total = sum(n for _, n in out.counts)
    live = [(t, out.head_count(t)) for t, n in out.counts if n > 0]
    if live:
        top = max(h for _, h in live)
        out.winners = [t for t, h in live if h == top]


async def tally(poll, seats: dict[int, int] | None = None) -> Tally:
    """把 Discord 的計票結果整理成「誰贏了、幾個人」。

    沒有人被設過席次時走**便宜的那條路** —— 直接用 Discord 給的票數，
    一次 API 都不用打。有席次加權才去撈「誰投了什麼」。
    """
    out = Tally()
    answers = list(getattr(poll, "answers", []) or [])
    for a in answers:
        out.counts.append((str(a.text), int(a.count or 0)))

    if not seats:
        _rank(out)
        return out

    out.weighted = True
    for a in answers:
        text = str(a.text)
        total = 0
        try:
            async for voter in a.voters():
                total += seats.get(voter.id, 1)
        except Exception as e:  # noqa: BLE001
            # 撈不到投票的人就退回票數 —— 少一點精確度，但不能整個開不了票
            logger.warning("🗳️ 撈不到「%s」的投票者（改用票數）：%s", text, e)
            total = int(a.count or 0)
        out.heads[text] = total
    _rank(out)
    return out


def should_run(t: Tally) -> tuple[bool, str]:
    """開完票之後，那個後續任務該不該做。

    **平手不做、沒人投不做。** 自動照著擲硬幣的結果去訂位，
    錯了是真的訂到別家餐廳、用的是別人的名字和電話。
    這種時候回去問一句的成本，遠低於訂錯的成本。
    """
    if t.nobody_voted:
        return False, "沒有人投票，所以我沒有接著做那件事"
    if t.tied:
        return False, ("最高票平手了（" + "、".join(t.winners) + "），"
                       "我不想自己挑一個就去做 —— 你決定哪一個，再跟我說一聲")
    return True, ""


#: 後續任務裡的**佔位符** —— 投票結果會原地填進去。
#: 中英文、全形半形括號都認，因為他會怎麼打誰也說不準。
PLACEHOLDER = re.compile(
    r"[{｛【\[]\s*(?:結果|投票結果|選項|得票|第一名|winner|result|option)\s*[}｝】\]]")

#: 預覽卡上示範用的字樣（還不知道誰會贏的時候顯示這個）
PLACEHOLDER_DEMO = "投票結果"


def has_placeholder(task: str) -> bool:
    return bool(PLACEHOLDER.search(task or ""))


def fill(task: str, winner: str) -> str:
    """把佔位符換成實際的得票選項。

    有佔位符就**原地替換** —— 他寫「去 {結果} 的官網訂位」，
    填出來就是「去鼎泰豐的官網訂位」，一句通順的指令。

    沒寫佔位符的話在後面補一段說明，不要硬塞進句子裡 ——
    「幫我訂位」自動變成「幫我鼎泰豐訂位」會比原本更難懂。
    """
    task = task or ""
    if has_placeholder(task):
        out = PLACEHOLDER.sub(lambda _: winner, task)
        # 模型常常自己補空格（「去 {結果} 的官網」）—— 中文夾空格讀起來卡，
        # 兩邊都是中文字才收掉，英文店名的空格要留著
        return re.sub(r"(?<=[\u4e00-\u9fff]) +(?=[\u4e00-\u9fff])", "", out)
    return f"{task}（投票結果是「{winner}」）"


def preview(task: str) -> str:
    """預覽卡上顯示的樣子：佔位符換成「投票結果」。"""
    return fill(task, PLACEHOLDER_DEMO) if has_placeholder(task) else task


_HINT_LEAD = re.compile(r"^\s*(幫我|我要|請你|請|麻煩|然後)+\s*")
_HINT_GO = re.compile(r"^\s*(去|到|上|再去)+\s*")


def search_hint(after: str) -> str:
    """從「去鼎泰豐的官網訂位」挖出可以拿去搜的字：「鼎泰豐 官網訂位」。

    **一定要給。** 不給的話 browser.py 只好拿整張工單去搜，
    而工單是寫給模型看的一大段指示 —— 丟進搜尋引擎只會得到一堆垃圾。
    """
    t = PLACEHOLDER.sub(" ", after or "")
    t = re.sub(r"[，,。.!！?？、「」（）()\n]+", " ", t)
    t = _HINT_GO.sub("", _HINT_LEAD.sub("", t))
    t = t.replace("的官網", " ").replace("的網站", " ")
    t = t.replace("官方網站", "").replace("官網", "")
    t = " ".join(t.split())
    # **要搜的是「訂位連結」不是「官網」。** 很多店的訂位根本不在自己官網上
    # （inline、EZTABLE、FunNow 這類外部系統），搜官網只會搜到首頁，
    # 然後它就開始在首頁和它猜的 /reservation/ 之間來回跳。
    for word, add in (("訂位", "線上訂位"), ("預約", "線上預約"),
                      ("報名", "報名網址"), ("掛號", "線上掛號"),
                      ("訂票", "訂票")):
        if word in t:
            t = t.replace(word, "").strip() + " " + add
            break
    return " ".join(t.split())[:60]


def precheck_task(after: str, question: str, heads: int = 0) -> str:
    """**開投票之前**先去確認那件事做不做得成。

    順序是他定的：先查有沒有位 → 再問個資 → 才開投票。理由很直接 ——
    那天根本沒位的話，叫一千個人投票是白費工，投完也只能回來跟他說沒位。

    這裡**只准查**。人數還沒出來（投票還沒開），這時候填表單送出去
    一定是錯的人數。
    """
    want = preview(after) if has_placeholder(after) else after
    head_line = (f"大概 **{heads} 位**（實際人數要等投票結果，可能更多）"
                 if heads else "人數還不確定")
    return (
        f"先去確認一件事：**{want}** 這件事現在做不做得成。\n\n"
        f"（背景：他要開投票統計「{question}」，{head_line}。\n"
        f"　投票還沒開，所以**現在不是去訂的時候**。）\n\n"
        f"請照這個順序：\n"
        "1. **先用搜尋找到訂位的連結**，不要自己猜官網的網址。"
        "很多店的訂位根本不在自己官網上（inline、EZTABLE、FunNow 這種"
        "外部系統），猜 /reservation/ 這種路徑只會被踢回首頁，"
        "然後你就會在首頁和那一頁之間來回跳。\n"
        "　搜尋結果裡**優先點訂位系統本身**（inline、EZTABLE、FunNow、"
        "OpenTable、或店家自己的網域）。**部落格、食記、新聞先跳過** —— "
        "那種文章常常是一兩年前寫的，而且又臭又長。\n"
        "　只有在**完全找不到訂位系統**的時候，才點一篇文章確認"
        "「這家到底能不能線上訂」，確認完就回報，不要在文章裡繼續翻。\n"
        "2. 進到訂位頁之後**只要查有沒有位子／名額**，"
        "看可選日期、空位表都可以。\n"
        "3. **絕對不要送出任何表單、不要真的訂下去、不要填他的個人資料。**"
        "這一趟只是確認，人數都還沒出來。\n"
        "4. 搜了也找不到線上訂位的話就講「查不到線上訂位」，"
        "不要自己亂猜有沒有位，也不要一直在同幾頁之間繞。\n\n"
        f"回報的時候講清楚：**那天那個時段到底有沒有位**、"
        f"最多可以訂幾位、有沒有什麼限制（低消、時限、要訂金）。"
    )


def task_with_result(task: str, winner: str, question: str,
                     heads: int = 0, identity: str = "",
                     public: bool = False) -> str:
    """填好佔位符，再把這件事變成一張清楚的工單。

    **人數一定要寫進去。** 後續任務十之八九是訂位／報名這種要填人數的事，
    少了這個數字模型只能自己猜一個 —— 而它猜的那個會變成真的訂位。

    **「先查有沒有位」也一定要寫。** 不寫的話它會直接衝到表單去填，
    填到一半才發現當天客滿，而使用者看到的是一個卡在半路的任務。
    先查再訂，沒位就回來講一聲，比訂到一半卡住有用得多。
    """
    body = fill(task, winner)
    head_line = f"、總共 **{heads} 位**" if heads else ""
    people = str(heads) if heads else "（還不知道，要問他）"
    return (
        f"{body}\n"
        f"\n（背景：這是一場投票的結果。問的是「{question}」，"
        f"大家投出來的是「{winner}」{head_line}。就照這個結果去做。）\n"
        f"\n請照這個順序：\n"
        f"1. **先用搜尋找到訂位連結**（不要猜官網路徑，很多店是用 inline、"
        f"EZTABLE 這種外部系統）。搜尋結果裡**優先點訂位系統本身**，"
        f"部落格、食記、新聞先跳過。進去**先查有沒有位子**（{people} 位）。"
        f"還沒確定日期時間就先問他。\n"
        + (f"2. 有位子 → 填資料。**他的資料在這裡，照抄就好**：\n{identity}\n"
           "　這裡沒有的欄位**問他本人**，絕對不要自己編一個。\n"
           if identity else
           "2. 有位子 → 填資料。需要姓名、電話這種個人資料時**問他本人**，"
           "絕對不要自己編一個。\n") +
        "3. **送出之前一定要先問過他**，他說可以才按下去。\n"
        "4. **沒有位子 → 不要硬訂、也不要自己改日期或改人數。** "
        "回來跟他講「那天沒位了」，讓他決定要換時間還是換一家。\n"
        + ("\n**這是公開頻道，很多人看得到。** 他的姓名電話照填沒關係，"
           "但**不要在回報裡把它們念出來**；還缺什麼資料就**私訊**問他，"
           "不要在這個頻道問。\n" if public else "")
        + "\n不管最後有沒有訂成，都要跟他講結果。")
