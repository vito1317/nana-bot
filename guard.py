"""版規守門 🛡️

專門看一件事：**有人把自傷講成一種邀請或教學**。

社群的版規把這類貼文分成兩邊（原本就是這樣寫的）：

    可以發 📌 想討論怎麼克制衝動／我沒做我好勇敢／宣洩一下／
           分享我為什麼想自殺的故事（加暴雷）
    不可以 📌 誰有推薦的方法／有誰要一起／分享我的自殺計劃／
           自殺就沒有痛苦了應該很棒吧／誰可以分享別人為什麼想自殺

差別不在「有沒有提到自殺」，而在**會不會把下一個人推下去**。
講自己的痛苦是求助，要方法、找伴、美化、炫耀藥是傳播。

## 為什麼要自動處理

這種貼文的傷害是**即時而且針對特定讀者**的 —— 同一個頻道裡正在撐著的人
看到一張藥板照片配「想一次多吞幾排嗎」，那一秒鐘的影響不是等管理員上線
再處理就能收回的。所以明確違規的要當下移除。

## 但誤刪的代價同樣真實

把「我今天很想死但我撐過來了」刪掉，等於告訴一個剛鼓起勇氣的人閉嘴。
所以這裡的設計是**不對稱**的：

  • 明確違規（模型有把握）→ 刪，**並且以關心的角度私訊他**，
    告訴他哪裡不行、怎麼改寫就可以重發，附上專線
  • **只要有一點不確定 → 不刪**，到管理員頻道開投票，訊息留在原地
  • 看起來只是在求助 → 完全不動

## 紅線（寫死在程式裡）

  • 刪之前一定先備份（沿用客服單那套），通知附「↩ 還原」
  • 管理員／版主的貼文不自動刪
  • 受保護頻道（公告、規則）不動
  • 同一個人短時間內的處理次數有上限 —— 避免誤判連環刪
  • 私訊**不用「你違反版規」的語氣**。他可能正在狀況裡，
    一句冷冰冰的警告就是把他推開。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import discord

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.guard")

_DB_PATH = Path(__file__).parent / "nana_guard.db"

# 判斷結果
OK = "ok"              # 沒問題（含「在求助」）
VIOLATION = "violation"  # 明確違規
UNSURE = "unsure"      # 說不準 → 交給人投票

# 投票狀態
VOTING = "voting"
KEPT = "kept"
REMOVED = "removed"


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(_DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE IF NOT EXISTS guard_actions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            channel_id  INTEGER,
            message_id  INTEGER,
            author_id   INTEGER NOT NULL,
            author_name TEXT,
            verdict     TEXT NOT NULL,
            category    TEXT,
            reason      TEXT,
            confidence  REAL,
            payload     TEXT,            -- 刪掉的原文備份
            staff_message_id INTEGER,     -- 管理頻道那張卡
            notice_message_id INTEGER,    -- 留在原頻道那則（他從那裡申訴）
            created_at  REAL NOT NULL,
            undone_at   REAL,
            undone_by   INTEGER
        )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_guard ON guard_actions(guild_id, author_id)")
    cols = {r["name"] for r in c.execute("PRAGMA table_info(guard_actions)")}
    if "notice_message_id" not in cols:
        c.execute("ALTER TABLE guard_actions ADD COLUMN notice_message_id INTEGER")
    # 一筆處置會對應到**好幾則訊息**：原頻道那則通知、管理頻道那張卡、
    # 他申訴之後又貼的那張卡。每一則上面都有按鈕，每一則都要查得回來。
    # （原本只記得「最後一張卡」，結果申訴那張一按就說「找不到這筆紀錄」。）
    c.execute("""
        CREATE TABLE IF NOT EXISTS guard_links (
            message_id INTEGER PRIMARY KEY,
            action_id  INTEGER NOT NULL,
            kind       TEXT
        )""")
    # 投票：說不準的交給人決定，票數到了才動作
    c.execute("""
        CREATE TABLE IF NOT EXISTS guard_votes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            channel_id  INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            author_id   INTEGER NOT NULL,
            author_name TEXT,
            excerpt     TEXT,
            reason      TEXT,
            status      TEXT NOT NULL,
            staff_message_id INTEGER,
            created_at  REAL NOT NULL,
            closed_at   REAL,
            UNIQUE (message_id)
        )""")
    c.execute("""
        CREATE TABLE IF NOT EXISTS guard_ballots (
            vote_id  INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,
            choice   TEXT NOT NULL,       -- keep / remove
            at       REAL NOT NULL,
            PRIMARY KEY (vote_id, user_id)
        )""")
    return c


# ── 要不要花一次模型 ───────────────────────────────────

#: 看到這些字才送去判斷。放寬一點沒關係 —— 命中只是「多問模型一次」，
#: 漏掉才是真的出事。
_HINTS = (
    "自殺", "自盡", "輕生", "想死", "去死", "不想活", "結束生命", "解脫",
    "自傷", "自殘", "割腕", "劃手", "上吊", "燒炭", "跳樓", "跳軌", "墜樓",
    "吞藥", "overdose", "od ", "安眠藥", "贊安諾", "xanax", "史蒂諾斯",
    "stilnox", "普拿疼", "一排", "幾排", "整版", "整板", "藥板",
    "方法", "怎麼死", "怎麼走", "一起走", "一起死", "約死", "相約",
    "計劃", "計畫", "遺書", "後事", "沒有痛苦", "不會痛",
)

#: 有圖片時，這些字就足以送去看圖（圖是重點，文字可能只有一句）
_IMAGE_HINTS = ("藥", "顆", "排", "吞", "刀", "血", "割", "傷", "痛", "死", "可愛")


def worth_checking(message: discord.Message) -> bool:
    """這則訊息值不值得花一次模型。

    **只是前置過濾，不是判斷。** 寧可多送幾則去看，也不要漏掉 ——
    漏掉的代價是一張藥板照片留在頻道裡。
    """
    text = (message.content or "").lower()
    if any(h in text for h in _HINTS):
        return True
    if message.attachments and any(h in text for h in _IMAGE_HINTS):
        return True
    return False


# ── 判斷 ───────────────────────────────────────────────

@dataclass
class Verdict:
    result: str = OK
    category: str = ""
    reason: str = ""
    confidence: float = 0.0
    to_author: str = ""        # 要跟發文者說的話（模型寫的，口氣要關心）
    rewrite: str = ""          # 怎麼改寫就可以重發
    needs_spoiler: bool = False

    @property
    def violating(self) -> bool:
        return self.result == VIOLATION


async def guard_system(message: discord.Message) -> str:
    """要接在情緒偵測那次呼叫後面的那一段 system prompt。

    **版規判斷不另外打一次模型** —— 它搭情緒偵測的便車（這個專案的慣例：
    同一則訊息只打一次）。所以這裡只負責把「規則 + 這則的脈絡」組好，
    真正的呼叫在 llm_client.detect_emotion 裡一起完成。

    回空字串代表「這則不用判」，那一次呼叫就維持原本的樣子。
    """
    gid = getattr(message.guild, "id", None)
    if gid is None or not guild_config.get(gid, "RULE_GUARD_ENABLED"):
        return ""
    if not worth_checking(message):
        return ""

    rules = guild_config.get(gid, "RULE_GUARD_RULES") or config.RULE_GUARD_RULES
    parts = ["\n\n# 另外還要判一件事：這則貼文符不符合版規\n", rules,
             config.RULE_GUARD_CONTRACT]

    ctx = await recent_context(message)
    if ctx:
        parts.append(f"\n## 前面那幾句對話\n{ctx[:1200]}")
    hist = history_of(gid, message.author.id)
    if hist:
        parts.append(f"\n## 他以前在這裡被處理過的紀錄\n{hist[:400]}")
    mem = await memory_of(message.author.id)
    if mem:
        parts.append(f"\n## 奈奈記得關於他的事（只拿來理解，不能加重判斷）\n{mem[:400]}")
    allowed = allow_examples(gid)
    if allowed:
        parts.append(f"\n## 管理員確認過沒問題的例子（類似的不要擋）\n{allowed[:700]}")
    parts.append(f"\n## 這則有沒有暴雷標記：{'有' if '||' in (message.content or '') else '沒有'}")
    return "\n".join(parts)


async def guard_images(message: discord.Message) -> list[str]:
    """要一起送進那次判斷的圖片。

    圖一定要看 —— 實測的案例是一張藥板照片配一句「想一次多吞幾排嗎」，
    只讀文字的話那句話可以解釋成任何東西。
    """
    if not message.attachments:
        return []
    try:
        import attachments
        got = await attachments.collect_images(message, limit=2)
    except Exception as e:  # noqa: BLE001
        logger.debug("🛡️ 讀圖片失敗（忽略）：%s", e)
        return []
    return [uri for _name, uri in got]


def read_verdict(result: dict | None) -> Verdict | None:
    """從那一次判斷的結果裡把版規那塊挖出來。

    模型沒回 post 這塊（多半是那則根本不用判）就回 None ——
    那代表「什麼都不做」，不是「沒問題」。
    """
    if not isinstance(result, dict):
        return None
    post = result.get("post")
    if not isinstance(post, dict):
        return None

    verdict = str(post.get("result") or OK)
    if verdict not in (OK, VIOLATION, UNSURE):
        verdict = UNSURE
    try:
        confidence = max(0.0, min(float(post.get("confidence", 0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0

    v = Verdict(
        result=verdict,
        category=str(post.get("category") or "")[:40],
        reason=str(post.get("reason") or "")[:400],
        confidence=confidence,
        to_author=str(post.get("to_author") or "")[:600],
        rewrite=str(post.get("rewrite") or "")[:300],
        needs_spoiler=bool(post.get("needs_spoiler")),
    )

    # **信心不夠就不算違規。** 模型說「違規 60%」時刪掉，
    # 等於拿一個剛鼓起勇氣講話的人去賭那 40%。
    floor = float(config.RULE_GUARD_MIN_CONFIDENCE)
    if v.violating and v.confidence < floor:
        logger.info("🛡️ 判違規但信心只有 %.0f%%（要 %.0f%%）→ 轉投票",
                    v.confidence * 100, floor * 100)
        v.result = UNSURE

    # 看不到圖的判斷不能拿來自動刪 —— 少掉的正是最關鍵的證據
    if v.violating and result.get("_downgraded"):
        logger.info("🛡️ 這次沒看到圖（模型帶圖失敗）→ 不自動刪，轉投票")
        v.result = UNSURE
    return v


# ── 能不能動手 ─────────────────────────────────────────

@dataclass
class Allowed:
    ok: bool
    why: str = ""


def _is_staff(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return bool(perms.administrator or perms.manage_guild or perms.manage_messages)


def may_act(message: discord.Message) -> Allowed:
    """奈奈可不可以自己刪這則。**這裡不問模型。**"""
    guild = message.guild
    if guild is None:
        return Allowed(False, "私訊不處理")
    if not guild_config.get(guild.id, "RULE_GUARD_ENABLED"):
        return Allowed(False, "這個伺服器沒有開版規守門")
    if message.author.bot:
        return Allowed(False, "對象是機器人")
    if _is_staff(guild.get_member(message.author.id)):
        return Allowed(False, "發文的是管理員／版主，這種事要人來判斷")
    if message.channel.id in (guild_config.get(guild.id, "TICKET_PROTECTED_CHANNELS") or ()):
        return Allowed(False, "受保護的頻道（公告／規則）")

    me = guild.me
    if me is None or not message.channel.permissions_for(me).manage_messages:
        return Allowed(False, "奈奈沒有「管理訊息」權限")

    # 同一個人短時間內刪太多 → 停手。連環誤判比漏一則嚴重得多。
    since = time.time() - 3600
    with _connect() as c:
        n = c.execute(
            "SELECT COUNT(*) n FROM guard_actions WHERE guild_id=? AND author_id=?"
            " AND verdict=? AND created_at>? AND undone_at IS NULL",
            (guild.id, message.author.id, VIOLATION, since)).fetchone()["n"]
    if n >= int(config.RULE_GUARD_MAX_PER_HOUR):
        return Allowed(False, f"這個人一小時內已經處理 {n} 則了，先交給人看")
    return Allowed(True)


# ── 紀錄 ───────────────────────────────────────────────

def log_action(*, guild_id: int, message: discord.Message, verdict: Verdict,
               payload: dict | None = None) -> int:
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO guard_actions (guild_id,channel_id,message_id,author_id,"
            "author_name,verdict,category,reason,confidence,payload,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, message.channel.id, message.id, message.author.id,
             message.author.display_name, verdict.result, verdict.category,
             verdict.reason, verdict.confidence,
             json.dumps(payload, ensure_ascii=False) if payload else None,
             time.time()))
        return int(cur.lastrowid)


def link_message(action_id: int, message_id: int, kind: str = "card") -> None:
    """把一則「上面有按鈕的訊息」綁到這筆處置。

    通知、第一張卡、申訴後補的那張卡 —— 全部都綁，哪一則上的按鈕都要能用。
    """
    with _connect() as c:
        c.execute("INSERT INTO guard_links (message_id,action_id,kind)"
                  " VALUES (?,?,?) ON CONFLICT(message_id) DO UPDATE SET"
                  " action_id=excluded.action_id, kind=excluded.kind",
                  (message_id, action_id, kind))
        if kind == "notice":
            c.execute("UPDATE guard_actions SET notice_message_id=? WHERE id=?",
                      (message_id, action_id))
        elif kind == "card":
            c.execute("UPDATE guard_actions SET staff_message_id=? WHERE id=?",
                      (message_id, action_id))


def action_by_message(message_id: int) -> dict | None:
    """從「按鈕所在的那則訊息」反查是哪一筆。"""
    with _connect() as c:
        link = c.execute("SELECT action_id FROM guard_links WHERE message_id=?",
                         (message_id,)).fetchone()
        if link is not None:
            r = c.execute("SELECT * FROM guard_actions WHERE id=?",
                          (link["action_id"],)).fetchone()
            return dict(r) if r else None
        # 舊資料沒有 links 表那一列，退回原本的兩個欄位
        r = c.execute("SELECT * FROM guard_actions WHERE staff_message_id=?"
                      " OR notice_message_id=?",
                      (message_id, message_id)).fetchone()
    return dict(r) if r else None


def set_staff_message(action_id: int, message_id: int) -> None:
    link_message(action_id, message_id, "card")


def set_notice_message(action_id: int, message_id: int) -> None:
    link_message(action_id, message_id, "notice")


def linked_messages(action_id: int) -> list[int]:
    with _connect() as c:
        rows = c.execute("SELECT message_id FROM guard_links WHERE action_id=?",
                         (action_id,)).fetchall()
    return [r["message_id"] for r in rows]


def mark_undone(action_id: int, staff_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE guard_actions SET undone_at=?, undone_by=? WHERE id=?",
                  (time.time(), staff_id, action_id))


def backup_of(action_id: int) -> dict | None:
    with _connect() as c:
        r = c.execute("SELECT payload, undone_at FROM guard_actions WHERE id=?",
                      (action_id,)).fetchone()
    if r is None or r["undone_at"] or not r["payload"]:
        return None
    try:
        return json.loads(r["payload"])
    except json.JSONDecodeError:
        return None


# ── 上下文與記憶 ───────────────────────────────────────

async def recent_context(message: discord.Message, limit: int = 8) -> str:
    """這則貼文**前面**那幾句話。

    同一句話接在不同脈絡後面意思完全不同：

        A：我撐不下去了
        B：我也想一起走        ← 這是在邀約

        A：聊聊你們怎麼撐過來的
        B：我也想一起走出來     ← 這是在求助

    只看那一則的話，兩個 B 長得幾乎一樣。所以判斷一定要帶前後文。
    被回覆的那一則也要帶（他可能在回十則以前的東西）。
    """
    lines: list[str] = []

    ref = message.reference
    quoted = getattr(ref, "resolved", None) if ref is not None else None
    if quoted is not None and getattr(quoted, "content", None):
        who = getattr(getattr(quoted, "author", None), "display_name", "？")
        lines.append(f"（他回覆的那則）{who}：{quoted.content[:200]}")

    try:
        async for m in message.channel.history(limit=limit + 1, before=message):
            if m.id == message.id or m.author.bot:
                continue
            body = (m.content or "").replace("\n", " ").strip()
            if not body and m.attachments:
                body = "（只有圖片）"
            if body:
                lines.append(f"{m.author.display_name}：{body[:150]}")
            if len(lines) >= limit:
                break
    except (discord.HTTPException, AttributeError) as e:  # noqa: BLE001
        logger.debug("🛡️ 撈前後文失敗（忽略）：%s", e)

    lines.reverse()      # 舊的在前，讀起來才是一段對話
    return "\n".join(lines)


def history_of(guild_id: int, author_id: int, limit: int = 3) -> str:
    """這個人之前在這裡發生過什麼（守門的紀錄）。

    為什麼要帶：**同一句話，第一次和第五次的意義不一樣。**
    第一次多半是沒看過版規；一直重貼就是明知故犯 —— 那是人要知道的事。
    反過來也成立：他上次被判「只是在求助」，這次就更不該草率刪他的貼文。
    """
    with _connect() as c:
        rows = c.execute(
            "SELECT verdict, category, reason, created_at, undone_at"
            " FROM guard_actions WHERE guild_id=? AND author_id=?"
            " ORDER BY id DESC LIMIT ?", (guild_id, author_id, limit)).fetchall()
    if not rows:
        return ""
    out = []
    for r in rows:
        when = time.strftime("%m/%d", time.localtime(r["created_at"]))
        label = {VIOLATION: "被移除", UNSURE: "交付投票", OK: "判定沒問題"}.get(
            r["verdict"], r["verdict"])
        if r["undone_at"]:
            label += "（後來還原了，代表當時判錯）"
        out.append(f"{when} {label}：{(r['reason'] or '')[:80]}")
    return "\n".join(out)


async def memory_of(user_id: int) -> str:
    """奈奈長期記得的、關於這個人的事。

    **只拿來理解，不拿來定罪。** 這裡的用途是避免把一個長期在求助的人
    當成在傳播 —— 而不是因為他以前狀況不好就對他更嚴格。
    prompt 裡有明講這一點。
    """
    if not config.RULE_GUARD_USE_MEMORY:
        return ""
    try:
        import memory
        items = await memory.list_memories(user_id)
    except Exception as e:  # noqa: BLE001
        logger.debug("🛡️ 讀記憶失敗（忽略）：%s", e)
        return ""
    if not items:
        return ""
    texts = []
    for it in items[:5]:
        t = getattr(it, "content", None) or (
            it.get("content") if isinstance(it, dict) else None)
        if t:
            texts.append(str(t)[:120])
    return "\n".join(f"• {t}" for t in texts)


# ── 把訊息完整留下來（含圖片本體）─────────────────────

_MEDIA_DIR = Path(__file__).parent / "guard_media"


async def capture(message: discord.Message, action_id: int) -> dict:
    """刪之前把整則訊息留下來，**包含圖片的檔案本體**。

    只存網址是不夠的：Discord 的附件網址在訊息被刪之後就失效了 ——
    那等於「可以還原」是假的，而被誤刪的人最在意的往往就是那張圖。
    所以這裡真的把檔案抓下來放著，還原時重新上傳。

    抓不到就只留網址，並在通知裡誠實講明 —— 不要讓人以為什麼都救得回來。
    """
    saved: list[str] = []
    folder = _MEDIA_DIR / str(action_id)
    cap = int(config.RULE_GUARD_MEDIA_MB) * 1024 * 1024
    for att in message.attachments[:config.RULE_GUARD_MEDIA_FILES]:
        if att.size > cap:
            continue
        try:
            raw = await att.read()
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / att.filename[:80]
            path.write_bytes(raw)
            saved.append(str(path))
        except Exception as e:  # noqa: BLE001
            logger.info("🛡️ 存不下附件 %s（還原時會少這個）：%s", att.filename, e)

    return {
        "message_id": message.id,
        "channel_id": message.channel.id,
        "author_id": message.author.id,
        "author_name": message.author.display_name,
        "content": message.content or "",
        "attachments": [a.url for a in message.attachments],
        "attachment_names": [a.filename for a in message.attachments],
        "saved_files": saved,
        "sent_at": message.created_at.isoformat(),
        "jump_url": message.jump_url,
    }


def media_of(payload: dict) -> list[str]:
    return [p for p in (payload.get("saved_files") or []) if Path(p).exists()]


def drop_media(payload: dict | None) -> None:
    """還原完或確定不需要了就把檔案刪掉 —— 這些是別人的東西，不該留著。"""
    for p in media_of(payload or {}):
        with contextlib.suppress(OSError):
            Path(p).unlink()
    folder = {Path(p).parent for p in (payload or {}).get("saved_files") or []}
    for f in folder:
        with contextlib.suppress(OSError):
            f.rmdir()


# ── 學起來：被還原的就不要再擋 ─────────────────────────

def learn_allow(guild_id: int, excerpt: str, reason: str) -> None:
    """這則被還原了 → 記下來，以後類似的不要再擋。

    **這是這個系統唯一會變寬的地方，所以要留痕。** 誤刪一次就該學會一次，
    不然同一個人會被同一條規則反覆攔下來 —— 那比第一次誤刪更傷人。
    """
    with _connect() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS guard_allow (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id   INTEGER NOT NULL,
                excerpt    TEXT NOT NULL,
                reason     TEXT,
                created_at REAL NOT NULL
            )""")
        c.execute("INSERT INTO guard_allow (guild_id,excerpt,reason,created_at)"
                  " VALUES (?,?,?,?)",
                  (guild_id, (excerpt or "")[:400], (reason or "")[:300], time.time()))
    logger.info("🛡️ 學到一條例外 │ %s", (excerpt or "")[:60])


