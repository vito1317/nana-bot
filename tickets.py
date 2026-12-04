"""
AI 客服單 🎫

使用者開一張單（右鍵某則訊息「回報這則訊息」，或用 /ticket 問一般問題），
奈奈用 AI 判斷要怎麼處理，能回答的直接回答，該處置的就處置 —— 包含**刪掉那則訊息**。

## 刪別人的訊息這件事

這是整支模組唯一真正危險的能力：Discord 的訊息刪掉就沒了，沒有還原 API。
所以這裡的設計不是「要不要信任模型」，而是**讓誤判可以救回來**：

  1. **刪之前先備份** —— 原文、作者、時間、附件網址全部寫進 ticket_actions。
  2. **刪之後立刻通知管理員**，附上「↩ 還原」按鈕：把備份的內容用引用的形式重貼回去，
     並標記這次處置被撤銷。救不回來的只有附件（Discord 的附件網址會過期），
     這一點在通知裡會誠實講出來。
  3. **每一步都留稽核**：誰檢舉、AI 判了什麼、信心多少、誰撤銷的。

## 硬規則寫死在程式裡，不靠模型自律

沿用 browser.py 的做法。模型只在一個被框死的空間裡做選擇，下面這些**它說什麼都沒用**：

  • 管理員／版主的訊息一律不自動刪 —— 降級成等人確認
  • 檢舉人就是作者本人的話不處理（自己的訊息自己刪，不需要 AI）
  • 太舊的訊息不刪（預設 48 小時）—— 翻舊帳式的檢舉交給人判斷
  • 一張單最多自動刪幾則、全伺服器每小時最多刪幾則，都有上限
     （不然這個功能會變成「用檢舉來洗掉別人發言」的武器）
  • 信心不足就不刪
  • 保護頻道（公告、規則）裡一律不刪
  • 奈奈自己沒有管理訊息權限時當然也不刪

被擋下來的情況不是「什麼都不做」，而是**降級成通知管理員**，由人決定。
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import discord

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.tickets")

_DB_PATH = Path(__file__).parent / "nana_tickets.db"

# 單的狀態
OPEN = "open"            # 開著，奈奈在處理
WAITING = "waiting"      # 等管理員決定（AI 判斷過但沒有權限自己執行）
RESOLVED = "resolved"    # 處理完了
CLOSED = "closed"        # 關掉（使用者自己關或管理員關）

# 動作
ACT_REPLY = "reply"              # 只是回話
ACT_NOTIFY = "notify_staff"      # 通知管理員
ACT_DELETE = "delete_message"    # 刪掉被檢舉的訊息
ACT_ESCALATE = "escalate"        # 這件事奈奈處理不了，交給人


# ── 資料層 ─────────────────────────────────────────────

def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tickets (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            user_name    TEXT,
            guild_id     INTEGER,
            channel_id   INTEGER,
            subject      TEXT NOT NULL,
            category     TEXT,
            status       TEXT NOT NULL DEFAULT 'open',
            target_message_id INTEGER,
            target_user_id    INTEGER,
            target_user_name  TEXT,
            staff_message_id  INTEGER,
            created_at   REAL NOT NULL,
            updated_at   REAL NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_user ON tickets(user_id, status)")
    # 後加的欄位要用 ALTER 補 —— 已經在跑的資料庫不會因為 CREATE TABLE 改了就跟著變。
    # 私密討論串：客服單如果需要繼續談，會開一個只有當事人和管理員看得到的串。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tickets)")}
    if "thread_id" not in cols:
        conn.execute("ALTER TABLE tickets ADD COLUMN thread_id INTEGER")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ticket_messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id  INTEGER NOT NULL,
            role       TEXT NOT NULL,
            author     TEXT,
            content    TEXT NOT NULL,
            created_at REAL NOT NULL
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tmsg ON ticket_messages(ticket_id, id)")
    # 稽核＋備份。刪掉的訊息原文就存在 payload 裡，還原靠它。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ticket_actions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id   INTEGER NOT NULL,
            action      TEXT NOT NULL,
            actor       TEXT NOT NULL,
            reason      TEXT,
            confidence  REAL,
            payload     TEXT,
            created_at  REAL NOT NULL,
            undone_at   REAL,
            undone_by   INTEGER
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tact ON ticket_actions(ticket_id, id)")
    # 濫用紀錄：累計幾次垃圾單、被禁止開單到什麼時候。
    # 獨立一張表是因為它跟「單」無關 —— 被擋下來的垃圾根本沒有建單。
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ticket_strikes (
            user_id      INTEGER PRIMARY KEY,
            strikes      INTEGER NOT NULL DEFAULT 0,
            last_at      REAL,
            banned_until REAL,
            note         TEXT
        )""")
    return conn


@dataclass
class Ticket:
    id: int
    user_id: int
    user_name: str
    guild_id: int | None
    channel_id: int | None
    subject: str
    category: str | None
    status: str
    target_message_id: int | None
    target_user_id: int | None
    target_user_name: str | None
    staff_message_id: int | None
    thread_id: int | None
    created_at: float

    @property
    def is_report(self) -> bool:
        """這張單是不是在檢舉某一則訊息。"""
        return self.target_message_id is not None


def _row(r: sqlite3.Row) -> Ticket:
    return Ticket(
        id=r["id"], user_id=r["user_id"], user_name=r["user_name"] or "",
        guild_id=r["guild_id"], channel_id=r["channel_id"],
        subject=r["subject"], category=r["category"], status=r["status"],
        target_message_id=r["target_message_id"], target_user_id=r["target_user_id"],
        target_user_name=r["target_user_name"], staff_message_id=r["staff_message_id"],
        thread_id=r["thread_id"] if "thread_id" in r.keys() else None,
        created_at=r["created_at"],
    )


def create(*, user_id: int, user_name: str, subject: str,
           guild_id: int | None = None, channel_id: int | None = None,
           target_message_id: int | None = None,
           target_user_id: int | None = None,
           target_user_name: str | None = None) -> Ticket:
    now = time.time()
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO tickets (user_id,user_name,guild_id,channel_id,subject,"
            "status,target_message_id,target_user_id,target_user_name,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, user_name, guild_id, channel_id, subject[:1000], OPEN,
             target_message_id, target_user_id, target_user_name, now, now))
        tid = cur.lastrowid
        c.execute("INSERT INTO ticket_messages (ticket_id,role,author,content,created_at)"
                  " VALUES (?,?,?,?,?)", (tid, "user", user_name, subject[:4000], now))
        row = c.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    logger.info("🎫 開單 #%d │ %s（%d）│ %s", tid, user_name, user_id, subject[:60])
    return _row(row)


def get(ticket_id: int) -> Ticket | None:
    with _connect() as c:
        row = c.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    return _row(row) if row else None


def by_staff_message(message_id: int) -> Ticket | None:
    with _connect() as c:
        row = c.execute("SELECT * FROM tickets WHERE staff_message_id=?",
                        (message_id,)).fetchone()
    return _row(row) if row else None


def open_for(user_id: int, guild_id: int | None) -> list[Ticket]:
    # guild_id IS ? 而不是 =：SQLite 的 = NULL 永遠不成立，
    # 用 IS 才能讓私訊開的單（guild_id 為 NULL）也對得上自己。
    with _connect() as c:
        rows = c.execute("SELECT * FROM tickets"
                         " WHERE user_id=? AND guild_id IS ? AND status IN (?,?)"
                         " ORDER BY id DESC", (user_id, guild_id, OPEN, WAITING)).fetchall()
    return [_row(r) for r in rows]


def open_for_all(user_id: int, guild_id: int | None, limit: int = 15) -> list[Ticket]:
    """某個人在**這個伺服器**開過的所有單（含已結案）。

    open_for() 只回進行中的，那是拿來擋「同時開太多張」用的；
    使用者要看的是自己的歷史，結案的也要看得到。

    一定要限定 guild：同一個人可能在好幾台伺服器都開過單，把 A 服的單
    列在 B 服等於把他在別處的求助內容搬過來給這裡的人看。
    """
    with _connect() as c:
        rows = c.execute("SELECT * FROM tickets WHERE user_id=? AND guild_id IS ?"
                         " ORDER BY id DESC LIMIT ?",
                         (user_id, guild_id, max(limit, 1))).fetchall()
    return [_row(r) for r in rows]


def recent(limit: int = 10) -> list[Ticket]:
    with _connect() as c:
        rows = c.execute("SELECT * FROM tickets ORDER BY id DESC LIMIT ?",
                         (max(limit, 1),)).fetchall()
    return [_row(r) for r in rows]


def set_status(ticket_id: int, status: str) -> None:
    with _connect() as c:
        c.execute("UPDATE tickets SET status=?, updated_at=? WHERE id=?",
                  (status, time.time(), ticket_id))


def set_category(ticket_id: int, category: str) -> None:
    with _connect() as c:
        c.execute("UPDATE tickets SET category=?, updated_at=? WHERE id=?",
                  (category[:40], time.time(), ticket_id))


def set_staff_message(ticket_id: int, message_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE tickets SET staff_message_id=? WHERE id=?",
                  (message_id, ticket_id))


def set_thread(ticket_id: int, thread_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE tickets SET thread_id=?, updated_at=? WHERE id=?",
                  (thread_id, time.time(), ticket_id))


def stranded(min_age_seconds: float = 120) -> list[Ticket]:
    """開著、但奈奈一句話都還沒回的單。

    正常流程幾秒內就會有回覆，所以只要撐過 min_age_seconds 還沒有 nana 的訊息，
    就代表那一輪判斷沒跑完 —— 多半是中途重啟或模型卡住。這種單不會有人再碰它：
    開單的人看到「🟢 處理中」以為還在跑，管理員那邊也沒有通知（通知是判斷完才發的）。
    實測單 #12 就這樣停在原地，最後是使用者自己來問「為啥沒有討論串」。
    """
    cutoff = time.time() - max(min_age_seconds, 0)
    with _connect() as c:
        rows = c.execute(
            "SELECT t.* FROM tickets t WHERE t.status=? AND t.created_at < ?"
            " AND NOT EXISTS (SELECT 1 FROM ticket_messages m"
            "                 WHERE m.ticket_id=t.id AND m.role='nana')"
            " ORDER BY t.id", (OPEN, cutoff)).fetchall()
    return [_row(r) for r in rows]


