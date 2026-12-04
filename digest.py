"""每日／每週匯報 📰

一天結束的時候，奈奈回頭看一遍今天大家聊了什麼，整理成一則短短的匯報貼到
指定頻道。週報同理，只是窗口拉成七天。

    「今天大家在聊期末、有人揪了週末的電影，還有阿明的生日 🎂」

## 這功能最容易做壞的地方

她是情緒支持機器人。頻道裡有人說「我最近真的撐不下去」，隔天被總結成一條
公告貼在大廳 —— 那不是匯報，那是把人的難過端出去給所有人看。**出賣一次信任，
之後沒有人敢在這裡講真話。**

所以紅線寫死在程式裡，不寫在提示詞裡：

  1. **只讀公開頻道。** 私訊、私人聊天室（`/room`）、討論串、客服單、
     管理頻道、NSFW 頻道 —— 一個都不讀。她讀得到不代表可以拿來匯報。
  2. **難過的內容在送進模型之前就整則丟掉**（`sensitive()`）。
     模型根本看不到，自然不可能寫進去。這比叫它「不要提」可靠得多。
  3. **不引用原句。** 匯報講的是「聊了什麼」，不是「誰說了什麼」。
     輸出會跟來源逐字比對，抓到照抄就把那一條拿掉（`quotes_source()`）。
  4. **不點名誰心情不好、不講處置。** 警告、舉發、刪文是 moderation 的事，
     匯報裡一個字都不提。
  5. **沒設頻道就等於沒開。** 不猜她應該貼到哪裡。

## 其他幾個決定

**不自己存一份訊息。** Discord 已經存了，到時候再讀回來就好。多存一份就多一個
會外洩的地方，而且使用者刪掉的訊息我們這邊還留著 —— 他刪了就是不想留。

**沒事就不要發。** 訊息太少、或模型說今天沒什麼好講的 → 安靜。
每天準時貼一則「今天大家都很安靜」的機器人，三天後就會被靜音。

**漏掉的不補。** 她離線一整天，隔天早上不會補發昨天的匯報 ——
那則匯報的讀者是「昨天在線上的人」，今天早上貼出來只是洗頻。
（跟 reminders.py 的重複提醒同一個道理。）
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import discord

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.digest")

_DB_PATH = Path(__file__).parent / "nana_digest.db"

DAILY = "daily"
WEEKLY = "weekly"
_WEEKDAY = "一二三四五六日"


def weekday_name(wd: int | None) -> str:
    """6 → 「星期日」；-1 或看不懂 → 「不發」。"""
    try:
        wd = int(wd)
    except (TypeError, ValueError):
        return "不發"
    return f"星期{_WEEKDAY[wd]}" if 0 <= wd <= 6 else "不發"


# ── 發過了沒 ────────────────────────────────────────────
# 只存一件事：某個伺服器的某種匯報，最後一次是哪一天發的。
# 掉了最多就是多發一則，所以用最小的表，不跟使用者資料混在一起。

def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(_DB_PATH, timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS sent ("
              "guild_id INTEGER NOT NULL, kind TEXT NOT NULL, "
              "day TEXT NOT NULL, at REAL, "
              "PRIMARY KEY (guild_id, kind))")
    return c


def last_sent(guild_id: int, kind: str) -> str | None:
    """最後一次發這種匯報是哪一天（YYYY-MM-DD）。"""
    try:
        with _connect() as c:
            row = c.execute("SELECT day FROM sent WHERE guild_id=? AND kind=?",
                            (guild_id, kind)).fetchone()
        return row[0] if row else None
    except sqlite3.Error as e:
        logger.warning("讀匯報紀錄失敗：%s", e)
        return None


def mark_sent(guild_id: int, kind: str, day: str) -> None:
    try:
        with _connect() as c:
            c.execute("INSERT INTO sent (guild_id,kind,day,at) VALUES (?,?,?,?) "
                      "ON CONFLICT(guild_id,kind) DO UPDATE SET "
                      "day=excluded.day, at=excluded.at",
                      (guild_id, kind, day, time.time()))
    except sqlite3.Error as e:
        logger.warning("寫匯報紀錄失敗：%s", e)


# ── 排程 ────────────────────────────────────────────────

def parse_time(raw: str | None) -> tuple[int, int] | None:
    """「22:00」→ (22, 0)。看不懂就 None（當成沒設定，不要猜）。"""
    if not raw:
        return None
    m = re.fullmatch(r"\s*(\d{1,2})\s*[:：.點]\s*(\d{1,2})?\s*", str(raw))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return (h, mi) if 0 <= h <= 23 and 0 <= mi <= 59 else None


def due(now: datetime, hhmm: tuple[int, int], last_day: str | None, *,
        weekday: int | None = None) -> bool:
    """現在該發了嗎。

    刻意**不補發**：過了 DIGEST_LATE_GRACE_MIN 就當這次沒發成，直接等明天。
    半夜三點補一則「今天大家聊了什麼」沒有任何人需要。
    """
    if weekday is not None and now.weekday() != weekday:
        return False
    today = now.date().isoformat()
    if last_day == today:
        return False
    target = now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    if now < target:
        return False
    late = (now - target).total_seconds() / 60
    return late <= config.DIGEST_LATE_GRACE_MIN


def enabled(guild_id: int | None) -> bool:
    if guild_id is None or not config.DIGEST_ENABLED:
        return False
    if not guild_config.get(guild_id, "DIGEST_ENABLED"):
        return False
    # 沒設頻道 = 沒開。不猜她應該貼到哪裡。
    return bool(guild_config.get(guild_id, "DIGEST_CHANNEL_ID"))


# ── 哪些內容不能進匯報 ──────────────────────────────────

def sensitive(text: str) -> bool:
    """這句話要不要在送進模型**之前**就整則丟掉。

    **這是這個模組最重要的一個函式。** 寧可誤殺也不要漏 ——
    少總結一件事沒有人會發現，把一個人的難過貼到大廳是沒辦法收回的。
    """
    low = (text or "").lower()
    return any(h in low for h in config.DIGEST_SKIP_HINTS)


def _public(ch: discord.TextChannel, me: discord.Member) -> bool:
    """@everyone 看得到、而且她讀得到歷史。

    權限只讀不夠 —— 一個只有管理員進得去的頻道她也「讀得到」，
    但那裡面的內容不該出現在大家看得到的匯報裡。
    """
    try:
        if ch.is_nsfw():
            return False
        default = ch.overwrites_for(ch.guild.default_role)
        if default.view_channel is False:
            return False
        perms = ch.permissions_for(me)
        return bool(perms.view_channel and perms.read_message_history)
    except Exception:  # noqa: BLE001
        return False


def _excluded_ids(guild: discord.Guild) -> set[int]:
    """明確不讀的頻道：管理用的、她自己貼匯報的那個、私人聊天室。"""
    g = guild.id
    ids = {guild_config.get(g, k) for k in (
        "DIGEST_CHANNEL_ID", "ALERT_CHANNEL_ID", "REVIEW_CHANNEL_ID",
        "TICKET_STAFF_CHANNEL_ID", "RULE_VOTE_CHANNEL_ID", "MOD_CHANNEL_ID",
        "FOCUS_REVIEW_CHANNEL_ID")}
    ids.update(config.PRIVATE_ROOMS)
    ids.discard(None)
    return {int(i) for i in ids if i}


def source_channels(guild: discord.Guild) -> list[discord.TextChannel]:
    """要讀哪幾個頻道。

    管理員指定了就用指定的（仍然逐一檢查公開性 —— 指定了也不能破紅線）；
    沒指定就挑她讀得到的公開頻道裡**最近有人講話的前幾個**。

    用 last_message_id 排序是刻意的：那是快取裡現成的欄位，
    排序不用打任何一次 API，但結果幾乎就是「哪裡最熱鬧」。
    """
    me = guild.me
    if me is None:
        return []
    skip = _excluded_ids(guild)
    picked = guild_config.get(guild.id, "DIGEST_SOURCE_CHANNELS") or []
    pool = [c for c in guild.text_channels
            if c.id not in skip and _public(c, me)]
    if picked:
        want = {int(c) for c in picked}
        pool = [c for c in pool if c.id in want]
    pool.sort(key=lambda c: c.last_message_id or 0, reverse=True)
    return pool[:config.DIGEST_MAX_CHANNELS]


# ── 把今天發生的事撈回來 ────────────────────────────────

@dataclass
class Line:
    channel: str
    who: str
    text: str


@dataclass
class Collected:
    lines: list[Line] = field(default_factory=list)
    channels: int = 0
    people: set[str] = field(default_factory=set)
    skipped: int = 0        # 被 sensitive() 擋下來的數量（只進 log）

    def __len__(self) -> int:
        return len(self.lines)


_MENTION = re.compile(r"<@!?\d+>|<@&\d+>|<#\d+>")
_URL = re.compile(r"https?://\S+")
_EMOJI = re.compile(r"<a?:\w+:\d+>")


def clean(text: str) -> str:
    """把 Discord 的標記換成人看得懂的字，順便拔掉網址。

    網址拔掉是因為匯報不需要它，留著只會佔掉模型的額度；
    `@某人` 換成「某人」是為了讓模型讀得順，也避免匯報貼出去時真的 tag 到人。
    """
    t = _EMOJI.sub("", text or "")
    t = _URL.sub("（連結）", t)
    t = _MENTION.sub("某人", t)
    return " ".join(t.split())


async def collect(guild: discord.Guild, since: datetime, *,
                  per_channel: int) -> Collected:
    """把 since 之後的公開對話撈回來（已經濾過敏感內容）。"""
    out = Collected()
    for ch in source_channels(guild):
        got: list[Line] = []
        try:
            async for m in ch.history(after=since, limit=per_channel,
                                      oldest_first=True):
                if m.author.bot:
                    continue
                text = clean(m.content)
                if len(text) < config.DIGEST_MIN_LINE_CHARS:
                    continue
                if text.startswith(("!", "/", "？", "?")) and len(text) < 12:
                    continue
                if sensitive(text):
                    out.skipped += 1
                    continue
                who = m.author.display_name
                got.append(Line(ch.name, who, text[:config.DIGEST_LINE_MAX_CHARS]))
                out.people.add(who)
        except discord.Forbidden:
            continue
        except Exception as e:  # noqa: BLE001
            logger.warning("📰 讀 #%s 的歷史失敗（跳過）：%s", ch.name, e)
            continue
        if got:
            out.channels += 1
            out.lines.extend(got)
    if out.skipped:
        logger.info("📰 %s：濾掉 %d 則不適合進匯報的訊息", guild.name, out.skipped)
    return out


def transcript(got: Collected) -> str:
    """組成要給模型看的那一段。超過上限就從**最舊的**開始砍。

    砍舊的不砍新的，是因為匯報的讀者比較在意後來發生的事；
    而且一天裡的好消息（「我上榜了」）多半出現在他有空講話的晚上。
    """
    chunks: list[str] = []
    last_ch = ""
    for ln in got.lines:
        if ln.channel != last_ch:
            chunks.append(f"\n【#{ln.channel}】")
            last_ch = ln.channel
        chunks.append(f"[{ln.who}] {ln.text}")
    text = "\n".join(chunks).strip()
    if len(text) > config.DIGEST_MAX_CHARS:
        text = "（前面還有，這裡只放後半段）\n" + text[-config.DIGEST_MAX_CHARS:]
    return text


# ── 寫那則匯報（整個流程唯一一次模型呼叫）──────────────

@dataclass
class Report:
    worth: bool
    opening: str = ""
    topics: list[dict] = field(default_factory=list)   # {title, detail}
    good_news: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not self.topics and not self.good_news


def read_report(raw: str | None) -> Report | None:
    if not raw:
        return None
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("📰 匯報的 JSON 解析不了：%s", (raw or "")[:200])
        return None
    if not isinstance(d, dict):
        return None
    topics = []
    for t in (d.get("topics") or [])[:config.DIGEST_MAX_TOPICS]:
        if isinstance(t, dict) and str(t.get("title") or "").strip():
            topics.append({"title": str(t["title"]).strip()[:60],
                           "detail": str(t.get("detail") or "").strip()[:200]})
    news = [str(n).strip()[:150] for n in (d.get("good_news") or [])
            if str(n).strip()][:config.DIGEST_MAX_NEWS]
    return Report(worth=bool(d.get("worth")),
                  opening=str(d.get("opening") or "").strip()[:150],
                  topics=topics, good_news=news)


def quotes_source(text: str, got: Collected, *, window: int | None = None) -> bool:
    """這句話是不是照抄了某個人的原文。

    規則 3 的執行面。提示詞裡寫了「不要引用」，但那是請求不是保證 ——
    這裡逐字比對，連續 N 個字一模一樣就認定是照抄。

    N 設得保守（預設 14）：中文裡連續 14 個字完全相同，幾乎不可能是巧合。
    """
    n = window or config.DIGEST_QUOTE_WINDOW
    probe = " ".join((text or "").split())
    if len(probe) < n:
        return False
    sources = [" ".join(ln.text.split()) for ln in got.lines]
    for i in range(len(probe) - n + 1):
        piece = probe[i:i + n]
        if any(piece in s for s in sources):
            return True
    return False


def scrub_quotes(rep: Report, got: Collected) -> Report:
    """把照抄原文的那幾條拿掉。整則都被拿光就變成「沒什麼好講的」。"""
    kept_t = [t for t in rep.topics
              if not quotes_source(f"{t['title']} {t['detail']}", got)]
    kept_n = [n for n in rep.good_news if not quotes_source(n, got)]
    dropped = (len(rep.topics) - len(kept_t)) + (len(rep.good_news) - len(kept_n))
    if dropped:
        logger.info("📰 %d 條因為照抄原文被拿掉", dropped)
    if quotes_source(rep.opening, got):
        rep.opening = ""
    rep.topics, rep.good_news = kept_t, kept_n
    return rep


async def write(guild: discord.Guild, got: Collected, kind: str,
                since: datetime) -> Report | None:
    """請模型把這一天／這一週整理成匯報。**整個流程只打這一次模型。**"""
    span = "今天" if kind == DAILY else "這一週"
    prompt = config.DIGEST_PROMPT.format(
        span=span,
        range=(f"{since:%m/%d %H:%M} 到 {datetime.now():%m/%d %H:%M}"),
        channels=got.channels,
        people=len(got.people),
        lines=len(got.lines),
        max_topics=config.DIGEST_MAX_TOPICS,
    )
    raw = await llm_client.chat_completion(
        [{"role": "system", "content": prompt},
         {"role": "user", "content": transcript(got)}],
        temperature=0.5,
        max_tokens=config.DIGEST_MAX_TOKENS,
        base_url=config.GEMMA4_BASE_URL,
        model=config.GEMMA4_MODEL,
        force_json=True,
    )
    rep = read_report(raw)
    if rep is None:
        return None
    return scrub_quotes(rep, got)


# ── 排版 ────────────────────────────────────────────────

def render(rep: Report, kind: str, got: Collected,
           since: datetime) -> discord.Embed:
    now = datetime.now()
    if kind == DAILY:
        title = f"📰 {now:%m/%d}（星期{_WEEKDAY[now.weekday()]}）的匯報"
    else:
        title = f"📰 {since:%m/%d} ～ {now:%m/%d} 這週的匯報"

    embed = discord.Embed(title=title, color=0xFFB7C5,
                          description=rep.opening or None)
    for t in rep.topics:
        embed.add_field(name=f"• {t['title']}",
                        value=t["detail"] or "​", inline=False)
    if rep.good_news:
        embed.add_field(name="🎉 值得記一下",
                        value="\n".join(f"・{n}" for n in rep.good_news),
                        inline=False)
    embed.set_footer(
        text=(f"{got.channels} 個頻道 · {len(got.people)} 個人 · "
              f"{len(got.lines)} 則訊息｜只看公開頻道，難過的話題不會寫進來"))
    return embed


# ── 一次完整的匯報 ──────────────────────────────────────

@dataclass
class Outcome:
    embed: discord.Embed | None = None
    why: str = ""           # 沒產出時的原因（給指令回覆和 log 用）


async def build(guild: discord.Guild, kind: str) -> Outcome:
    """從撈資料到排版。**不負責送出** —— 送出的決定留給呼叫端。

    拆開是因為 `/digest now` 要能先給管理員看過再決定公不公開，
    排程那條則是直接送。同一段邏輯兩種用法。
    """
    hours = 24 if kind == DAILY else 24 * 7
    since = datetime.now() - timedelta(hours=hours)
    per_ch = (config.DIGEST_PER_CHANNEL if kind == DAILY
              else config.DIGEST_PER_CHANNEL_WEEKLY)

    got = await collect(guild, since, per_channel=per_ch)
    if len(got) < config.DIGEST_MIN_MESSAGES:
        return Outcome(why=f"這段時間只有 {len(got)} 則公開對話，不夠整理成匯報")

    rep = await write(guild, got, kind, since)
    if rep is None:
        return Outcome(why="模型沒有回來（或回的格式看不懂）")
    if not rep.worth or rep.is_empty():
        return Outcome(why="模型判斷這段時間沒有特別值得匯報的事")
    return Outcome(embed=render(rep, kind, got, since))
