"""每個伺服器自己的設定 🏠

## 為什麼需要它

奈奈原本所有設定都是**一份全域值**（config.py 裡的 ALERT_CHANNEL_ID、
REVIEW_CHANNEL_ID、TICKET_STAFF_CHANNEL_ID…）。一個伺服器的時候沒問題，
但她現在同時待在好幾個伺服器裡，於是會發生這種事：

  • B 伺服器的管理員設了自己的警告頻道 → A 伺服器的警告也開始往 B 送
  • 入群審核的規則寫死成「病友互助空間」→ 其他社群拿到完全不適用的審核
  • 角色設定只有一種 → 每個社群的奈奈講話都一模一樣

所以設定要「以伺服器為單位」。這個模組就是那層：**先看這個伺服器有沒有自己的
設定，沒有才退回 config.py 的全域預設**。

## 提示詞為什麼只能改一半

自訂提示詞分成兩段：

    [ 可以改的部分 ]  ← 管理員用指令寫的（社群規則、角色個性）
    [ 不能改的部分 ]  ← 程式永遠接在後面（輸出格式、安全紅線）

不這樣做的話，管理員寫了自己的審核規則卻沒寫 JSON 格式，回來的東西就解析不出來，
整個審核系統當場停擺；角色提示詞也一樣 —— 自傷求助要給專線、不做診斷這些，
不能靠管理員記得寫。**紅線寫死在程式裡，不靠提示詞自律。**

## 存哪裡

sqlite（跟 settings.json 那份全域設定分開）。理由是提示詞是長文字、而且每個
伺服器一份，塞進那個扁平的 JSON 會很難看；sqlite 也不怕寫到一半壞掉。

讀取會走記憶體快取 —— on_message 每一則都會問「這個伺服器的設定是什麼」，
不能每次都去打資料庫。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import config

logger = logging.getLogger("nana.guild_config")

_DB_PATH = Path(__file__).parent / "nana_guilds.db"

# 每個伺服器的設定快取：{guild_id: {key: value}}。
# 啟動時載入一次，之後只有 set/clear 會動它 —— 只有這一個程序在寫。
_cache: dict[int, dict[str, Any]] = {}
_loaded = False

#: 下面有個公開的 set()（讀起來像 gconf.set(guild, KEY, value)），
#: 它會在這個模組裡蓋掉內建的 set，所以先留一個別名。
_builtin_set = set


@dataclass(frozen=True)
class Setting:
    key: str
    kind: str          # channel / role / channels / bool / choice / text
    label: str
    note: str = ""
    choices: tuple[str, ...] = ()


#: 可以「按伺服器」設定的東西。沒列在這裡的就是真正的全域設定（模型位址之類的）。
SCHEMA: dict[str, Setting] = {s.key: s for s in (
    Setting("ALERT_CHANNEL_ID", "channel", "危險訊息警告頻道",
            "偵測到自傷／危險訊號時，通知往這裡送"),
    Setting("REVIEW_CHANNEL_ID", "channel", "入群審核頻道",
            "新成員的表單貼在這裡，奈奈在這裡審"),
    Setting("REVIEW_REMOVE_ROLE_ID", "role", "審核通過要移除的角色",
            "通常是「未審核」那個角色"),
    Setting("REVIEW_ADD_ROLE_ID", "role", "審核通過要加上的角色"),
    Setting("REVIEW_RULES", "text", "入群審核的規則",
            "你社群的審核標準。輸出格式由程式接上，不用自己寫"),
    Setting("REVIEW_FORM_FIELDS", "lines", "入群表單的欄位",
            "一行一個欄位名稱。訊息裡出現 3 個以上就當成表單"),
    Setting("PERSONA_PROMPT", "text", "奈奈在這個伺服器的角色設定",
            "她的個性與說話方式。安全紅線由程式接上，改不掉"),
    Setting("TICKET_ENABLED", "bool", "客服單系統"),
    Setting("TICKET_STAFF_CHANNEL_ID", "channel", "客服單的管理員頻道"),
    Setting("TICKET_PROTECTED_CHANNELS", "channels", "客服單不能自動刪訊息的頻道"),
    Setting("TICKET_AI_CAN_DELETE", "bool", "允許奈奈自己刪訊息"),
    Setting("TICKET_AI_CAN_TIMEOUT", "bool", "允許奈奈自己禁言"),
    Setting("TICKET_THREAD_MODE", "choice", "客服單討論串",
            choices=("always", "needed", "off")),
    Setting("FOCUS_REVIEW_CHANNEL_ID", "channel", "重點關注審核頻道"),
    Setting("FOCUS_REVIEW_MODE", "choice", "重點關注審核模式",
            choices=("ai", "manual")),
    Setting("FIXED_REPLY_CHANNEL_ID", "channel", "專屬回覆頻道",
            "在這個頻道裡不用叫她也會回"),
    Setting("RULE_GUARD_ENABLED", "bool", "版規守門",
            "自傷相關的貼文會自動判斷，明確違規的移除、說不準的交付投票"),
    Setting("RULE_VOTE_CHANNEL_ID", "channel", "版規投票／通知頻道",
            "沒設就沿用客服單的管理頻道"),
    Setting("RULE_GUARD_RULES", "text", "版規本文",
            "判斷依據。輸出格式由程式接上，不用自己寫"),
    Setting("CHIME_ENABLED", "bool", "加入話題",
            "大家在慶生、在恭喜人的時候她會跟著說一句；抱怨和負面的話題不參與"),
    Setting("EXPLAIN_ENABLED", "bool", "自動科普",
            "有人問問題或提到知識點時，她自己補一段說明；沒把握會先上網查"),
    Setting("DIGEST_ENABLED", "bool", "每日匯報",
            "每天把公開頻道聊過的事整理成一則貼出來；難過的話題不會寫進去"),
    Setting("DIGEST_CHANNEL_ID", "channel", "匯報要貼到哪",
            "沒設就等於沒開 —— 不會自己挑一個頻道貼"),
    Setting("DIGEST_TIME", "time", "每天幾點匯報",
            "例如 22:00。遲到超過兩小時就跳過這次，不補發"),
    Setting("DIGEST_WEEKLY_DAY", "weekday", "週報在星期幾",
            "-1 就是不發週報。跟日報同一天時只發週報"),
    Setting("DIGEST_SOURCE_CHANNELS", "channels", "匯報要讀哪些頻道",
            "空的話就讀她看得到的公開頻道裡最熱鬧的幾個"),
    Setting("AUTO_CHECKIN_ENABLED", "bool", "主動關心",
            "關掉之後這個伺服器的人不會再收到她主動來找"),
    Setting("MOD_ENABLED", "bool", "警告與舉發系統"),
    Setting("MOD_CHANNEL_ID", "channel", "舉發案件要貼到哪",
            "沒設就沿用客服單的管理頻道"),
    Setting("MOD_LADDER", "ladder", "警告門檻階梯",
            "累積幾點做什麼處置，到門檻會自動執行"),
    Setting("MOD_WARN_EXPIRE_DAYS", "number", "警告多久後失效（天）"),
    Setting("MOD_ASK_ACCUSED", "bool", "自動私訊當事人問說法"),
    Setting("MOD_ASK_VICTIM", "bool", "自動私訊受害者問想法",
            "別人替他反映時才會問（他自己來講的就不用問）"),
    Setting("MOD_ASK_WITNESS", "bool", "自動私訊證人問說法"),
    Setting("MOD_PING_ROLE_ID", "role", "有事要管理員看時通知哪個身分組",
            "申訴、需要裁決的舉發會 @ 這個身分組"),
    Setting("MOD_SETTLE_ENABLED", "bool", "和解機制",
            "舉發後問當事人要不要和解，成立可減免"),
    Setting("MOD_SETTLE_DISCOUNT", "number", "和解成立減免幾點"),
    Setting("MOD_SETTLE_MAX_POINTS", "number", "累積幾點以上就不再給和解"),
)}


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(_DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id   INTEGER NOT NULL,
            key        TEXT NOT NULL,
            value      TEXT NOT NULL,      -- json，才存得下 list 和 None
            updated_at REAL NOT NULL,
            updated_by INTEGER,
            PRIMARY KEY (guild_id, key)
        )""")
    return c


