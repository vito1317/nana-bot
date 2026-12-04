"""警告與舉發 ⚠️

管理員設定規則，奈奈負責**收集說法**和**照規則執行**。

## 兩件事

  1. **警告**：管理員（或成立的舉發）給一次警告，帶點數與有效期限。
     點數累積到管理員設定的門檻 → **自動執行**對應處置（禁言／踢出／停權）。
  2. **舉發**：有人檢舉別人 → 奈奈**分別私訊**當事人和證人問說法，
     收齊之後把三方說法彙整成一張卡貼到管理頻道，由管理員裁決。

## 為什麼是「分別私訊」而不是開一個討論串

三方放同一個串裡，後講的人會被前面的說法帶著走，也很容易當場吵起來。
分開問的話每個人講的是自己記得的事，管理員看到的才是三份獨立的說法。
代價是奈奈要自己把它們湊起來 —— 那正是這個模組在做的事。

## 紅線（寫死在程式裡，不靠模型自律）

  • 管理員／身分組比奈奈高的人，**碰不到**（不發警告也不處置）
  • 處置一律留紀錄、可撤銷；踢出與停權這種不可逆的，執行前後都通知管理頻道
  • 同一個人短時間內重複舉發同一個人 → 擋下來（見 _spam_guard）
  • 私訊問話**只問一次**，對方不回就不再追；沉默不等於承認，卡片上如實寫「沒有回應」
  • 奈奈不會把某一方的說法**原封不動轉給另一方** —— 那會變成她在幫人吵架
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import discord

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.moderation")

_DB_PATH = Path(__file__).parent / "nana_moderation.db"

# 案件狀態
ASKING = "asking"        # 正在問當事人／證人
WAITING = "waiting"      # 收齊了，等管理員裁決
UPHELD = "upheld"        # 成立
SETTLED = "settled"      # 和解結案
REJECTED = "rejected"    # 不成立
CLOSED = "closed"        # 管理員結案（不裁決）

# 問話對象
ACCUSED = "accused"      # 被舉發的人
VICTIM = "victim"        # 被影響的人（第三方代為舉發時，他才是當事人）
WITNESS = "witness"      # 證人
REPORTER = "reporter"    # 舉發的人（補問細節時用）
APPEAL_WITNESS = "appeal_witness"   # 申訴時新提出的證人

_ROLE_LABEL = {ACCUSED: "當事人", VICTIM: "受害者", WITNESS: "證人",
               REPORTER: "舉發人", APPEAL_WITNESS: "申訴證人"}

# 處置動作
ACT_NONE = "none"
ACT_TIMEOUT = "timeout"
ACT_KICK = "kick"
ACT_BAN = "ban"

_ACTION_LABEL = {ACT_TIMEOUT: "禁言", ACT_KICK: "踢出", ACT_BAN: "停權"}


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(_DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            user_name  TEXT,
            reason     TEXT NOT NULL,
            points     INTEGER NOT NULL DEFAULT 1,
            issued_by  INTEGER,
            case_id    INTEGER,
            created_at REAL NOT NULL,
            expires_at REAL,
            revoked_at REAL,
            revoked_by INTEGER
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_warn ON warnings(guild_id, user_id)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS cases (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id      INTEGER NOT NULL,
            reporter_id   INTEGER NOT NULL,
            reporter_name TEXT,
            target_id     INTEGER NOT NULL,
            target_name   TEXT,
            victim_id     INTEGER,        -- 受害者（第三方代為舉發時 ≠ reporter）
            victim_name   TEXT,
            subject       TEXT NOT NULL,
            channel_id    INTEGER,
            message_id    INTEGER,
            message_text  TEXT,
            status        TEXT NOT NULL,
            verdict       TEXT,
            ai_note       TEXT,           -- 模型的判斷（人看得到，但不等於裁決）
            staff_message_id INTEGER,
            thread_id        INTEGER,      -- 舉發人追蹤進度的私密討論串
            progress_message_id INTEGER,   -- 串裡那張進度卡（就地更新）
            created_at    REAL NOT NULL,
            updated_at    REAL NOT NULL,
            closed_at     REAL
        )""")
    c.execute("""
        CREATE TABLE IF NOT EXISTS case_asks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id     INTEGER NOT NULL,
            role        TEXT NOT NULL,
            user_id     INTEGER NOT NULL,
            user_name   TEXT,
            asked_at    REAL,
            answered_at REAL,
            answer      TEXT,
            failed      TEXT,            -- 私訊寄不出去的原因
            UNIQUE (case_id, user_id, role)
        )""")
    # 舊版的唯一鍵是 (case_id, user_id)，同一個人換角色就會蓋掉原本那一列 ——
    # 而「他以證人身分講過什麼」是要留著的證據。把鍵換成含 role。
    old_unique = c.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='case_asks'"
    ).fetchone()
    if old_unique and "UNIQUE (case_id, user_id)" in (old_unique["sql"] or ""):
        c.executescript("""
            ALTER TABLE case_asks RENAME TO case_asks_old;
            CREATE TABLE case_asks (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id     INTEGER NOT NULL,
                role        TEXT NOT NULL,
                user_id     INTEGER NOT NULL,
                user_name   TEXT,
                asked_at    REAL,
                answered_at REAL,
                answer      TEXT,
                failed      TEXT,
                UNIQUE (case_id, user_id, role)
            );
            INSERT INTO case_asks
                SELECT id, case_id, role, user_id, user_name, asked_at,
                       answered_at, answer, failed FROM case_asks_old;
            DROP TABLE case_asks_old;
        """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_ask ON case_asks(case_id)")
    # 舊版建的 cases 表沒有受害者欄位 —— 補上，不然升級後整個模組都開不起來
    cols = {r["name"] for r in c.execute("PRAGMA table_info(cases)")}
    for col in ("victim_id INTEGER", "victim_name TEXT", "ai_note TEXT",
                "thread_id INTEGER", "progress_message_id INTEGER"):
        if col.split()[0] not in cols and cols:
            c.execute(f"ALTER TABLE cases ADD COLUMN {col}")

    # 和解。獨立一張表：和解是「兩個人之間的事」，有自己的生命週期
    # （提出→道歉→對方接受或不接受），跟案件的裁決狀態不是同一回事。
    c.execute("""
        CREATE TABLE IF NOT EXISTS settlements (
            case_id     INTEGER PRIMARY KEY,
            offered_at  REAL,
            apology     TEXT,
            apology_at  REAL,
            reply       TEXT,
            accepted_at REAL,
            declined_at REAL,
            discount    INTEGER DEFAULT 0,
            note        TEXT
        )""")
    # 申訴。一件案子只能申訴一次（除非管理員重開）——
    # 不限次數的話，同一個人可以靠反覆申訴把管理員耗到放棄。
    c.execute("""
        CREATE TABLE IF NOT EXISTS appeals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id       INTEGER NOT NULL,
            user_id       INTEGER NOT NULL,
            reason        TEXT NOT NULL,
            ai_result     TEXT,
            ai_reason     TEXT,
            ai_confidence REAL,
            outcome       TEXT,            -- keep / reduce / overturn
            decided_by    INTEGER,         -- 0 = 系統自動
            created_at    REAL NOT NULL,
            decided_at    REAL,
            staff_message_id INTEGER
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_appeal ON appeals(case_id)")

    # 處置紀錄（稽核）
    c.execute("""
        CREATE TABLE IF NOT EXISTS mod_actions (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            action     TEXT NOT NULL,
            minutes    INTEGER,
            reason     TEXT,
            actor      TEXT NOT NULL,     -- "auto" 或 "staff:<id>"
            case_id    INTEGER,
            created_at REAL NOT NULL,
            undone_at  REAL,
            undone_by  INTEGER
        )""")
    return c


# ── 資料 ───────────────────────────────────────────────

@dataclass
class Warning:
    id: int
    guild_id: int
    user_id: int
    user_name: str
    reason: str
    points: int
    issued_by: int | None
    case_id: int | None
    created_at: float
    expires_at: float | None
    revoked_at: float | None

    @property
    def active(self) -> bool:
        if self.revoked_at:
            return False
        return not self.expires_at or self.expires_at > time.time()


@dataclass
class Ask:
    role: str
    user_id: int
    user_name: str
    asked_at: float | None
    answered_at: float | None
    answer: str
    failed: str

    @property
    def label(self) -> str:
        return _ROLE_LABEL.get(self.role, self.role)


@dataclass
class Case:
    id: int
    guild_id: int
    reporter_id: int
    reporter_name: str
    target_id: int
    target_name: str
    victim_id: int | None
    victim_name: str
    subject: str
    channel_id: int | None
    message_id: int | None
    message_text: str
    status: str
    verdict: str
    ai_note: str
    staff_message_id: int | None
    thread_id: int | None
    progress_message_id: int | None
    created_at: float
    asks: list[Ask] = field(default_factory=list)

    @property
    def open(self) -> bool:
        return self.status in (ASKING, WAITING)

    #: victim_id 存 0 代表「**沒有特定受害者**」（洗版、廣告、違規內容這類，
    #: 受害的是整個社群）。跟 NULL（還沒判斷出來）是兩回事。
    NO_VICTIM = 0

    @property
    def no_victim(self) -> bool:
        return self.victim_id == 0 and self.victim_id is not None

    @property
    def harmed_id(self) -> int:
        """真正被冒犯的人。0 代表沒有特定的人。

        第三方代為舉發（「小明一直在罵小美」）時，該收到道歉、該決定要不要
        和解的是小美，不是路過看到的那個人。沒認出來才退回舉發人。
        """
        if self.no_victim:
            return 0
        return self.victim_id or self.reporter_id


def _warning(r: sqlite3.Row) -> Warning:
    return Warning(
        id=r["id"], guild_id=r["guild_id"], user_id=r["user_id"],
        user_name=r["user_name"] or "", reason=r["reason"], points=r["points"],
        issued_by=r["issued_by"], case_id=r["case_id"],
        created_at=r["created_at"], expires_at=r["expires_at"],
        revoked_at=r["revoked_at"])


def _case(r: sqlite3.Row, asks: list[Ask] | None = None) -> Case:
    return Case(
        id=r["id"], guild_id=r["guild_id"],
        reporter_id=r["reporter_id"], reporter_name=r["reporter_name"] or "",
        target_id=r["target_id"], target_name=r["target_name"] or "",
        victim_id=r["victim_id"] if "victim_id" in r.keys() else None,
        victim_name=(r["victim_name"] if "victim_name" in r.keys() else "") or "",
        subject=r["subject"], channel_id=r["channel_id"],
        message_id=r["message_id"], message_text=r["message_text"] or "",
        status=r["status"], verdict=r["verdict"] or "",
        ai_note=(r["ai_note"] if "ai_note" in r.keys() else "") or "",
        staff_message_id=r["staff_message_id"],
        thread_id=r["thread_id"] if "thread_id" in r.keys() else None,
        progress_message_id=(r["progress_message_id"]
                             if "progress_message_id" in r.keys() else None),
        created_at=r["created_at"], asks=asks or [])


# ── 警告 ───────────────────────────────────────────────

def warn(*, guild_id: int, user_id: int, user_name: str, reason: str,
         points: int = 1, issued_by: int | None = None,
         case_id: int | None = None) -> Warning:
    """記一次警告。有效期限照這個伺服器的設定。"""
    days = int(guild_config.get(guild_id, "MOD_WARN_EXPIRE_DAYS") or 0)
    now = time.time()
    expires = now + days * 86400 if days > 0 else None
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO warnings (guild_id,user_id,user_name,reason,points,"
            "issued_by,case_id,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (guild_id, user_id, user_name[:80], reason[:500], max(1, int(points)),
             issued_by, case_id, now, expires))
        row = c.execute("SELECT * FROM warnings WHERE id=?", (cur.lastrowid,)).fetchone()
    w = _warning(row)
    logger.info("⚠️ 警告 #%d │ %s（%d）│ %d 點 │ %s",
                w.id, user_name, user_id, w.points, reason[:60])
    return w


def warnings_of(guild_id: int, user_id: int, *, include_expired: bool = False
                ) -> list[Warning]:
    with _connect() as c:
        rows = c.execute(
            "SELECT * FROM warnings WHERE guild_id=? AND user_id=?"
            " ORDER BY id DESC", (guild_id, user_id)).fetchall()
    out = [_warning(r) for r in rows]
    return out if include_expired else [w for w in out if w.active]


def points_of(guild_id: int, user_id: int) -> int:
    """目前有效的累積點數（過期和撤銷的不算）。"""
    return sum(w.points for w in warnings_of(guild_id, user_id))


def revoke(warning_id: int, staff_id: int) -> Warning | None:
    """撤銷一次警告。**點數會跟著退回去**，所以誤判是可以完全回復的。"""
    with _connect() as c:
        c.execute("UPDATE warnings SET revoked_at=?, revoked_by=? WHERE id=?",
                  (time.time(), staff_id, warning_id))
        row = c.execute("SELECT * FROM warnings WHERE id=?", (warning_id,)).fetchone()
    return _warning(row) if row else None


def log_action(*, guild_id: int, user_id: int, action: str, minutes: int = 0,
               reason: str = "", actor: str = "auto",
               case_id: int | None = None) -> int:
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO mod_actions (guild_id,user_id,action,minutes,reason,"
            "actor,case_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (guild_id, user_id, action, minutes, reason[:500], actor, case_id,
             time.time()))
        return int(cur.lastrowid)


# ── 門檻階梯 ───────────────────────────────────────────

DEFAULT_LADDER: list[dict] = [
    {"points": 3, "action": ACT_TIMEOUT, "minutes": 60},
    {"points": 5, "action": ACT_TIMEOUT, "minutes": 1440},
    {"points": 8, "action": ACT_KICK, "minutes": 0},
]


def ladder(guild_id: int | None) -> list[dict]:
    """這個伺服器的門檻階梯（點數由小到大）。"""
    got = guild_config.get(guild_id, "MOD_LADDER")
    rungs = got if isinstance(got, list) and got else DEFAULT_LADDER
    clean = []
    for r in rungs:
        if not isinstance(r, dict):
            continue
        try:
            pts = int(r.get("points", 0))
        except (TypeError, ValueError):
            continue
        act = str(r.get("action") or ACT_NONE)
        if pts <= 0 or act not in (ACT_TIMEOUT, ACT_KICK, ACT_BAN):
            continue
        clean.append({"points": pts, "action": act,
                      "minutes": max(0, int(r.get("minutes") or 0))})
    return sorted(clean, key=lambda r: r["points"])


def rung_for(guild_id: int | None, points: int) -> dict | None:
    """這個點數**剛好踩到**哪一階。

    刻意用「剛好等於」而不是「大於等於最高階」：不然每加一點警告就會再處置一次，
    同一個人連續被禁言三次，而他只是多被記了一點。
    """
    for rung in ladder(guild_id):
        if rung["points"] == points:
            return rung
    return None


def ladder_text(guild_id: int | None) -> str:
    rows = ladder(guild_id)
    if not rows:
        return "（沒有設定，累積警告不會自動處置）"
    out = []
    for r in rows:
        act = _ACTION_LABEL.get(r["action"], r["action"])
        if r["action"] == ACT_TIMEOUT and r["minutes"]:
            mins = r["minutes"]
            act += f" {mins // 60} 小時" if mins >= 60 else f" {mins} 分鐘"
        out.append(f"**{r['points']} 點** → {act}")
    return "\n".join(out)


# ── 紅線 ───────────────────────────────────────────────

@dataclass
class Verdict:
    allowed: bool
    reason: str = ""


def _is_staff(member: discord.Member | None) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return bool(perms.administrator or perms.manage_guild or perms.manage_messages)


def may_punish(member: discord.Member | None, me: discord.Member | None,
               action: str) -> Verdict:
    """奈奈可不可以對這個人執行這個處置。

    **這裡不問模型。** 「該不該罰」是規則決定的，「能不能罰」是程式決定的。
    """
    if member is None:
        return Verdict(False, "找不到這個人（可能已經離開伺服器）")
    if member.bot:
        return Verdict(False, "對象是機器人")
    if _is_staff(member):
        return Verdict(False, "對象是管理員／版主，這種事要人來決定")
    if me is None:
        return Verdict(False, "奈奈不在這個伺服器裡")
    if getattr(member, "top_role", None) and getattr(me, "top_role", None) \
            and member.top_role >= me.top_role:
        return Verdict(False, "對方的身分組比奈奈高，她動不了")

    perms = me.guild_permissions
    need = {ACT_TIMEOUT: ("moderate_members", "禁言成員"),
            ACT_KICK: ("kick_members", "踢出成員"),
            ACT_BAN: ("ban_members", "停權成員")}.get(action)
    if need and not getattr(perms, need[0], False):
        return Verdict(False, f"奈奈沒有「{need[1]}」權限")
    return Verdict(True)


def _spam_guard(guild_id: int, reporter_id: int, target_id: int) -> str:
    """同一個人一直舉發同一個人 → 擋下來。

    舉發是會讓被舉發的人收到私訊的，沒有這道閘等於給了一個騷擾別人的工具。
    """
    window = time.time() - 3600
    with _connect() as c:
        same = c.execute(
            "SELECT COUNT(*) n FROM cases WHERE guild_id=? AND reporter_id=?"
            " AND target_id=? AND created_at>?",
            (guild_id, reporter_id, target_id, window)).fetchone()["n"]
        total = c.execute(
            "SELECT COUNT(*) n FROM cases WHERE guild_id=? AND reporter_id=?"
            " AND created_at>?", (guild_id, reporter_id, window)).fetchone()["n"]
    if same:
        return "你一小時內已經舉發過同一個人了，先等管理員看完那一件 🌸"
    if total >= int(config.MOD_MAX_REPORTS_PER_HOUR):
        return "你這一小時的舉發次數已經到上限了，先等等好嗎 🌸"
    return ""


# ── 舉發案件 ───────────────────────────────────────────

def open_case(*, guild_id: int, reporter_id: int, reporter_name: str,
              target_id: int, target_name: str, subject: str,
              victim_id: int | None = None, victim_name: str = "",
              channel_id: int | None = None, message_id: int | None = None,
              message_text: str = "") -> tuple[Case | None, str]:
    """開一件舉發。擋下來的話回 (None, 原因)。"""
    if reporter_id == target_id:
        return None, "不能舉發自己喔 🌸"
    blocked = _spam_guard(guild_id, reporter_id, target_id)
    if blocked:
        return None, blocked

    now = time.time()
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO cases (guild_id,reporter_id,reporter_name,target_id,"
            "target_name,victim_id,victim_name,subject,channel_id,message_id,"
            "message_text,status,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, reporter_id, reporter_name[:80], target_id, target_name[:80],
             victim_id, (victim_name or "")[:80],
             subject[:1000], channel_id, message_id, message_text[:1000],
             ASKING, now, now))
        row = c.execute("SELECT * FROM cases WHERE id=?", (cur.lastrowid,)).fetchone()
    case = _case(row)
    logger.info("🚩 舉發 #%d │ %s（%d）→ %s（%d）│ %s",
                case.id, reporter_name, reporter_id, target_name, target_id,
                subject[:60])
    return case, ""


def get_case(case_id: int) -> Case | None:
    with _connect() as c:
        row = c.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return None
        asks = c.execute("SELECT * FROM case_asks WHERE case_id=? ORDER BY id",
                         (case_id,)).fetchall()
    return _case(row, [Ask(role=a["role"], user_id=a["user_id"],
                           user_name=a["user_name"] or "", asked_at=a["asked_at"],
                           answered_at=a["answered_at"], answer=a["answer"] or "",
                           failed=a["failed"] or "") for a in asks])


def by_staff_message(message_id: int) -> Case | None:
    with _connect() as c:
        row = c.execute("SELECT id FROM cases WHERE staff_message_id=?",
                        (message_id,)).fetchone()
    return get_case(row["id"]) if row else None


def set_staff_message(case_id: int, message_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE cases SET staff_message_id=? WHERE id=?",
                  (message_id, case_id))


def set_status(case_id: int, status: str, *, verdict: str = "") -> None:
    with _connect() as c:
        c.execute("UPDATE cases SET status=?, verdict=COALESCE(NULLIF(?,''),verdict),"
                  " updated_at=?, closed_at=CASE WHEN ? IN ('upheld','rejected','closed')"
                  " THEN ? ELSE closed_at END WHERE id=?",
                  (status, verdict[:500], time.time(), status, time.time(), case_id))


def note_ask(case_id: int, role: str, user_id: int, user_name: str,
             *, failed: str = "") -> None:
    """記下「問過誰了」。**同一個人只問一次**（UNIQUE 擋住重複）。"""
    with _connect() as c:
        c.execute(
            "INSERT INTO case_asks (case_id,role,user_id,user_name,asked_at,failed)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(case_id,user_id,role) DO UPDATE SET"
            " failed=excluded.failed, asked_at=excluded.asked_at",
            (case_id, role, user_id, user_name[:80], time.time(), failed[:200]))


def record_answer(case_id: int, user_id: int, answer: str) -> bool:
    """收下某個人的說法。回傳是否真的有記到（沒被問過的人不算）。"""
    with _connect() as c:
        cur = c.execute(
            "UPDATE case_asks SET answer=?, answered_at=? WHERE id = ("
            "  SELECT id FROM case_asks WHERE case_id=? AND user_id=?"
            "  AND answered_at IS NULL ORDER BY id DESC LIMIT 1)",
            (answer[:2000], time.time(), case_id, user_id))
        return cur.rowcount > 0


def pending_answer_for(user_id: int) -> Case | None:
    """這個人現在有沒有一件「被問了還沒回」的案子。

    用來接私訊：他直接在私訊裡打字回覆時，要知道那句話屬於哪一件。
    只認**最近一件**，而且過了時限就不再認 —— 不然他幾天後隨口講一句話，
    會被當成對某件舊案的說法記進卡片裡。
    """
    cutoff = time.time() - config.MOD_ASK_WINDOW_HOURS * 3600
    with _connect() as c:
        row = c.execute(
            "SELECT case_id FROM case_asks WHERE user_id=? AND answered_at IS NULL"
            " AND asked_at > ? ORDER BY asked_at DESC LIMIT 1",
            (user_id, cutoff)).fetchone()
    if not row:
        return None
    case = get_case(row["case_id"])
    return case if case and case.open else None


def all_answered(case: Case) -> bool:
    """該問的都問完了嗎（寄不出去的算問完 —— 再等也不會有答案）。"""
    return all(a.answered_at or a.failed for a in case.asks)


def open_cases(guild_id: int, limit: int = 15) -> list[Case]:
    with _connect() as c:
        rows = c.execute(
            "SELECT id FROM cases WHERE guild_id=? AND status IN (?,?)"
            " ORDER BY id DESC LIMIT ?",
            (guild_id, ASKING, WAITING, limit)).fetchall()
    return [c for c in (get_case(r["id"]) for r in rows) if c]


# ── 自動執行處置 ───────────────────────────────────────

@dataclass
class Enforced:
    """實際做了什麼。done=False 時 why 是沒做的原因。"""
    done: bool = False
    action: str = ACT_NONE
    minutes: int = 0
    why: str = ""
    points: int = 0


async def enforce(guild: discord.Guild, member: discord.Member | None, *,
                  points: int, case_id: int | None = None,
                  reason: str = "") -> Enforced:
    """點數剛好踩到某一階 → **直接執行**那一階的處置。

    管理員要的就是「設好就自動跑」，所以這裡不再問人。但自動的前提是
    那些設定本來就是人訂的，而且每一步都留紀錄、通知、可撤銷。

    紅線照樣先過一次（may_punish）—— 設定寫得再狠，也動不了管理員、
    動不了身分組比奈奈高的人、沒有權限就不會硬做。
    """
    rung = rung_for(guild.id, points)
    if rung is None:
        return Enforced(points=points, why="還沒踩到門檻")

    action, minutes = rung["action"], rung["minutes"]
    check = may_punish(member, guild.me, action)
    if not check.allowed:
        logger.info("⚠️ %d 點該 %s，但沒做：%s", points, action, check.reason)
        return Enforced(action=action, minutes=minutes, points=points,
                        why=check.reason)

    note = f"累積警告 {points} 點" + (f"｜{reason[:80]}" if reason else "")
    try:
        if action == ACT_TIMEOUT:
            import datetime
            until = datetime.timedelta(minutes=max(1, minutes))
            await member.timeout_for(until, reason=note)
        elif action == ACT_KICK:
            await member.kick(reason=note)
        elif action == ACT_BAN:
            await member.ban(reason=note, delete_message_days=0)
    except discord.Forbidden:
        return Enforced(action=action, minutes=minutes, points=points,
                        why="Discord 拒絕了（權限或身分組順序）")
    except discord.HTTPException as e:
        return Enforced(action=action, minutes=minutes, points=points,
                        why=f"執行失敗：{str(e)[:80]}")

    log_action(guild_id=guild.id, user_id=member.id, action=action,
               minutes=minutes, reason=note, actor="auto", case_id=case_id)
    logger.info("⚖️ 自動處置 │ %s（%d）│ %s%s │ %d 點",
                member.display_name, member.id, _ACTION_LABEL.get(action, action),
                f" {minutes} 分" if minutes else "", points)
    return Enforced(done=True, action=action, minutes=minutes, points=points)


async def undo_action(guild: discord.Guild, action_id: int, staff_id: int) -> str:
    """撤銷一次自動處置（禁言解除、停權解除）。踢出沒辦法收回，只能再邀請。"""
    with _connect() as c:
        row = c.execute("SELECT * FROM mod_actions WHERE id=?", (action_id,)).fetchone()
    if row is None:
        return "找不到這筆處置紀錄。"
    if row["undone_at"]:
        return "這筆已經撤銷過了。"

    kind = row["action"]
    try:
        if kind == ACT_TIMEOUT:
            member = guild.get_member(row["user_id"])
            if member is None:
                return "他已經不在這個伺服器了。"
            await member.timeout_for(None, reason=f"由 {staff_id} 撤銷")
        elif kind == ACT_BAN:
            await guild.unban(discord.Object(id=row["user_id"]),
                              reason=f"由 {staff_id} 撤銷")
        elif kind == ACT_KICK:
            return "踢出沒辦法收回，要請他自己重新加入 🙏"
    except discord.HTTPException as e:
        return f"撤銷失敗：{str(e)[:100]}"

    with _connect() as c:
        c.execute("UPDATE mod_actions SET undone_at=?, undone_by=? WHERE id=?",
                  (time.time(), staff_id, action_id))
    return f"已撤銷{_ACTION_LABEL.get(kind, kind)}。"


def last_action(guild_id: int, user_id: int,
                case_id: int | None = None) -> int | None:
    """最近一次還沒撤銷的自動處置 id。

    **給定 case_id 時只找那件案子的處置。** 少了這個限制會出事：
    同一個人有兩件案子時，他對 A 案申訴成功，卻把 B 案的禁言一起解掉了 ——
    B 案那邊沒有任何人同意過這件事。
    """
    sql = ("SELECT id FROM mod_actions WHERE guild_id=? AND user_id=?"
           " AND actor='auto' AND undone_at IS NULL")
    args: list = [guild_id, user_id]
    if case_id is not None:
        sql += " AND case_id=?"
        args.append(case_id)
    with _connect() as c:
        row = c.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
    return int(row["id"]) if row else None


# ── 私訊問話 ───────────────────────────────────────────

def ask_text(case: Case, role: str) -> str:
    """要私訊給對方的那句話。

    寫法上有幾件事是刻意的：
      • **不轉述舉發人的原話**，只講「有人反映了什麼類型的事」——
        原話常常帶情緒，原封不動轉過去等於幫忙吵架
      • 明說「還沒有任何處置」，不然對方會以為自己已經被定罪
      • 明說可以不回答 —— 逼問換不到真話，只會換到防衛
    """
    who = case.target_name or "某位成員"
    if role == ACCUSED:
        return (
            f"嗨，我是{config.BOT_NAME} 🌸\n"
            f"有人向管理員反映了一件跟你有關的事，我想先聽聽你的說法。\n\n"
            f"**事由**：{case.subject[:300]}\n"
            + (f"**相關訊息**：{case.message_text[:200]}\n" if case.message_text else "")
            + f"\n你願意的話，直接回覆我就好（我會原話轉給管理員，不會給其他人看）。\n"
            f"-# 目前**還沒有任何處置**，這只是在了解情況。你也可以不回答，"
            f"我會如實寫「沒有回應」。")
    if role == VICTIM:
        # 他沒有自己來講，是別人替他反映的。所以第一句要先說明「為什麼我會來問你」，
        # 而且要講得很清楚：**他可以完全不回應**，也可以說「其實沒事」。
        # 被別人替自己定義成受害者，本身就是一件不太舒服的事。
        return (
            f"嗨，我是{config.BOT_NAME} 🌸\n"
            f"有人向管理員反映了一件事，說你可能被影響到，我想確認一下你的想法。\n\n"
            f"**他說的是**：{case.subject[:300]}\n\n"
            f"這樣的描述跟你的感受一樣嗎？想補充什麼直接回覆我就好。\n"
            f"-# 如果你覺得沒這回事、或不想處理，直接說就可以，我會照你說的轉給管理員。"
            f"不回覆也沒關係，我只會問這一次。")
    if role == APPEAL_WITNESS:
        # 申訴證人要說清楚「這是在複查一件已經處置過的事」——
        # 不講的話他會以為自己被捲進一件新的檢舉。
        return (
            f"嗨，我是{config.BOT_NAME} 🌸\n"
            f"有人對一件已經處置過的事提出申訴，說你當時在場。\n\n"
            f"**事由**：{case.subject[:300]}\n\n"
            f"你記得的部分直接回覆我就好 —— 尤其是**前後發生了什麼**。\n"
            f"-# 你的說法只會給管理員看。沒看到或不確定也可以直接說，"
            f"不想回答也沒關係。")
    if role == WITNESS:
        return (
            f"嗨，我是{config.BOT_NAME} 🌸\n"
            f"有件事發生的時候你可能在場，管理員想知道你看到什麼。\n\n"
            f"**事由**：{case.subject[:300]}\n"
            f"**涉及**：{who}\n\n"
            f"你記得的部分直接回覆我就好；不確定或沒看到也可以直接說。\n"
            f"-# 你的說法只會給管理員看，不會轉給當事人。不想回答也沒關係。")
    return (f"嗨 🌸 關於你提出的那件事（{case.subject[:200]}），"
            f"管理員想再多了解一點，可以補充嗎？")


async def ask(bot: discord.Client, case: Case, user: discord.abc.User,
              role: str) -> bool:
    """私訊問一個人。寄不出去（關私訊）也要記下來，卡片上要看得到。"""
    try:
        dm = user.dm_channel or await user.create_dm()
        await dm.send(ask_text(case, role), view=AnswerView())
        note_ask(case.id, role, user.id, getattr(user, "display_name", ""))
        logger.info("🚩 #%d 已私訊%s %s（%d）", case.id,
                    _ROLE_LABEL.get(role, role),
                    getattr(user, "display_name", ""), user.id)
        return True
    except discord.Forbidden:
        note_ask(case.id, role, user.id, getattr(user, "display_name", ""),
                 failed="他關閉了私訊")
        return False
    except discord.HTTPException as e:
        note_ask(case.id, role, user.id, getattr(user, "display_name", ""),
                 failed=f"私訊失敗：{str(e)[:60]}")
        return False


class AnswerModal(discord.ui.Modal):
    """在私訊裡按「✍️ 回覆」跳出來的框。

    為什麼不只靠「直接打字回覆」：私訊裡的閒聊很容易被誤收成證詞，
    而且他可能分好幾則講。用框的話送出的就是完整一份，邊界很清楚。
    （直接打字還是收得到，見 main.handle_case_dm —— 兩條路都留著。）
    """

    def __init__(self) -> None:
        super().__init__(title="你的說法", custom_id="mod:answer:modal")
        self.add_item(discord.ui.InputText(
            label="發生了什麼事？",
            style=discord.InputTextStyle.long,
            placeholder="照你記得的講就好，不確定的地方可以說不確定。",
            max_length=1500, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        case = pending_answer_for(interaction.user.id)
        if case is None:
            await interaction.response.send_message(
                "這件事已經處理完了，謝謝你 🌸", ephemeral=True)
            return
        text = (self.children[0].value or "").strip()
        if not record_answer(case.id, interaction.user.id, text):
            await interaction.response.send_message(
                "我已經收過你的說法了，謝謝 🌸", ephemeral=True)
            return
        await interaction.response.send_message(
            "收到了，我會轉給管理員 🌸 謝謝你願意講。", ephemeral=True)
        logger.info("🚩 #%d 收到 %s 的說法（%d 字）",
                    case.id, interaction.user.display_name, len(text))
        if _on_answer is not None:
            await _on_answer(case.id)


class AnswerView(discord.ui.View):
    """私訊裡那顆回覆按鈕。**持久化**（重啟後還要能按）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="✍️ 回覆", style=discord.ButtonStyle.primary,
                       custom_id="mod:answer")
    async def answer(self, _b: discord.ui.Button,
                     interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AnswerModal())


#: 有人回答之後要做的事（main 在啟動時掛上去 —— 這個模組不該認識 bot 的流程）
_on_answer = None


def on_answer(callback) -> None:
    global _on_answer
    _on_answer = callback


# ── 管理員看到的卡片 ───────────────────────────────────

_STATUS_LABEL = {
    ASKING: "🟡 收集說法中",
    WAITING: "🟠 等你裁決",
    UPHELD: "🔴 成立",
    SETTLED: "🤝 和解結案",
    REJECTED: "🟢 不成立",
    CLOSED: "⚫ 已結案",
}


def case_embed(case: Case) -> discord.Embed:
    """三方說法彙整成一張卡。

    重點是**把「沒有回應」也寫出來**：卡片上少一個人的說法，管理員無法分辨
    是「還在等」還是「他不講」還是「他根本沒收到」。三種情況的意義差很多。
    """
    color = {UPHELD: 0xE74C3C, REJECTED: 0x57F287,
             CLOSED: 0x99AAB5}.get(case.status, 0xF0B232)
    embed = discord.Embed(
        title=f"🚩 舉發 #{case.id}",
        description=case.subject[:1000],
        color=color)
    embed.add_field(name="舉發人", value=f"<@{case.reporter_id}>", inline=True)
    embed.add_field(name="被舉發", value=f"<@{case.target_id}>", inline=True)
    if case.no_victim:
        embed.add_field(name="受害者", value="（沒有特定對象，像是洗版／廣告）",
                        inline=True)
    elif case.victim_id and case.victim_id != case.reporter_id:
        # 標明是判斷出來的：第三方代為反映時「誰被影響」是從文字推的，
        # 那句話常常很難斷（實測「ob 說蛤要去給帽帽幹」就推錯過一次）。
        # 和解的道歉會送給這個人，所以管理員要看得出這裡可能要改。
        embed.add_field(name="受害者（我判斷的）",
                        value=f"<@{case.victim_id}>", inline=True)
    embed.add_field(name="狀態",
                    value=_STATUS_LABEL.get(case.status, case.status), inline=True)

    if case.message_text:
        where = f"<#{case.channel_id}>" if case.channel_id else ""
        embed.add_field(name=f"相關訊息 {where}",
                        value=case.message_text[:600] or "（沒有文字）", inline=False)

    # REPORTER 放最後：那是他在討論串裡補充的內容，
    # 不放的話管理員永遠看不到（他以為講了，卡片上卻沒有）
    for role in (ACCUSED, VICTIM, WITNESS, APPEAL_WITNESS, REPORTER):
        for a in [x for x in case.asks if x.role == role]:
            if a.answered_at:
                value = a.answer[:900] or "（空白）"
            elif a.failed:
                value = f"⚠️ 問不到：{a.failed}"
            else:
                value = "⏳ 還在等他回覆"
            name = (f"{a.label}後來補充　{a.user_name}" if a.role == REPORTER
                    else f"{a.label}　{a.user_name}")
            embed.add_field(name=name, value=value, inline=False)

    st = settlement_of(case.id)
    if st is not None:
        if st.accepted:
            value = f"✅ **對方接受了**\n>>> {st.apology[:600]}"
        elif st.declined:
            value = ("✋ 沒有和解" + (f"：{st.reply}" if st.reply else "")
                     + (f"\n>>> {st.apology[:400]}" if st.apology else ""))
        elif st.waiting_reporter:
            value = f"⏳ 已經把話轉給對方，等他決定\n>>> {st.apology[:600]}"
        else:
            value = "⏳ 已經問當事人要不要和解，還沒回"
        embed.add_field(name="🤝 和解", value=value[:1000], inline=False)

    pts = points_of(case.guild_id, case.target_id)
    embed.add_field(
        name="對方目前的警告",
        value=(f"{pts} 點" + (f"（下一階：{ladder_text(case.guild_id).splitlines()[0]}）"
                              if pts == 0 and ladder(case.guild_id) else "")),
        inline=True)
    if case.verdict:
        embed.add_field(name="裁決", value=case.verdict[:500], inline=False)
    if case.ai_note:
        embed.add_field(name="🤖 我的判斷", value=case.ai_note[:800], inline=False)

    # 有人申訴的話一定要標在這張卡上 —— 管理員看的是這裡，
    # 申訴卡是另一則訊息，很容易被洗過去或根本沒注意到。
    ap = appeal_of(case.id)
    if ap is not None:
        embed.add_field(
            name="⚖️ 申訴",
            value=(f"<@{ap.user_id}> 提出申訴 · {appeal_progress(case, ap)}"
                   f"\n>>> {ap.reason[:300]}")[:1000],
            inline=False)

    embed.set_footer(text=f"— {config.BOT_NAME}｜按鈕的處置都留有稽核紀錄，可以撤銷")
    return embed


class CaseView(discord.ui.View):
    """管理員的裁決面板。**持久化**，所以按鈕的 custom_id 固定、
    案件靠「按鈕所在那則訊息」反查（跟客服單同一套做法）。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction: discord.Interaction) -> Case | None:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.manage_messages or perms.manage_guild)):
            await interaction.response.send_message(
                "這個要管理員才能按 🌸", ephemeral=True)
            return None
        case = by_staff_message(interaction.message.id)
        if case is None:
            await interaction.response.send_message(
                "找不到這件舉發（可能被清掉了）。", ephemeral=True)
            return None
        return case

    @discord.ui.button(label="成立（發警告）", style=discord.ButtonStyle.danger,
                       emoji="⚠️", custom_id="mod:case:uphold")
    async def uphold(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = await self._guard(interaction)
        if case is None:
            return
        await interaction.response.defer()
        if _on_uphold is not None:
            await _on_uphold(case, interaction)

    @discord.ui.button(label="不成立", style=discord.ButtonStyle.secondary,
                       emoji="❌", custom_id="mod:case:reject")
    async def reject(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = await self._guard(interaction)
        if case is None:
            return
        set_status(case.id, REJECTED, verdict=f"由 <@{interaction.user.id}> 判定不成立")
        await interaction.response.edit_message(
            embed=case_embed(get_case(case.id) or case), view=None)
        await refresh_progress(interaction.client, case.id)
        logger.info("🚩 #%d 不成立（由 %d）", case.id, interaction.user.id)
        # 一定要告訴提出的人 —— 沉默比「不成立」更傷人
        await notify_progress(
            interaction.client, get_case(case.id) or case,
            "管理員看過之後判定這件事不成立。謝謝你提出來，"
            "如果還有別的情況隨時再跟我說 🌸")

    @discord.ui.button(label="不採計和解", style=discord.ButtonStyle.secondary,
                       emoji="🚫", custom_id="mod:case:nosettle")
    async def no_settle(self, _b: discord.ui.Button,
                        interaction: discord.Interaction):
        """和解談成了，但管理員認為這件事不該就這樣算了。

        **只否決減免，不否決那句道歉** —— 話已經說出去了，那是他們之間的事；
        管理員能決定的是「這件事在紀錄上算不算數」。
        """
        case = await self._guard(interaction)
        if case is None:
            return
        decline_settlement(case.id, reply=f"管理員 <@{interaction.user.id}> 不採計")
        set_discount(case.id, 0)
        await interaction.response.edit_message(
            embed=case_embed(get_case(case.id) or case), view=self)
        logger.info("🤝 #%d 管理員不採計和解（由 %d）", case.id, interaction.user.id)

    @discord.ui.button(label="結案（不裁決）", style=discord.ButtonStyle.secondary,
                       emoji="📁", custom_id="mod:case:close")
    async def close(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = await self._guard(interaction)
        if case is None:
            return
        set_status(case.id, CLOSED, verdict=f"由 <@{interaction.user.id}> 結案")
        await interaction.response.edit_message(
            embed=case_embed(get_case(case.id) or case), view=None)
        await refresh_progress(interaction.client, case.id)


#: 「成立」按下去要做的事（發警告→可能觸發自動處置），由 main 掛上
_on_uphold = None


def on_uphold(callback) -> None:
    global _on_uphold
    _on_uphold = callback


async def post_case(bot: discord.Client, case: Case) -> discord.Message | None:
    """把卡片貼到這個伺服器的管理頻道（沒設就借警告頻道）。"""
    gid = case.guild_id
    cid = (guild_config.get(gid, "MOD_CHANNEL_ID")
           or guild_config.get(gid, "TICKET_STAFF_CHANNEL_ID")
           or guild_config.get(gid, "ALERT_CHANNEL_ID"))
    channel = bot.get_channel(cid) if cid else None
    if channel is None:
        logger.warning("🚩 #%d 沒有管理頻道可以貼", case.id)
        return None
    try:
        msg = await channel.send(embed=case_embed(case), view=CaseView())
    except discord.HTTPException as e:
        logger.warning("🚩 #%d 貼卡片失敗：%s", case.id, e)
        return None
    set_staff_message(case.id, msg.id)
    return msg


async def refresh_case(bot: discord.Client, case_id: int) -> None:
    """就地更新那張卡（有人回覆、狀態改變時）。

    永遠只有一張卡 —— 每收到一份說法就貼一則新的，管理頻道會變成一串
    互相矛盾的半成品，最後沒人知道哪一則才是完整的。
    """
    case = get_case(case_id)
    if case is None or not case.staff_message_id:
        return
    cid = (guild_config.get(case.guild_id, "MOD_CHANNEL_ID")
           or guild_config.get(case.guild_id, "TICKET_STAFF_CHANNEL_ID")
           or guild_config.get(case.guild_id, "ALERT_CHANNEL_ID"))
    channel = bot.get_channel(cid) if cid else None
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(case.staff_message_id)
        await msg.edit(embed=case_embed(case),
                       view=CaseView() if case.open else None)
    except discord.HTTPException as e:
        logger.debug("🚩 #%d 更新卡片失敗（忽略）：%s", case_id, e)


# ── 和解 🤝 ────────────────────────────────────────────
#
# 舉發成立不一定要以處置收場。當事人願意好好說一句、對方也願意接受的時候，
# 罰下去除了留下兩個更氣的人以外沒有別的作用。
#
# **但這件事最容易做壞成「機器人一直勸受害者原諒」**，所以下面每一條都是紅線：
#
#   1. **先收說法，才談和解。** 一開口就問「要不要和解」等於在他還沒講完話之前
#      就先幫他決定「這件事沒那麼嚴重」。
#   2. **只問一次，不催。** 受害者沉默就是不和解，而且**不因此對他不利**。
#   3. **要先有道歉才會去問受害者。** 沒有內容的「他想和解」不該拿去打擾人。
#   4. **接受與否只有受害者本人能按。** 管理員可以否決和解，但不能代替他接受。
#   5. **有些事不和解。** 威脅、自傷、性方面的騷擾、未成年安全 —— 這類直接跳過，
#      連問都不問（見 _NO_SETTLE）。累犯也不給（同一個人一直靠道歉脫身）。
#   6. **和解不是沒發生過。** 紀錄一律留著，卡片上看得到，累犯時算得出來。

#: 這些字眼出現在事由裡就不提和解。寧可漏放行，不要誤問。
_NO_SETTLE = (
    "威脅", "恐嚇", "跟蹤", "性騷", "猥褻", "裸", "約砲", "未成年", "小孩",
    "自殺", "自傷", "自殘", "割腕", "輕生", "死給", "殺了", "肉搜", "個資",
    "詐騙", "勒索", "散播", "外流",
)


def may_settle(case: Case) -> Verdict:
    """這件事適不適合提和解。**不問模型** —— 這是規則，不是判斷。"""
    if not guild_config.get(case.guild_id, "MOD_SETTLE_ENABLED"):
        return Verdict(False, "這個伺服器沒有開和解")
    if case.no_victim:
        # 和解是兩個人之間的事。洗版、廣告這種受害的是整個社群，
        # 沒有人有資格代替社群接受道歉 —— 路過來反映的人更不行。
        return Verdict(False, "這件事沒有特定的受害者，沒有人能代替社群和解")
    if case.status not in (ASKING, WAITING, UPHELD):
        return Verdict(False, "案件已經結束了")

    text = f"{case.subject} {case.message_text}"
    hit = next((w for w in _NO_SETTLE if w in text), "")
    if hit:
        return Verdict(False, f"這類事情不走和解（出現「{hit}」）")

    cap = int(guild_config.get(case.guild_id, "MOD_SETTLE_MAX_POINTS") or 0)
    if cap:
        pts = points_of(case.guild_id, case.target_id)
        if pts >= cap:
            return Verdict(False, f"對方已經累積 {pts} 點，不再適用和解")

    if settled_recently(case.guild_id, case.target_id):
        return Verdict(False, "他最近才靠和解結案過一次")
    return Verdict(True)


def settled_recently(guild_id: int, user_id: int) -> bool:
    """最近是不是才和解過。

    沒有這條的話「道歉→和解→再犯」會變成一條可以無限重複的路。
    """
    days = int(config.MOD_SETTLE_COOLDOWN_DAYS)
    if days <= 0:
        return False
    cutoff = time.time() - days * 86400
    with _connect() as c:
        row = c.execute(
            "SELECT COUNT(*) n FROM settlements s JOIN cases c ON c.id=s.case_id"
            " WHERE c.guild_id=? AND c.target_id=? AND s.accepted_at > ?",
            (guild_id, user_id, cutoff)).fetchone()
    return bool(row["n"])


@dataclass
class Settlement:
    case_id: int
    offered_at: float | None
    apology: str
    apology_at: float | None
    reply: str
    accepted_at: float | None
    declined_at: float | None
    discount: int

    @property
    def accepted(self) -> bool:
        return bool(self.accepted_at)

    @property
    def declined(self) -> bool:
        return bool(self.declined_at)

    @property
    def waiting_reporter(self) -> bool:
        """道歉寫好了，還在等對方決定。"""
        return bool(self.apology_at) and not (self.accepted_at or self.declined_at)


def settlement_of(case_id: int) -> Settlement | None:
    with _connect() as c:
        r = c.execute("SELECT * FROM settlements WHERE case_id=?",
                      (case_id,)).fetchone()
    if r is None:
        return None
    return Settlement(
        case_id=r["case_id"], offered_at=r["offered_at"],
        apology=r["apology"] or "", apology_at=r["apology_at"],
        reply=r["reply"] or "", accepted_at=r["accepted_at"],
        declined_at=r["declined_at"], discount=r["discount"] or 0)


def note_offer(case_id: int) -> None:
    with _connect() as c:
        c.execute("INSERT INTO settlements (case_id, offered_at) VALUES (?,?)"
                  " ON CONFLICT(case_id) DO NOTHING", (case_id, time.time()))


def record_apology(case_id: int, text: str) -> bool:
    """收下當事人要給對方的話。已經寫過就不再收（避免反覆改寫去騷擾對方）。"""
    with _connect() as c:
        cur = c.execute(
            "UPDATE settlements SET apology=?, apology_at=?"
            " WHERE case_id=? AND apology_at IS NULL",
            (text[:1000], time.time(), case_id))
        return cur.rowcount > 0


def accept_settlement(case_id: int, reply: str = "") -> bool:
    with _connect() as c:
        cur = c.execute(
            "UPDATE settlements SET accepted_at=?, reply=?"
            " WHERE case_id=? AND accepted_at IS NULL AND declined_at IS NULL",
            (time.time(), reply[:500], case_id))
        return cur.rowcount > 0


def decline_settlement(case_id: int, reply: str = "") -> bool:
    with _connect() as c:
        cur = c.execute(
            "UPDATE settlements SET declined_at=?, reply=?"
            " WHERE case_id=? AND accepted_at IS NULL AND declined_at IS NULL",
            (time.time(), reply[:500], case_id))
        return cur.rowcount > 0


def set_discount(case_id: int, points: int) -> None:
    with _connect() as c:
        c.execute("UPDATE settlements SET discount=? WHERE case_id=?",
                  (int(points), case_id))


def settle_points(guild_id: int, base: int) -> int:
    """和解成立之後這件事記幾點。

    預設減到 0 —— **但紀錄還在**（警告那一列照樣寫進去，只是 0 點不推進門檻）。
    「不計點」和「沒發生過」是兩回事：下次再犯時管理員看得到他上次是怎麼收場的。
    """
    cut = int(guild_config.get(guild_id, "MOD_SETTLE_DISCOUNT") or 0)
    return max(0, int(base) - cut)


def settle_ask_text(case: Case) -> str:
    """問當事人要不要和解的那句話。

    措辭上刻意避開兩件事：不說「你這樣不對」（裁決還沒下），
    也不說「和解就沒事了」（那是在教他把道歉當成交易）。
    """
    return (
        f"關於剛剛那件事（{case.subject[:200]}），管理員還在看。\n\n"
        f"在那之前，你想跟對方說點什麼嗎？🤝\n"
        f"如果你願意寫一句話給他、他也願意接受，這件事可以用和解收場，"
        f"**處置會減輕或不記點**。\n"
        f"-# 不想也沒關係，管理員一樣會照規則處理，不會因為你沒寫而加重。"
    )


def settle_offer_text(case: Case, apology: str) -> str:
    """把當事人的話轉給被冒犯的人。

    **這裡是整個系統唯一會原話轉述的地方** —— 因為這句話本來就是他寫給對方的，
    而且是他自己按下送出的。其餘場合（說法、證詞）一律不轉。
    """
    return (
        f"關於你舉發的那件事（{case.subject[:150]}），"
        f"對方想跟你說：\n\n"
        f">>> {apology[:900]}\n\n"
        f"你願意就這樣和解嗎？\n"
        f"-# **不接受完全沒問題**，管理員照樣會處理，也不會有人知道是你不接受。"
        f"你不回覆的話就當作不和解。"
    )


class ApologyModal(discord.ui.Modal):
    """當事人寫給對方的那段話。"""

    def __init__(self) -> None:
        super().__init__(title="你想跟對方說的話", custom_id="mod:settle:modal")
        self.add_item(discord.ui.InputText(
            label="寫給他的話",
            style=discord.InputTextStyle.long,
            placeholder="用你自己的話就好。對方會原封不動看到這段。",
            max_length=800, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        case = pending_settle_for(interaction.user.id)
        if case is None:
            await interaction.response.send_message(
                "這件事已經處理完了 🌸", ephemeral=True)
            return
        text = (self.children[0].value or "").strip()
        if not record_apology(case.id, text):
            await interaction.response.send_message(
                "你已經寫過了，我送出去了 🌸", ephemeral=True)
            return
        await interaction.response.send_message(
            "我幫你轉給他了 🤝 他願不願意接受由他決定，你先不用再做什麼。",
            ephemeral=True)
        logger.info("🤝 #%d 收到和解訊息（%d 字）", case.id, len(text))
        if _on_settle_step is not None:
            await _on_settle_step(case.id)


class SettleView(discord.ui.View):
    """私訊給當事人的那兩顆按鈕。持久化。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="🤝 我想和解", style=discord.ButtonStyle.primary,
                       custom_id="mod:settle:offer")
    async def offer(self, _b: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.send_modal(ApologyModal())

    @discord.ui.button(label="不用", style=discord.ButtonStyle.secondary,
                       custom_id="mod:settle:skip")
    async def skip(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = pending_settle_for(interaction.user.id)
        if case is not None:
            decline_settlement(case.id, reply="（當事人選擇不和解）")
            if _on_settle_step is not None:
                await _on_settle_step(case.id)
        await interaction.response.send_message(
            "好，那就交給管理員照規則處理 🌸", ephemeral=True)


class AcceptView(discord.ui.View):
    """私訊給被冒犯的人的那兩顆按鈕。持久化。

    **接受只能由他本人按** —— 管理員可以否決和解，但不能代替他原諒。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ 接受和解", style=discord.ButtonStyle.success,
                       custom_id="mod:settle:accept")
    async def accept(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = awaiting_reply_from(interaction.user.id)
        if case is None:
            await interaction.response.send_message(
                "這件事已經處理完了 🌸", ephemeral=True)
            return
        accept_settlement(case.id)
        await interaction.response.send_message(
            "好，那這件事就到這裡 🤝 謝謝你願意。", ephemeral=True)
        logger.info("🤝 #%d 對方接受和解", case.id)
        if _on_settled is not None:
            await _on_settled(case.id)

    @discord.ui.button(label="✋ 不接受", style=discord.ButtonStyle.secondary,
                       custom_id="mod:settle:decline")
    async def decline(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = awaiting_reply_from(interaction.user.id)
        if case is None:
            await interaction.response.send_message(
                "這件事已經處理完了 🌸", ephemeral=True)
            return
        decline_settlement(case.id, reply="（對方不接受）")
        await interaction.response.send_message(
            "了解，管理員會照規則處理。你不需要做別的事 🌸", ephemeral=True)
        if _on_settle_step is not None:
            await _on_settle_step(case.id)


def pending_settle_for(user_id: int) -> Case | None:
    """這個人現在有沒有一件「被問了要不要和解、還沒寫」的案子。"""
    cutoff = time.time() - config.MOD_ASK_WINDOW_HOURS * 3600
    with _connect() as c:
        row = c.execute(
            "SELECT c.id FROM settlements s JOIN cases c ON c.id=s.case_id"
            " WHERE c.target_id=? AND s.offered_at > ? AND s.apology_at IS NULL"
            " AND s.declined_at IS NULL AND s.accepted_at IS NULL"
            " ORDER BY s.offered_at DESC LIMIT 1",
            (user_id, cutoff)).fetchone()
    return get_case(row["id"]) if row else None


def awaiting_reply_from(user_id: int) -> Case | None:
    """這個人現在有沒有一件「對方道歉了、等他決定」的案子。"""
    cutoff = time.time() - config.MOD_ASK_WINDOW_HOURS * 3600
    with _connect() as c:
        row = c.execute(
            "SELECT c.id FROM settlements s JOIN cases c ON c.id=s.case_id"
            " WHERE COALESCE(c.victim_id, c.reporter_id)=? AND s.apology_at > ?"
            " AND s.accepted_at IS NULL AND s.declined_at IS NULL"
            " ORDER BY s.apology_at DESC LIMIT 1",
            (user_id, cutoff)).fetchone()
    return get_case(row["id"]) if row else None


#: 和解流程推進時（寫了道歉、不和解、對方不接受）→ 更新卡片
_on_settle_step = None
#: 和解成立 → 減免處置
_on_settled = None


def on_settle(step_callback, settled_callback) -> None:
    global _on_settle_step, _on_settled
    _on_settle_step, _on_settled = step_callback, settled_callback


async def offer_settlement(bot: discord.Client, case: Case) -> str:
    """私訊當事人問要不要和解。回傳沒問成的原因（問成了回空字串）。"""
    check = may_settle(case)
    if not check.allowed:
        return check.reason
    if settlement_of(case.id) is not None:
        return "已經問過了"

    user = bot.get_user(case.target_id)
    if user is None:
        return "找不到當事人"
    try:
        dm = user.dm_channel or await user.create_dm()
        await dm.send(settle_ask_text(case), view=SettleView())
    except discord.HTTPException as e:
        return f"私訊不出去：{str(e)[:60]}"

    note_offer(case.id)
    logger.info("🤝 #%d 已問當事人要不要和解", case.id)
    return ""


async def relay_apology(bot: discord.Client, case: Case) -> bool:
    """把當事人寫的話送給被冒犯的人，並附上接受／不接受。"""
    st = settlement_of(case.id)
    if st is None or not st.apology:
        return False
    user = bot.get_user(case.harmed_id)
    if user is None:
        return False
    try:
        dm = user.dm_channel or await user.create_dm()
        await dm.send(settle_offer_text(case, st.apology), view=AcceptView())
    except discord.HTTPException as e:
        logger.info("🤝 #%d 轉不出去：%s", case.id, e)
        return False
    logger.info("🤝 #%d 已把和解訊息轉給對方", case.id)
    return True


# ── 從事由裡認出「他在說誰」 ───────────────────────────

_NAME_NOISE = re.compile(r"[【】\[\]（）()<>《》｜|·・.:：，,。!！?？~～\s]+")


def _norm_name(name: str) -> str:
    """把暱稱洗成好比對的樣子。

    Discord 暱稱常常長這樣：`【晚睡幫】54`、`🌙 小黑 | 美術`。
    不洗的話「小黑」比不到「🌙 小黑 | 美術」—— 而使用者打的一定是「小黑」。
    """
    s = _NAME_NOISE.sub(" ", name or "")
    return " ".join(s.split()).lower()


#: 常見的詞，不能拿來當人名的線索（「說」「一直」這種每句話都有）
_NAME_STOP = {
    "一直", "有人", "我們", "他們", "你們", "大家", "這個", "那個", "什麼", "怎麼",
    "訊息", "頻道", "伺服", "管理", "不要", "可以", "因為", "所以", "還有", "然後",
    "已經", "真的", "就是", "沒有", "不是", "很多", "今天", "昨天", "剛剛", "現在",
    "性騷", "騷擾", "尊重", "女性", "男性", "口頭", "嚴重", "為什", "麼會",
}


def _windows(text: str, lo: int = 2, hi: int = 6) -> list[str]:
    """句子裡所有可能是名字的片段（2～6 個字）。

    只取「連續的字母、數字或中日文字」—— 跨過標點和空白的片段不會是名字。
    去掉常見詞，不然「一直」「訊息」會命中一堆無關的人。
    """
    out: set[str] = set()
    for chunk in re.findall(r"[0-9a-z\u3040-\u30ff\u4e00-\u9fff]+", (text or "").lower()):
        for size in range(lo, hi + 1):
            for i in range(0, len(chunk) - size + 1):
                w = chunk[i:i + size]
                if w not in _NAME_STOP:
                    out.add(w)
        if lo <= len(chunk) <= hi and chunk not in _NAME_STOP:
            out.add(chunk)
    return sorted(out, key=len, reverse=True)


@dataclass
class Guess:
    member: discord.Member
    why: str
    sure: bool          # True = 確定（@ 到了），False = 猜的，要他確認


def find_target(guild, text: str, *, exclude_ids: tuple[int, ...] = (),
                expand_similar: bool = True,
                use_fragments: bool = True) -> list[Guess]:
    """從事由裡找出「他在說誰」。

    三個層次，可靠度由高到低：

      1. **@ 到的人** —— 完全確定，不用再問
      2. 暱稱／帳號名稱**完整出現**在句子裡
      3. 去掉裝飾之後的暱稱出現在句子裡（【】、表情、分隔線那些）

    **猜到的一律要他確認**（sure=False）。舉發會讓對方收到私訊，
    認錯人的代價是把不相干的人捲進一件他毫不知情的事 —— 這種錯不能自動發生。

    刻意不做模糊比對（編輯距離之類）：名字差一個字往往就是不同的人。
    寧可找不到讓他自己挑，也不要找錯。
    """
    if guild is None or not text:
        return []

    skip = set(exclude_ids) | {getattr(getattr(guild, "me", None), "id", 0)}
    out: list[Guess] = []
    seen: set[int] = set()

    def add(member, why: str, sure: bool) -> None:
        if member is None or member.id in skip or member.id in seen:
            return
        if getattr(member, "bot", False):
            return
        seen.add(member.id)
        out.append(Guess(member, why, sure))

    # ① @ 到的人
    for uid in re.findall(r"<@!?(\d+)>", text):
        add(guild.get_member(int(uid)), "你 @ 到的人", True)
    if out:
        return out

    lowered = _norm_name(text)
    raw = (text or "").lower()

    # ② 名字完整出現
    for member in getattr(guild, "members", []):
        for name in filter(None, (getattr(member, "display_name", ""),
                                  getattr(member, "name", ""),
                                  getattr(member, "global_name", ""))):
            if len(name) >= 2 and name.lower() in raw:
                add(member, f"事由裡出現了「{name}」", False)
                break

    # ③ 去掉裝飾之後才對得上（【晚睡幫】54 → 54）
    if not out:
        for member in getattr(guild, "members", []):
            plain = _norm_name(getattr(member, "display_name", ""))
            if len(plain) >= 2 and plain in lowered:
                add(member, f"事由裡出現了「{plain}」", False)

    # ④ 他打的是**綽號或片段**。
    #
    # 上面三層都要求「對方的名字完整出現在句子裡」，但沒有人會打全名 ——
    # 實測「ob 口頭性騷擾…」裡的 ob 只是那個人名字的一小段，比不到就整件事
    # 掉回一般客服單，一件性騷擾檢舉沒有人知道要處理。
    #
    # 所以反過來比：**句子裡出現的片段，出現在誰的名字裡**。
    # 這樣一定會多抓到幾個（「帽帽」可能同時命中兩個人），所以一律要他確認 ——
    # 這也正是這一層存在的意義：寧可列出三個讓他點一下，也不要沉默地漏掉。
    if not out and use_fragments:
        windows = _windows(lowered)
        if windows:
            scored: list[tuple[int, object, str]] = []
            for member in getattr(guild, "members", []):
                if member.id in skip or getattr(member, "bot", False):
                    continue
                name = _norm_name(getattr(member, "display_name", ""))
                alt = _norm_name(getattr(member, "name", ""))
                hit = ""
                for w in windows:
                    if (w in name or w in alt) and len(w) > len(hit):
                        hit = w
                if hit:
                    scored.append((len(hit), member, hit))
            scored.sort(key=lambda x: -x[0])
            for _n, member, hit in scored[:5]:
                add(member, f"你打的「{hit}」在他的名字裡", False)

    # ④ 名字相近的人也一起列出來。
    #
    # 他打「小黑」，伺服器裡還有「小黑貓」「小黑🖤」的話，上面只會比到「小黑」
    # 那一個，然後她就直接問「你說的是小黑嗎」—— 但他想講的可能是另一個。
    # 舉發會讓對方收到私訊，寧可多問一句，也不要讓不相干的人被捲進來。
    #
    # **分析「誰對誰做了什麼」時要關掉這一段**（expand_similar=False）——
    # 那時候多塞進來的人會打亂「先出現的是做事的人」這個順序。
    if expand_similar and out and not out[0].sure:
        for g in similar_to(guild, [x.member for x in out], skip=skip | seen):
            add(g.member, g.why, False)

    return out[:5]


def similar_to(guild, members: list, *, skip: set) -> list[Guess]:
    """名字跟這些人很像的其他成員。"""
    hit = {_norm_name(getattr(m, "display_name", "")) for m in members}
    out: list[Guess] = []
    for member in getattr(guild, "members", []):
        if member.id in skip or getattr(member, "bot", False):
            continue
        plain = _norm_name(getattr(member, "display_name", ""))
        if len(plain) < 2:
            continue
        if any(h and h != plain and (h in plain or plain in h) for h in hit):
            out.append(Guess(member, "名字跟你講的很像", False))
    return out


#: 「A 對 B 做了什麼」裡面的動作詞。用來分辨兩個名字誰是做的人、誰是被做的人。
_ACTION_WORDS = ("罵", "嗆", "攻擊", "騷擾", "威脅", "侮辱", "羞辱", "嘲笑", "霸凌",
                 "針對", "洗版", "刷屏", "打擾", "糾纏", "傳", "貼", "講", "說",
                 "欺負", "排擠", "造謠", "抹黑", "騙", "偷")

#: 講到自己的講法。出現這些就表示舉發的人自己就是當事人。
_SELF_WORDS = ("我", "本人", "自己")


def find_parties(guild, text: str, author) -> tuple[list[Guess], object | None]:
    """從一句話裡認出「被舉發的人」和「受害者」。

    真實的舉發長這幾種樣子：

        「有人叫我去死」          → 被舉發：那個人　受害者：講話的人
        「小黑一直酸我」          → 被舉發：小黑　　受害者：講話的人
        「小黑一直在罵小美」      → 被舉發：小黑　　受害者：小美（**不是**來講的人）

    第三種最容易做錯。路過看到的人來反映時，該收到道歉、該決定要不要和解的是
    小美 —— 把那個位置給了路人，等於讓不相干的人替當事人原諒。

    中文大致是「動作的人在前」，所以兩個名字都認得出來時，**先出現的當作被舉發的**。
    這是猜的，所以回傳之後一定要讓人確認（見 Guess.sure）。
    """
    # 先用精確比對決定角色 —— 相似名擴充會打亂「先出現的是做事的人」的順序
    guesses = find_target(guild, text, exclude_ids=(author.id,),
                          expand_similar=False)
    if not guesses:
        return [], None

    lowered = (text or "").lower()

    def at(g) -> int:
        """這個人的名字出現在句子的第幾個字。"""
        name = (getattr(g.member, "display_name", "") or "").lower()
        i = lowered.find(name) if name else -1
        if i < 0:
            i = lowered.find(_norm_name(getattr(g.member, "display_name", "")))
        return i if i >= 0 else 10 ** 6

    # 同一個位置比到好幾個名字時只留最長的那個。
    # 「小黑貓一直在罵小美」會同時比到「小黑」和「小黑貓」——
    # 不處理的話兩個都排在位置 0，「誰先出現」就分不出來了。
    # （被擠掉的那個等一下會以「名字很像」的身分回來讓他確認。）
    best: dict[int, Guess] = {}
    for g in guesses:
        pos = at(g)
        cur = best.get(pos)
        if cur is None or len(getattr(g.member, "display_name", "")) > \
                len(getattr(cur.member, "display_name", "")):
            best[pos] = g
    guesses = [best[k] for k in sorted(best)]

    def with_similar(chosen: list) -> list:
        """角色定完了，再把名字像的人補上讓他確認是哪一位。"""
        skip = {author.id, getattr(getattr(guild, "me", None), "id", 0)} \
            | {g.member.id for g in chosen}
        return chosen + similar_to(guild, [g.member for g in chosen], skip=skip)

    if guesses[0].sure:          # @ 到的人不用再猜
        return guesses, author

    # 他在講自己的事 → 受害者就是他
    if any(w in text for w in _SELF_WORDS):
        return with_similar(guesses), author

    if len(guesses) < 2:
        return with_similar(guesses), author

    first, second = guesses[0], guesses[1]

    # 中間真的有動作詞才算「A 對 B 做了什麼」；沒有的話兩個都只是被提到
    between = lowered[at(first):at(second)]
    if any(w in between for w in _ACTION_WORDS):
        return with_similar([first]), second.member
    return with_similar(guesses), author


def list_lines(guild_id: int, user_id: int | None = None, *,
               as_staff: bool = False, limit: int = 8) -> list[str]:
    """舉發案件的摘要列，接在客服單清單後面。

    為什麼要接在一起：對使用者來說「我跟奈奈反映過的事」就是一件事，
    分成兩份清單要他自己記得去哪裡看，等於把內部的模組切分丟給他承擔。

    一般人只看得到**自己有份**的（他舉發的、他是受害者的）——
    別人的舉發內容裡有誰檢舉誰，不是公開資訊。
    """
    with _connect() as c:
        if as_staff:
            rows = c.execute(
                "SELECT * FROM cases WHERE guild_id=? ORDER BY id DESC LIMIT ?",
                (guild_id, limit)).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM cases WHERE guild_id=?"
                " AND (reporter_id=? OR victim_id=?) ORDER BY id DESC LIMIT ?",
                (guild_id, user_id, user_id, limit)).fetchall()

    out = []
    for r in rows:
        case = _case(r)
        label = _STATUS_LABEL.get(case.status, case.status)
        full = get_case(case.id) or case
        waiting = [a.user_name for a in full.asks
                   if not a.answered_at and not a.failed]
        line = f"`#{case.id}` {label}　{case.subject[:60]}"
        if as_staff:
            line += f"\n　　<@{case.reporter_id}> → <@{case.target_id}>"
        if waiting:
            line += f"\n　　-# 還在等：{'、'.join(waiting)}"
        out.append(line)
    return out


# ── 讓模型判斷「這在講誰」 ─────────────────────────────

async def _roster(guild, channel, author, *, limit: int = 25) -> list:
    """湊出要給模型挑的名單。

    伺服器上千人不可能全送，所以只放**有理由出現在這件事裡**的人：

      • 片段比對命中的（他打了「ob」「帽帽」這種）
      • 最近在這個頻道講過話的（檢舉多半是剛剛才發生的事）

    後者是關鍵的一半：名字寫成「虫合」的人，使用者打「蛤」怎麼比都比不到，
    但他十分鐘前才在這個頻道講過話 —— 模型看得懂那是同一個人。
    """
    picked: list = []
    seen: set[int] = {author.id, getattr(getattr(guild, "me", None), "id", 0)}

    def take(member) -> None:
        if member is None or member.id in seen or getattr(member, "bot", False):
            return
        seen.add(member.id)
        picked.append(member)

    try:
        if channel is not None and hasattr(channel, "history"):
            async for msg in channel.history(limit=60):
                take(getattr(msg, "author", None))
                if len(picked) >= limit:
                    break
    except Exception as e:  # noqa: BLE001
        logger.debug("撈頻道最近發言者失敗（忽略）：%s", e)
    return picked[:limit]


def _roster_lines(members: list) -> list[str]:
    out = []
    for i, m in enumerate(members):
        name = getattr(m, "display_name", "")
        handle = getattr(m, "name", "")
        out.append(f"[{i}] {name}" + (f"（@{handle}）" if handle and handle != name else ""))
    return out


async def find_parties_ai(guild, channel, text: str, author
                          ) -> tuple[list[Guess], object | None, bool, list]:
    """用模型判斷「這是不是檢舉、在講誰、誰被影響」。

    回傳 (被檢舉的人, 受害者, 是不是檢舉)。

    **模型只負責指認，不負責決定。** 它挑出來的人一律標成要確認（sure=False），
    後面還是得由使用者點頭 —— 認錯人的代價是一個無關的人收到私訊。

    模型壞掉、逾時、挑了不存在的編號，全部退回字串比對（find_parties）——
    這條路在開單流程裡，不能因為模型不在就整個開不了單。
    """
    guessed, victim = find_parties(guild, text, author)
    witnesses: list = []

    pool: list = [g.member for g in guessed]
    seen = {m.id for m in pool}
    for m in await _roster(guild, channel, author):
        if m.id not in seen:
            seen.add(m.id)
            pool.append(m)
    if not pool:
        return guessed, victim, bool(guessed), witnesses

    try:
        data = await llm_client.decide_report_parties(text, _roster_lines(pool))
    except Exception as e:  # noqa: BLE001
        logger.debug("檢舉對象判斷失敗（退回字串比對）：%s", e)
        return guessed, victim, bool(guessed), witnesses
    if not data:
        return guessed, victim, bool(guessed), witnesses

    def at(idx) -> object | None:
        try:
            i = int(idx)
        except (TypeError, ValueError):
            return None
        return pool[i] if 0 <= i < len(pool) else None

    is_report = bool(data.get("is_report"))
    target = at(data.get("target"))
    reason = str(data.get("reason") or "")[:120]

    raw_victim = data.get("victim")
    if raw_victim == "reporter":
        hurt = author
    else:
        hurt = at(raw_victim) or (author if is_report else None)

    # 證人由模型初步篩。它列不出來就是沒有 —— 這裡不再用字串去補，
    # 補進來的多半是雜訊，而雜訊會變成陌生人收到的一則私訊。
    for idx in (data.get("witnesses") or [])[:config.MOD_MAX_WITNESSES]:
        w = at(idx)
        if w is not None and w.id not in (author.id, getattr(target, "id", 0)):
            witnesses.append(w)

    if target is None:
        # 模型說是檢舉但指不出人 → 保留字串比對的結果（可能它才對）
        return (guessed, victim or (author if is_report else None), is_report,
                witnesses)

    out = [Guess(target, reason or "我從你的描述判斷是他", False)]
    # 名字相近的人一起列出來讓他確認是哪一位
    skip = {author.id, target.id, getattr(getattr(guild, "me", None), "id", 0)}
    out += similar_to(guild, [target], skip=skip)
    logger.info("🚩 模型判斷：檢舉=%s │ 對象=%s │ 受害=%s │ 證人=%s │ %s",
                is_report, getattr(target, "display_name", "?"),
                getattr(hurt, "display_name", "?"),
                "、".join(w.display_name for w in witnesses) or "（無）", reason)
    return out, hurt, is_report, witnesses


# ── AI 判斷處分 ────────────────────────────────────────

VERDICT_UPHELD = "upheld"
VERDICT_REJECTED = "rejected"
VERDICT_UNCLEAR = "unclear"


@dataclass
class Judgement:
    """模型對一件舉發的判斷。**它說了不算**，還要過下面那層硬規則。"""
    verdict: str = VERDICT_UNCLEAR
    points: int = 0
    confidence: float = 0.0
    reason: str = ""
    to_parties: str = ""

    @property
    def upheld(self) -> bool:
        return self.verdict == VERDICT_UPHELD


def judge_context(case: Case) -> str:
    """把一件案子整理成給模型看的樣子。"""
    parts = [f"# 這件事\n{case.subject}"]
    if case.message_text:
        parts.append(f"\n# 被檢舉的那則訊息\n作者：{case.target_name}\n"
                     f"{case.message_text[:800]}")

    for a in case.asks:
        if a.answered_at:
            parts.append(f"\n# {a.label}（{a.user_name}）怎麼說\n{a.answer[:800]}")
        elif a.failed:
            parts.append(f"\n# {a.label}（{a.user_name}）\n（問不到：{a.failed}）")
        else:
            parts.append(f"\n# {a.label}（{a.user_name}）\n（沒有回應）")

    # 和解的結果一定要帶進來。少了它，模型只看得到當事人那句「開玩笑的而已」，
    # 卻不知道受害者**不接受**那個道歉 —— 實測單 #1 就因此判成不成立。
    st = settlement_of(case.id)
    if st is not None:
        if st.accepted:
            parts.append(f"\n# 和解\n當事人說：{st.apology[:300]}\n"
                         f"**受害者接受了**這個道歉。")
        elif st.declined:
            parts.append(
                f"\n# 和解\n"
                + (f"當事人說：{st.apology[:300]}\n" if st.apology else
                   "當事人不願意道歉。\n")
                + "**受害者不接受和解** —— 他不認為這件事沒事。")
        elif st.apology_at:
            parts.append(f"\n# 和解\n當事人說：{st.apology[:300]}\n"
                         "（還在等受害者決定）")

    pts = points_of(case.guild_id, case.target_id)
    parts.append(f"\n# 背景\n被檢舉的人目前累積 {pts} 點警告。")
    return "\n".join(parts)


async def judge(case: Case) -> Judgement | None:
    """問模型這件事成不成立、該記幾點。判斷不出來回 None。"""
    if not config.MOD_AI_JUDGE:
        return None
    try:
        data = await llm_client.judge_case(judge_context(case))
    except Exception as e:  # noqa: BLE001
        logger.warning("🚩 #%d 判斷失敗：%s", case.id, e)
        return None
    if not data:
        return None

    verdict = str(data.get("verdict") or VERDICT_UNCLEAR)
    if verdict not in (VERDICT_UPHELD, VERDICT_REJECTED, VERDICT_UNCLEAR):
        verdict = VERDICT_UNCLEAR
    try:
        confidence = max(0.0, min(float(data.get("confidence", 0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0
    try:
        points = int(data.get("points") or 0)
    except (TypeError, ValueError):
        points = 1

    out = Judgement(
        verdict=verdict,
        # **點數夾在設定的上限內**。模型偶爾會回 5、10 這種數字，
        # 而點數直接決定會不會觸發自動處置 —— 那不能由一句 JSON 說了算。
        points=max(0, min(points, config.MOD_AI_MAX_POINTS)),
        confidence=confidence,
        reason=str(data.get("reason") or "")[:500],
        to_parties=str(data.get("to_parties") or "")[:300],
    )
    logger.info("🚩 #%d 模型判斷：%s │ %d 點 │ 信心 %.0f%% │ %s",
                case.id, out.verdict, out.points, out.confidence * 100,
                out.reason[:80])
    return out


def may_auto_apply(case: Case, j: Judgement) -> Verdict:
    """這個判斷可不可以**不經過人**就生效。

    成立與不成立刻意不對稱：

      • **成立可以自動** —— 警告記得下去、點數退得回來、處置解得掉，
        而且被處置的人會收到通知知道可以申訴。錯了救得回來。
      • **不成立一律不自動** —— 自動駁回對來求助的人是不可逆的傷害：
        他會覺得講了等於沒講，而且沒有任何紀錄能把那件事救回來。
        所以模型說不成立時只寫成建議，等人按。
    """
    if not j.upheld:
        return Verdict(False, "只有「成立」會自動生效，不成立要人決定")
    if j.confidence < config.MOD_JUDGE_MIN_CONFIDENCE:
        return Verdict(False, f"信心 {j.confidence:.0%} 不到 "
                              f"{config.MOD_JUDGE_MIN_CONFIDENCE:.0%}")
    if j.points <= 0:
        return Verdict(False, "判斷成立但沒有建議點數")

    # 這一點警告會不會直接把人踢掉／停權？不可逆的事不讓模型自己做。
    pts = points_of(case.guild_id, case.target_id) + j.points
    rung = rung_for(case.guild_id, pts)
    if rung and rung["action"] in (ACT_KICK, ACT_BAN) \
            and not config.MOD_AI_AUTO_IRREVERSIBLE:
        return Verdict(False,
                       f"這一筆會讓他到 {pts} 點（{_ACTION_LABEL[rung['action']]}）—— "
                       f"不可逆的處置要你按")
    return Verdict(True)


def set_ai_note(case_id: int, note: str) -> None:
    with _connect() as c:
        c.execute("UPDATE cases SET ai_note=?, updated_at=? WHERE id=?",
                  (note[:900], time.time(), case_id))


# ── 讓舉發的人看得到進度 ───────────────────────────────

def progress_embed(case: Case, viewer_id: int) -> discord.Embed:
    """舉發人／受害者看到的進度卡。

    **跟管理員那張不一樣，而且差別是刻意的。** 這裡不給：
      • 當事人和證人**說了什麼**（那是給管理員判斷用的，不是給對造看的）
      • 誰是證人（講了什麼會被知道的話，以後沒有人敢當證人）
      • 模型的判斷理由（還沒定案的東西不該讓當事人拿去爭論）

    給的是「事情走到哪、還在等什麼、結果是什麼」—— 那才是他真正想知道的。
    不給的話他只能一直問管理員，或者以為沒人理他。
    """
    stage = {
        ASKING: "🟡 我正在問相關的人",
        WAITING: "🟠 說法收齊了，等管理員裁決",
        UPHELD: "🔴 成立，已經處理",
        REJECTED: "🟢 管理員判定不成立",
        SETTLED: "🤝 雙方和解，結案",
        CLOSED: "⚫ 已結案",
    }.get(case.status, case.status)

    embed = discord.Embed(
        title=f"🚩 舉發 #{case.id} 的進度",
        description=case.subject[:500],
        color={UPHELD: 0xE74C3C, REJECTED: 0x57F287,
               SETTLED: 0x5865F2}.get(case.status, 0xF0B232))
    embed.add_field(name="目前狀態", value=stage, inline=False)
    embed.add_field(name="提出時間", value=f"<t:{int(case.created_at)}:R>", inline=True)

    # 「還在等誰」只講角色，不講名字 —— 講了等於告訴他證人是誰
    pending = [_ROLE_LABEL.get(a.role, a.role) for a in case.asks
               if not a.answered_at and not a.failed]
    got = [_ROLE_LABEL.get(a.role, a.role) for a in case.asks if a.answered_at]
    if got:
        embed.add_field(name="已經回覆", value="、".join(got), inline=True)
    if pending:
        embed.add_field(name="還在等", value="、".join(pending), inline=True)

    unreachable = [a for a in case.asks if a.failed]
    if unreachable and case.status == ASKING:
        embed.add_field(
            name="問不到的人",
            value=f"有 {len(unreachable)} 位聯絡不上（可能關閉了私訊），"
                  f"管理員會直接看你提供的內容。",
            inline=False)

    st = settlement_of(case.id)
    if st is not None and case.status != SETTLED:
        if st.waiting_reporter:
            embed.add_field(name="🤝 和解", value="對方寫了一段話給你，等你決定",
                            inline=False)
        elif st.declined:
            embed.add_field(name="🤝 和解", value="沒有和解，照規則處理", inline=False)
        elif st.offered_at:
            embed.add_field(name="🤝 和解", value="我問了對方要不要和解", inline=False)

    if case.status in (UPHELD, SETTLED, REJECTED, CLOSED):
        embed.add_field(name="結果", value=(case.verdict or "已結案")[:500],
                        inline=False)

    embed.set_footer(text="狀態有變化我會私訊通知你｜其他人看不到這張卡")
    return embed


def cases_for(user_id: int, guild_id: int | None = None, limit: int = 10
              ) -> list[Case]:
    """這個人提出的、或他是受害者的案件。"""
    sql = ("SELECT id FROM cases WHERE (reporter_id=? OR victim_id=?)"
           + (" AND guild_id=?" if guild_id else "")
           + " ORDER BY id DESC LIMIT ?")
    args = [user_id, user_id] + ([guild_id] if guild_id else []) + [limit]
    with _connect() as c:
        rows = c.execute(sql, args).fetchall()
    return [x for x in (get_case(r["id"]) for r in rows) if x]


def may_view(case: Case, user_id: int) -> bool:
    """誰看得到這張進度卡：提出的人、受害者。**被舉發的人看不到。**

    讓被舉發的人看得到「誰檢舉我、進度到哪」會直接變成報復的入口。
    他該知道的事（有人反映了什麼、結果是什麼）另外由私訊告訴他。
    """
    return user_id in (case.reporter_id, case.victim_id or case.reporter_id)


async def notify_progress(bot: discord.Client, case: Case, note: str) -> None:
    """進度有變化時私訊提出的人（和受害者）。

    不通知的話他只會看到「我講完之後就沒聲音了」—— 那是所有檢舉制度
    最讓人放棄的一點。
    """
    targets = {case.reporter_id}
    if case.victim_id:
        targets.add(case.victim_id)
    for uid in targets:
        user = bot.get_user(uid)
        if user is None:
            continue
        try:
            dm = user.dm_channel or await user.create_dm()
            await dm.send(f"🚩 **舉發 #{case.id}**：{note}\n"
                          f"-# 用 `/report_status` 隨時看進度。")
        except discord.HTTPException:
            pass


def set_thread(case_id: int, thread_id: int, message_id: int | None = None) -> None:
    with _connect() as c:
        c.execute("UPDATE cases SET thread_id=?, progress_message_id=COALESCE(?,"
                  "progress_message_id) WHERE id=?",
                  (thread_id, message_id, case_id))


def by_thread(thread_id: int) -> Case | None:
    with _connect() as c:
        row = c.execute("SELECT id FROM cases WHERE thread_id=?",
                        (thread_id,)).fetchone()
    return get_case(row["id"]) if row else None


async def open_case_thread(bot: discord.Client, case: Case, opener
                           ) -> "discord.Thread | None":
    """開一個只有舉發人和管理員看得到的討論串。

    為什麼舉發也要有串（客服單早就有了）：
      • 進度卡可以**就地更新**，他隨時進來看就知道走到哪，不用一直問
      • 他想補充「後來又發生一次」時有地方講，而且會進到同一件案子裡
      • 管理員要追問他細節時也在這裡，不用私訊來回

    **被舉發的人不會被加進來。** 他該知道的事由私訊告訴他；
    讓他看得到「誰檢舉我、進度到哪」等於開了一條報復的路。
    """
    channel = bot.get_channel(case.channel_id) if case.channel_id else None
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    if not isinstance(channel, discord.TextChannel):
        cid = (guild_config.get(case.guild_id, "MOD_CHANNEL_ID")
               or guild_config.get(case.guild_id, "TICKET_STAFF_CHANNEL_ID"))
        channel = bot.get_channel(cid) if cid else None
    if not isinstance(channel, discord.TextChannel):
        return None

    try:
        # 串名用**事由**，不用任何人的名字。
        #
        # 一開始寫成「舉發 #1 - <開串的人>」，結果看起來像是在檢舉那個人自己 ——
        # 而那是來求助的人。反過來放被舉發者的名字更糟：那等於在頻道列表上
        # 公告「這個人被檢舉了」，而事情還沒查清楚。
        topic = (case.subject or "").replace("\n", " ").strip()[:40] or "待處理"
        thread = await channel.create_thread(
            name=f"🚩 舉發 #{case.id} - {topic}"[:100],
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=config.TICKET_THREAD_ARCHIVE_MINUTES,
            reason=f"舉發 #{case.id}")
        await thread.add_user(opener)
        # 受害者也該看得到進度（他才是這件事的當事人）
        if case.victim_id and case.victim_id != case.reporter_id:
            victim = bot.get_user(case.victim_id)
            if victim is not None:
                with contextlib.suppress(discord.HTTPException):
                    await thread.add_user(victim)
    except discord.HTTPException as e:
        logger.info("🚩 #%d 開不了討論串（忽略）：%s", case.id, e)
        return None

    msg = None
    with contextlib.suppress(discord.HTTPException):
        msg = await thread.send(
            embed=progress_embed(case, case.reporter_id),
            content="這裡只有你和管理員看得到 🚩\n"
                    "-# 想補充什麼直接打在這裡，我會一起交給管理員。"
                    "進度變了我會更新上面那張卡。")
    set_thread(case.id, thread.id, getattr(msg, "id", None))
    logger.info("🚩 #%d 開了討論串 %d", case.id, thread.id)
    return thread


async def refresh_progress(bot: discord.Client, case_id: int) -> None:
    """就地更新討論串裡那張進度卡。

    每次進度變化都貼一則新的話，串裡會變成一長串互相矛盾的舊狀態 ——
    跟管理頻道那張卡同一個理由：永遠只有一張，看到什麼就是現在的狀態。
    """
    case = get_case(case_id)
    if case is None or not case.thread_id:
        return
    thread = bot.get_channel(case.thread_id)
    if thread is None:
        return
    try:
        if case.progress_message_id:
            msg = await thread.fetch_message(case.progress_message_id)
            await msg.edit(embed=progress_embed(case, case.reporter_id))
        else:
            msg = await thread.send(embed=progress_embed(case, case.reporter_id))
            set_thread(case.id, thread.id, msg.id)
    except discord.HTTPException as e:
        logger.debug("🚩 #%d 更新進度卡失敗（忽略）：%s", case_id, e)


def add_note(case_id: int, user_id: int, user_name: str, text: str) -> None:
    """把他在討論串裡補充的內容記進案子裡。

    用 case_asks 那張表（role=reporter）—— 補充本來就是「他的說法」的一部分，
    管理員看卡片時要看得到。
    """
    with _connect() as c:
        c.execute(
            "INSERT INTO case_asks (case_id,role,user_id,user_name,asked_at,"
            "answered_at,answer) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(case_id,user_id,role) DO UPDATE SET"
            " answer = COALESCE(answer,'') || char(10) || excluded.answer,"
            " answered_at = excluded.answered_at",
            (case_id, REPORTER, user_id, user_name[:80], time.time(),
             time.time(), text[:2000]))


def victim_options(guild, victim, *, exclude_ids: tuple[int, ...] = ()) -> list[Guess]:
    """受害者的候選名單（他本人 + 名字跟他很像的人）。

    為什麼受害者也要問：名字認錯的後果跟認錯當事人一樣重 ——
    **和解的道歉會送到他手上**，而他可能跟這件事完全無關。
    「小黑」跟「小黑貓」之間挑錯一個，等於把別人的私事轉給陌生人看。
    """
    if victim is None:
        return []
    skip = set(exclude_ids) | {victim.id,
                               getattr(getattr(guild, "me", None), "id", 0)}
    return [Guess(victim, "我判斷是他", False)] + similar_to(guild, [victim], skip=skip)


def witness_options(guild, text: str, *, exclude_ids: tuple[int, ...] = (),
                    limit: int = 5) -> list[Guess]:
    """事由裡**明確提到名字**的其他人 —— 可能是在場的證人。

    **刻意關掉片段比對**（use_fragments=False）。那一層是給「找當事人」用的：
    找不到人的話整件檢舉會沉掉，所以寧可多抓幾個讓他選。證人剛好相反 ——
    抓錯的代價是一個毫不相干的人收到「你當時在場嗎」的私訊。

    實測就是這樣壞的：事由裡有「ob」，片段比對命中了 @logicb159357、
    @jobar1220、@lowlifenowife（帳號裡剛好有 ob），三個完全無關的人被列成證人。
    """
    out = []
    for g in find_target(guild, text, exclude_ids=tuple(exclude_ids),
                         expand_similar=False, use_fragments=False):
        if g.member.id not in exclude_ids:
            out.append(Guess(g.member, "事由裡提到他", False))
    return out[:limit]


# ── 事後改角色 ─────────────────────────────────────────

def role_of(case: Case, user_id: int) -> str:
    """這個人在案子裡目前是什麼角色（沒有就回空字串）。"""
    roles = [a.role for a in case.asks if a.user_id == user_id]
    for r in (VICTIM, ACCUSED, WITNESS, REPORTER):    # 取最重的那個
        if r in roles:
            return r
    return ""


def participants(case: Case) -> list[tuple[int, str, str]]:
    """這件案子裡出現過的人：(id, 名字, 角色)。"""
    out = [(case.target_id, case.target_name, ACCUSED)]
    if case.victim_id and case.victim_id not in (0, case.reporter_id):
        out.append((case.victim_id, case.victim_name, VICTIM))
    for a in case.asks:
        if a.user_id not in [x[0] for x in out] and a.user_id != case.reporter_id:
            out.append((a.user_id, a.user_name, a.role))
    return out


def set_victim(case_id: int, user_id: int | None, user_name: str = "") -> None:
    with _connect() as c:
        c.execute("UPDATE cases SET victim_id=?, victim_name=?, updated_at=?"
                  " WHERE id=?",
                  (user_id, user_name[:80], time.time(), case_id))


def drop_empty_ask(case_id: int, user_id: int, role: str) -> bool:
    """把某個人「還沒回答過」的那一列問話刪掉。回傳有沒有刪到。

    角色換掉之後，舊角色那一問就作廢了 —— **但只有在他還沒回答的時候**。
    已經回答過的一定要留（那是證據）；沒回答的留著只會害人：
    卡片上永遠顯示「還在等證人」，而那個問題我們已經不想要答案了，
    整件案子也因此永遠收不齊說法、跑不到判斷那一步（實測單 #1 就是這樣）。
    """
    with _connect() as c:
        cur = c.execute(
            "DELETE FROM case_asks WHERE case_id=? AND user_id=? AND role=?"
            " AND answered_at IS NULL AND (answer IS NULL OR answer='')"
            " AND (failed IS NULL OR failed='')",
            (case_id, user_id, role))
        return cur.rowcount > 0


def demote_role(case_id: int, user_id: int, new_role: str) -> None:
    """把某個人現有的紀錄改標成另一個角色（**不動他說過的話**）。

    用在「原本的受害者其實只是在場」這種情況：他的說法照樣是證據，
    只是角色標錯了。重新問一次沒有意義，所以不發私訊。
    """
    with _connect() as c:
        c.execute("UPDATE case_asks SET role=? WHERE case_id=? AND user_id=?"
                  " AND role IN (?,?)",
                  (new_role, case_id, user_id, VICTIM, WITNESS))


async def reassign(bot: discord.Client, case: Case, member, new_role: str
                   ) -> tuple[bool, str]:
    """把某個人改成新的角色，**重發該角色的私訊，但舊紀錄留著**。

    為什麼舊紀錄不能刪：他以證人身分講過的話是這件事的證據之一，
    而且管理員後來要判斷「為什麼中途改了角色」時得看得到原本的說法。

    為什麼要重發私訊：兩種角色問的是**不一樣的問題**。證人被問的是
    「你看到什麼」，受害者被問的是「這樣的描述跟你的感受一樣嗎」——
    沿用舊的問話等於從來沒有以受害者的身分問過他。
    """
    if member is None:
        return False, "找不到這個人"
    if member.id == case.target_id:
        return False, "他是被舉發的人，不能同時當受害者或證人"
    if new_role not in (VICTIM, WITNESS):
        return False, "只能改成受害者或證人"

    old = role_of(case, member.id)
    if old == new_role:
        return False, f"他本來就是{_ROLE_LABEL.get(new_role, new_role)}"

    if new_role == VICTIM:
        # 原本的受害者（如果是別人）降成證人 —— 他的說法照樣留著
        if case.victim_id and case.victim_id not in (0, member.id,
                                                     case.reporter_id):
            demote_role(case.id, case.victim_id, WITNESS)
        set_victim(case.id, member.id, getattr(member, "display_name", ""))
    else:
        if case.victim_id == member.id:
            set_victim(case.id, None, "")

    # 舊角色那一問作廢：沒回答過就刪掉（回答過的留著當紀錄）
    dropped = drop_empty_ask(case.id, member.id, old) if old else False

    fresh = get_case(case.id) or case
    ok = await ask(bot, fresh, member, new_role)      # 新角色 → 新的一列 + 新私訊
    logger.info("🚩 #%d 角色調整：%s %s → %s%s%s", case.id,
                getattr(member, "display_name", "?"),
                _ROLE_LABEL.get(old, old or "（無）"),
                _ROLE_LABEL.get(new_role, new_role),
                "（舊的那一問還沒回答，作廢）" if dropped else "",
                "" if ok else "（私訊寄不出去）")
    return True, ("我重新問他了（以" + _ROLE_LABEL.get(new_role, new_role)
                  + "的身分），之前的說法我留著。" if ok else
                  "角色改好了，但私訊寄不出去（他可能關閉了私訊）。")


# ── 等太久就往下走 ─────────────────────────────────────

def _stale(sql: str, hours: float) -> list[Case]:
    cutoff = time.time() - max(hours, 0) * 3600
    with _connect() as c:
        rows = c.execute(sql, (cutoff,)).fetchall()
    return [x for x in (get_case(r["id"]) for r in rows) if x]


def asks_timed_out(hours: float | None = None) -> list[Case]:
    """問了很久還沒人回的案子。"""
    hours = config.MOD_ASK_TIMEOUT_HOURS if hours is None else hours
    return _stale(
        "SELECT DISTINCT c.id FROM cases c JOIN case_asks a ON a.case_id=c.id"
        f" WHERE c.status='{ASKING}' AND a.answered_at IS NULL"
        " AND (a.failed IS NULL OR a.failed='') AND a.asked_at < ?", hours)


def settlements_timed_out(hours: float | None = None) -> list[Case]:
    """和解問了很久沒有下文的案子。"""
    hours = config.MOD_SETTLE_TIMEOUT_HOURS if hours is None else hours
    return _stale(
        "SELECT c.id FROM cases c JOIN settlements s ON s.case_id=c.id"
        f" WHERE c.status IN ('{ASKING}','{WAITING}')"
        " AND s.accepted_at IS NULL AND s.declined_at IS NULL"
        " AND COALESCE(s.apology_at, s.offered_at) < ?", hours)


def appeal_asks_timed_out(hours: float | None = None) -> list[Case]:
    """申訴證人問很久沒回的案子。

    這條也不能少：申訴卡在「等證人」的話，被處置的人會一直被罰著等一個
    可能永遠不會來的回覆 —— 而他已經在等的是一件對他不利的事。
    """
    hours = config.MOD_ASK_TIMEOUT_HOURS if hours is None else hours
    return _stale(
        "SELECT DISTINCT c.id FROM cases c"
        " JOIN case_asks a ON a.case_id=c.id"
        " JOIN appeals ap ON ap.case_id=c.id"
        f" WHERE a.role='{APPEAL_WITNESS}' AND a.answered_at IS NULL"
        " AND (a.failed IS NULL OR a.failed='')"
        " AND (ap.outcome IS NULL OR ap.outcome='') AND a.asked_at < ?", hours)


def staff_timed_out(hours: float | None = None) -> list[Case]:
    """交給管理員之後也沒有人處理的案子。"""
    hours = config.MOD_STAFF_TIMEOUT_HOURS if hours is None else hours
    return _stale(f"SELECT id FROM cases WHERE status='{WAITING}'"
                  " AND updated_at < ?", hours)


def mark_unanswered(case_id: int, hours: float) -> int:
    """把「問了這麼久還沒回」的那幾列標成問不到。回傳標了幾個。

    標成 failed 而不是刪掉：**沒有回應本身就是紀錄**。
    管理員要看得出當事人是「說了什麼」還是「被問了但不理」——
    那兩件事在判斷上完全不同（不回應不等於承認，但也不是沒發生過）。
    """
    cutoff = time.time() - max(hours, 0) * 3600
    with _connect() as c:
        cur = c.execute(
            "UPDATE case_asks SET failed=? WHERE case_id=? AND answered_at IS NULL"
            " AND (failed IS NULL OR failed='') AND asked_at < ?",
            (f"問了超過 {int(hours)} 小時，沒有回應", case_id, cutoff))
        return cur.rowcount


# ── 申訴 ⚖️ ────────────────────────────────────────────

APPEAL_KEEP = "keep"
APPEAL_REDUCE = "reduce"
APPEAL_OVERTURN = "overturn"

_APPEAL_LABEL = {APPEAL_KEEP: "維持原判", APPEAL_REDUCE: "減輕",
                 APPEAL_OVERTURN: "撤銷"}


@dataclass
class Appeal:
    id: int
    case_id: int
    user_id: int
    reason: str
    ai_result: str
    ai_reason: str
    ai_confidence: float
    outcome: str
    decided_by: int | None
    created_at: float
    staff_message_id: int | None

    @property
    def decided(self) -> bool:
        return bool(self.outcome)


def _appeal(r) -> Appeal:
    return Appeal(
        id=r["id"], case_id=r["case_id"], user_id=r["user_id"],
        reason=r["reason"], ai_result=r["ai_result"] or "",
        ai_reason=r["ai_reason"] or "", ai_confidence=r["ai_confidence"] or 0.0,
        outcome=r["outcome"] or "", decided_by=r["decided_by"],
        created_at=r["created_at"], staff_message_id=r["staff_message_id"])


def appeal_of(case_id: int) -> Appeal | None:
    with _connect() as c:
        r = c.execute("SELECT * FROM appeals WHERE case_id=? ORDER BY id DESC"
                      " LIMIT 1", (case_id,)).fetchone()
    return _appeal(r) if r else None


def appeal_by_message(message_id: int) -> Appeal | None:
    with _connect() as c:
        r = c.execute("SELECT * FROM appeals WHERE staff_message_id=?",
                      (message_id,)).fetchone()
    return _appeal(r) if r else None


def may_appeal(case: Case, user_id: int) -> Verdict:
    """這個人現在能不能對這件事提申訴。

    **只有被處置的那個人能申訴。** 舉發的人覺得判太輕不是申訴 ——
    那是再開一件案子的事；讓他也能申訴的話，被判不成立的人會被反覆追打。
    """
    if not config.MOD_APPEAL_ENABLED:
        return Verdict(False, "這個伺服器沒有開申訴")
    if user_id != case.target_id:
        return Verdict(False, "只有被處置的人可以申訴")
    if case.status not in (UPHELD, SETTLED):
        return Verdict(False, "這件事沒有對你做出處置")

    days = config.MOD_APPEAL_WINDOW_DAYS
    if days > 0 and case.created_at < time.time() - days * 86400:
        return Verdict(False, f"超過 {days} 天了，申訴請直接找管理員")

    got = appeal_of(case.id)
    if got is not None:
        return Verdict(False, "這件事你已經申訴過了" if got.decided
                              else "你的申訴還在處理中")
    return Verdict(True)


def open_appeal(case_id: int, user_id: int, reason: str) -> Appeal:
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO appeals (case_id,user_id,reason,created_at)"
            " VALUES (?,?,?,?)", (case_id, user_id, reason[:1500], time.time()))
        r = c.execute("SELECT * FROM appeals WHERE id=?", (cur.lastrowid,)).fetchone()
    logger.info("⚖️ 申訴 #%d │ 案件 #%d │ %d", cur.lastrowid, case_id, user_id)
    return _appeal(r)


def save_review(appeal_id: int, result: str, reason: str, confidence: float) -> None:
    with _connect() as c:
        c.execute("UPDATE appeals SET ai_result=?, ai_reason=?, ai_confidence=?"
                  " WHERE id=?", (result, reason[:500], confidence, appeal_id))


def decide_appeal(appeal_id: int, outcome: str, by: int) -> None:
    with _connect() as c:
        c.execute("UPDATE appeals SET outcome=?, decided_by=?, decided_at=?"
                  " WHERE id=?", (outcome, by, time.time(), appeal_id))


def set_appeal_message(appeal_id: int, message_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE appeals SET staff_message_id=? WHERE id=?",
                  (message_id, appeal_id))


def appeal_context(case: Case, appeal: Appeal) -> str:
    """給複審用的材料：原本的一切 + 他這次講的。"""
    parts = [judge_context(case)]
    parts.append(f"\n# 當初的處置\n{case.verdict or '（沒有紀錄）'}")
    if case.ai_note:
        parts.append(f"\n# 當初的判斷理由\n{case.ai_note}")
    parts.append(f"\n# 他現在提出的申訴\n{appeal.reason}")

    # 申訴時新找的證人 —— 這常常是唯一的新證據，一定要進來
    for a in case.asks:
        if a.role != APPEAL_WITNESS:
            continue
        if a.answered_at:
            parts.append(f"\n# 申訴證人（{a.user_name}）說\n{a.answer[:800]}")
        elif a.failed:
            parts.append(f"\n# 申訴證人（{a.user_name}）\n（問不到：{a.failed}）")
        else:
            parts.append(f"\n# 申訴證人（{a.user_name}）\n（還沒回覆）")
    return "\n".join(parts)


async def review_appeal(case: Case, appeal: Appeal) -> tuple[str, str, float]:
    """複審。回傳 (結果, 理由, 信心)；判不出來回 keep。"""
    try:
        data = await llm_client.review_appeal(appeal_context(case, appeal))
    except Exception as e:  # noqa: BLE001
        logger.warning("⚖️ 申訴複審失敗：%s", e)
        return APPEAL_KEEP, "複審沒跑成功，交給管理員看", 0.0
    if not data:
        return APPEAL_KEEP, "複審沒跑成功，交給管理員看", 0.0

    result = str(data.get("result") or APPEAL_KEEP)
    if result not in (APPEAL_KEEP, APPEAL_REDUCE, APPEAL_OVERTURN):
        result = APPEAL_KEEP
    try:
        confidence = max(0.0, min(float(data.get("confidence", 0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0
    reason = str(data.get("reason") or "")[:500]
    to_him = str(data.get("to_appellant") or "")[:300]
    save_review(appeal.id, result, reason, confidence)
    logger.info("⚖️ 申訴 #%d 複審：%s │ 信心 %.0f%% │ %s",
                appeal.id, result, confidence * 100, reason[:70])
    return result, (reason + ("\n" + to_him if to_him else "")), confidence


def may_auto_appeal(case: Case, result: str, confidence: float) -> Verdict:
    """複審的結果可不可以直接生效。

    三條，每一條都有理由：

      • **只有撤銷／減輕會自動生效。** 維持原判要人看過 ——
        「機器人再看一次還是覺得你錯」對申訴的人來說等於沒有申訴管道。
      • 信心要夠（比判罰時高，因為這是在推翻一個已經做過的判斷）。
      • **原本是管理員判的就不自動改。** AI 可以推翻自己，
        不能推翻人 —— 那是管理員的判斷，該由人來收回。
    """
    if result == APPEAL_KEEP:
        return Verdict(False, "維持原判要人看過")
    if confidence < config.MOD_APPEAL_MIN_CONFIDENCE:
        return Verdict(False, f"信心 {confidence:.0%} 不到 "
                              f"{config.MOD_APPEAL_MIN_CONFIDENCE:.0%}")
    if "<@" in (case.verdict or ""):
        return Verdict(False, "原本是管理員判的，要由人來改")
    return Verdict(True)


async def apply_appeal(bot: discord.Client, case: Case, result: str,
                       by: int = 0) -> str:
    """執行複審的結果。回傳做了什麼（給人看的一句話）。"""
    guild = bot.get_guild(case.guild_id)
    lines = []

    live = [w for w in warnings_of(case.guild_id, case.target_id) if w.case_id == case.id]
    if result == APPEAL_OVERTURN:
        for w in live:
            revoke(w.id, staff_id=by)
        if live:
            lines.append(f"撤銷了 {len(live)} 筆警告（共 {sum(w.points for w in live)} 點）")
        set_status(case.id, REJECTED,
                   verdict=f"申訴成立，原處置撤銷（{'管理員' if by else '複審'}）")
    elif result == APPEAL_REDUCE:
        for w in live:
            if w.points > 1:
                revoke(w.id, staff_id=by)
                warn(guild_id=case.guild_id, user_id=case.target_id,
                     user_name=case.target_name,
                     reason=f"[申訴後減輕] {case.subject}", points=w.points - 1,
                     issued_by=by or None, case_id=case.id)
                lines.append(f"警告從 {w.points} 點減成 {w.points - 1} 點")
            else:
                revoke(w.id, staff_id=by)
                lines.append("撤銷了那 1 點警告")

    # 處置也要跟著解除 —— 只改點數不解除禁言，等於申訴成功了還是被關著
    if guild is not None and result in (APPEAL_OVERTURN, APPEAL_REDUCE):
        # 只解除**這件案子**造成的處置（見 last_action 的說明）
        aid = last_action(case.guild_id, case.target_id, case_id=case.id)
        if aid:
            lines.append(await undo_action(guild, aid, staff_id=by))

    return "、".join(lines) or "沒有需要調整的處置"


def appeal_embed(case: Case, appeal: Appeal) -> discord.Embed:
    color = {APPEAL_OVERTURN: 0x57F287, APPEAL_REDUCE: 0xF0B232}.get(
        appeal.ai_result, 0x5865F2)
    embed = discord.Embed(
        title=f"⚖️ 申訴｜舉發 #{case.id}",
        description=f"<@{appeal.user_id}> 對這件處置提出申訴。",
        color=color)
    embed.add_field(name="原本的事由", value=case.subject[:500], inline=False)
    embed.add_field(name="當初的處置", value=(case.verdict or "—")[:500], inline=False)
    embed.add_field(name="他說", value=appeal.reason[:900], inline=False)
    for a in appeal_witnesses(case):
        value = (a.answer[:500] if a.answered_at else
                 (f"⚠️ 問不到：{a.failed}" if a.failed else "⏳ 還在等他回覆"))
        embed.add_field(name=f"申訴證人　{a.user_name}", value=value, inline=False)
    if appeal.ai_result:
        embed.add_field(
            name="🤖 我重新看過",
            value=(f"**{_APPEAL_LABEL.get(appeal.ai_result, appeal.ai_result)}**"
                   f"（信心 {appeal.ai_confidence:.0%}）\n{appeal.ai_reason}")[:900],
            inline=False)
    if appeal.outcome:
        embed.add_field(
            name="結果",
            value=(_APPEAL_LABEL.get(appeal.outcome, appeal.outcome)
                   + ("（自動）" if appeal.decided_by == 0 else
                      f"（由 <@{appeal.decided_by}>）")),
            inline=False)
    embed.set_footer(text="申訴不會讓處置變重；撤銷會退回點數並解除禁言")
    return embed


class AppealStaffView(discord.ui.View):
    """管理員處理申訴的按鈕。持久化。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction: discord.Interaction):
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.manage_messages or perms.manage_guild)):
            await interaction.response.send_message("這個要管理員才能按 🌸",
                                                    ephemeral=True)
            return None, None
        appeal = appeal_by_message(interaction.message.id)
        if appeal is None:
            await interaction.response.send_message("找不到這件申訴。", ephemeral=True)
            return None, None
        return appeal, get_case(appeal.case_id)

    async def _finish(self, interaction: discord.Interaction, result: str) -> None:
        appeal, case = await self._guard(interaction)
        if appeal is None or case is None:
            return
        await interaction.response.defer()
        did = await apply_appeal(interaction.client, case, result,
                                 by=interaction.user.id)
        decide_appeal(appeal.id, result, by=interaction.user.id)
        fresh_case = get_case(case.id) or case
        fresh_appeal = appeal_of(case.id) or appeal
        with contextlib.suppress(discord.HTTPException):
            await interaction.message.edit(
                embed=appeal_embed(fresh_case, fresh_appeal), view=None)
        if _on_appeal_done is not None:
            await _on_appeal_done(case.id, result, did)

    @discord.ui.button(label="撤銷處置", style=discord.ButtonStyle.success,
                       emoji="↩", custom_id="mod:appeal:overturn")
    async def overturn(self, _b, interaction: discord.Interaction):
        await self._finish(interaction, APPEAL_OVERTURN)

    @discord.ui.button(label="減輕", style=discord.ButtonStyle.primary,
                       emoji="⬇", custom_id="mod:appeal:reduce")
    async def reduce(self, _b, interaction: discord.Interaction):
        await self._finish(interaction, APPEAL_REDUCE)

    @discord.ui.button(label="維持原判", style=discord.ButtonStyle.secondary,
                       emoji="✋", custom_id="mod:appeal:keep")
    async def keep(self, _b, interaction: discord.Interaction):
        await self._finish(interaction, APPEAL_KEEP)


