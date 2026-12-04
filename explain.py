"""自動科普 🔍

有人在頻道裡問了一個問題，或是提到一個「其實蠻有趣、可以講清楚」的東西，
奈奈會自己補一段說明 —— 不用 @ 她。

    Hasson：第一次知道分部積分可以這樣速算的（附一張 DI 表格的截圖）
    奈奈：那個叫 tabular method（DI 法）… 什麼時候能用、什麼時候不行 …

## 為什麼不是「問她她才答」

這個社群裡大部分人不會特地 @ 機器人問問題 —— 他們就是隨口講一句
「第一次知道原來可以這樣」，然後話題就過去了。那正是補一段的時機。

## 三個會出事的地方，各有對策

  1. **講錯比不講更糟。** 所以判斷時會順便回「這題我有沒有把握」，
     沒把握就先上網查過再寫（搜尋結果會一起塞進去，並要求她講出處）。

  2. **變成百科機器人很煩。** 同一個頻道 30 分鐘一次、一天 8 次，
     同一個人 1 小時一次；前面已經有人回答過的不插嘴；
     最近講過的題目不重講。

  3. **有些題目不能亂科普。** 用藥、劑量、診斷、法律、投資、政治 ——
     這類一律不碰（本地關鍵字先擋一層，模型再回一個 sensitive 旗標）。
     有人在難過的時候問「為什麼我這麼沒用」，那不是知識問題，
     走的是情緒支持那條線。

## 一樣搭便車

要不要科普、是什麼題目、要不要先查資料，全部在情緒偵測那一次判斷裡
一起回來（這個專案的慣例：同一則訊息只打一次模型）。只有真的決定要講時，
才會為了「把那段寫出來」再打一次。
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field

import discord

import chime
import config
import guild_config
import llm_client
import websearch

logger = logging.getLogger("nana.explain")

# ── 記帳（記憶體，重啟歸零）───────────────────────────
_last_in_channel: dict[int, float] = {}
_last_for_user: dict[tuple[int, int], float] = {}
_day_hits: dict[int, deque[float]] = {}
_recent_topics: dict[int, deque[tuple[str, float]]] = {}   # 頻道 → 最近講過的題目
_PRUNE_AT = 2000


def _prune() -> None:
    now = time.time()
    if len(_last_in_channel) > _PRUNE_AT:
        cutoff = now - max(config.EXPLAIN_CHANNEL_COOLDOWN_S, 3600)
        for k in [k for k, ts in _last_in_channel.items() if ts < cutoff]:
            _last_in_channel.pop(k, None)
    if len(_last_for_user) > _PRUNE_AT:
        cutoff = now - max(config.EXPLAIN_USER_COOLDOWN_S, 3600)
        for k in [k for k, ts in _last_for_user.items() if ts < cutoff]:
            _last_for_user.pop(k, None)


def _today_count(channel_id: int) -> int:
    hits = _day_hits.get(channel_id)
    if not hits:
        return 0
    cutoff = time.time() - 86400
    while hits and hits[0] < cutoff:
        hits.popleft()
    return len(hits)


# ── 題目去重 ───────────────────────────────────────────

def _norm(topic: str) -> str:
    """比對用的簡化字串（去標點與空白）。"""
    return re.sub(r"[\s，。、！？!?,.;；:：（）()「」【】]+", "", topic or "").lower()


def said_before(channel_id: int, topic: str) -> bool:
    """這個頻道最近有沒有講過同一題。

    「同一題」用很鬆的比法（互為子字串就算）—— 同一群人在同一個下午
    問兩次「為什麼天空是藍的」，第二次她不該再講一遍。
    """
    key = _norm(topic)
    if not key:
        return False
    cutoff = time.time() - config.EXPLAIN_TOPIC_TTL_S
    seen = _recent_topics.get(channel_id)
    if not seen:
        return False
    while seen and seen[0][1] < cutoff:
        seen.popleft()
    return any(key in old or old in key for old, _ts in seen)


def remember_topic(channel_id: int, topic: str) -> None:
    seen = _recent_topics.setdefault(channel_id, deque(maxlen=config.EXPLAIN_TOPIC_MEMORY))
    seen.append((_norm(topic), time.time()))


# ── 前置過濾（本地判斷，不花模型）──────────────────────

@dataclass
class Allowed:
    ok: bool
    why: str = ""


#: 看起來在問問題
_ASK_HINTS = (
    "?", "？", "嗎", "呢", "為什麼", "為何", "為啥", "怎麼", "怎樣", "如何",
    "什麼是", "是什麼", "是啥", "哪裡", "哪個", "哪一", "多少", "幾個", "幾年",
    "有人知道", "有沒有人知道", "請問", "求解", "求教", "想問", "好奇",
    "差別", "差在哪", "原理", "原因", "意思是", "怎麼辦到", "怎麼算",
)

#: 看起來在講一個「可以展開講」的東西（例：第一次知道分部積分可以這樣速算）
_TOPIC_HINTS = (
    "第一次知道", "原來", "居然", "竟然", "聽說", "據說", "難怪", "長知識",
    "學到", "學會", "發現", "有趣的是", "冷知識", "知識點", "小知識",
    "可以這樣", "還能這樣", "這麼神", "太神了",
)

#: 這些題目一律不科普（本地先擋一層，模型那邊也會再判一次）
_BLOCK_HINTS = (
    # 醫療／用藥：這是情緒支持的社群，講錯劑量是會出人命的
    "吃幾顆", "劑量", "幾毫克", "mg", "副作用", "停藥", "斷藥", "過量",
    "安眠藥", "抗憂鬱", "贊安諾", "血清素", "診斷", "確診", "病名",
    "自殺", "自殘", "割腕", "吞藥",
    # 法律／金錢
    "違法嗎", "會被告", "判幾年", "刑責", "告他", "合約", "報稅",
    "投資", "股票", "幣", "明牌", "穩賺", "報酬率",
    # 政治／宗教／八卦
    "政治", "選舉", "藍綠", "統獨", "宗教", "教派",
)


def _enabled(guild_id: int | None) -> bool:
    if not config.EXPLAIN_ENABLED:
        return False
    if guild_id is None:
        return False            # 私訊本來就每句都會回，不需要自動補充
    return bool(guild_config.get(guild_id, "EXPLAIN_ENABLED"))


def worth_asking(message: discord.Message) -> bool:
    """值不值得連「要不要科普」一起問。**只是前置過濾，不是判斷。**"""
    text = (message.content or "").strip()
    if not text:
        return False
    if len(text) < config.EXPLAIN_MIN_CHARS or len(text) > config.EXPLAIN_SRC_MAX_CHARS:
        return False
    low = text.lower()
    if low.startswith(("http", "!", "/", "```")):
        return False
    if any(h in low for h in _BLOCK_HINTS):
        return False
    return any(h in low for h in _ASK_HINTS) or any(h in low for h in _TOPIC_HINTS)


def may_explain(message: discord.Message) -> Allowed:
    """她現在可不可以在這裡補一段。**這裡不問模型。**"""
    guild = message.guild
    if guild is None:
        return Allowed(False, "私訊不用自動科普")
    if not _enabled(guild.id):
        return Allowed(False, "這個伺服器沒開")
    if message.author.bot:
        return Allowed(False, "機器人的訊息")

    channel = message.channel
    channel_id = getattr(channel, "id", 0)
    if config.EXPLAIN_CHANNELS and channel_id not in config.EXPLAIN_CHANNELS:
        return Allowed(False, "不在指定頻道")

    me = getattr(guild, "me", None)
    if me is not None and hasattr(channel, "permissions_for"):
        try:
            if not channel.permissions_for(me).send_messages:
                return Allowed(False, "她在這個頻道不能發言")
        except (AttributeError, TypeError):
            pass

    now = time.time()
    last = _last_in_channel.get(channel_id, 0.0)
    if now - last < config.EXPLAIN_CHANNEL_COOLDOWN_S:
        left = int((config.EXPLAIN_CHANNEL_COOLDOWN_S - (now - last)) / 60)
        return Allowed(False, f"這個頻道還在冷卻（剩 {left} 分鐘）")
    if _today_count(channel_id) >= config.EXPLAIN_MAX_PER_DAY:
        return Allowed(False, "這個頻道今天的次數用完了")
    key = (message.author.id, channel_id)
    if now - _last_for_user.get(key, 0.0) < config.EXPLAIN_USER_COOLDOWN_S:
        return Allowed(False, "剛補充過這個人的問題")
    return Allowed(True)


# ── 判斷（搭情緒偵測那一次的便車）──────────────────────

@dataclass
class Topic:
    worth: bool = False
    topic: str = ""           # 要講的題目
    question: str = ""        # 他其實想知道什麼
    kind: str = ""
    confidence: float = 0.0
    already_answered: bool = False
    sensitive: bool = False
    need_source: bool = False     # 模型自己說沒把握 → 先上網查
    query: str = ""
    images: list[str] = field(default_factory=list)


async def explain_system(message: discord.Message) -> str:
    """接在情緒偵測那次呼叫後面的那一段 system prompt。

    回空字串代表「這則不用問」，那一次呼叫維持原樣。
    """
    if not may_explain(message).ok:
        return ""
    if not worth_asking(message):
        return ""

    ctx, bot_spoke = await chime.recent_context(
        message, quiet_after=config.EXPLAIN_QUIET_AFTER_BOT_S)
    if bot_spoke:
        return ""           # 她剛講過話，先別又貼一段

    parts = ["\n\n# 另外還要判一件事：這則需不需要補一段說明\n",
             config.EXPLAIN_CONTRACT]
    if ctx:
        parts.append(f"\n## 這個頻道前面那幾句\n{ctx[:1000]}\n"
                     f"（**前面已經有人把它講清楚了就回 already_answered: true** ——"
                     f"她不該再講一次別人剛講過的東西。）")
    if message.attachments:
        parts.append("\n## 這則有附圖\n圖片會一起給你看。"
                     "內容常常在圖裡（截圖、公式、梗圖），判斷時要看圖。")
    return "\n".join(parts)


async def images(message: discord.Message) -> list[str]:
    """要一起送進那次判斷的圖片。

    科普的題目常常**整個在截圖裡**（那則分部積分就是一張 IG 截圖），
    只讀文字的話根本不知道在講什麼。
    """
    if not message.attachments:
        return []
    try:
        import attachments
        got = await attachments.collect_images(message, limit=2)
    except Exception as e:  # noqa: BLE001
        logger.debug("🔍 讀圖片失敗（忽略）：%s", e)
        return []
    return [uri for _name, uri in got]


def read_verdict(result: dict | None) -> Topic | None:
    """從那一次判斷的結果裡把科普那塊挖出來。沒回就是 None（什麼都不做）。"""
    if not isinstance(result, dict):
        return None
    block = result.get("explain")
    if not isinstance(block, dict):
        return None
    try:
        confidence = max(0.0, min(float(block.get("confidence", 0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0
    return Topic(
        worth=bool(block.get("worth")),
        topic=str(block.get("topic") or "")[:120],
        question=str(block.get("question") or "")[:200],
        kind=str(block.get("kind") or "")[:20],
        confidence=confidence,
        already_answered=bool(block.get("already_answered")),
        sensitive=bool(block.get("sensitive")),
        need_source=bool(block.get("need_source")),
        query=str(block.get("query") or "")[:100],
    )


def approve(message: discord.Message, verdict: Topic | None,
            emotion: dict | None = None) -> Allowed:
    """模型說值得講了，程式同不同意。通過的話**順便佔住名額**。"""
    if verdict is None or not verdict.worth:
        return Allowed(False, "模型說不用")
    if not verdict.topic:
        return Allowed(False, "沒講出題目是什麼")
    if verdict.sensitive:
        return Allowed(False, "這種題目不自動科普")
    if verdict.already_answered:
        return Allowed(False, "前面已經有人回答了")
    if verdict.confidence < config.EXPLAIN_MIN_CONFIDENCE:
        return Allowed(False, f"信心只有 {verdict.confidence:.0%}")
    if any(h in _norm(verdict.topic) for h in _BLOCK_HINTS):
        return Allowed(False, "題目踩到不能科普的範圍")

    # 情緒的事不是知識問題 —— 有人難過時問「為什麼我這麼沒用」，
    # 那要的是有人聽他說，不是一段心理學。
    emotion = emotion or {}
    if emotion.get("is_danger"):
        return Allowed(False, "危險訊息：這裡不插話")
    if emotion.get("needs_support"):
        return Allowed(False, "他需要的是陪伴，不是知識")
    if str(emotion.get("emotion") or "") in config.CHIME_NEGATIVE_EMOTIONS:
        return Allowed(False, f"情緒是「{emotion.get('emotion')}」，先不補充")

    channel_id = getattr(message.channel, "id", 0)
    if said_before(channel_id, verdict.topic):
        return Allowed(False, "最近才講過同一題")

    again = may_explain(message)
    if not again.ok:
        return again

    now = time.time()
    _last_in_channel[channel_id] = now
    _last_for_user[(message.author.id, channel_id)] = now
    _day_hits.setdefault(channel_id, deque()).append(now)
    remember_topic(channel_id, verdict.topic)
    _prune()
    return Allowed(True)


def release(message: discord.Message) -> None:
    """佔了名額但最後沒講出來 → 還回去。"""
    channel_id = getattr(message.channel, "id", 0)
    _last_in_channel.pop(channel_id, None)
    _last_for_user.pop((message.author.id, channel_id), None)
    hits = _day_hits.get(channel_id)
    if hits:
        hits.pop()
    topics = _recent_topics.get(channel_id)
    if topics:
        topics.pop()


# ── 先查資料（沒把握才查）──────────────────────────────

async def sources(verdict: Topic) -> str:
    """模型說自己沒把握時，先上網查過再寫。

    **要不要查是那一次判斷順便回的**（need_source）—— 不另外問一次模型。
    查不到就回空字串，她會照常用自己知道的講，不會因此卡住。
    """
    if not verdict.need_source:
        return ""
    query = verdict.query or verdict.topic
    if not query:
        return ""
    try:
        results = await websearch.search(query)
    except Exception as e:  # noqa: BLE001
        logger.debug("🔍 查資料失敗（忽略）：%s", e)
        return ""
    logger.info("🔍 科普前先查過「%s」→ %d 筆", query[:40], len(results))
    return websearch.format_for_prompt(query, results)


# ── 寫那一段 ───────────────────────────────────────────

async def write_note(message: discord.Message, verdict: Topic,
                     source_block: str = "") -> str:
    """用奈奈的口氣把那段科普寫出來（這是第二次、也是最後一次呼叫模型）。"""
    ctx, _ = await chime.recent_context(
        message, quiet_after=config.EXPLAIN_QUIET_AFTER_BOT_S)
    prompt = (
        config.EXPLAIN_WRITE_PROMPT
        .replace("{topic}", verdict.topic)
        .replace("{question}", verdict.question or verdict.topic)
        .replace("{who}", message.author.display_name)
        .replace("{message}", (message.content or "")[:400])
        .replace("{context}", ctx[:800] or "（沒有前文）")
        .replace("{limit}", str(config.EXPLAIN_MAX_CHARS))
    ) + source_block

    payload: str | list[dict] = prompt
    if verdict.images:
        payload = [{"type": "text", "text": prompt}]
        for uri in verdict.images[:2]:
            payload.append({"type": "image_url", "image_url": {"url": uri}})

    note = await llm_client.generate_support_response(
        user_message=payload,
        guild_id=getattr(message.guild, "id", None),
    )
    if not note and verdict.images:
        # 帶圖失敗 → 退成純文字重試（她至少還能照文字講）
        note = await llm_client.generate_support_response(
            user_message=prompt, guild_id=getattr(message.guild, "id", None))
    return clean_note(note or "")


_MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")


def clean_note(text: str) -> str:
    """整理成可以直接貼出去的樣子。

    太長就砍到最後一個完整段落 —— 自動補充是「順手講一下」，
    貼一篇論文在別人的話題下面比不講還討厭。
    """
    note = (text or "").strip()
    if not note:
        return ""
    note = _MENTION_RE.sub("", note).strip()
    note = re.sub(r"^(奈奈|" + re.escape(config.BOT_NAME) + r")\s*[:：]\s*", "", note)
    note = note.strip()
    if len(note) > config.EXPLAIN_MAX_CHARS:
        cut = max(note.rfind(c, 0, config.EXPLAIN_MAX_CHARS)
                  for c in ("\n", "。", "！", "!", "？", "?"))
        note = note[:cut + 1].rstrip() if cut > config.EXPLAIN_MAX_CHARS // 3 \
            else note[:config.EXPLAIN_MAX_CHARS].rstrip() + "…"
    return note