def _load() -> None:
    global _loaded
    try:
        with _connect() as c:
            rows = c.execute("SELECT guild_id, key, value FROM guild_settings").fetchall()
    except sqlite3.Error as e:
        logger.warning("讀伺服器設定失敗，先用全域預設：%s", e)
        _loaded = True
        return
    _cache.clear()
    for r in rows:
        try:
            _cache.setdefault(r["guild_id"], {})[r["key"]] = json.loads(r["value"])
        except (json.JSONDecodeError, TypeError):
            continue
    _loaded = True
    if _cache:
        logger.info("🏠 載入 %d 個伺服器的自訂設定", len(_cache))


def _ensure() -> None:
    if not _loaded:
        _load()


def default_of(key: str) -> Any:
    """這個設定的全域預設（config.py 裡那個）。"""
    return getattr(config, key, None)


def get(guild_id: int | None, key: str) -> Any:
    """這個伺服器的設定值。沒設過就用全域預設。

    guild_id 是 None（私訊）時只能用全域值 —— 私訊不屬於任何伺服器。
    """
    _ensure()
    if guild_id is not None:
        got = _cache.get(guild_id)
        if got is not None and key in got:
            return got[key]
    return default_of(key)


def is_set(guild_id: int | None, key: str) -> bool:
    """這個伺服器有沒有自己設過（用來分辨「設成關」和「沒設過」）。"""
    _ensure()
    return guild_id is not None and key in _cache.get(guild_id, {})