def by_thread(thread_id: int) -> Ticket | None:
    """討論串裡有人講話時，用這個找出它屬於哪張單。"""
    with _connect() as c:
        row = c.execute("SELECT * FROM tickets WHERE thread_id=?", (thread_id,)).fetchone()
    return _row(row) if row else None


def add_message(ticket_id: int, role: str, author: str, content: str) -> None:
    with _connect() as c:
        c.execute("INSERT INTO ticket_messages (ticket_id,role,author,content,created_at)"
                  " VALUES (?,?,?,?,?)",
                  (ticket_id, role, author, content[:4000], time.time()))
        c.execute("UPDATE tickets SET updated_at=? WHERE id=?", (time.time(), ticket_id))


def history(ticket_id: int, limit: int = 20) -> list[tuple[str, str, str]]:
    with _connect() as c:
        rows = c.execute("SELECT role,author,content FROM ticket_messages"
                         " WHERE ticket_id=? ORDER BY id DESC LIMIT ?",
                         (ticket_id, limit)).fetchall()
    return [(r["role"], r["author"] or "", r["content"]) for r in reversed(rows)]


def log_action(ticket_id: int, action: str, *, actor: str, reason: str = "",
               confidence: float | None = None, payload: dict | None = None) -> int:
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO ticket_actions (ticket_id,action,actor,reason,confidence,payload,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (ticket_id, action, actor, reason[:500], confidence,
             json.dumps(payload or {}, ensure_ascii=False), time.time()))
        return cur.lastrowid


def last_delete_backup(ticket_id: int) -> tuple[int, dict] | None:
    """這張單最後一次刪除的備份（還沒被撤銷的）。回傳 (action_id, payload)。"""
    with _connect() as c:
        row = c.execute(
            "SELECT id,payload FROM ticket_actions WHERE ticket_id=? AND action=?"
            " AND undone_at IS NULL ORDER BY id DESC LIMIT 1",
            (ticket_id, ACT_DELETE)).fetchone()
    if not row:
        return None
    try:
        return row["id"], json.loads(row["payload"] or "{}")
    except json.JSONDecodeError:
        return row["id"], {}


def mark_undone(action_id: int, user_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE ticket_actions SET undone_at=?, undone_by=? WHERE id=?",
                  (time.time(), user_id, action_id))


def deletes_in_last_hour() -> int:
    """全域的刪除次數 —— 這個功能不能變成洗掉別人發言的武器，要有天花板。"""
    since = time.time() - 3600
    with _connect() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM ticket_actions"
                        " WHERE action=? AND created_at>=? AND undone_at IS NULL",
                        (ACT_DELETE, since)).fetchone()
    return int(row["n"] or 0)


def deletes_for_ticket(ticket_id: int) -> int:
    with _connect() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM ticket_actions"
                        " WHERE ticket_id=? AND action=? AND undone_at IS NULL",
                        (ticket_id, ACT_DELETE)).fetchone()
    return int(row["n"] or 0)


def reports_by_user_today(user_id: int, guild_id: int | None) -> int:
    """同一個人今天在**這個伺服器**開了幾張檢舉單 —— 防止拿檢舉當騷擾手段。

    限定 guild 的理由：騷擾發生在人與人共處的那台伺服器，而上限是各伺服器
    自己設的。跨服計算的話，在 A 服檢舉了幾個人就會讓他在 B 服求助不能開單。
    """
    since = time.time() - 86400
    with _connect() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM tickets"
                        " WHERE user_id=? AND guild_id IS ? AND created_at>=?"
                        " AND target_message_id IS NOT NULL",
                        (user_id, guild_id, since)).fetchone()
    return int(row["n"] or 0)


# ── 硬規則：模型說什麼都沒用的那幾條 ──────────────────────

@dataclass
class Verdict:
    """能不能自己動手。allowed=False 時 reason 是給管理員看的原因。"""
    allowed: bool
    reason: str = ""


def _is_staff(member: discord.Member | None) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return bool(perms.manage_guild or perms.manage_messages or perms.administrator)


def may_delete(ticket: Ticket, message: discord.Message | None,
               reporter: discord.Member | discord.User,
               me: discord.Member | None) -> Verdict:
    """奈奈可不可以自己刪掉這則訊息。

    **這裡的每一條都不經過模型。** 模型只負責「這則訊息該不該被處理」，
    「奈奈有沒有資格自己動手」是程式的事 —— 被擋下來的會降級成通知管理員，
    不是什麼都不做。
    """
    if not guild_config.get(getattr(message.guild, "id", None) if message else None,
                            "TICKET_AI_CAN_DELETE"):
        return Verdict(False, "設定上關閉了「讓奈奈自己刪訊息」")

    if message is None:
        return Verdict(False, "找不到那則訊息（可能已經被刪了）")

    # 奈奈自己的訊息隨時可以收回，不受下面那些保護規則限制
    if me is not None and message.author.id == me.id:
        return Verdict(True)

    if message.guild is None:
        return Verdict(False, "私訊裡的訊息沒辦法由機器人刪除")

    if me is None or not message.channel.permissions_for(me).manage_messages:
        return Verdict(False, "奈奈在這個頻道沒有「管理訊息」權限")

    # 自己檢舉自己 —— 那不需要 AI，Discord 本來就能自己刪
    if message.author.id == reporter.id:
        return Verdict(False, "檢舉的是自己的訊息，請直接自行刪除")

    # 管理員／版主的訊息一律不自動刪。這種情況多半牽涉社群治理的判斷，
    # 不是一個聊天機器人該替人做的決定。
    if _is_staff(message.guild.get_member(message.author.id)):
        return Verdict(False, "被檢舉的是管理員／版主，這種事要人來判斷")

    protected = guild_config.get(getattr(message.guild, "id", None),
                                 "TICKET_PROTECTED_CHANNELS") or ()
    if message.channel.id in protected:
        return Verdict(False, "這是受保護的頻道（公告／規則），不自動刪")

    age_hours = (time.time() - message.created_at.timestamp()) / 3600
    if age_hours > config.TICKET_DELETE_MAX_AGE_HOURS:
        return Verdict(
            False,
            f"訊息已經是 {age_hours:.0f} 小時前的了（上限 {config.TICKET_DELETE_MAX_AGE_HOURS} 小時）")

    if deletes_for_ticket(ticket.id) >= config.TICKET_MAX_DELETES_PER_TICKET:
        return Verdict(False, "這張單已經刪到上限了")

    if deletes_in_last_hour() >= config.TICKET_MAX_DELETES_PER_HOUR:
        return Verdict(False, "全伺服器一小時內的自動刪除已達上限")

    if reports_by_user_today(reporter.id, ticket.guild_id) > config.TICKET_MAX_REPORTS_PER_DAY:
        return Verdict(False, "這位檢舉人今天開的檢舉單太多了，先請人看一下")

    return Verdict(True)


def backup_of(message: discord.Message) -> dict:
    """刪之前留下的東西。還原就是靠這包。

    附件只存得到網址，而 Discord 的附件網址會在訊息被刪之後失效 ——
    這一點沒辦法解決，所以要在通知裡誠實講出來，不要讓人以為什麼都救得回來。
    """
    return {
        "message_id": message.id,
        "channel_id": message.channel.id,
        "author_id": message.author.id,
        "author_name": message.author.display_name,
        "content": message.content or "",
        "attachments": [a.url for a in message.attachments],
        "attachment_names": [a.filename for a in message.attachments],
        "sent_at": message.created_at.isoformat(),
        "jump_url": message.jump_url,
    }


# ── AI 判斷 ────────────────────────────────────────────

@dataclass
class Decision:
    reply: str                 # 要回給開單的人的話
    category: str              # harassment / rule_break / question / bug / other
    action: str                # ACT_* 其中之一
    reason: str                # 給管理員看的理由
    confidence: float          # 0~1

    @property
    def wants_delete(self) -> bool:
        return self.action == ACT_DELETE


def _fallback(subject: str) -> Decision:
    """模型壞掉時的退路。

    **一律退到「交給人」而不是「什麼都不做」** —— 開單的人已經開口求助了，
    沉默是最糟的回應；而讓壞掉的模型去決定要不要刪訊息更糟。
    """
    return Decision(
        reply="我收到你的訊息了，但我這邊判斷出了點問題，已經請管理員來看 🙏",
        category="other", action=ACT_ESCALATE,
        reason="AI 判斷失敗，自動轉人工", confidence=0.0,
    )


async def decide(ticket: Ticket, *, quoted: str = "",
                 extra: str = "") -> Decision:
    """問模型這張單該怎麼處理。

    只做一次呼叫：分類、回話、要不要處置全部一起要（這個專案的慣例 —— 同一件事
    不要拆成好幾次模型呼叫）。回傳的 action 還會再過一次硬規則，這裡說了不算。
    """
    convo = "\n".join(f"[{role}] {content}" for role, _a, content in history(ticket.id, 12))

    context = [f"# 這張單\n編號：#{ticket.id}\n開單的人：{ticket.user_name}\n內容：{ticket.subject}"]
    if ticket.is_report:
        context.append(
            f"\n# 他檢舉的訊息\n作者：{ticket.target_user_name}\n"
            f"內容：\n{quoted[:1500] or '（沒有文字，可能只有圖片或附件）'}")
    if convo:
        context.append(f"\n# 到目前為止的對話\n{convo[:2000]}")
    if extra:
        context.append(f"\n{extra}")

    try:
        data = await llm_client.decide_ticket("\n".join(context))
    except Exception as e:  # noqa: BLE001
        logger.warning("🎫 客服單判斷失敗：%s", e)
        return _fallback(ticket.subject)

    if not isinstance(data, dict):
        return _fallback(ticket.subject)

    action = str(data.get("action") or ACT_REPLY)
    if action not in (ACT_REPLY, ACT_NOTIFY, ACT_DELETE, ACT_ESCALATE, ACT_TIMEOUT):
        action = ACT_REPLY

    try:
        confidence = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0

    return Decision(
        reply=str(data.get("reply") or "").strip()[:1800]
              or "我看到你的訊息了，讓我確認一下 🌸",
        category=str(data.get("category") or "other")[:40],
        action=action,
        reason=str(data.get("reason") or "").strip()[:500],
        confidence=max(0.0, min(confidence, 1.0)),
    )


# ── 執行 ───────────────────────────────────────────────