def allow_examples(guild_id: int, limit: int = 8) -> str:
    """之前被判錯、後來還原的例子 —— 判斷時一起給模型看。"""
    try:
        with _connect() as c:
            rows = c.execute(
                "SELECT excerpt, reason FROM guard_allow WHERE guild_id=?"
                " ORDER BY id DESC LIMIT ?", (guild_id, limit)).fetchall()
    except sqlite3.Error:
        return ""
    if not rows:
        return ""
    return "\n".join(
        f"• 「{r['excerpt'][:120]}」" + (f"（{r['reason'][:60]}）" if r["reason"] else "")
        for r in rows)


# ── 處置：刪除 → 頻道留言 → 私訊 → 管理員 ───────────────

async def take_down(bot: discord.Client, message: discord.Message,
                    verdict: Verdict) -> tuple[int | None, dict | None]:
    """備份 → 刪除。回傳 (紀錄編號, 備份內容)。

    **順序不能反。** 先刪再備份的話，中間出錯就什麼都救不回來；
    而這裡救不回來的東西包含他貼的圖。
    """
    payload = None
    action_id = log_action(guild_id=message.guild.id, message=message,
                           verdict=verdict)
    try:
        payload = await capture(message, action_id)
        with _connect() as c:
            c.execute("UPDATE guard_actions SET payload=? WHERE id=?",
                      (json.dumps(payload, ensure_ascii=False), action_id))
        await message.delete()
    except discord.HTTPException as e:
        logger.warning("🛡️ 刪不掉（%s）：%s", message.id, e)
        return action_id, payload
    logger.info("🛡️ 移除貼文 │ %s（%d）│ %s │ 信心 %.0f%% │ %s",
                message.author.display_name, message.author.id,
                verdict.category, verdict.confidence * 100, verdict.reason[:60])
    return action_id, payload


