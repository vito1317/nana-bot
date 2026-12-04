"""偶爾加入話題 🎈

頻道裡有人過生日、有人考上了、大家在鬧，奈奈會**跟著說一句**——
就像群組裡那個不常講話、但該出現的時候會出現的人。

## 兩條不一樣的線

她原本只有在「有人叫她」或「有人心情不好」的時候才開口。這條是第三種：
**沒人叫她，話題本身值得一起熱鬧一下。**

    有人 @ 她          → handle_direct_conversation（本來就有）
    偵測到有人難過     → 情緒支持回覆（本來就有）
    大家在祝生日快樂   → 這裡，跟著說一句 🎂

## 設計原則

  1. **寧缺勿濫。** 預設同一個頻道 90 分鐘才可能出現一次、一天最多 4 次。
     這不是「多講幾句比較熱鬧」的功能 —— 一直插話的機器人很煩，
     而且會讓真正需要她的時候那句話變得不值錢。

  2. **不參與抱怨和負面的話題。** 有人在罵公司、吵架、講政治、心情差，
     她不插嘴。那些場合要嘛不關她的事，要嘛該走情緒支持那條線
     （真的有人難過 → needs_support → 那邊會好好回，不是在這裡湊熱鬧）。
     這條是寫死的：負面情緒、needs_support、is_danger 一律不講。

  3. **同一則訊息只打一次模型。**（這個專案的慣例）
     「要不要加入」搭情緒偵測那一次的便車，跟版規守門一樣。
     只有真的決定要講話時，才會為了「寫那一句」再打一次 ——
     那是罕見事件，不是每則訊息都付的成本。

  4. **她剛講過話就先別出現。** 她前十分鐘才在這個頻道回過別人，
     現在又自己冒出來一句，看起來就是在洗頻。

  5. **AI 判斷，程式把關。** 要不要加入、這是什麼場合，交給模型；
     但「哪些場合可以」「多久一次」「負面不碰」寫死在這裡。
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass

import discord

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.chime")

# ── 記帳（全放記憶體，跟 reactions.py 一樣）──────────────
# 重啟後重新算 —— 頂多剛開機那陣子多講一兩句，不值得為它開一個資料庫。
_last_in_channel: dict[int, float] = {}      # 頻道 → 上次在這裡講話的時間
_last_for_user: dict[tuple[int, int], float] = {}   # (人, 頻道) → 上次跟著他的話題
_day_hits: dict[int, deque[float]] = {}      # 頻道 → 今天講過的時間戳
_PRUNE_AT = 2000


def _prune() -> None:
    """表長太大時清掉過期的。"""
    now = time.time()
    if len(_last_in_channel) > _PRUNE_AT:
        cutoff = now - max(config.CHIME_CHANNEL_COOLDOWN_S, 3600)
        for k in [k for k, ts in _last_in_channel.items() if ts < cutoff]:
            _last_in_channel.pop(k, None)
    if len(_last_for_user) > _PRUNE_AT:
        cutoff = now - max(config.CHIME_USER_COOLDOWN_S, 3600)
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


# ── 前置過濾（本地判斷，不花模型）──────────────────────

@dataclass
class Allowed:
    ok: bool
    why: str = ""


def _enabled(guild_id: int | None) -> bool:
    if not config.CHIME_ENABLED:
        return False
    if guild_id is None:
        return False            # 私訊本來就每句都會回，不需要「插話」
    return bool(guild_config.get(guild_id, "CHIME_ENABLED"))


def worth_asking(message: discord.Message) -> bool:
    """這則訊息值不值得連「要不要加入」一起問。

    **只是前置過濾，不是判斷。** 判斷是模型的事；這裡只決定要不要把那一段
    提示詞掛上去 —— 每則訊息都掛的話，情緒偵測的 prompt 會一直多那一塊。

    兩種會問：
      • 出現慶祝／好消息的字眼（生日快樂、恭喜、錄取…）
      • 看起來正在鬧（哈哈、笑死、一堆表情符號）
    """
    text = (message.content or "").strip()
    if not text:
        return False
    if len(text) < config.CHIME_MIN_CHARS or len(text) > config.CHIME_SRC_MAX_CHARS:
        return False
    low = text.lower()
    # 抱怨／負面的字眼出現就直接不問 —— 連問都不要問，省得模型判錯
    if any(h in low for h in config.CHIME_AVOID_HINTS):
        return False
    if any(h in low for h in config.CHIME_FUN_HINTS):
        return True
    # 正在鬧：笑聲或一串表情
    if any(h in low for h in ("哈哈", "笑死", "www", "ㄏㄏ", "xdd", "lol")):
        return True
    return len(_EMOJI_RE.findall(text)) >= 2


#: 粗略的 emoji 範圍，只用來判斷「這則訊息氣氛熱不熱鬧」，不求精準
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]"
)


def may_chime(message: discord.Message) -> Allowed:
    """她現在可不可以在這個頻道插一句。**這裡不問模型。**"""
    guild = message.guild
    if guild is None:
        return Allowed(False, "私訊不插話")
    if not _enabled(guild.id):
        return Allowed(False, "這個伺服器沒開")
    if message.author.bot:
        return Allowed(False, "機器人的訊息")

    channel = message.channel
    channel_id = getattr(channel, "id", 0)
    if config.CHIME_CHANNELS and channel_id not in config.CHIME_CHANNELS:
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
    if now - last < config.CHIME_CHANNEL_COOLDOWN_S:
        left = int((config.CHIME_CHANNEL_COOLDOWN_S - (now - last)) / 60)
        return Allowed(False, f"這個頻道還在冷卻（剩 {left} 分鐘）")

    if _today_count(channel_id) >= config.CHIME_MAX_PER_DAY:
        return Allowed(False, "這個頻道今天的次數用完了")

    key = (message.author.id, channel_id)
    if now - _last_for_user.get(key, 0.0) < config.CHIME_USER_COOLDOWN_S:
        return Allowed(False, "剛跟過這個人的話題")

    return Allowed(True)


# ── 判斷（搭情緒偵測那一次的便車）──────────────────────

@dataclass
class Chime:
    join: bool = False
    kind: str = ""          # 生日／恭喜／好消息／節日／趣事／歡迎
    topic: str = ""         # 一句話說明現在在講什麼（寫那句話時要用）
    why: str = ""
    confidence: float = 0.0


async def chime_system(message: discord.Message) -> str:
    """要接在情緒偵測那次呼叫後面的那一段 system prompt。

    回空字串代表「這則不用問」，那一次呼叫就維持原本的樣子。

    **這裡不呼叫模型** —— 真正的呼叫在 llm_client.detect_emotion 裡一起完成
    （同一則訊息只打一次，見模組開頭）。
    """
    if not may_chime(message).ok:
        return ""
    if not worth_asking(message):
        return ""

    ctx, bot_spoke = await recent_context(message)
    if bot_spoke:
        # 她十分鐘前才在這裡講過話，現在又自己冒出來就太多了
        return ""

    parts = [
        "\n\n# 另外還要判一件事：奈奈要不要跟著加入這個話題\n",
        config.CHIME_CONTRACT,
    ]
    if ctx:
        parts.append(f"\n## 這個頻道前面那幾句\n{ctx[:1000]}\n"
                     f"（判斷時要看整段 —— 大家正在一起慶祝某件事的話，"
                     f"跟著說一句才自然；只有一個人自言自語就不用。）")
    return "\n".join(parts)


def read_verdict(result: dict | None) -> Chime | None:
    """從那一次判斷的結果裡把「要不要加入」那塊挖出來。

    模型沒回這塊就回 None —— 那代表「什麼都不做」。
    """
    if not isinstance(result, dict):
        return None
    block = result.get("chime")
    if not isinstance(block, dict):
        return None
    try:
        confidence = max(0.0, min(float(block.get("confidence", 0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0
    return Chime(
        join=bool(block.get("join")),
        kind=str(block.get("kind") or "")[:20],
        topic=str(block.get("topic") or "")[:200],
        why=str(block.get("why") or "")[:200],
        confidence=confidence,
    )


def approve(message: discord.Message, verdict: Chime | None,
            emotion: dict | None = None) -> Allowed:
    """最後一道關卡：模型說要講了，程式同不同意。

    通過的話**順便把名額佔住** —— 寫那句話要等一次模型，這中間同頻道的
    下一則訊息可能也通過判斷，不先佔位的話兩句會一起冒出來。
    真的沒送出去時記得叫 release()。
    """
    if verdict is None or not verdict.join:
        return Allowed(False, "模型說不用")

    if verdict.kind not in config.CHIME_KINDS:
        return Allowed(False, f"不是會參與的場合（{verdict.kind or '未指定'}）")

    if verdict.confidence < config.CHIME_MIN_CONFIDENCE:
        return Allowed(False, f"信心只有 {verdict.confidence:.0%}")

    # ── 負面的話題一律不碰（寫死，不靠模型自律）──
    # 有人真的難過時走的是情緒支持那條線，不是在這裡湊熱鬧。
    emotion = emotion or {}
    if emotion.get("is_danger"):
        return Allowed(False, "危險訊息：這裡絕對不插話")
    if emotion.get("needs_support"):
        return Allowed(False, "對方需要的是關心，不是湊熱鬧")
    if str(emotion.get("emotion") or "") in config.CHIME_NEGATIVE_EMOTIONS:
        return Allowed(False, f"情緒是「{emotion.get('emotion')}」，不參與")

    # 判斷期間可能又有別則訊息佔走名額了，冷卻要重算一次
    again = may_chime(message)
    if not again.ok:
        return again

    now = time.time()
    channel_id = getattr(message.channel, "id", 0)
    _last_in_channel[channel_id] = now
    _last_for_user[(message.author.id, channel_id)] = now
    _day_hits.setdefault(channel_id, deque()).append(now)
    _prune()
    return Allowed(True)


def release(message: discord.Message) -> None:
    """佔了名額但最後沒講（模型寫不出來、送出失敗）→ 還回去。"""
    channel_id = getattr(message.channel, "id", 0)
    _last_in_channel.pop(channel_id, None)
    _last_for_user.pop((message.author.id, channel_id), None)
    hits = _day_hits.get(channel_id)
    if hits:
        hits.pop()


# ── 寫那一句話 ─────────────────────────────────────────

async def write_line(message: discord.Message, verdict: Chime) -> str:
    """用奈奈的口氣寫出要說的那一句。

    這是**第二次**呼叫模型，但只有真的要講話時才會走到這裡 ——
    以預設的冷卻來算，一個頻道一天最多 4 次。
    """
    ctx, _ = await recent_context(message)
    who = message.author.display_name
    prompt = (
        config.CHIME_WRITE_PROMPT
        .replace("{kind}", verdict.kind or "有趣的話題")
        .replace("{topic}", verdict.topic or "")
        .replace("{who}", who)
        .replace("{context}", ctx[:800] or "（沒有前文）")
        .replace("{message}", (message.content or "")[:300])
        .replace("{limit}", str(config.CHIME_MAX_CHARS))
    )
    line = await llm_client.generate_support_response(
        user_message=prompt,
        guild_id=getattr(message.guild, "id", None),
    )
    return clean_line(line or "")


_MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")


def clean_line(text: str) -> str:
    """把模型寫的那句話整理成可以直接送出去的樣子。

    會做三件事，每一件都是實際會出事的：
      • 砍掉 @everyone／@here／任何 @ —— 插話不該吵到別人
      • 砍掉她很愛加的引號和「奈奈：」開頭
      • 太長就不送 —— 插話就是一句話，寫成一段的話根本不是插話
    """
    line = (text or "").strip()
    if not line:
        return ""
    line = _MENTION_RE.sub("", line).strip()
    # 模型常回「奈奈：…」或整句包在引號裡
    line = re.sub(r"^(奈奈|" + re.escape(config.BOT_NAME) + r")\s*[:：]\s*", "", line)
    line = line.strip().strip('「」"“”\'')
    line = " ".join(line.split("\n")).strip()
    if not line:
        return ""
    if len(line) > config.CHIME_MAX_CHARS:
        # 一句話講完的話通常有句號／驚嘆號，砍到最後一個標點
        cut = max(line.rfind(c, 0, config.CHIME_MAX_CHARS)
                  for c in ("。", "！", "!", "～", "~", "？", "?"))
        if cut >= config.CHIME_MIN_LINE_CHARS:
            line = line[:cut + 1]
        else:
            return ""
    return line


# ── 上下文 ─────────────────────────────────────────────

async def recent_context(message: discord.Message, limit: int = 8,
                         quiet_after: float | None = None) -> tuple[str, bool]:
    """頻道裡前面那幾句，以及「她自己剛剛是不是才講過話」。

    兩件事一起拿是因為**只撈一次 history**：
      • 前文 → 判斷大家是不是正在一起慶祝某件事（跟著祝生日就靠這個）
      • 她剛講過 → 那就先別又冒出來（會像在洗頻）

    explain.py 也用這支（quiet_after 傳自己的窗口）—— 兩個功能要看的東西一樣，
    沒必要各撈一次 history。
    """
    lines: list[str] = []
    bot_spoke = False
    me_id = getattr(getattr(message.guild, "me", None), "id", None)
    if quiet_after is None:
        quiet_after = config.CHIME_QUIET_AFTER_BOT_S
    quiet_cutoff = time.time() - quiet_after

    try:
        async for m in message.channel.history(limit=limit + 4, before=message):
            if m.id == message.id:
                continue
            if getattr(m.author, "bot", False):
                if me_id is not None and m.author.id == me_id:
                    ts = getattr(m, "created_at", None)
                    if ts is None or ts.timestamp() >= quiet_cutoff:
                        bot_spoke = True
                continue
            body = (m.content or "").replace("\n", " ").strip()
            if body:
                lines.append(f"{m.author.display_name}：{body[:120]}")
            if len(lines) >= limit:
                break
    except (discord.HTTPException, AttributeError) as e:  # noqa: BLE001
        logger.debug("🎈 撈前文失敗（忽略）：%s", e)

    lines.reverse()         # 舊的在前，讀起來才是一段對話
    return "\n".join(lines), bot_spoke