def set(guild_id: int, key: str, value: Any, *, by: int | None = None) -> None:  # noqa: A001
    _ensure()
    with _connect() as c:
        c.execute(
            "INSERT INTO guild_settings (guild_id,key,value,updated_at,updated_by)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(guild_id,key) DO UPDATE SET"
            " value=excluded.value, updated_at=excluded.updated_at,"
            " updated_by=excluded.updated_by",
            (guild_id, key, json.dumps(value, ensure_ascii=False), time.time(), by))
    _cache.setdefault(guild_id, {})[key] = value


def clear(guild_id: int, key: str) -> None:
    """改回用全域預設。"""
    _ensure()
    with _connect() as c:
        c.execute("DELETE FROM guild_settings WHERE guild_id=? AND key=?",
                  (guild_id, key))
    _cache.get(guild_id, {}).pop(key, None)


def all_for(guild_id: int | None) -> dict[str, Any]:
    """這個伺服器實際生效的每一項設定（自訂的 + 沒設過而沿用的預設）。"""
    return {k: get(guild_id, k) for k in SCHEMA}


def customised(guild_id: int | None) -> dict[str, Any]:
    """只有這個伺服器自己設過的那些。"""
    _ensure()
    return dict(_cache.get(guild_id or 0, {}))


def guilds() -> list[int]:
    _ensure()
    return sorted(_cache)


# ── 提示詞：可以改的那一半 + 程式永遠接上的那一半 ──────────
#
# 兩半的文字分別放在 config.py（角色）和 review.py（審核）裡，這裡只負責組起來。
# **沒有自訂過的伺服器，拿到的字跟拆開前一模一樣** —— 預設就是現在跑的這份。

def system_prompt(guild_id: int | None) -> str:
    """奈奈在這個伺服器的角色設定（自訂的個性 + 固定的底線）。"""
    persona = get(guild_id, "PERSONA_PROMPT") or config.PERSONA_PROMPT
    return persona.rstrip() + "\n" + config.SYSTEM_RULES


def review_prompt(guild_id: int | None) -> str:
    """這個伺服器的入群審核提示詞（自訂的規則 + 固定的輸出格式）。"""
    import review          # 延遲載入，避免 import 繞圈

    rules = get(guild_id, "REVIEW_RULES") or review.REVIEW_RULES
    return rules.rstrip() + review.REVIEW_OUTPUT_CONTRACT


def followup_prompt(guild_id: int | None, *, form_content: str,
                    conversation: str) -> str:
    """追問那一輪的提示詞。**用的是同一份規則** ——
    管理員改了審核標準，追問時不能又跑回舊標準。"""
    import review

    rules = get(guild_id, "REVIEW_RULES") or review.REVIEW_RULES
    return (review.FOLLOWUP_FRAME
            .replace("{rules}", rules.rstrip())
            .replace("{form_content}", form_content)
            .replace("{conversation}", conversation)
            + review.REVIEW_OUTPUT_CONTRACT)


def form_fields(guild_id: int | None) -> list[str]:
    """這個伺服器的入群表單欄位。"""
    import review

    got = get(guild_id, "REVIEW_FORM_FIELDS")
    if isinstance(got, list) and got:
        return [str(x).strip() for x in got if str(x).strip()]
    return list(review.FORM_FIELDS)


# ── 只在邀請過的伺服器活動 ─────────────────────────────
#
# 她有刪訊息、禁言、讀聊天紀錄的權限。誰都能把她拉進自己的伺服器的話，
# 等於把這些權限送給不認識的人 —— 所以預設**只待在擁有者邀請的伺服器**。
#
# 「目前已經在的那幾個」在第一次啟動時會自動寫進白名單（見 main.seed_allowed_guilds），
# 所以這條規則上線不會把她從任何現有的伺服器踢出去。

_ALLOW_KEY = "__allowed__"          # guild_id = 0 的那一列，存全域白名單


def allowed_guilds() -> "set[int]":
    _ensure()
    got = _cache.get(0, {}).get(_ALLOW_KEY)
    return _builtin_set(got) if isinstance(got, list) else _builtin_set()


def allow_guild(guild_id: int, *, by: int | None = None) -> None:
    ids = allowed_guilds() | {guild_id}
    set(0, _ALLOW_KEY, sorted(ids), by=by)


def disallow_guild(guild_id: int, *, by: int | None = None) -> None:
    ids = allowed_guilds() - {guild_id}
    set(0, _ALLOW_KEY, sorted(ids), by=by)


def is_allowed(guild_id: int | None) -> bool:
    """這個伺服器能不能用奈奈。

    白名單是空的時候一律放行 —— 那代表還沒建立過名單（全新安裝或剛升級），
    這時候把她從所有伺服器趕出去只會讓人以為壞了。名單一旦有內容就嚴格比對。
    """
    if guild_id is None:
        return True                 # 私訊不屬於任何伺服器
    ids = allowed_guilds()
    return not ids or guild_id in ids