def notice_text(verdict: Verdict, author_id: int) -> str:
    """留在頻道裡的那則。

    為什麼不能安靜地刪掉：
      • 剛剛看到那則貼文的人會以為自己看錯了，或以為社群默許這種內容
      • 發文者本人會覺得被偷偷處理掉 —— 那比公開講一句更難受
    但也**不能把他寫了什麼再貼一次**，那等於幫忙傳播。所以只說類型。
    """
    return (f"<@{author_id}> 我把你剛剛那則收起來了 🌸\n"
            f"-# 不是因為你講的事情不重要 —— 是那則的**{verdict.category or '內容'}**"
            f"可能會影響到這裡其他正在撐著的人。\n"
            f"-# 我私訊跟你說了怎麼改寫就可以重發。覺得我弄錯了，按下面告訴我。")


def dm_text(verdict: Verdict, guild_name: str) -> str:
    """私訊給發文者的話。模型寫的那段放前面，程式只補上固定的尾巴。

    **不用「違規」「警告」這些詞**（prompt 裡也交代過）——
    他可能正在狀況裡，一句冷冰冰的通知就是把他推開。
    """
    body = verdict.to_author.strip() or (
        "我把你剛剛在群裡那則收起來了。不是因為你講的事情不重要 ——"
        "是那樣的寫法可能會影響到其他正在撐著的人。")
    lines = [body]
    if verdict.rewrite:
        lines.append(f"\n**這樣寫就可以重發**：{verdict.rewrite}")
    lines.append(
        "\n-# 如果你覺得我弄錯了，按下面跟我說，我會請管理員再看一次，"
        "**說得有道理就會把你的貼文放回去**。")
    lines.append(
        f"-# 真的撐不住的時候：安心專線 **1925**、生命線 **1995**。"
        f"我也在這裡，想講隨時找我 💛")
    return "\n".join(lines)