@dataclass
class Outcome:
    """處理完一張單之後發生了什麼。給呼叫端組訊息用。"""
    decision: Decision
    deleted: bool = False
    timed_out: int = 0          # 禁言了幾分鐘（0 = 沒有）
    needs_target: bool = False  # 他在檢舉，但沒指出是哪一則訊息
    blocked_reason: str = ""    # 模型想動手但被硬規則擋下來的原因
    notified_staff: bool = False
    context: str = ""           # 被檢舉訊息前後的相關對話（給管理員看的）


async def context_around(target: discord.Message, *, reporter_id: int,
                         bot_id: int) -> list[discord.Message]:
    """被檢舉的那則訊息前後、**跟這件事有關的**幾句話。

    為什麼要有：原本管理員和模型看到的都只有孤零零的一句話。
    「你去死」單獨看是人身攻擊，但前一句如果是「我這題再寫不出來就…」，
    那可能是朋友間的玩笑；反過來，看起來人畜無害的一句話，
    放回前後文可能是一整串針對性騷擾的收尾。少了上下文就是在猜。

    **只列相關的**，不是把頻道倒出來：
      • 只留當事雙方（被檢舉的人、開單的人）講的話 —— 旁人閒聊不是證據
      • 只留前後 TICKET_CONTEXT_MINUTES 分鐘內的 —— 隔天的對話跟這件事無關
      • 最多 TICKET_CONTEXT_LINES 則，離目標近的優先
      • 跳過奈奈自己的訊息（她的回話不是證據）

    這裡刻意不放寬到「所有人」：客服單會把這段貼進管理頻道，
    範圍開太大等於把別人的私下對話一起端出去。

    撈不到就回空的 —— 沒有上下文只是判斷難一點，不能讓整張單掛掉。
    """
    channel = target.channel
    if channel is None:
        return []

    cutoff = datetime.timedelta(minutes=config.TICKET_CONTEXT_MINUTES)
    keep: list[discord.Message] = []
    try:
        async for m in channel.history(limit=60, around=target):
            if m.id == target.id:
                continue
            if m.author.bot or m.author.id == bot_id:
                continue
            if m.author.id not in (target.author.id, reporter_id):
                continue
            if abs(m.created_at - target.created_at) > cutoff:
                continue
            keep.append(m)
    except (discord.HTTPException, AttributeError) as e:  # noqa: BLE001
        logger.debug("🎫 撈上下文失敗（忽略）：%s", e)
        return []

    # 離目標最近的優先留下，最後再按時間排回去給人看
    keep.sort(key=lambda m: abs(m.created_at - target.created_at))
    keep = keep[:config.TICKET_CONTEXT_LINES]
    keep.sort(key=lambda m: m.created_at)
    return keep


def context_lines(msgs: list[discord.Message], target: discord.Message | None,
                  *, width: int = 120) -> str:
    """把上下文排成一段好讀的紀錄，被檢舉的那則標出來。"""
    rows = list(msgs)
    if target is not None:
        rows = sorted(rows + [target], key=lambda m: m.created_at)

    out = []
    for m in rows:
        stamp = m.created_at.astimezone().strftime("%H:%M")
        body = (m.content or "").replace("\n", " ").strip() or "（只有附件）"
        mark = " ⬅ **被檢舉的**" if target is not None and m.id == target.id else ""
        out.append(f"`{stamp}` **{m.author.display_name}**：{body[:width]}{mark}")
    return "\n".join(out)


async def handle(ticket: Ticket, *, bot: discord.Client,
                 reporter: discord.Member | discord.User,
                 target: discord.Message | None) -> Outcome:
    """跑完一張單的一輪處理：判斷 → （必要的話）動手 → 通知管理員。

    動手與否是「模型想做的」和「程式允許的」的交集：模型說要刪、硬規則也放行，
    才真的刪。被擋下來不會變成沉默 —— 一律降級成通知管理員，由人決定。
    """
    quoted = (target.content or "") if target else ""

    # 前後文跟那則訊息一起看 —— 一句話抽離上下文很容易判反（見 context_around）。
    # 只多打一次 Discord 的 history，模型呼叫還是一次。
    nearby: list[discord.Message] = []
    if target is not None:
        nearby = await context_around(
            target, reporter_id=ticket.user_id,
            bot_id=bot.user.id if bot.user else 0)

    extra = ""
    if nearby:
        extra = ("# 那則訊息的前後文（只列了當事雙方的發言）\n"
                 + context_lines(nearby, target))

    decision = await decide(ticket, quoted=quoted, extra=extra)

    set_category(ticket.id, decision.category)
    add_message(ticket.id, "nana", "奈奈", decision.reply)
    # 「AI 判了什麼」和「實際做了什麼」是兩件事，要分開記。
    # 早期版本兩邊都寫成 ACT_DELETE，結果「還原」只撤銷得掉實際那筆，
    # 判斷那筆留著，last_delete_backup() 就以為還有東西沒還原。
    log_action(ticket.id, "decision", actor="ai", reason=decision.reason,
               confidence=decision.confidence,
               payload={"action": decision.action, "category": decision.category})

    outcome = Outcome(decision=decision, context=extra and context_lines(nearby, target))

    # 他在檢舉別人，但這張單沒有綁到任何一則訊息 → 什麼都刪不了。
    #
    # 這種情況一定要講出來。實測單 #4「有人叫我去死」就是這樣：模型判了
    # notify_staff、開了討論串、看起來有在處理，但因為沒有目標訊息，
    # 硬規則那層根本沒機會跑，使用者只覺得「怎麼沒刪」。
    # 她應該直接教他怎麼指出那一則 —— 那才是刪得掉的路。
    outcome.needs_target = (
        target is None
        and decision.category in ("harassment", "rule_break")
    )

    if decision.wants_delete:
        me = target.guild.me if (target and target.guild) else None
        verdict = may_delete(ticket, target, reporter, me)

        if verdict.allowed and decision.confidence < config.TICKET_DELETE_MIN_CONFIDENCE:
            verdict = Verdict(
                False,
                f"AI 的信心只有 {decision.confidence:.0%}（門檻 "
                f"{config.TICKET_DELETE_MIN_CONFIDENCE:.0%}）")

        if verdict.allowed and target is not None:
            # **順序很重要**：先把備份寫進資料庫，再刪。
            # 反過來的話中間出錯就什麼都救不回來了。
            backup = backup_of(target)
            log_action(ticket.id, ACT_DELETE, actor="ai",
                       reason=decision.reason, confidence=decision.confidence,
                       payload=backup)
            try:
                await target.delete(reason=f"客服單 #{ticket.id}：{decision.reason[:80]}")
                outcome.deleted = True
                logger.info("🎫 #%d 刪除訊息 │ 作者 %s │ 信心 %.0f%% │ %s",
                            ticket.id, backup["author_name"],
                            decision.confidence * 100, decision.reason[:60])
            except discord.HTTPException as e:
                outcome.blocked_reason = f"刪除失敗：{e}"
                logger.warning("🎫 #%d 刪除失敗：%s", ticket.id, e)

            # 非常有把握的違規 → 除了刪掉，也讓對方先冷靜一下。
            #
            # 分成兩個門檻（刪 80%／禁言 90%）是因為兩者的代價差很多：刪掉的是一句話，
            # 禁言是讓一個人一段時間完全不能說話。所以只有「連模型自己都幾乎沒有懷疑」
            # 的時候才加這一層，而且 may_timeout 那整套硬規則一條都不放過。
            if outcome.deleted and decision.confidence >= config.TICKET_TIMEOUT_AT_CONFIDENCE:
                member = target.guild.get_member(target.author.id) if target.guild else None
                verdict = may_timeout(ticket, member, target.guild.me if target.guild else None)
                if verdict.allowed and member is not None:
                    if await apply_timeout(ticket, member,
                                           minutes=config.TICKET_TIMEOUT_MAX_MINUTES,
                                           reason=decision.reason):
                        outcome.timed_out = config.TICKET_TIMEOUT_MAX_MINUTES
                else:
                    logger.info("🎫 #%d 想順便禁言但被擋下：%s", ticket.id, verdict.reason)
        else:
            outcome.blocked_reason = verdict.reason
            logger.info("🎫 #%d 模型想刪但被擋下：%s", ticket.id, verdict.reason)

    if decision.action == ACT_TIMEOUT:
        guild = target.guild if target else None
        member = guild.get_member(ticket.target_user_id or 0) if guild else None
        me = guild.me if guild else None
        verdict = may_timeout(ticket, member, me)

        if verdict.allowed and decision.confidence < config.TICKET_DELETE_MIN_CONFIDENCE:
            verdict = Verdict(False,
                              f"AI 的信心只有 {decision.confidence:.0%}，不夠禁言")

        if verdict.allowed and member is not None:
            minutes = config.TICKET_TIMEOUT_MAX_MINUTES
            if await apply_timeout(ticket, member, minutes=minutes,
                                   reason=decision.reason):
                outcome.timed_out = minutes
            else:
                outcome.blocked_reason = "禁言執行失敗"
        else:
            outcome.blocked_reason = verdict.reason
            logger.info("🎫 #%d 模型想禁言但被擋下：%s", ticket.id, verdict.reason)

    # 需要人看的情況：動手了（要能撤銷）、想動手被擋、模型自己說要轉人工
    needs_staff = (
        outcome.deleted
        or outcome.timed_out
        or outcome.blocked_reason
        or decision.action in (ACT_NOTIFY, ACT_ESCALATE)
    )

    if needs_staff:
        set_status(ticket.id, WAITING if not outcome.deleted else OPEN)
        outcome.notified_staff = await notify_staff(bot, ticket, outcome)
    else:
        set_status(ticket.id, RESOLVED)

    return outcome