#: 申訴處理完之後要做的事（通知當事人），由 main 掛上
_on_appeal_done = None


def on_appeal_done(callback) -> None:
    global _on_appeal_done
    _on_appeal_done = callback


def ping_staff(guild_id: int | None) -> str:
    """要 @ 的身分組（沒設定就回空字串）。

    申訴是**有時效的**：被禁言的人在等，而申訴窗口只有幾天。
    一張安靜貼出來的卡片很容易被洗過去，所以這種事要 @ 出來。
    """
    rid = guild_config.get(guild_id, "MOD_PING_ROLE_ID")
    return f"<@&{rid}>" if rid else ""


async def post_appeal(bot: discord.Client, case: Case, appeal: Appeal
                      ) -> discord.Message | None:
    cid = (guild_config.get(case.guild_id, "MOD_CHANNEL_ID")
           or guild_config.get(case.guild_id, "TICKET_STAFF_CHANNEL_ID")
           or guild_config.get(case.guild_id, "ALERT_CHANNEL_ID"))
    channel = bot.get_channel(cid) if cid else None
    if channel is None:
        logger.warning("⚖️ 申訴 #%d 沒有管理頻道可以貼", appeal.id)
        return None

    # 已經自動處理掉的只留紀錄，不吵人；要人決定的才 @
    need_staff = not appeal.outcome
    head = (f"{ping_staff(case.guild_id)} ⚖️ **有人提出申訴**"
            f"（舉發 #{case.id}）—— 需要你看一下。" if need_staff else
            f"⚖️ 申訴已自動處理（舉發 #{case.id}），留個紀錄。")
    try:
        msg = await channel.send(
            content=head.strip(),
            embed=appeal_embed(case, appeal),
            view=None if appeal.outcome else AppealStaffView())
    except discord.HTTPException as e:
        logger.warning("⚖️ 申訴 #%d 貼不出去：%s", appeal.id, e)
        return None
    set_appeal_message(appeal.id, msg.id)
    logger.info("⚖️ 申訴 #%d 已通知管理員（案件 #%d）", appeal.id, case.id)
    return msg