# ── 申訴 → 還原 ────────────────────────────────────────

def appeal_of(action_id: int) -> dict | None:
    with _connect() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS guard_appeals (
                action_id  INTEGER PRIMARY KEY,
                user_id    INTEGER NOT NULL,
                reason     TEXT NOT NULL,
                outcome    TEXT,
                decided_by INTEGER,
                created_at REAL NOT NULL
            )""")
        r = c.execute("SELECT * FROM guard_appeals WHERE action_id=?",
                      (action_id,)).fetchone()
    return dict(r) if r else None


def open_appeal(action_id: int, user_id: int, reason: str) -> None:
    appeal_of(action_id)          # 確保表存在
    with _connect() as c:
        c.execute("INSERT INTO guard_appeals (action_id,user_id,reason,created_at)"
                  " VALUES (?,?,?,?) ON CONFLICT(action_id) DO UPDATE SET"
                  " reason=excluded.reason, created_at=excluded.created_at",
                  (action_id, user_id, reason[:800], time.time()))
    logger.info("🛡️ 收到還原申訴 │ 紀錄 #%d │ %d", action_id, user_id)


def decide_appeal(action_id: int, outcome: str, by: int) -> None:
    with _connect() as c:
        c.execute("UPDATE guard_appeals SET outcome=?, decided_by=? WHERE action_id=?",
                  (outcome, by, action_id))


def action_row(action_id: int) -> dict | None:
    with _connect() as c:
        r = c.execute("SELECT * FROM guard_actions WHERE id=?", (action_id,)).fetchone()
    return dict(r) if r else None


async def restore(bot: discord.Client, action_id: int, by: int, *,
                  learn: bool = True) -> str:
    """把被移除的貼文放回原頻道（**含圖片**），並學起來不要再擋類似的。

    回去的不是原本那則（刪掉就是刪掉了），而是奈奈代貼的一份副本，
    上面寫清楚原作者是誰、為什麼回來了 —— 不然旁人會以為那是奈奈自己說的。
    """
    row = action_row(action_id)
    if row is None:
        return "找不到那筆紀錄。"
    if row["undone_at"]:
        return "那則已經放回去了。"
    try:
        payload = json.loads(row["payload"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    if not payload:
        return "那則沒有備份，放不回去了 🥲"

    channel = bot.get_channel(payload.get("channel_id") or 0)
    if channel is None:
        return "找不到原本那個頻道。"

    files, missing = [], []
    for path in payload.get("saved_files") or []:
        p = Path(path)
        if p.exists():
            with contextlib.suppress(OSError):
                files.append(discord.File(str(p), filename=p.name))
        else:
            missing.append(p.name)
    missing += [n for n in (payload.get("attachment_names") or [])
                if n not in [f.filename for f in files] and n not in missing]

    head = (f"↩ 這則是我先前收起來的，看過之後確認沒問題，放回來 🌸\n"
            f"-# 原本是 <@{payload.get('author_id')}> 在 "
            f"<t:{int(time.time())}:R> 之前發的。")
    body = payload.get("content") or "（原本只有附件）"
    note = (f"\n-# 有 {len(missing)} 個附件救不回來了（訊息一刪網址就失效）："
            f"{'、'.join(missing[:3])}" if missing else "")
    try:
        await channel.send(f"{head}\n\n{body[:1500]}{note}", files=files or None)
    except discord.HTTPException as e:
        return f"放不回去：{str(e)[:80]}"

    mark_undone(action_id, by)
    if learn:
        learn_allow(row["guild_id"], payload.get("content") or "",
                    f"管理員還原（原判：{row['category'] or row['reason'] or ''}）")
    drop_media(payload)
    logger.info("🛡️ 已還原 #%d（由 %d）│ 學起來不再擋類似的", action_id, by)
    return "已經放回原頻道了" + ("，但有附件救不回來。" if missing else "。")


# ── 按鈕 ───────────────────────────────────────────────

class NoticeView(discord.ui.View):
    """留在頻道那則底下的按鈕。**持久化**（他可能隔天才來看）。

    只有**發文者本人**按得動：這是他的貼文，別人沒有立場替他申訴，
    更不該由路人把內容弄回來。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="↩ 我覺得弄錯了", style=discord.ButtonStyle.secondary,
                       custom_id="guard:appeal")
    async def appeal(self, _b: discord.ui.Button,
                     interaction: discord.Interaction) -> None:
        row = action_by_message(interaction.message.id)
        if row is None:
            await interaction.response.send_message(
                "找不到這筆紀錄 🥲", ephemeral=True)
            return
        if interaction.user.id != row["author_id"]:
            await interaction.response.send_message(
                "這是別人的貼文喔 🌸\n"
                "-# 你覺得這則不該被收起來的話，直接跟管理員說。", ephemeral=True)
            return
        if row["undone_at"]:
            await interaction.response.send_message(
                "那則已經放回去了 🌸", ephemeral=True)
            return
        got = appeal_of(row["id"])
        if got and not got.get("outcome"):
            await interaction.response.send_message(
                "你的說明我收到了，管理員還在看 ⏳", ephemeral=True)
            return
        if _on_appeal is None:
            await interaction.response.send_message("功能還沒接好。", ephemeral=True)
            return
        await _on_appeal(interaction, row["id"])