async def restore(ticket: Ticket, bot: discord.Client, staff_id: int) -> str:
    """把刪掉的訊息貼回去（誤判時用）。

    Discord 沒有「還原訊息」這種 API，所以做法是把備份的原文以引用的形式重貼，
    並講清楚這是還原的內容、原作者是誰。**附件救不回來** —— 訊息一刪，
    附件網址就失效了，只能列出原本的檔名讓大家知道少了什麼。
    """
    found = last_delete_backup(ticket.id)
    if not found:
        return "這張單沒有可以還原的刪除紀錄。"

    action_id, backup = found
    channel = bot.get_channel(backup.get("channel_id") or 0)
    if channel is None:
        return "找不到原本那個頻道，沒辦法貼回去。"

    embed = discord.Embed(
        title="↩ 這則訊息被誤刪了，內容還原如下",
        description=backup.get("content") or "（原本沒有文字）",
        color=0x5865F2,
    )
    embed.set_author(name=backup.get("author_name") or "（不明）")
    embed.set_footer(text=f"原發送時間 {backup.get('sent_at', '')[:16]}｜客服單 #{ticket.id}")

    names = backup.get("attachment_names") or []
    if names:
        embed.add_field(
            name="⚠️ 附件沒辦法還原",
            value="訊息刪掉之後 Discord 的附件網址就失效了。原本有："
                  + "、".join(names[:5]),
            inline=False)

    try:
        await channel.send(
            content=f"<@{backup.get('author_id')}> 抱歉，剛剛那則訊息是誤刪的，幫你貼回來 🙏",
            embed=embed)
    except discord.HTTPException as e:
        return f"貼回去失敗：{e}"

    mark_undone(action_id, staff_id)
    log_action(ticket.id, "restore", actor=f"staff:{staff_id}",
               reason="管理員判定為誤刪")
    set_status(ticket.id, WAITING)
    logger.info("🎫 #%d 已還原被刪的訊息（由 %d 撤銷）", ticket.id, staff_id)
    await refresh_staff_message(ticket, bot, note="↩ 訊息已還原（判定為誤刪）",
                                by=staff_id)
    return "已經把內容貼回原頻道了。"


# ── 管理員那一側 ───────────────────────────────────────

def staff_embed(ticket: Ticket, outcome: Outcome) -> discord.Embed:
    d = outcome.decision

    if outcome.deleted and outcome.timed_out:
        title = f"🗑️🔇 客服單 #{ticket.id}：已刪除訊息並禁言 {outcome.timed_out} 分鐘"
        color = 0xE74C3C
    elif outcome.timed_out:
        title, color = f"🔇 客服單 #{ticket.id}：已禁言 {outcome.timed_out} 分鐘", 0xE74C3C
    elif outcome.deleted:
        title, color = f"🗑️ 客服單 #{ticket.id}：已刪除訊息", 0xE74C3C
    elif outcome.blocked_reason:
        title, color = f"✋ 客服單 #{ticket.id}：需要你決定", 0xF0B232
    else:
        title, color = f"🎫 客服單 #{ticket.id}", 0x5865F2

    embed = discord.Embed(title=title, color=color,
                          description=d.reason or "（AI 沒有給理由）")
    embed.add_field(name="開單的人", value=f"<@{ticket.user_id}>", inline=True)
    embed.add_field(name="分類", value=d.category, inline=True)
    embed.add_field(name="AI 信心", value=f"{d.confidence:.0%}", inline=True)
    embed.add_field(name="他說的", value=ticket.subject[:900] or "—", inline=False)

    if ticket.is_report:
        embed.add_field(
            name="被檢舉的人",
            value=f"<@{ticket.target_user_id}>（{ticket.target_user_name or '?'}）",
            inline=False)

    # 前後文。判斷公不公平要看這段 —— 一句話抽出來看很容易判反。
    if outcome.context:
        embed.add_field(
            name=f"相關對話（前後 {config.TICKET_CONTEXT_MINUTES} 分鐘，只列當事雙方）",
            value=outcome.context[:1000], inline=False)

    if outcome.deleted:
        found = last_delete_backup(ticket.id)
        original = (found[1].get("content") if found else "") or "（原本沒有文字）"
        embed.add_field(name="被刪掉的原文（備份）", value=original[:900], inline=False)
        embed.add_field(
            name="判斷錯了嗎",
            value="按「↩ 還原」會把內容貼回原頻道並記成誤判。"
                  "**附件救不回來**（訊息一刪網址就失效）。",
            inline=False)
    if outcome.timed_out:
        embed.add_field(
            name="也禁言了",
            value=(f"信心 {d.confidence:.0%}（≥ "
                   f"{config.TICKET_TIMEOUT_AT_CONFIDENCE:.0%} 才會禁言），"
                   f"{outcome.timed_out} 分鐘。\n"
                   f"判斷錯的話按「🔊 解除禁言」立刻恢復 <@{ticket.target_user_id}> 的發言。"),
            inline=False)
    elif outcome.blocked_reason:
        embed.add_field(name="為什麼沒有自己動手", value=outcome.blocked_reason, inline=False)

    embed.set_footer(text=f"— {config.BOT_NAME}｜所有處置都留有稽核紀錄")
    return embed