def cases_about(user_id: int, limit: int = 5) -> list[Case]:
    """這個人被處置過的案子（最新的在前）—— 申訴時用來找出是哪一件。"""
    with _connect() as c:
        rows = c.execute(
            "SELECT id FROM cases WHERE target_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit)).fetchall()
    return [x for x in (get_case(r["id"]) for r in rows) if x]


def appealable_for(user_id: int) -> Case | None:
    """這個人現在有沒有一件可以申訴的處置（最新的那件）。"""
    for case in cases_about(user_id):
        if may_appeal(case, user_id).allowed:
            return case
    return None


def appeal_witnesses(case: Case) -> list[Ask]:
    return [a for a in case.asks if a.role == APPEAL_WITNESS]


def appeal_ready(case: Case) -> bool:
    """申訴證人都回覆了（或問不到）嗎。沒有證人的話一律 True。"""
    return all(a.answered_at or a.failed for a in appeal_witnesses(case))


async def refresh_appeal(bot: discord.Client, case: Case, appeal: Appeal) -> None:
    """就地更新管理頻道那張申訴卡（證人回覆、複審跑完時）。"""
    if not appeal.staff_message_id:
        return
    cid = (guild_config.get(case.guild_id, "MOD_CHANNEL_ID")
           or guild_config.get(case.guild_id, "TICKET_STAFF_CHANNEL_ID")
           or guild_config.get(case.guild_id, "ALERT_CHANNEL_ID"))
    channel = bot.get_channel(cid) if cid else None
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(appeal.staff_message_id)
        await msg.edit(embed=appeal_embed(case, appeal),
                       view=None if appeal.decided else AppealStaffView())
    except discord.HTTPException as e:
        logger.debug("⚖️ 更新申訴卡失敗（忽略）：%s", e)


async def search_members(guild, text: str, *, limit: int = 10) -> list:
    """用 Discord 的成員搜尋找人（他明確打了名字的時候用）。

    為什麼不能只翻快取：伺服器上千人，而他打的是「Momo」，
    對方的暱稱卻是「MOMO AKA 中華民國滿分男代表」——
    要嘛完整比對不到，要嘛那個人根本不在最近講過話的名單裡。
    query_members 是 Discord 自己的前綴搜尋，這種事它最準。
    """
    words = [w for w in re.findall(r"[0-9A-Za-z\u3040-\u30ff\u4e00-\u9fff]{2,}",
                                   text or "")][:3]
    out, seen = [], set()
    for w in words:
        try:
            found = await guild.query_members(query=w, limit=limit)
        except Exception as e:  # noqa: BLE001
            logger.debug("成員搜尋失敗（忽略）：%s", e)
            continue
        for m in found:
            if m.id not in seen and not getattr(m, "bot", False):
                seen.add(m.id)
                out.append(m)
    return out


async def find_witnesses_ai(guild, channel, text: str, author, *,
                            exclude_ids: tuple[int, ...] = (),
                            explicit: bool = False) -> list[Guess]:
    """用模型從一段話裡找出「他說誰在場」。

    名單的湊法跟找當事人一樣（片段比對命中的人 + 最近在這個頻道講過話的人）——
    「阿明看到了」裡的阿明，八成就是剛剛還在那個頻道講話的人。

    找不到、模型壞掉、名單是空的 → 回空陣列。**不退回字串比對**：
    那一層在證人這件事上全是雜訊（實測會把帳號裡剛好有 "ob" 的三個人抓進來），
    而多抓一個人的代價是一則寄給陌生人的私訊。
    """
    if guild is None or not text:
        return []

    skip = set(exclude_ids) | {author.id,
                               getattr(getattr(guild, "me", None), "id", 0)}
    pool = [g.member for g in witness_options(guild, text, exclude_ids=tuple(skip))]
    seen = {m.id for m in pool}

    # 他是**直接打名字**告訴我是誰的時候，就該認真去找這個名字 ——
    # 這時候片段比對和成員搜尋都要用上（跟「從一長串抱怨裡抽名字」不同，
    # 那邊放寬會抓到一堆無關的人，這邊放寬只是多給他幾個選項）。
    if explicit and guild is not None:
        for g in find_target(guild, text, exclude_ids=tuple(skip)):
            if g.member.id not in seen:
                seen.add(g.member.id)
                pool.append(g.member)
        for m in await search_members(guild, text):
            if m.id not in seen and m.id not in skip:
                seen.add(m.id)
                pool.append(m)
    for m in await _roster(guild, channel, author):
        if m.id not in seen and m.id not in skip:
            seen.add(m.id)
            pool.append(m)
    if not pool:
        return []

    try:
        data = await llm_client.decide_witnesses(text, _roster_lines(pool))
    except Exception as e:  # noqa: BLE001
        logger.debug("找證人失敗（忽略）：%s", e)
        return []
    if not data:
        return []

    reason = str(data.get("reason") or "他說這個人當時在場")[:100]
    out: list[Guess] = []
    for idx in (data.get("witnesses") or [])[:config.MOD_MAX_WITNESSES]:
        try:
            i = int(idx)
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(pool) and pool[i].id not in skip:
            out.append(Guess(pool[i], reason, False))
    if out:
        logger.info("⚖️ 模型找到證人：%s │ %s",
                    "、".join(g.member.display_name for g in out), reason[:60])
    return out


def appeals_awaiting_review(minutes: float = 10) -> list[tuple[Case, Appeal]]:
    """已經記下來、但還沒開始複審的申訴。

    為什麼需要：問證人的那個畫面是**臨時的**（ephemeral view），
    機器人重啟、逾時、他把視窗關掉，那個畫面就死了。
    申訴本身已經存進資料庫了，但如果沒有人來推它，它會永遠停在那裡 ——
    而他以為自己已經申訴了，正在等結果。
    """
    cutoff = time.time() - max(minutes, 0) * 60
    with _connect() as c:
        rows = c.execute(
            "SELECT ap.id, ap.case_id FROM appeals ap"
            " WHERE (ap.outcome IS NULL OR ap.outcome='')"
            "   AND (ap.ai_result IS NULL OR ap.ai_result='')"
            "   AND ap.created_at < ?"
            "   AND NOT EXISTS (SELECT 1 FROM case_asks a"
            "                   WHERE a.case_id=ap.case_id AND a.role=?"
            "                     AND a.answered_at IS NULL"
            "                     AND (a.failed IS NULL OR a.failed=''))",
            (cutoff, APPEAL_WITNESS)).fetchall()
    out = []
    for r in rows:
        case = get_case(r["case_id"])
        appeal = appeal_of(r["case_id"])
        if case and appeal and appeal.id == r["id"]:
            out.append((case, appeal))
    return out


def appeal_status_for(user_id: int) -> tuple[Case, Appeal] | None:
    """這個人最近一件「已經提出的」申訴（不論處理完了沒）。

    用來分辨三種情況，它們對他的意義完全不同：
      • 還沒申訴過 → 「你目前沒有可以申訴的處置」
      • 申訴中     → 「我收到了，還在處理」  ← 講成前者等於告訴他「你沒申訴過」
      • 已經有結果 → 「結果是…」
    """
    for case in cases_about(user_id):
        appeal = appeal_of(case.id)
        if appeal is not None and appeal.user_id == user_id:
            return case, appeal
    return None


def appeal_progress(case: Case, appeal: Appeal) -> str:
    """申訴走到哪了（給申訴的人看的一句話）。"""
    if appeal.decided:
        return (f"**{_APPEAL_LABEL.get(appeal.outcome, appeal.outcome)}**"
                + (f"\n{appeal.ai_reason}" if appeal.ai_reason else ""))
    pending = [a.user_name for a in appeal_witnesses(case)
               if not a.answered_at and not a.failed]
    if pending:
        return f"⏳ 在等你找的證人回覆（{'、'.join(pending)}）"
    if appeal.ai_result:
        return "⏳ 我重新看過了，等管理員決定"
    return "⏳ 我正在重新看一次"