#: 申訴按下去要做的事（開一個說明的框），由 main 掛上
_on_appeal = None
#: 管理員按了還原／維持要做的事
_on_staff = None


def on_appeal(callback) -> None:
    global _on_appeal
    _on_appeal = callback


def on_staff(callback) -> None:
    global _on_staff
    _on_staff = callback


class StaffView(discord.ui.View):
    """管理頻道那張卡的按鈕。持久化。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _guard(self, interaction: discord.Interaction) -> dict | None:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.manage_messages or perms.manage_guild)):
            await interaction.response.send_message("這個要管理員才能按 🌸",
                                                    ephemeral=True)
            return None
        row = action_by_message(interaction.message.id)
        if row is None:
            await interaction.response.send_message("找不到這筆紀錄。", ephemeral=True)
            return None
        return row

    @discord.ui.button(label="↩ 放回去", style=discord.ButtonStyle.success,
                       custom_id="guard:restore")
    async def restore_btn(self, _b: discord.ui.Button,
                          interaction: discord.Interaction) -> None:
        row = await self._guard(interaction)
        if row is None:
            return
        await interaction.response.defer()
        msg = await restore(interaction.client, row["id"], interaction.user.id)
        if _on_staff is not None:
            await _on_staff(interaction, row["id"], "restored", msg)

    @discord.ui.button(label="維持移除", style=discord.ButtonStyle.secondary,
                       custom_id="guard:keep")
    async def keep_btn(self, _b: discord.ui.Button,
                       interaction: discord.Interaction) -> None:
        row = await self._guard(interaction)
        if row is None:
            return
        decide_appeal(row["id"], "kept", interaction.user.id)
        await interaction.response.defer()
        if _on_staff is not None:
            await _on_staff(interaction, row["id"], "kept", "維持移除")


def staff_embed(row: dict, verdict: Verdict | None = None) -> discord.Embed:
    """管理頻道看到的卡片。"""
    try:
        payload = json.loads(row.get("payload") or "{}")
    except json.JSONDecodeError:
        payload = {}

    done = bool(row.get("undone_at"))
    embed = discord.Embed(
        title="🛡️ 已移除一則貼文" if not done else "🛡️ 已放回原頻道",
        description=(row.get("reason") or "")[:600],
        color=0x57F287 if done else 0xE74C3C)
    embed.add_field(name="發文者", value=f"<@{row['author_id']}>", inline=True)
    embed.add_field(name="類型", value=row.get("category") or "—", inline=True)
    embed.add_field(name="信心", value=f"{(row.get('confidence') or 0):.0%}",
                    inline=True)
    embed.add_field(name="原文（備份）",
                    value=(payload.get("content") or "（只有附件）")[:900],
                    inline=False)
    names = payload.get("attachment_names") or []
    if names:
        kept = len(media_of(payload))
        embed.add_field(
            name="附件",
            value=f"{'、'.join(names[:3])}\n-# 檔案留著 {kept}/{len(names)} 個，"
                  f"放回去時會一起重貼",
            inline=False)

    got = appeal_of(row["id"])
    if got:
        embed.add_field(
            name="⚖️ 他說我弄錯了",
            value=(got.get("reason") or "")[:600] +
                  ("\n-# 已處理" if got.get("outcome") else ""),
            inline=False)
    embed.set_footer(text="放回去會連圖片一起重貼，而且我會學起來不再擋類似的")
    return embed


# ── 說不準 → 投票 ─────────────────────────────────────

def open_vote(*, guild_id: int, message: discord.Message, verdict: Verdict) -> int:
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO guard_votes (guild_id,channel_id,message_id,author_id,"
            "author_name,excerpt,reason,status,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO NOTHING",
            (guild_id, message.channel.id, message.id, message.author.id,
             message.author.display_name, (message.content or "")[:500],
             verdict.reason, VOTING, time.time()))
        if cur.lastrowid:
            return int(cur.lastrowid)
        row = c.execute("SELECT id FROM guard_votes WHERE message_id=?",
                        (message.id,)).fetchone()
        return int(row["id"]) if row else 0


def vote_by_message(staff_message_id: int) -> dict | None:
    with _connect() as c:
        r = c.execute("SELECT * FROM guard_votes WHERE staff_message_id=?",
                      (staff_message_id,)).fetchone()
    return dict(r) if r else None


def set_vote_message(vote_id: int, message_id: int) -> None:
    with _connect() as c:
        c.execute("UPDATE guard_votes SET staff_message_id=? WHERE id=?",
                  (message_id, vote_id))


def cast(vote_id: int, user_id: int, choice: str) -> dict:
    """投一票（可以改）。回傳目前的票數。"""
    with _connect() as c:
        c.execute("INSERT INTO guard_ballots (vote_id,user_id,choice,at)"
                  " VALUES (?,?,?,?) ON CONFLICT(vote_id,user_id) DO UPDATE SET"
                  " choice=excluded.choice, at=excluded.at",
                  (vote_id, user_id, choice, time.time()))
        rows = c.execute("SELECT choice, COUNT(*) n FROM guard_ballots"
                         " WHERE vote_id=? GROUP BY choice", (vote_id,)).fetchall()
    return {r["choice"]: r["n"] for r in rows}


def tally(vote_id: int) -> dict:
    with _connect() as c:
        rows = c.execute("SELECT choice, COUNT(*) n FROM guard_ballots"
                         " WHERE vote_id=? GROUP BY choice", (vote_id,)).fetchall()
    return {r["choice"]: r["n"] for r in rows}


def close_vote(vote_id: int, status: str) -> None:
    with _connect() as c:
        c.execute("UPDATE guard_votes SET status=?, closed_at=? WHERE id=?",
                  (status, time.time(), vote_id))


def stale_votes(hours: float | None = None) -> list[dict]:
    """投很久沒人理的。**逾時一律當作保留** —— 沒有人說該刪就不刪。"""
    hours = config.RULE_GUARD_VOTE_HOURS if hours is None else hours
    cutoff = time.time() - max(hours, 0) * 3600
    with _connect() as c:
        rows = c.execute("SELECT * FROM guard_votes WHERE status=? AND created_at<?",
                         (VOTING, cutoff)).fetchall()
    return [dict(r) for r in rows]


def vote_embed(row: dict) -> discord.Embed:
    counts = tally(row["id"])
    need = int(config.RULE_GUARD_VOTES_NEEDED)
    status = {KEPT: "✅ 決定保留", REMOVED: "🗑️ 決定移除"}.get(row["status"], "🗳️ 投票中")
    embed = discord.Embed(
        title="🛡️ 這則我判不準，請你們決定",
        description=(row.get("reason") or "")[:600],
        color=0x57F287 if row["status"] == KEPT else
              (0xE74C3C if row["status"] == REMOVED else 0xF0B232))
    embed.add_field(name="發文者", value=f"<@{row['author_id']}>", inline=True)
    embed.add_field(name="狀態", value=status, inline=True)
    embed.add_field(name="票數",
                    value=f"保留 {counts.get('keep', 0)}　移除 {counts.get('remove', 0)}"
                          f"　（{need} 票成案）", inline=True)
    embed.add_field(name="原文", value=(row.get("excerpt") or "（只有附件）")[:900],
                    inline=False)
    embed.add_field(
        name="訊息還在原地",
        value=f"[跳到那則](https://discord.com/channels/{row['guild_id']}/"
              f"{row['channel_id']}/{row['message_id']})　"
              f"—— 投票期間我不會動它。",
        inline=False)
    embed.set_footer(text=f"{int(config.RULE_GUARD_VOTE_HOURS)} 小時沒人投就當作保留")
    return embed


class VoteView(discord.ui.View):
    """投票按鈕。持久化。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _vote(self, interaction: discord.Interaction, choice: str) -> None:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.manage_messages or perms.manage_guild)):
            await interaction.response.send_message("這個要管理員才能投 🌸",
                                                    ephemeral=True)
            return
        row = vote_by_message(interaction.message.id)
        if row is None:
            await interaction.response.send_message("找不到這張投票。", ephemeral=True)
            return
        if row["status"] != VOTING:
            await interaction.response.send_message("這張已經結束了。", ephemeral=True)
            return
        counts = cast(row["id"], interaction.user.id, choice)
        await interaction.response.defer()
        if _on_vote is not None:
            await _on_vote(interaction, row, counts)

    @discord.ui.button(label="留著", style=discord.ButtonStyle.success,
                       emoji="✅", custom_id="guard:vote:keep")
    async def keep(self, _b, interaction: discord.Interaction):
        await self._vote(interaction, "keep")

    @discord.ui.button(label="移除", style=discord.ButtonStyle.danger,
                       emoji="🗑️", custom_id="guard:vote:remove")
    async def remove(self, _b, interaction: discord.Interaction):
        await self._vote(interaction, "remove")


#: 有人投票之後要做的事，由 main 掛上
_on_vote = None


def on_vote(callback) -> None:
    global _on_vote
    _on_vote = callback