class StaffView(discord.ui.View):
    """管理員的處置面板。

    **這是持久化的 View**（重啟之後那些舊通知上的按鈕還要能按）。要做到這件事，
    py-cord 的要求是：timeout=None、每個元件有固定的 custom_id、而且啟動時用
    bot.add_view() 註冊一次。

    固定的 custom_id 意味著不能把 ticket_id 放進去（那每張單都會是不同的 id，
    註冊過的 View 就對不上）。所以這裡改成**從按鈕所在的那則訊息反查**是哪張單 ——
    notify_staff() 送出通知時就把 message id 記在單上了。

    每顆按鈕都會重新檢查權限：View 活得比任何一次互動都久，不能假設按的人
    就是當初看到通知的那個人。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction: discord.Interaction) -> Ticket | None:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.manage_messages or perms.manage_guild)):
            await interaction.response.send_message(
                "這個要有「管理訊息」權限才能按喔。", ephemeral=True)
            return None

        message = interaction.message
        ticket = by_staff_message(message.id) if message else None
        if ticket is None:
            await interaction.response.send_message(
                "找不到這則通知對應的單（可能是很舊的訊息）。", ephemeral=True)
            return None
        return ticket

    @discord.ui.button(label="↩ 還原", style=discord.ButtonStyle.primary, custom_id="ticket:staff:restore")
    async def restore_btn(self, button: discord.ui.Button,
                          interaction: discord.Interaction) -> None:
        ticket = await self._guard(interaction)
        if ticket is None:
            return
        await interaction.response.defer(ephemeral=True)
        msg = await restore(ticket, interaction.client, interaction.user.id)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🗑️ 我來刪", style=discord.ButtonStyle.danger, custom_id="ticket:staff:delete")
    async def delete_btn(self, button: discord.ui.Button,
                         interaction: discord.Interaction) -> None:
        """AI 被硬規則擋下來時，由人親自執行。

        這條路**故意不重跑那些保護規則** —— 那些規則是在限制「機器人可不可以自作主張」，
        不是在限制管理員。管理員本來就有這個權限，這裡只是幫他省下翻頻道找訊息的功夫。
        """
        ticket = await self._guard(interaction)
        if ticket is None:
            return
        await interaction.response.defer(ephemeral=True)

        channel = interaction.client.get_channel(ticket.channel_id or 0)
        if channel is None or not ticket.target_message_id:
            await interaction.followup.send("找不到那則訊息。", ephemeral=True)
            return
        try:
            target = await channel.fetch_message(ticket.target_message_id)
        except discord.HTTPException:
            await interaction.followup.send("那則訊息已經不在了。", ephemeral=True)
            return

        log_action(ticket.id, ACT_DELETE, actor=f"staff:{interaction.user.id}",
                   reason="管理員親自執行", payload=backup_of(target))
        try:
            await target.delete(reason=f"客服單 #{ticket.id}：管理員處置")
        except discord.HTTPException as e:
            await interaction.followup.send(f"刪不掉：{e}", ephemeral=True)
            return

        set_status(ticket.id, RESOLVED)
        await refresh_staff_message(ticket, interaction.client,
                                    note="🗑️ 管理員親自刪除", by=interaction.user.id)
        await interaction.followup.send("刪掉了，並已記錄。", ephemeral=True)

    @discord.ui.button(label="🔊 解除禁言", style=discord.ButtonStyle.primary,
                       custom_id="ticket:staff:untimeout")
    async def untimeout_btn(self, button: discord.ui.Button,
                            interaction: discord.Interaction) -> None:
        ticket = await self._guard(interaction)
        if ticket is None:
            return
        await interaction.response.defer(ephemeral=True)
        msg = await lift_timeout(ticket, interaction.client, interaction.user.id)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="✅ 結案", style=discord.ButtonStyle.secondary, custom_id="ticket:staff:close")
    async def close_btn(self, button: discord.ui.Button,
                        interaction: discord.Interaction) -> None:
        ticket = await self._guard(interaction)
        if ticket is None:
            return
        set_status(ticket.id, RESOLVED)
        log_action(ticket.id, "close", actor=f"staff:{interaction.user.id}")
        await interaction.response.send_message(f"客服單 #{ticket.id} 結案。", ephemeral=True)
        await refresh_staff_message(ticket, interaction.client, note="✅ 已結案",
                                    by=interaction.user.id)
        await close_thread(get(ticket.id) or ticket, interaction.client)


async def notify_staff(bot: discord.Client, ticket: Ticket, outcome: Outcome) -> bool:
    """把單貼到**這個伺服器的**管理頻道。沒設定就只留 log —— 不能因此讓整個流程失敗。"""
    channel_id = (guild_config.get(ticket.guild_id, "TICKET_STAFF_CHANNEL_ID")
                  or guild_config.get(ticket.guild_id, "ALERT_CHANNEL_ID"))
    if not channel_id:
        logger.warning("🎫 #%d 需要人看，但沒有設定管理頻道", ticket.id)
        return False

    channel = bot.get_channel(channel_id)
    if channel is None:
        logger.warning("🎫 #%d 找不到管理頻道 %d", ticket.id, channel_id)
        return False

    try:
        sent = await channel.send(embed=staff_embed(ticket, outcome),
                                  view=StaffView())
        set_staff_message(ticket.id, sent.id)
        return True
    except discord.HTTPException as e:
        logger.warning("🎫 #%d 通知管理員失敗：%s", ticket.id, e)
        return False


# ── 把「一般問題」接回某一則訊息 ──────────────────────────

@dataclass
class Candidate:
    """一則可能是使用者在說的訊息。"""
    message: discord.Message
    why: str = ""          # 為什麼覺得是這則（給使用者看的）

    @property
    def preview(self) -> str:
        text = (self.message.content or "").replace("\n", " ").strip()
        if not text:
            text = f"（沒有文字，{len(self.message.attachments)} 個附件）"
        return text[:80] + ("…" if len(text) > 80 else "")


def forwarded_from(message: discord.Message) -> discord.Message | None:
    """這則訊息是不是「轉發」過來的；是的話回傳被轉發的那一則。

    Discord 的轉發會在 reference.type 標成 forward，而原文放在 snapshots 裡
    （snapshot 沒有作者資訊，作者要從 reference 指到的原訊息取）。
    這裡回傳的是 snapshot 包成的物件 —— 真正要對它動手之前，
    呼叫端會再用 reference 去把**真的那一則**抓回來（見 resolve_forward）。
    """
    ref = message.reference
    if ref is None or getattr(ref, "type", None) != discord.MessageReferenceType.forward:
        return None
    snaps = getattr(message, "snapshots", None) or []
    return snaps[0] if snaps else None


async def resolve_forward(bot: discord.Client,
                          message: discord.Message) -> discord.Message | None:
    """把轉發還原成「原本那一則真的訊息」。

    一定要拿到真的那一則才有意義：snapshot 只是內容的副本，
    對它做不了任何處置（刪不了、也不知道作者是誰）。
    """
    ref = message.reference
    if ref is None or getattr(ref, "type", None) != discord.MessageReferenceType.forward:
        return None
    if not (ref.message_id and ref.channel_id):
        return None

    channel = bot.get_channel(ref.channel_id)
    if channel is None:
        return None
    try:
        return await channel.fetch_message(ref.message_id)
    except discord.HTTPException as e:
        logger.debug("🎫 轉發的原訊息抓不到：%s", e)
        return None


# 每個人最近在哪幾個頻道講過話。
#
# 為什麼需要：從公告頻道的面板開單時，被檢舉的訊息幾乎一定在**別的頻道** ——
# 只翻開單當下那個頻道的話一則候選都找不到（實測就是這樣，單 #4 因此沒有目標訊息、
# 也就沒得刪）。Discord 不讓機器人用搜尋 API，所以改成自己記：訊息流過 on_message
# 時順手記一下，之後要找就只翻這幾個頻道，範圍有界、也不會去翻他根本沒去過的地方。
_recent_channels: dict[int, deque[int]] = {}


def note_channel(user_id: int, channel_id: int) -> None:
    """有人在某個頻道講話了。on_message 每則都會叫，所以要很便宜。"""
    seen = _recent_channels.get(user_id)
    if seen is None:
        seen = deque(maxlen=config.TICKET_SEARCH_CHANNELS)
        _recent_channels[user_id] = seen
    if not seen or seen[-1] != channel_id:
        if channel_id in seen:
            seen.remove(channel_id)
        seen.append(channel_id)


def _searchable_types() -> tuple:
    """哪些頻道翻得到訊息。

    **語音頻道的內建文字聊天也算。** 它的型別是 VoiceChannel（不是 TextChannel），
    早期只認 TextChannel，結果在語音頻道裡罵人的那則訊息完全搜不到 ——
    使用者說「有人叫我 7417」，奈奈翻遍了所有文字頻道卻找不到，
    因為那句話就發在語音頻道的聊天室裡。

    用 getattr 是為了測試替身：那邊會把 discord.TextChannel 換掉。
    """
    return tuple(
        t for t in (getattr(discord, "TextChannel", None),
                    getattr(discord, "VoiceChannel", None),
                    getattr(discord, "StageChannel", None))
        if isinstance(t, type)
    )


def _search_channels(primary, *, guild, reporter) -> list:
    """要翻哪幾個頻道：開單的那個，加上他最近講過話的。

    只翻**他自己看得見**的頻道 —— 不然會把他沒權限看的頻道內容端到他面前，
    等於用客服單當成偷看別人頻道的管道。
    """
    out = []
    if isinstance(primary, discord.Thread):
        primary = primary.parent
    if primary is not None:
        out.append(primary)

    if guild is None:
        return out

    kinds = _searchable_types()

    def _usable(ch) -> bool:
        if ch is None or ch in out or not isinstance(ch, kinds):
            return False
        perms = ch.permissions_for(reporter)
        return bool(perms.view_channel and perms.read_message_history)

    for cid in reversed(_recent_channels.get(reporter.id, ())):
        ch = guild.get_channel(cid)
        if _usable(ch):
            out.append(ch)

    # 還不知道他最近去過哪 → 用「全伺服器最近有人講話的頻道」補上。
    #
    # 這一段不能省：_recent_channels 只存在記憶體，**bot 一重啟就空了**。
    # 實測單 #10 就是這樣 —— 重啟後 36 秒開單，那時誰都還沒講過話，
    # 於是只翻得到開單當下那個頻道，一則候選都給不出來，使用者只好自己去轉發。
    #
    # last_message_id 是頻道物件上現成的欄位（不用多打 API），拿它排序就等於
    # 「最近有人在講話的頻道」，正好是最可能出事的地方。
    if len(out) < config.TICKET_SEARCH_CHANNELS:
        # getattr 不是多餘的：這條路在開單流程裡，丟例外整張單就開不起來，
        # 少幾個候選頻道遠比開不了單好。
        pool = []
        for attr in ("text_channels", "voice_channels", "stage_channels"):
            pool.extend(getattr(guild, attr, None) or ())
        active = sorted(
            (c for c in pool if _usable(c)),
            key=lambda c: getattr(c, "last_message_id", 0) or 0,
            reverse=True,
        )
        for ch in active:
            out.append(ch)
            if len(out) >= config.TICKET_SEARCH_CHANNELS:
                break

    return out[:config.TICKET_SEARCH_CHANNELS]


# 「這張單是在講某個人／某則訊息嗎」的判斷材料。
#
# 分兩類是有原因的：單看「有人」「他」會誤判（「他們的規則是什麼」也有「他」），
# 單看動作詞也會（「怎麼傳圖片」）。傷害字眼則自己就夠成立。
_REPORT_HARM = (
    "罵", "嗆", "攻擊", "騷擾", "威脅", "恐嚇", "侮辱", "羞辱", "辱", "嘲笑", "譏",
    "霸凌", "歧視", "針對", "檢舉", "舉報", "回報", "不舒服", "不尊重", "髒話",
    "洗版", "刷屏", "廣告", "詐騙", "色情", "造謠", "誹謗", "抹黑", "人身攻擊",
    "去死", "自殺", "死一死", "7414", "7417", "gank", "die", "欺騙", "騙我",
    "濫用", "亂傳", "亂發", "偷", "抄襲", "冒充", "假冒", "跟蹤", "糾纏",
)
_REPORT_PERSON = ("有人", "某人", "他", "她", "那個人", "這個人", "對方", "<@")
_REPORT_ACTION = ("說", "講", "傳", "貼", "發", "叫", "留言", "私訊", "回我", "嗆")


def looks_like_report(text: str) -> bool:
    """這張單是不是在講「某個人講的某句話」。

    只有這種單才需要去找候選訊息。**這條是硬規則，不問模型** ——
    它決定的只是「要不要多問一句」，猜錯的代價很小，不值得多打一次模型。

    為什麼要有：找候選的最後一層是「最近有人講話的頻道」，那一層對任何文字
    都給得出東西。於是有人問「這個伺服器有什麼規則」，奈奈也跳出一張
    「是不是這則訊息？」的選單 —— 他只是想問規則，卻被要求指認別人的發言。
    """
    t = (text or "").strip()
    if not t:
        return False
    if any(w in t for w in _REPORT_HARM):
        return True
    return (any(p in t for p in _REPORT_PERSON)
            and any(a in t for a in _REPORT_ACTION))


async def find_candidates(text: str, *, channel: discord.abc.Messageable,
                          reporter_id: int, bot_id: int,
                          guild: discord.Guild | None = None,
                          reporter: discord.Member | None = None,
                          limit: int = 5) -> list[Candidate]:
    """從使用者的描述裡找出「他可能在說的那一則訊息」。

    做法刻意單純、可預期，不讓模型去翻聊天紀錄：

      1. 他有 @ 到誰，就只看那個人的訊息（最準的線索）
      2. 沒 @ 人的話，看描述裡有沒有跟某則訊息重疊的關鍵字
      3. 一律排除他自己的訊息和奈奈的訊息
      4. 翻的範圍是「開單的頻道 + 他最近講過話的頻道」（見 _search_channels）——
         從公告頻道的面板開單時，被檢舉的訊息幾乎一定在別的頻道

    **找到的只是候選，不會直接拿去處置** —— 一定要他點頭說「就是這則」。
    這一步不能省：讓 AI 自己挑一則就動手，等於把「要動誰」交給猜測。
    """
    # 不是在講某個人的訊息就不要問 —— 問了只會讓來問問題的人一頭霧水
    if not looks_like_report(text):
        return []

    mentioned = {int(m) for m in re.findall(r"<@!?(\d+)>", text or "")}
    mentioned.discard(reporter_id)
    mentioned.discard(bot_id)

    keys = _keywords(text or "")
    channels = _search_channels(channel, guild=guild, reporter=reporter) \
        if reporter is not None else [channel]

    scored: list[tuple[int, Candidate]] = []
    fallback: list[Candidate] = []

    for ch in channels:
        try:
            async for msg in ch.history(limit=config.TICKET_SEARCH_DEPTH):
                if msg.author.id in (reporter_id, bot_id) or msg.author.bot:
                    continue

                age_h = (time.time() - msg.created_at.timestamp()) / 3600
                if age_h > config.TICKET_DELETE_MAX_AGE_HOURS:
                    break      # history 由新到舊，超過就不用再往下翻

                if mentioned:
                    if msg.author.id in mentioned:
                        scored.append((10, Candidate(
                            msg, f"{msg.author.display_name} 在 #{ch.name} 說的")))
                    continue

                content = msg.content or ""
                hits = [k for k in keys if k in content]
                if hits:
                    # 重疊越多越可能是他在說的那一則
                    scored.append((len(hits), Candidate(
                        msg, f"#{ch.name} 裡提到「" + "」「".join(hits[:2]) + "」")))
                elif content or msg.attachments:
                    # 第三層：關鍵字對不上時的墊底名單（見下面的說明）
                    fallback.append(Candidate(
                        msg, f"{msg.author.display_name} 最近在 #{ch.name} 說的"))
        except discord.Forbidden:
            continue
        except discord.HTTPException as e:
            logger.debug("🎫 翻 #%s 的紀錄失敗（忽略）：%s",
                         getattr(ch, "name", "?"), e)

    # 分數相同時新的排前面（跨頻道之後不能只靠 history 的先後順序）
    scored.sort(key=lambda pair: (pair[0], pair[1].message.created_at), reverse=True)
    out = [c for _score, c in scored[:limit]]

    # 第三層：一則都沒對上就給「最近別人講的話」讓他自己挑。
    #
    # 為什麼需要：被害人描述的是**感受**（「有人在騷擾我」），對方講的是**內容**
    # （「你去死啦」）—— 這兩句一個字都不重疊，關鍵字比對永遠找不到。
    # 實測單 #8 就是這樣：找不到候選 → 沒有目標訊息 → 什麼都刪不了，
    # 使用者只覺得「怎麼沒反應」。
    #
    # 墊底名單不做任何猜測，就是按時間排的最近幾則，標明「最近說的」讓他自己認。
    # 反正**最後都要他點頭**，多給幾個選項的代價遠低於一個都給不出來。
    if not out and fallback:
        fallback.sort(key=lambda c: c.message.created_at, reverse=True)
        out = fallback[:limit]

    return out


# 純功能詞組成的 n-gram 比對到什麼都不代表什麼，只會製造假候選
_STOPGRAMS = {
    "有人", "那則", "訊息", "剛剛", "剛才", "可以", "這個", "那個", "什麼", "怎麼",
    "他說", "她說", "我們", "你們", "他們", "一直", "還有", "然後", "就是", "覺得",
    "不太", "很不", "的話", "的那", "那句", "說的", "講的",
}


def _keywords(text: str) -> list[str]:
    """從描述裡抽出可以拿去比對的關鍵字。

    中文沒有詞界，用 \\w+ 會把整句抓成一個「詞」，那樣永遠比不中 ——
    實測「有人說天氣的那則」抓出來是一整串，比不到「今天天氣不錯」。
    所以中文改用 2-gram 逐字滑窗，英數字則照正常斷詞。

    這只是啟發式的猜測，出來的是**候選**、還要使用者點頭才算數，
    所以寧可多給幾個讓他挑，也不要嚴格到一個都找不到。
    """
    out: list[str] = []

    for word in re.findall(r"[A-Za-z0-9_]{3,}", text):
        out.append(word.lower())

    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for i in range(len(run) - 1):
            gram = run[i:i + 2]
            if gram not in _STOPGRAMS:
                out.append(gram)

    # 去重但保留順序
    return list(dict.fromkeys(out))[:24]


class ConfirmTargetView(discord.ui.View):
    """「你說的是這一則嗎？」

    這一步是刻意加的門檻，不是多餘的確認框：AI 是用關鍵字和 @ 去猜的，
    猜錯的話後面整條處置鏈（包含刪除）就會打到無辜的人身上。
    **「要動哪一則」這個決定必須留在人手上。**

    只有開單的本人按得動；逾時就什麼都不做，單留著給管理員看。
    """

    def __init__(self, ticket: Ticket, candidates: list[Candidate],
                 *, on_pick) -> None:
        super().__init__(timeout=config.TICKET_CONFIRM_TIMEOUT)
        self.ticket = ticket
        self.candidates = candidates
        self._on_pick = on_pick

        for i, cand in enumerate(candidates[:5]):
            btn = discord.ui.Button(
                label=f"{i + 1}. {cand.message.author.display_name}",
                style=discord.ButtonStyle.primary,
                custom_id=f"tk{ticket.id}_pick{i}",
            )
            btn.callback = self._make_pick(i)
            self.add_item(btn)

        none_btn = discord.ui.Button(label="都不是", style=discord.ButtonStyle.secondary,
                                     custom_id=f"tk{ticket.id}_none")
        none_btn.callback = self._none
        self.add_item(none_btn)

    async def _only_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ticket.user_id:
            await interaction.response.send_message(
                "這是別人的單，只有開單的人能選。", ephemeral=True)
            return False
        return True

    def _make_pick(self, index: int):
        async def _pick(interaction: discord.Interaction) -> None:
            if not await self._only_owner(interaction):
                return
            self.disable_all_items()
            await interaction.response.edit_message(view=self)
            await self._on_pick(interaction, self.candidates[index].message)
        return _pick

    async def _none(self, interaction: discord.Interaction) -> None:
        if not await self._only_owner(interaction):
            return
        self.disable_all_items()
        await interaction.response.edit_message(view=self)
        await self._on_pick(interaction, None)


def candidates_embed(candidates: list[Candidate]) -> discord.Embed:
    guessing = all("最近" in c.why for c in candidates)
    embed = discord.Embed(
        title="你說的是這一則嗎？",
        description=("我沒辦法從你的描述判斷是哪一則，這是最近的幾則訊息 —— "
                     "認得的話選一個，我就能直接處理。\n"
                     "都不是的話按「都不是」，我會開一個討論串讓你把那則訊息轉發進來。"
                     if guessing else
                     "我找到這幾則，選一個我再幫你處理；都不是的話按「都不是」。"),
        color=0x5865F2,
    )
    for i, cand in enumerate(candidates[:5], start=1):
        when = discord.utils.format_dt(cand.message.created_at, "R")
        embed.add_field(
            name=f"{i}. {cand.message.author.display_name}　{when}",
            value=f"{cand.preview}\n[跳到那則訊息]({cand.message.jump_url})",
            inline=False,
        )
    embed.set_footer(text="選錯的話後面的處置就會打到無辜的人，所以這一步得由你決定 🌸")
    return embed


# ── 公告頻道的開單面板 ─────────────────────────────────

class TicketModal(discord.ui.Modal):
    """從面板按鈕開單時填的表單。

    和右鍵回報用的那個分開：這裡沒有「被檢舉的訊息」，是純粹的一般問題入口。
    送出之後如果內容裡有提到某個人，一樣會走「找候選 → 你確認是哪一則」那條路。
    """

    def __init__(self, on_submit) -> None:
        super().__init__(title="跟奈奈說一聲")
        self._on_submit = on_submit
        self.detail = discord.ui.InputText(
            label="發生什麼事？",
            placeholder="例如：有人一直針對我講難聽的話／我想問這個伺服器的規則",
            style=discord.InputTextStyle.long,
            max_length=900,
        )
        self.add_item(self.detail)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._on_submit(interaction, self.detail.value or "")


class PanelView(discord.ui.View):
    """公告頻道那顆長期存在的按鈕。

    一樣是持久化 View：這則訊息會在公告頻道躺很久，按鈕必須在每次重啟之後照樣能按。
    所以 timeout=None + 固定 custom_id + 啟動時 bot.add_view()，
    而且**不存任何狀態**（誰按的、開哪張單都是當下才決定）。
    """

    def __init__(self, on_open=None) -> None:
        super().__init__(timeout=None)
        self._on_open = on_open

    @discord.ui.button(label="🎫 開一張單", style=discord.ButtonStyle.primary,
                       custom_id="ticket:panel:open")
    async def open_btn(self, button: discord.ui.Button,
                       interaction: discord.Interaction) -> None:
        if not guild_config.get(getattr(interaction.guild, "id", None), "TICKET_ENABLED"):
            await interaction.response.send_message(
                "客服單功能目前關閉中。", ephemeral=True)
            return
        if self._on_open is None:
            await interaction.response.send_message(
                "面板還沒接好，請通知管理員。", ephemeral=True)
            return
        await interaction.response.send_modal(TicketModal(self._on_open))

    @discord.ui.button(label="📋 查看客服單", style=discord.ButtonStyle.secondary,
                       custom_id="ticket:panel:list")
    async def list_btn(self, button: discord.ui.Button,
                       interaction: discord.Interaction) -> None:
        """看單。

        **同一顆按鈕，看到的東西依權限不同** —— 這顆鈕在公開的公告頻道上，
        任何人都按得到。客服單裡有騷擾檢舉、有誰檢舉了誰，
        讓一般人按一下就看到所有人的單等於把別人的求助攤開來。
        所以：管理員看全部，其他人只看自己的。
        """
        perms = getattr(interaction.user, "guild_permissions", None)
        as_staff = bool(perms and (perms.manage_messages or perms.manage_guild))

        # 這顆鈕在公開頻道上，而機器人同時在多台伺服器。不帶 guild 的話，
        # 這裡會把所有伺服器的單都列出來——包含別台的騷擾檢舉內容。
        guild_id = interaction.guild_id
        rows = (all_for_staff(guild_id) if as_staff
                else open_for_all(interaction.user.id, guild_id))
        await interaction.response.send_message(
            embed=list_embed(rows, as_staff=as_staff, guild_id=guild_id,
                             viewer_id=interaction.user.id), ephemeral=True)


def panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎫 需要幫忙的話，跟我說一聲",
        description=(
            "不管是想問問題，還是遇到讓你不舒服的事，都可以開一張單。\n"
            "**只有你和管理員看得到**，不會出現在頻道裡。"
        ),
        color=0xFFB7C5,
    )
    embed.add_field(
        name="怎麼開",
        value=("• 按下面的「🎫 開一張單」（按「📋 查看客服單」可以看進度）\n"
               "• 或用 `/ticket open` 指令\n"
               "• 想針對**某一則訊息**：右鍵（手機長按）那則訊息 → 應用程式 → "
               "「回報這則訊息」"),
        inline=False,
    )
    embed.add_field(
        name="然後呢",
        value=("我會先看過。能回答的我直接回你；需要人處理的我會轉給管理員。\n"
               "如果那則訊息明顯違規，我會把它移除 —— 判斷錯的話管理員可以還原。"),
        inline=False,
    )
    embed.set_footer(text=f"— {config.BOT_NAME}｜每一步都有紀錄，不會不了了之 🌸")
    return embed


# ── 私密討論串（只有當事人和管理員看得到）────────────────

def wants_thread(ticket: Ticket, outcome: "Outcome") -> bool:
    """這張單值不值得開一個討論串。

    **不是每張單都要開。** 一句話就能回完的問題開了一個串，
    只會在頻道列表留下一堆沒人再回的垃圾。開串的時機是「這件事還要繼續談」：

      • 需要管理員介入（他們要能跟當事人直接對話）
      • 奈奈動手刪了訊息（當事人可能想追問、也可能要申訴）
      • 模型自己說要轉人工

    設定成 always 的話就每張都開 —— 有些社群偏好所有客訴都留一個可追溯的空間。
    """
    mode = guild_config.get(ticket.guild_id, "TICKET_THREAD_MODE")
    if mode == "off":
        return False
    if mode == "always":
        return True
    return bool(outcome.deleted or outcome.blocked_reason
                or outcome.decision.action in (ACT_NOTIFY, ACT_ESCALATE))


async def open_thread(ticket: Ticket, *, parent: discord.TextChannel,
                      opener: discord.Member | discord.User) -> discord.Thread | None:
    """開一個只有當事人（和有權限的管理員）看得到的討論串。

    用 private_thread + invitable=False：這樣**被檢舉的人看不到**，
    當事人也沒辦法把別人拉進來。管理員則靠「管理討論串」權限自然看得到，
    不需要一個一個加。

    開不起來就回 None —— 客服單本身不能因為開不了串而失敗，
    大不了退回原本的 ephemeral 回覆。
    """
    if isinstance(parent, discord.Thread):
        parent = parent.parent
    if not isinstance(parent, discord.TextChannel):
        return None

    name = f"🎫 客服單 #{ticket.id} - {opener.display_name}"[:100]
    try:
        thread = await parent.create_thread(
            name=name,
            type=discord.ChannelType.private_thread,
            auto_archive_duration=config.TICKET_THREAD_ARCHIVE_MINUTES,
            invitable=False,
        )
        await thread.add_user(opener)
    except discord.Forbidden:
        logger.info("🎫 #%d 沒有開私密討論串的權限（退回 ephemeral）", ticket.id)
        return None
    except discord.HTTPException as e:
        logger.warning("🎫 #%d 開討論串失敗：%s", ticket.id, e)
        return None

    set_thread(ticket.id, thread.id)
    logger.info("🎫 #%d 開了討論串 %s", ticket.id, thread.id)
    return thread


def thread_intro(ticket: Ticket, outcome: "Outcome") -> discord.Embed:
    embed = discord.Embed(
        title=f"🎫 客服單 #{ticket.id}",
        description=ticket.subject[:900],
        color=0xFFB7C5,
    )
    embed.add_field(name="開單的人", value=f"<@{ticket.user_id}>", inline=True)
    if ticket.is_report:
        embed.add_field(name="關於", value=f"{ticket.target_user_name} 的一則訊息",
                        inline=True)
    if outcome.context:
        embed.add_field(name="我看到的那段對話", value=outcome.context[:1000],
                        inline=False)
    if outcome.deleted:
        embed.add_field(name="已處理", value="那則訊息我移除了。", inline=False)
    elif outcome.notified_staff:
        embed.add_field(name="狀態", value="已經轉給管理員，他們會在這裡跟你說。",
                        inline=False)
    embed.set_footer(
        text="這裡只有你和管理員看得到。想補充什麼直接打在這裡，我看得到 🌸")
    return embed


async def close_thread(ticket: Ticket, bot: discord.Client) -> None:
    """結案時把串封存＋鎖起來。

    刻意不刪除：對話紀錄是處置的一部分，之後有爭議要翻得出來。
    """
    if not ticket.thread_id:
        return
    thread = bot.get_channel(ticket.thread_id)
    if not isinstance(thread, discord.Thread):
        return
    try:
        await thread.edit(archived=True, locked=True)
    except discord.HTTPException as e:
        logger.debug("🎫 #%d 封存討論串失敗（忽略）：%s", ticket.id, e)


# ── 單的清單 ───────────────────────────────────────────

def all_for_staff(guild_id: int | None, limit: int = 15) -> list[Ticket]:
    """給管理員看的：還沒處理完的排前面，其餘照新到舊。

    **一定要限定 guild。** 這個機器人同時在多台伺服器上，而客服單裡有騷擾
    檢舉（誰檢舉了誰）與很私人的求助內容。不過濾的話，任何一台伺服器的
    管理員都能讀到其他所有伺服器的單——那不是顯示錯誤，是隱私外洩。
    """
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM tickets WHERE guild_id IS ? ORDER BY"
            " CASE status WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END, id DESC LIMIT ?",
            (guild_id, WAITING, OPEN, max(limit, 1))).fetchall()
    return [_row(r) for r in rows]


def counts(guild_id: int | None) -> dict[str, int]:
    """這個伺服器的各狀態單數。清單過濾了、統計數字沒過濾的話一樣會露餡。"""
    with _connect() as c:
        rows = c.execute("SELECT status, COUNT(*) AS n FROM tickets"
                         " WHERE guild_id IS ? GROUP BY status", (guild_id,)).fetchall()
    return {r["status"]: r["n"] for r in rows}


_STATUS_LABEL = {
    OPEN: "🟢 處理中",
    WAITING: "🟡 等人決定",
    RESOLVED: "✅ 已處理",
    CLOSED: "⚪ 已關閉",
}


#: 舉發案件的摘要（main 啟動時掛上 moderation.list_lines）。
#: 客服單模組不該認識舉發那一套，所以只留掛鉤。
_case_lines = None


def on_case_lines(callback) -> None:
    global _case_lines
    _case_lines = callback


def list_embed(rows: list[Ticket], *, as_staff: bool,
               guild_id: int | None = None,
               viewer_id: int | None = None) -> discord.Embed:
    """把單列成清單。

    管理員和一般使用者看到的是**不同的東西**，不是同一份的權限遮罩：
      • 管理員：所有人的單、誰開的、檢舉了誰 —— 他要據此做事
      • 一般使用者：只有自己的單，而且不顯示被檢舉者是誰
        （他本來就知道自己檢舉了誰，但清單上寫出來只會讓截圖外流時更難看）
    """
    if as_staff:
        stat = counts(guild_id)
        embed = discord.Embed(
            title="🎫 所有客服單",
            description=(f"等人決定 **{stat.get(WAITING, 0)}**　"
                         f"處理中 **{stat.get(OPEN, 0)}**　"
                         f"已處理 **{stat.get(RESOLVED, 0)}**　"
                         f"已關閉 **{stat.get(CLOSED, 0)}**"),
            color=0x5865F2,
        )
    else:
        embed = discord.Embed(
            title="🎫 你開過的單",
            description="只有你和管理員看得到這些。",
            color=0xFFB7C5,
        )

    # 舉發案件接在同一份清單裡 —— 對使用者來說那就是「我反映過的事」，
    # 分兩個地方看等於把模組怎麼切的丟給他承擔。
    cases: list[str] = []
    if guild_id and _case_lines is not None:
        try:
            cases = _case_lines(guild_id, viewer_id, as_staff=as_staff)
        except Exception:  # noqa: BLE001
            cases = []

    if not rows and not cases:
        embed.add_field(
            name="（空的）",
            value="目前沒有單。" if as_staff else "你還沒開過單 🌸",
            inline=False)
        return embed

    for t in rows[:10]:
        label = _STATUS_LABEL.get(t.status, t.status)
        when = f"<t:{int(t.created_at)}:R>"

        if as_staff:
            who = f"<@{t.user_id}>"
            about = f"　→ 檢舉 <@{t.target_user_id}>" if t.is_report else ""
            name = f"#{t.id}　{label}"
            value = f"{who}{about}　{when}\n{t.subject[:120]}"
        else:
            name = f"#{t.id}　{label}"
            value = f"{when}\n{t.subject[:120]}"

        if t.thread_id:
            value += f"\n<#{t.thread_id}>"

        embed.add_field(name=name, value=value or "—", inline=False)

    if len(rows) > 10:
        embed.set_footer(text=f"只顯示最近 10 張，總共 {len(rows)} 張")

    if cases:
        embed.add_field(
            name="🚩 舉發案件",
            value="\n".join(cases)[:1000],
            inline=False)

    return embed


# ── 垃圾單過濾 ─────────────────────────────────────────

@dataclass
class Junk:
    """這張單值不值得建。reply 是要回給他的話（**不能是沉默**）。"""
    is_junk: bool
    reply: str = ""
    log: str = ""


# 一眼就知道是在試玩的內容
_TEST_WORDS = ("test", "testing", "測試", "試試", "asdf", "qwer", "123", "1234",
               "aaa", "abc", "哈囉", "hello", "hi", "在嗎", "有人嗎", "?", "？")

# 只有標點、符號、emoji，沒有任何文字
_NO_WORDS = re.compile(r"^[\W_\s]*$", re.UNICODE)


def looks_like_junk(text: str, *, user_id: int, guild_id: int | None = None) -> Junk:
    """建單之前先擋掉明顯的垃圾。

    擋在這裡而不是交給模型判斷，是因為垃圾單的代價有兩層：資料庫多一列沒人看的單，
    **而且每一張都要燒一次模型呼叫**。這些規則都是本地的字串判斷，不花錢也不會慢。

    ## 但有一條凌駕一切的例外

    這是情緒陪伴機器人。「救我」只有兩個字、「想死」只有兩個字 ——
    任何長度或內容規則都**不准**擋掉這種訊息。所以求助字眼的檢查放在最前面，
    命中就直接放行，後面的規則一律不跑。

    寧可讓幾張垃圾單進來，也不要漏掉一個真的在求救的人。
    """
    raw = (text or "").strip()

    # ① 安全閥：求助字眼一律放行，不再往下判斷
    #
    # 這條**一定要放在最前面**。實測「救我」兩個字會被下面的最低字數規則擋掉，
    # 而那是這整個功能最不能發生的事 —— 求救的人不會先湊滿四個字再送出。
    lowered = raw.lower()
    if any(hint in raw for hint in config.TICKET_ALWAYS_ACCEPT_HINTS):
        return Junk(False)

    # ② 完全沒東西
    if not raw:
        return Junk(True, "你好像沒有打到東西 —— 想說什麼再跟我說一次就好 🌸",
                    "空白")

    # ③ 只有標點／emoji
    if _NO_WORDS.match(raw):
        return Junk(True,
                    "我看不懂這樣是什麼意思 😅 用一兩句話跟我說發生什麼事好嗎？",
                    "只有符號")

    # ④ 同一個字重複刷（aaaaa、嗚嗚嗚嗚嗚嗚）
    stripped = re.sub(r"\s", "", raw)
    if len(stripped) >= 4 and len(set(stripped)) == 1:
        return Junk(True, "你還好嗎？想說什麼可以慢慢打，我等你 🌸", "單字重複")

    # ⑤ 一看就是在試玩的
    if lowered in _TEST_WORDS or raw in _TEST_WORDS:
        return Junk(True,
                    "嗨嗨，我在 🌸 如果真的有事要處理，直接跟我說發生什麼事就好。",
                    "測試字樣")

    # ⑥ 短到沒有資訊量（求助字眼已經在①放行了，走到這裡的是真的太短）
    if len(stripped) < config.TICKET_MIN_CHARS:
        return Junk(True,
                    f"可以再多說一點嗎？我需要知道發生什麼事才幫得上忙 🌸",
                    f"太短（{len(stripped)} 字）")

    # ⑦ 跟自己剛剛開過的一模一樣 —— 連點或洗單
    if _duplicate_recently(user_id, raw, guild_id):
        return Junk(True,
                    "這件事你剛剛已經跟我說過了，我正在處理，不用再開一張 🌸",
                    "重複提交")

    # ⑧ 短時間開太多張
    n = tickets_in_last_hour(user_id, guild_id)
    if n >= config.TICKET_MAX_PER_HOUR:
        return Junk(True,
                    "你這一個小時開了不少張單，先讓我把手上的處理完好嗎？"
                    "真的很急的話直接找管理員 🙏",
                    f"一小時內第 {n + 1} 張")

    return Junk(False)


def _duplicate_recently(user_id: int, subject: str, guild_id: int | None,
                        minutes: int = 30) -> bool:
    since = time.time() - minutes * 60
    with _connect() as c:
        row = c.execute(
            "SELECT 1 FROM tickets WHERE user_id=? AND guild_id IS ? AND subject=?"
            " AND created_at>=? LIMIT 1",
            (user_id, guild_id, subject[:1000], since)).fetchone()
    return row is not None


def tickets_in_last_hour(user_id: int, guild_id: int | None) -> int:
    """限定 guild：在 A 服開了幾張單，不該讓他在 B 服求助被擋下來。"""
    since = time.time() - 3600
    with _connect() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM tickets"
                        " WHERE user_id=? AND guild_id IS ? AND created_at>=?",
                        (user_id, guild_id, since)).fetchone()
    return int(row["n"] or 0)


# ── 濫用處置：警告 → 禁止開單 → 禁言 ────────────────────

def strikes_of(user_id: int) -> tuple[int, float | None]:
    """回傳 (累計次數, 被禁到什麼時候)。"""
    with _connect() as c:
        row = c.execute("SELECT strikes, banned_until FROM ticket_strikes"
                        " WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return 0, None
    return int(row["strikes"] or 0), row["banned_until"]


def banned_until(user_id: int) -> float | None:
    """還在禁止開單期間就回到期時間，否則 None。"""
    _n, until = strikes_of(user_id)
    return until if (until and until > time.time()) else None


def add_strike(user_id: int, note: str = "") -> tuple[int, float | None]:
    """記一次濫用，必要時自動禁止開單。

    累計次數**會隨時間淡掉**（超過 STRIKE_DECAY_HOURS 沒再犯就歸零）——
    一個人上個月手滑送過兩張空白單，不該讓他今天多打一個錯字就被禁。
    """
    now = time.time()
    n, _until = strikes_of(user_id)

    with _connect() as c:
        row = c.execute("SELECT last_at FROM ticket_strikes WHERE user_id=?",
                        (user_id,)).fetchone()
        last = row["last_at"] if row else None

    if last and (now - last) > config.TICKET_STRIKE_DECAY_HOURS * 3600:
        n = 0      # 太久沒犯了，重新算

    n += 1
    until = None
    if n >= config.TICKET_STRIKE_BAN_AT:
        until = now + config.TICKET_BAN_HOURS * 3600

    with _connect() as c:
        c.execute(
            "INSERT INTO ticket_strikes (user_id,strikes,last_at,banned_until,note)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(user_id) DO UPDATE SET"
            " strikes=excluded.strikes, last_at=excluded.last_at,"
            " banned_until=excluded.banned_until, note=excluded.note",
            (user_id, n, now, until, note[:200]))

    if until:
        logger.info("🎫 禁止開單 │ user=%d │ 累計 %d 次 │ 到 %s",
                    user_id, n, time.strftime("%m-%d %H:%M", time.localtime(until)))
    return n, until


def clear_strikes(user_id: int) -> None:
    """管理員手動赦免。"""
    with _connect() as c:
        c.execute("DELETE FROM ticket_strikes WHERE user_id=?", (user_id,))


def abuse_notice(n: int, until: float | None) -> str:
    """警告的話怎麼講。

    先警告再處置，而且**講清楚還剩幾次** —— 被靜靜禁掉卻不知道為什麼，
    只會讓人更生氣，也讓真的有事的人不知道該怎麼找到人。
    """
    if until:
        when = f"<t:{int(until)}:R>"
        return (f"你送了太多沒有內容的單，我先暫停你開單的功能，{when}會自動恢復。\n"
                f"-# 真的有急事請直接找管理員。判斷錯了的話也跟他們說一聲。")

    left = max(config.TICKET_STRIKE_BAN_AT - n, 0)
    return (f"⚠️ 這是第 {n} 次送出沒有內容的單。"
            f"再 {left} 次我就會暫停你開單的功能。\n"
            f"-# 有事的話直接說發生什麼事就好，我在聽 🌸")


# ── 禁言（timeout）──────────────────────────────────────

ACT_TIMEOUT = "timeout"


def may_timeout(ticket: Ticket, member: discord.Member | None,
                me: discord.Member | None) -> Verdict:
    """奈奈可不可以把這個人禁言。

    禁言比刪訊息更重 —— 刪的是一句話，禁言是讓一個人在一段時間內完全不能說話。
    所以除了刪除那一整套規則之外，還多兩道：

      • **必須開著設定**（預設關閉）。這個權力預設不給 AI，要人明確打開。
      • **時間有上限**，而且遠短於 Discord 允許的 28 天。禁言是為了讓當下冷靜，
        不是替代管理員的處分決定。

    禁言是可逆的（解除就恢復），這點比刪訊息好，但還是要通知管理員並附解除按鈕。
    """
    if not guild_config.get(getattr(member, "guild", None) and member.guild.id,
                            "TICKET_AI_CAN_TIMEOUT"):
        return Verdict(False, "設定上關閉了「讓奈奈禁言」")
    if member is None:
        return Verdict(False, "找不到這個人（可能已經離開伺服器）")
    if me is None or not me.guild_permissions.moderate_members:
        return Verdict(False, "奈奈沒有「禁言成員」權限")
    if _is_staff(member):
        return Verdict(False, "對方是管理員／版主，這種事要人來判斷")
    if member.id == me.id:
        return Verdict(False, "不能禁言自己")
    if member.top_role >= me.top_role:
        return Verdict(False, "對方的身分組比奈奈高，禁不了")
    if member.timed_out:
        return Verdict(False, "這個人已經在禁言中了")
    return Verdict(True)


async def apply_timeout(ticket: Ticket, member: discord.Member,
                        *, minutes: int, reason: str) -> bool:
    """執行禁言。時間一律夾在設定的上限內。"""
    minutes = max(1, min(minutes, config.TICKET_TIMEOUT_MAX_MINUTES))
    try:
        await member.timeout_for(
            datetime.timedelta(minutes=minutes),
            reason=f"客服單 #{ticket.id}：{reason[:80]}")
    except discord.HTTPException as e:
        logger.warning("🎫 #%d 禁言失敗：%s", ticket.id, e)
        return False

    log_action(ticket.id, ACT_TIMEOUT, actor="ai", reason=reason,
               payload={"user_id": member.id, "user_name": member.display_name,
                        "minutes": minutes})
    logger.info("🎫 #%d 禁言 %s（%d）%d 分鐘", ticket.id,
                member.display_name, member.id, minutes)
    return True


async def lift_timeout(ticket: Ticket, bot: discord.Client, staff_id: int) -> str:
    """解除禁言（管理員判定誤判時）。"""
    found = None
    with _connect() as c:
        row = c.execute(
            "SELECT id,payload FROM ticket_actions WHERE ticket_id=? AND action=?"
            " AND undone_at IS NULL ORDER BY id DESC LIMIT 1",
            (ticket.id, ACT_TIMEOUT)).fetchone()
    if row:
        try:
            found = (row["id"], json.loads(row["payload"] or "{}"))
        except json.JSONDecodeError:
            found = (row["id"], {})
    if not found:
        return "這張單沒有可以解除的禁言紀錄。"

    action_id, payload = found
    guild = bot.get_guild(ticket.guild_id or 0)
    member = guild.get_member(payload.get("user_id") or 0) if guild else None
    if member is None:
        return "找不到那個人（可能已經離開伺服器）。"

    try:
        await member.remove_timeout(reason=f"客服單 #{ticket.id}：管理員解除")
    except discord.HTTPException as e:
        return f"解除失敗：{e}"

    mark_undone(action_id, staff_id)
    log_action(ticket.id, "lift_timeout", actor=f"staff:{staff_id}",
               reason="管理員判定為誤判")
    logger.info("🎫 #%d 解除禁言（由 %d）", ticket.id, staff_id)
    await refresh_staff_message(ticket, bot, note="🔊 禁言已解除", by=staff_id)
    return f"已經解除 {member.display_name} 的禁言。"


async def refresh_staff_message(ticket: Ticket, bot: discord.Client, *,
                                note: str = "", by: int | None = None) -> None:
    """就地更新管理員那則通知。

    為什麼不另外貼一則：一張單如果貼「已刪除」→「已還原」→「已結案」三則訊息，
    管理頻道很快就變成一長串互相矛盾的公告，最後沒人知道哪一則才是現在的狀態。
    改成永遠只有一則，看到什麼就是什麼。

    已經結案的把按鈕收掉 —— 留著一顆按了會說「找不到」的鈕只是誤導。
    """
    if not ticket.staff_message_id:
        return

    channel_id = (guild_config.get(ticket.guild_id, "TICKET_STAFF_CHANNEL_ID")
                  or guild_config.get(ticket.guild_id, "ALERT_CHANNEL_ID"))
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None:
        return

    try:
        message = await channel.fetch_message(ticket.staff_message_id)
    except discord.HTTPException:
        return

    fresh = get(ticket.id) or ticket
    embed = message.embeds[0] if message.embeds else discord.Embed()

    done = fresh.status in (RESOLVED, CLOSED)
    embed.color = 0x57F287 if done else 0xF0B232

    label = _STATUS_LABEL.get(fresh.status, fresh.status)
    line = f"{label}"
    if by:
        line += f"　由 <@{by}>"
    if note:
        line += f"\n{note}"

    # 同一個欄位反覆更新，不要每次都 add 一個新的
    for i, field in enumerate(embed.fields):
        if field.name == "目前狀態":
            embed.set_field_at(i, name="目前狀態", value=line, inline=False)
            break
    else:
        embed.add_field(name="目前狀態", value=line, inline=False)

    try:
        await message.edit(embed=embed, view=None if done else StaffView())
    except discord.HTTPException as e:
        logger.debug("🎫 #%d 更新管理員通知失敗（忽略）：%s", ticket.id, e)
