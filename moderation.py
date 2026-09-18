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

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import discord

import config
import guild_config

logger = logging.getLogger("nana.moderation")

_DB_PATH = Path(__file__).parent / "nana_moderation.db"

# 案件狀態
ASKING = "asking"        # 正在問當事人／證人
WAITING = "waiting"      # 收齊了，等管理員裁決
UPHELD = "upheld"        # 成立
REJECTED = "rejected"    # 不成立
CLOSED = "closed"        # 管理員結案（不裁決）

# 問話對象
ACCUSED = "accused"      # 被舉發的人
WITNESS = "witness"      # 證人
REPORTER = "reporter"    # 舉發的人（補問細節時用）

_ROLE_LABEL = {ACCUSED: "當事人", WITNESS: "證人", REPORTER: "舉發人"}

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
            subject       TEXT NOT NULL,
            channel_id    INTEGER,
            message_id    INTEGER,
            message_text  TEXT,
            status        TEXT NOT NULL,
            verdict       TEXT,
            staff_message_id INTEGER,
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
            UNIQUE (case_id, user_id)
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_ask ON case_asks(case_id)")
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
    subject: str
    channel_id: int | None
    message_id: int | None
    message_text: str
    status: str
    verdict: str
    staff_message_id: int | None
    created_at: float
    asks: list[Ask] = field(default_factory=list)

    @property
    def open(self) -> bool:
        return self.status in (ASKING, WAITING)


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
        subject=r["subject"], channel_id=r["channel_id"],
        message_id=r["message_id"], message_text=r["message_text"] or "",
        status=r["status"], verdict=r["verdict"] or "",
        staff_message_id=r["staff_message_id"],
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
            "target_name,subject,channel_id,message_id,message_text,status,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, reporter_id, reporter_name[:80], target_id, target_name[:80],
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
            " VALUES (?,?,?,?,?,?) ON CONFLICT(case_id,user_id) DO UPDATE SET"
            " failed=excluded.failed",
            (case_id, role, user_id, user_name[:80], time.time(), failed[:200]))


def record_answer(case_id: int, user_id: int, answer: str) -> bool:
    """收下某個人的說法。回傳是否真的有記到（沒被問過的人不算）。"""
    with _connect() as c:
        cur = c.execute(
            "UPDATE case_asks SET answer=?, answered_at=?"
            " WHERE case_id=? AND user_id=? AND answered_at IS NULL",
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


def last_action(guild_id: int, user_id: int) -> int | None:
    """最近一次還沒撤銷的自動處置 id。"""
    with _connect() as c:
        row = c.execute(
            "SELECT id FROM mod_actions WHERE guild_id=? AND user_id=?"
            " AND actor='auto' AND undone_at IS NULL ORDER BY id DESC LIMIT 1",
            (guild_id, user_id)).fetchone()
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
    embed.add_field(name="狀態",
                    value=_STATUS_LABEL.get(case.status, case.status), inline=True)

    if case.message_text:
        where = f"<#{case.channel_id}>" if case.channel_id else ""
        embed.add_field(name=f"相關訊息 {where}",
                        value=case.message_text[:600] or "（沒有文字）", inline=False)

    for role in (ACCUSED, WITNESS):
        for a in [x for x in case.asks if x.role == role]:
            if a.answered_at:
                value = a.answer[:900] or "（空白）"
            elif a.failed:
                value = f"⚠️ 問不到：{a.failed}"
            else:
                value = "⏳ 還在等他回覆"
            embed.add_field(name=f"{a.label}　{a.user_name}", value=value,
                            inline=False)

    pts = points_of(case.guild_id, case.target_id)
    embed.add_field(
        name="對方目前的警告",
        value=(f"{pts} 點" + (f"（下一階：{ladder_text(case.guild_id).splitlines()[0]}）"
                              if pts == 0 and ladder(case.guild_id) else "")),
        inline=True)
    if case.verdict:
        embed.add_field(name="裁決", value=case.verdict[:500], inline=False)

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
        logger.info("🚩 #%d 不成立（由 %d）", case.id, interaction.user.id)

    @discord.ui.button(label="結案（不裁決）", style=discord.ButtonStyle.secondary,
                       emoji="📁", custom_id="mod:case:close")
    async def close(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = await self._guard(interaction)
        if case is None:
            return
        set_status(case.id, CLOSED, verdict=f"由 <@{interaction.user.id}> 結案")
        await interaction.response.edit_message(
            embed=case_embed(get_case(case.id) or case), view=None)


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
