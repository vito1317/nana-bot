"""用講的改設定 🗣️

管理員不用去翻 `/settings` 底下那二十幾個子指令，直接跟奈奈說就好：

    「把自動科普關掉」
    「每天晚上十點匯報到 #大廳」
    「累積 5 點就禁言一天」
    「警告多久失效？改成 90 天」

## 為什麼要有這個

`/settings` 已經到 Discord 的**子指令上限 25 個**了 —— 再多一個旋鈕，
整批指令會同步失敗（不是新指令上不去，是**全部**指令都不會更新，實測過一次）。
所以旋鈕只會愈來愈擠，名字也愈來愈難猜：`reply_on_keyword` 跟 `speak_up`
差在哪，不看說明是不知道的。

講話沒有這個上限，而且他本來就知道自己想要什麼 ——
他缺的只是「那個東西在這裡叫什麼名字」。這一層就是在補那個翻譯。

## AI 判斷，程式把關（這個模組尤其重要）

模型只做一件事：**把一句話對應到哪一個旋鈕、調到什麼值**。
剩下的每一關都是程式在把：

  1. **只有管理員改得動。** 在呼叫模型之前就檢查，不是請模型判斷。
  2. **旋鈕是白名單。** 模型回一個不在 `KNOBS` 裡的 key → 直接丟掉。
     它不可能靠講話去改沒列出來的東西（模型位址、Token、擁有者…）。
  3. **值要通得過型別檢查。** 頻道要真的是這個伺服器裡的頻道、
     數字要在範圍內、選項要在清單裡。對不上就回去問，不寫入。
  4. **寫入之前一定要他按確認。** 設定會影響整個伺服器裡的每一個人，
     一句聽岔的話不該直接改掉。卡片上寫清楚**從什麼改成什麼**。
  5. **確認按鈕只有本人按得動。** 別人不能替他確認。
  6. **每一筆都記 log 和 updated_by。** 事後查得到是誰改的。

## 成本

一樣遵守「同一則訊息只打一次模型」的精神：先用關鍵字過濾，
看起來不是在調設定就完全不花模型。真的在調設定時才多打那一次 ——
那是罕見事件，不是每則訊息都要付的錢。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import config
import guild_config
import llm_client

logger = logging.getLogger("nana.settings_nl")

_WEEKDAY_NAMES = ("一", "二", "三", "四", "五", "六", "日")


# ── 有哪些旋鈕 ──────────────────────────────────────────

@dataclass(frozen=True)
class Knob:
    key: str
    scope: str              # guild（這個伺服器）／global（所有伺服器）
    kind: str               # bool/channel/role/choice/number/percent/time/
                            # weekday/channels/lines/text/ladder
    label: str
    note: str = ""
    choices: tuple[str, ...] = ()
    lo: float | None = None
    hi: float | None = None
    warn: str = ""          # 確認卡上要加的警語


#: 不開放用講的改的 kind —— 它們有自己更合適的入口。
#: text（角色設定、版規本文）是整份文件，用一句話覆蓋掉太危險，走 /prompt edit。
_NO_NL_KINDS = {"text"}

#: config.py 裡的全域開關（`/settings` 也是改這些）。
#: **會影響她待的每一個伺服器** —— 確認卡上一定要講。
_GLOBAL_WARN = "⚠️ 這是**全域**開關，會影響奈奈待的每一個伺服器，不只這裡。"

_GLOBALS: tuple[Knob, ...] = (
    Knob("REPLY_ON_MENTION", "global", "bool", "被 @ 時自動回覆", warn=_GLOBAL_WARN),
    Knob("REPLY_ON_KEYWORD", "global", "bool", "提到「奈奈」時自動回覆",
         warn=_GLOBAL_WARN),
    Knob("EMOTION_AUTO_REPLY", "global", "bool", "偵測到難過時主動關心",
         note="關掉之後只送警告給管理員，不會主動回覆當事人", warn=_GLOBAL_WARN),
    Knob("EMOTION_THRESHOLD", "global", "number", "主動關心的情緒強度門檻",
         note="1～5，愈高愈少出手", lo=1, hi=5, warn=_GLOBAL_WARN),
    Knob("REACTION_ENABLED", "global", "bool", "主動按表情回應", warn=_GLOBAL_WARN),
    Knob("REACTION_PROBABILITY", "global", "percent", "按表情的節流比例",
         note="100% 表示該按就按；調低會隨機少按一些", lo=0, hi=1,
         warn=_GLOBAL_WARN),
    Knob("REACTION_FOLLOW_ENABLED", "global", "bool", "跟著別人按表情",
         warn=_GLOBAL_WARN),
    Knob("REPLY_CONTEXT_ENABLED", "global", "bool", "看得到被回覆的那則訊息",
         warn=_GLOBAL_WARN),
    Knob("ATTACHMENT_ENABLED", "global", "bool", "讀附件（圖片、PDF、Word…）",
         warn=_GLOBAL_WARN),
    Knob("BROWSER_ENABLED", "global", "bool", "瀏覽器操作",
         note="關掉之後她不會再開瀏覽器幫人操作網站", warn=_GLOBAL_WARN),
    Knob("BROWSER_ADMIN_ONLY", "global", "bool", "瀏覽器操作只開放管理員",
         warn=_GLOBAL_WARN),
    Knob("VOICE_WAKE_ENABLED", "global", "bool", "語音要先叫「奈奈」才回應",
         warn=_GLOBAL_WARN),
)

#: 改了之後她就有權力動別人的訊息／把人禁言 —— 確認卡要特別提。
_DANGER = {
    "TICKET_AI_CAN_DELETE": "她之後可以**自己刪別人的訊息**（仍受保護頻道與硬規則限制）。",
    "TICKET_AI_CAN_TIMEOUT": "她之後可以**自己把人禁言**。",
    "RULE_GUARD_ENABLED": "明確違規的貼文會被**自動移除**（說不準的仍然交付投票）。",
    "MOD_LADDER": "到門檻會**自動執行處置**（禁言／踢出／停權）。",
}


def _from_schema() -> tuple[Knob, ...]:
    """每個伺服器自己的設定，直接沿用 guild_config.SCHEMA。

    刻意不另外列一份：兩份清單一定會有不一樣的那天，
    到時候「用講的改不到某個設定」會很難查。
    """
    out = []
    for s in guild_config.SCHEMA.values():
        if s.kind in _NO_NL_KINDS:
            continue
        lo = hi = None
        if s.key == "MOD_WARN_EXPIRE_DAYS":
            lo, hi = 1, 3650
        elif s.key in ("MOD_SETTLE_DISCOUNT", "MOD_SETTLE_MAX_POINTS"):
            lo, hi = 0, 50
        out.append(Knob(s.key, "guild", s.kind, s.label, s.note,
                        tuple(s.choices), lo, hi, _DANGER.get(s.key, "")))
    return tuple(out)


def knobs() -> dict[str, Knob]:
    """key → Knob。每次重算，這樣 SCHEMA 加東西時這裡自動跟上。"""
    return {k.key: k for k in (*_from_schema(), *_GLOBALS)}


# ── 前置過濾（不花模型）──────────────────────────────────

_SET_VERBS = (
    # 明講要改
    "設定", "設成", "設為", "改", "換", "調", "弄成", "變成", "重設", "恢復",
    # 開
    "打開", "開啟", "啟用", "開起來", "開一下",
    # 關
    "關掉", "關閉", "停用", "取消", "關起來",
    # 祈使／否定的講法（「別再自己插話了」「週報不要發了」）——
    # 很多人不會說「請把 X 設成 Y」，只會說「不要再 X 了」
    "不要", "別", "不准", "不讓", "停止", "不想",
)
_SET_NOUNS = (
    "設定", "功能", "開關", "頻道", "權限", "門檻", "角色", "身分組",
    "匯報", "日報", "週報", "科普", "插話", "加入話題", "表情", "按表情",
    "關心", "主動", "客服單", "版規", "守門", "審核", "警告", "舉發",
    "和解", "申訴", "禁言", "瀏覽器", "語音", "附件", "提及", "關鍵字",
    "情緒", "冷卻", "通知", "重點關注", "專屬",
    "刪訊息", "刪文", "刪別人", "停權", "踢出", "回覆", "回話",
)


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_number(s: str) -> int | None:
    """「十」「十二」「二十三」→ 10／12／23。只處理 0～99，夠講時間用。

    模型被要求直接輸出 "22:00"，這條是它沒照做時的備援 ——
    備援看不懂就回 None 讓流程去問他，不要猜一個時間出來。
    """
    s = s.strip()
    if not s or any(c not in _CN_DIGITS and c != "十" for c in s):
        return None
    if "十" not in s:
        n = 0
        for c in s:
            n = n * 10 + _CN_DIGITS[c]
        return n
    head, _, tail = s.partition("十")
    tens = _CN_DIGITS.get(head, 1) if head else 1
    ones = _CN_DIGITS.get(tail, 0) if tail else 0
    return tens * 10 + ones


#: 看起來在講一個時間（阿拉伯或中文數字都算）。
_TIME_RE = re.compile(r"(?:[0-9]{1,2}\s*[:：]\s*[0-9]{2})"
                      r"|(?:[0-9零〇一二三四五六七八九十兩]{1,3}\s*點)")
#: Discord 的頻道提及
_CHANNEL_RE = re.compile(r"<#\d+>")


def looks_like(text: str) -> bool:
    """這句話看起來是在調設定嗎。

    **只是前置過濾，不是判斷。** 判斷是模型的事；這裡只決定要不要為了它
    多打一次模型 —— 每句閒聊都打的話，她的本業（陪聊）會變慢。

    要同時出現「動詞」和「名詞」才算：「關掉」一個字太容易誤中
    （「把窗戶關掉」「他把我關掉了」），配上設定類的名詞才有把握。
    """
    if not text:
        return False
    low = text.lower()
    if not any(n in low for n in _SET_NOUNS):
        return False          # 沒有設定類的名詞 → 一定不是
    # 三種講法都算數：
    #   「把自動科普**關掉**」      → 動詞
    #   「匯報到 **#大廳**」        → 指到一個頻道
    #   「每天**十點**匯報」        → 指到一個時間
    return (any(v in low for v in _SET_VERBS)
            or bool(_CHANNEL_RE.search(text))
            or bool(_TIME_RE.search(text)))


# ── 模型要看的東西 ──────────────────────────────────────

def _show(knob: Knob, value: Any) -> str:
    """把目前的值寫成人看得懂的樣子（也給模型看）。"""
    if value in (None, "", [], 0) and knob.kind in ("channel", "role"):
        return "未設定"
    if knob.kind == "bool":
        return "開" if value else "關"
    if knob.kind == "channel":
        return f"<#{value}>"
    if knob.kind == "role":
        return f"<@&{value}>"
    if knob.kind == "channels":
        return "、".join(f"<#{c}>" for c in value) if value else "未設定（自動挑）"
    if knob.kind == "percent":
        return f"{round(float(value or 0) * 100)}%"
    if knob.kind == "weekday":
        v = int(value if value is not None else -1)
        return "不發" if v < 0 else f"星期{_WEEKDAY_NAMES[v % 7]}"
    if knob.kind == "lines":
        return "、".join(value) if value else "預設"
    if knob.kind == "ladder":
        return "已自訂" if value else "預設"
    return str(value) if value not in (None, "") else "未設定"


def current(guild_id: int | None, knob: Knob) -> Any:
    return (getattr(config, knob.key, None) if knob.scope == "global"
            else guild_config.get(guild_id, knob.key))


def snapshot(guild_id: int | None) -> str:
    """給模型看的旋鈕清單（含現在的值）。"""
    rows = []
    for k in knobs().values():
        bits = [k.key, k.kind, k.label]
        if k.choices:
            bits.append("可選：" + "/".join(k.choices))
        bits.append("現在＝" + _show(k, current(guild_id, k)))
        rows.append(" ｜ ".join(bits))
    return "\n".join(rows)


def build_prompt(guild_id: int | None) -> str:
    return config.SETTINGS_NL_PROMPT.format(knobs=snapshot(guild_id))


# ── 讀模型的回覆 ────────────────────────────────────────

@dataclass
class Intent:
    changes: list[dict] = field(default_factory=list)   # {key, value}
    ask: str = ""        # 他講得不夠清楚，要反問什麼
    none: bool = False   # 根本不是在調設定


def read_intent(raw: str | None) -> Intent:
    if not raw:
        return Intent(none=True)
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("設定意圖的 JSON 解析不了：%s", (raw or "")[:200])
        return Intent(none=True)
    if not isinstance(d, dict):
        return Intent(none=True)

    table = knobs()
    changes = []
    for c in (d.get("changes") or [])[:config.SETTINGS_NL_MAX_CHANGES]:
        if not isinstance(c, dict):
            continue
        key = str(c.get("key") or "").strip().upper()
        # **白名單**：模型編出來的 key 到這裡就斷了
        if key not in table:
            if key:
                logger.info("🗣️ 模型回了不存在的設定 %r，丟掉", key)
            continue
        changes.append({"key": key, "value": c.get("value")})
    ask = str(d.get("ask") or "").strip()[:200]
    return Intent(changes=changes, ask=ask, none=not changes and not ask)


# ── 把值轉成真的能寫進去的東西 ──────────────────────────

#: 頻道／身分組名字上的裝飾。`💬︱閒聊`、`【重要】規則`、`・ 心情樹洞 ・`
#: 這種才是常態，乾乾淨淨叫「閒聊」的反而少。
#:
#: 分隔線那一格要特別小心：`📢︱公告` 裡的「︱」是 U+FE31（直式破折號），
#: 不是鍵盤上的「｜」U+FF5C。漏掉它的話洗出來是「︱公告」，跟「公告」對不上，
#: 然後「公告」就會跟「公告存檔」一起被當成有歧義，白問他一次。
_NOISE = re.compile(
    r"[【】\[\]（）()<>《》〈〉「」『』｜|¦‖·・．.:：，,、。!！?？~～"
    r"\-–—_=＝+*※#＃♡♥☆★◆●○▌▎\s]+"
    r"|[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2190-\u21FF"
    r"\uFE10-\uFE6F\u3000-\u303F]")

#: 他講的時候常常會多帶一個量詞：「閒聊頻道」「公告區」
_SUFFIX = re.compile(r"(頻道|群組|聊天室|的頻道|那個頻道|區|channel|room)$")


def norm_label(text: str) -> str:
    """洗成好比對的樣子。`💬︱閒聊` → `閒聊`、`閒聊頻道` → `閒聊`。"""
    s = _NOISE.sub("", str(text or "")).casefold()
    return _SUFFIX.sub("", s).strip()


def pick(raw: str, items: list, mention: str) -> tuple[int | None, str]:
    """他講的那個名字是哪一個頻道／身分組。→ (id, 錯誤訊息)

    **純文字講就可以**（「開在閒聊」「貼到公告」），不用真的去打 `#`。
    名字上的裝飾會先洗掉再比，所以「閒聊」對得到 `💬︱閒聊`。

    由嚴到鬆試四輪，前面中了就不往下走 —— 一旦進到模糊比對，
    「公告」會同時命中「公告」和「公告存檔」，那時候只能回去問他。
    **寧可問一句，也不要猜一個名字很像的頻道**：猜錯的結果是
    把投票開在錯的地方，或把警告往錯的地方送。
    """
    want = str(raw).strip().lstrip("#@").strip()
    m = re.fullmatch(rf"<{mention}(\d+)>", str(raw).strip())
    if m is None and want.isdigit():
        m = re.fullmatch(r"(\d+)", want)
    if m:
        wanted = int(m.group(1))
        hit = next((i for i in items if i.id == wanted), None)
        return (hit.id, "") if hit else (None, "那個不在這個伺服器裡")
    if not want:
        return None, "沒說是哪一個"

    low, norm = want.casefold(), norm_label(want)
    if not norm:
        return None, "沒說是哪一個"

    for pred in (
        lambda i: i.name.casefold() == low,                     # 完全一樣
        lambda i: norm_label(i.name) == norm,                   # 洗掉裝飾後一樣
        lambda i: norm in norm_label(i.name),                   # 他打的是一部分
        lambda i: norm_label(i.name) and norm_label(i.name) in norm,  # 他多打了字
    ):
        near = [i for i in items if pred(i)]
        if len(near) == 1:
            return near[0].id, ""
        if len(near) > 1:
            return None, ("有好幾個對得上：「" + "」「".join(i.name for i in near[:5])
                          + "」，你說的是哪一個？")
    return None, f"找不到「{want}」"


class Lookup:
    """把名字對回這個伺服器裡真正的頻道／身分組。

    抽成一個介面是為了**測得到** —— 測試丟一個假的進來就能跑完整條路，
    不用真的連 Discord。
    """

    def channel(self, raw: str) -> tuple[int | None, str]:
        """→ (id, 錯誤訊息)。找不到或有歧義時 id 是 None。"""
        raise NotImplementedError

    def role(self, raw: str) -> tuple[int | None, str]:
        raise NotImplementedError


@dataclass
class Change:
    knob: Knob
    value: Any = None
    before: str = ""
    after: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


_TRUE = ("開", "打開", "開啟", "啟用", "要", "是", "on", "true", "yes", "enable",
         "開起來", "1", "有")
_FALSE = ("關", "關掉", "關閉", "停用", "不要", "否", "off", "false", "no",
          "disable", "關起來", "0", "沒有", "取消")
_CLEAR = ("清空", "清掉", "移除", "拿掉", "不設", "取消設定", "none", "null",
          "預設", "自動")


def _as_bool(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return None


def _as_number(raw: Any) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", str(raw))
    return float(m.group()) if m else None


def _as_time(raw: Any) -> str | None:
    """「22:00」「晚上十點」→「22:00」。看不懂回 None（不要猜）。"""
    s = str(raw).strip()
    m = re.search(r"(\d{1,2})\s*[:：.點]\s*(\d{1,2})?", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
    elif re.fullmatch(r"\s*\d{1,2}\s*", s):
        h, mi = int(s), 0
    else:
        cn = re.search(r"([零〇一二三四五六七八九十兩]{1,3})\s*點(半)?", s)
        if not cn:
            return None
        # 「晚一點」「等一點」「快一點」裡的「一點」不是時間。
        # 只有講明了時段（晚上一點）或接了「半」（一點半）才當成一點鐘 ——
        # 猜錯的代價是匯報跑到半夜一點發，寧可回去問他。
        if cn.group(1) == "一" and not cn.group(2) and not any(
                w in s for w in ("早上", "上午", "中午", "下午", "晚上",
                                 "凌晨", "半夜", "am", "pm")):
            return None
        h = cn_number(cn.group(1))
        if h is None:
            return None
        mi = 30 if cn.group(2) else 0
    if "晚上" in s or "下午" in s or "pm" in s.lower():
        if h < 12:
            h += 12
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return f"{h:02d}:{mi:02d}"


def _as_weekday(raw: Any) -> int | None:
    s = str(raw).strip()
    if any(c in s for c in ("不發", "不要", "關", "沒有")):
        return -1
    for i, name in enumerate(_WEEKDAY_NAMES):
        if f"星期{name}" in s or f"週{name}" in s or f"禮拜{name}" in s:
            return i
    n = _as_number(s)
    if n is None:
        return None
    n = int(n)
    return n if -1 <= n <= 6 else None


def _as_ladder(raw: Any) -> list[dict] | None:
    """「5 點禁言一天」這種。模型會先整理成結構，這裡只做檢查。"""
    if not isinstance(raw, list):
        return None
    out = []
    for r in raw:
        if not isinstance(r, dict):
            return None
        try:
            pts = int(r.get("points", 0))
            act = str(r.get("action") or "").strip()
            mins = int(r.get("minutes") or 0)
        except (TypeError, ValueError):
            return None
        if not (1 <= pts <= 50) or act not in ("timeout", "kick", "ban"):
            return None
        if act == "timeout" and not (1 <= mins <= 40320):
            return None
        out.append({"points": pts, "action": act,
                    "minutes": mins if act == "timeout" else 0})
    out.sort(key=lambda r: r["points"])
    return out


def _plan_one(knob: Knob, raw: Any, guild_id: int | None,
              look: Lookup) -> Change:
    """一個旋鈕要改成什麼。**所有型別檢查都在這裡**，過不了就不寫。"""
    ch = Change(knob=knob, before=_show(knob, current(guild_id, knob)))
    kind = knob.kind
    cleared = str(raw).strip().lower() in _CLEAR

    if kind == "bool":
        v = _as_bool(raw)
        if v is None:
            ch.error = "聽不出來是要開還是要關"
            return ch
        ch.value = v

    elif kind == "channel":
        if cleared:
            ch.value = 0
        else:
            cid, err = look.channel(str(raw))
            if cid is None:
                ch.error = err or "找不到這個頻道"
                return ch
            ch.value = cid

    elif kind == "role":
        if cleared:
            ch.value = 0
        else:
            rid, err = look.role(str(raw))
            if rid is None:
                ch.error = err or "找不到這個身分組"
                return ch
            ch.value = rid

    elif kind == "channels":
        if cleared:
            ch.value = []
        else:
            items = raw if isinstance(raw, list) else re.split(r"[、,，\s]+", str(raw))
            ids, bad = [], []
            for it in [i for i in items if str(i).strip()]:
                cid, _ = look.channel(str(it))
                (ids.append(cid) if cid else bad.append(str(it)))
            if bad:
                ch.error = "這幾個頻道找不到：" + "、".join(bad[:4])
                return ch
            ch.value = ids

    elif kind == "choice":
        s = str(raw).strip()
        if s not in knob.choices:
            ch.error = "只能是：" + "／".join(knob.choices)
            return ch
        ch.value = s

    elif kind in ("number", "percent"):
        n = _as_number(raw)
        if n is None:
            ch.error = "聽不出來是多少"
            return ch
        if kind == "percent":
            # 「50%」「50」→ 0.5；「0.5」→ 0.5
            n = n / 100 if n > 1 else n
        if knob.lo is not None and n < knob.lo:
            ch.error = f"不能小於 {knob.lo:g}"
            return ch
        if knob.hi is not None and n > knob.hi:
            ch.error = f"不能大於 {knob.hi:g}"
            return ch
        ch.value = n if kind == "percent" else int(n)

    elif kind == "time":
        v = _as_time(raw)
        if v is None:
            ch.error = "看不懂這個時間（像「22:00」這樣寫就可以）"
            return ch
        ch.value = v

    elif kind == "weekday":
        v = _as_weekday(raw)
        if v is None:
            ch.error = "看不懂是星期幾"
            return ch
        ch.value = v

    elif kind == "lines":
        items = raw if isinstance(raw, list) else re.split(r"[、,，\n]+", str(raw))
        items = [str(i).strip() for i in items if str(i).strip()][:20]
        if not items:
            ch.error = "沒有看到任何欄位"
            return ch
        ch.value = items

    elif kind == "ladder":
        v = _as_ladder(raw)
        if v is None:
            ch.error = "門檻的寫法看不懂（像「5 點禁言 60 分鐘」這樣講）"
            return ch
        ch.value = v

    else:
        ch.error = f"這個設定不能用講的改（{kind}）"
        return ch

    ch.after = _show(knob, ch.value)
    if ch.after == ch.before:
        ch.error = "本來就是這樣了"
    return ch


def plan(intent: Intent, guild_id: int | None, look: Lookup) -> list[Change]:
    table = knobs()
    return [_plan_one(table[c["key"]], c.get("value"), guild_id, look)
            for c in intent.changes if c["key"] in table]


# ── 真的寫下去 ──────────────────────────────────────────

def apply(change: Change, guild_id: int, by: int) -> None:
    """寫入。呼叫這個之前一定要先有人按過確認。"""
    k = change.knob
    if k.scope == "global":
        setattr(config, k.key, change.value)
        config.save_settings()
    else:
        guild_config.set(guild_id, k.key, change.value, by=by)
    logger.info("🗣️ 用講的改了設定 │ %s：%s → %s │ 伺服器 %s │ 改的人 %s",
                k.key, change.before, change.after, guild_id, by)


# ── 判斷（唯一一次模型呼叫）──────────────────────────────

async def read(text: str, guild_id: int | None) -> Intent:
    """他這句話要調哪個旋鈕。

    呼叫端必須**先**確認他是管理員 —— 權限不是模型判斷的事。
    """
    raw = await llm_client.chat_completion(
        [{"role": "system", "content": build_prompt(guild_id)},
         {"role": "user", "content": text[:config.SETTINGS_NL_MAX_INPUT]}],
        temperature=0.1,
        max_tokens=config.SETTINGS_NL_MAX_TOKENS,
        base_url=config.GEMMA4_BASE_URL,
        model=config.GEMMA4_MODEL,
        force_json=True,
    )
    return read_intent(raw)
