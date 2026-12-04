"""
奈奈 — Discord 情緒支持機器人 🌸
主程式入口（使用 py-cord）

功能：
  1. 自動情緒偵測：監聽所有訊息，偵測到負面情緒時主動關心
  2. 危險訊息警告：偵測到自傷等危險訊號時，立即發送警告到指定頻道
  3. 關鍵字觸發：訊息中包含「奈奈」等關鍵字時，用 AI 回應
  4. 對話模式：使用者 @奈奈、回覆奈奈的訊息、私訊均可直接對話
     （用 Discord 的「回覆」指著某則訊息時，那則訊息的內容也會一起給奈奈看）
  5. 自動表情回應：不管有沒有在跟奈奈講話，都會挑貼合語氣的 emoji 按上去；
     別人按了表情她也會跟著按（危險訊息偵測和表情判斷共用同一次模型呼叫）
  6. 語音頻道：透過 /join 加入語音頻道，橋接 MiniCPM-o 4.5 語音 AI
  7. 斜線指令：/chat、/mood、/reset、/help、/support、/join、/leave、/status
  8. 前綴指令：!nana、!reset、!help、!mood、!support
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import io
import os
import logging
import re
import threading
import time
from datetime import datetime, timedelta

import discord
import httpx
from discord.ext import commands, tasks

import activity
import audio_sink
import attachments
import browser
import chime
import config
import digest
import explain
import guild_config as gconf
import llm_client
import agent
import guard
import memory
import moderation
import reactions
import reaction_memory
import polls
import reminders
import settings_nl
import focus_review
import numpy as np

import stats
import tickets
import webfetch
import websearch
from conversation import ConversationManager
from voice_bridge import (bridge, OmniSink, AIAudioSource, MixedAudioSource,
                          recording_done)
import review as review_module
from review import ReviewManager, detect_form, parse_form, ai_review, ai_followup_review, approve_member

# ── 日誌設定 ───────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(name)-12s │ %(levelname)-7s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("nana")

# ── Opus ───────────────────────────────────────────────
if not discord.opus.is_loaded():
    for lib in ("libopus.so.0", "libopus.so", "libopus.dylib"):
        try:
            discord.opus.load_opus(lib)
            logger.info("Opus loaded: %s", lib)
            break
        except OSError:
            continue

# ── Discord Bot（py-cord）──────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True

# auto_sync_commands=False：py-cord 的自動同步是 bulk 覆寫，會連 Discord 為
# Activity 自動建立的 Entry Point 指令（type 4，語音頻道裡「啟動活動」那個）
# 一起刪掉，Discord 就回 50240 並**整批拒絕** —— 結果所有指令都同步不了。
# 改成自己同步，把 Entry Point 一起送回去（見 sync_commands_keep_entry_point）。
bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None,
    auto_sync_commands=False,
)

conv_manager = ConversationManager()
review_manager = ReviewManager()

# user_id → channel_id：瀏覽任務是在哪個頻道交代的。
# 從 Activity 操作時（那裡沒有頻道概念）要把結果送回原本的對話裡。
_last_channel_of: dict[int, int] = {}

# 瀏覽器 session 的回收巡邏（on_ready 起，見 browser.reaper）
_browser_reaper: asyncio.Task | None = None
_persistent_views_registered = False


# ═══════════════════════════════════════════════════════
# 事件處理
# ═══════════════════════════════════════════════════════


@bot.event
async def on_ready():
    """機器人上線"""
    logger.info("🌸 %s 已上線！(%s)", config.BOT_NAME, bot.user)
    global _persistent_views_registered
    if not _persistent_views_registered:
        bot.add_view(focus_review.FocusReviewView())
        # 客服單的兩個 View 都會活在很舊的訊息上（公告面板、管理員通知），
        # 不在這裡註冊的話重啟之後那些按鈕就全部按不動了
        bot.add_view(ticket_panel_view())
        bot.add_view(tickets.StaffView())
        # 舉發：私訊裡那顆「✍️ 回覆」和管理頻道的裁決按鈕都活在舊訊息上，
        # 不註冊的話重啟之後當事人按了沒反應 —— 而他可能正要講他那一邊的說法
        bot.add_view(moderation.AnswerView())
        bot.add_view(moderation.CaseView())
        moderation.on_answer(_case_answer_arrived)
        moderation.on_uphold(_case_upheld)
        bot.add_view(moderation.SettleView())
        bot.add_view(moderation.AcceptView())
        moderation.on_settle(_settle_step, _settled)
        bot.add_view(moderation.AppealStaffView())
        bot.add_view(AppealButton())
        bot.add_view(AppealAddWitnessView())
        moderation.on_appeal_done(_appeal_done)
        tickets.on_case_lines(moderation.list_lines)
        bot.add_view(guard.NoticeView())
        bot.add_view(guard.StaffView())
        bot.add_view(guard.VoteView())
        guard.on_appeal(_guard_appeal)
        guard.on_staff(_guard_staff_done)
        guard.on_vote(_guard_vote_cast)
        _persistent_views_registered = True
    logger.info("   已連接 %d 個伺服器", len(bot.guilds))
    logger.info("   觸發關鍵字: %s", ", ".join(config.TRIGGER_KEYWORDS))
    if config.ALERT_CHANNEL_ID:
        logger.info("   ⚠️ 危險訊息警告頻道: %d", config.ALERT_CHANNEL_ID)
    else:
        logger.warning("   ⚠️ 未設定 ALERT_CHANNEL_ID，危險訊息警告功能停用")

    # 變數名不能叫 activity —— 會遮蔽 activity 模組（Activity 操作台）
    presence = discord.Activity(
        type=discord.ActivityType.listening,
        name="你的心聲 💛 | /help",
    )
    await bot.change_presence(status=discord.Status.online, activity=presence)

    # 清理殘留的語音連線（避免重啟後 4017 錯誤）
    for vc in list(bot.voice_clients):
        try:
            await vc.disconnect(force=True)
            logger.info("🔇 已清理殘留語音連線: %s", vc.channel)
        except Exception:
            pass

    # 強制離開所有語音頻道（即使 voice_clients 為空）
    for guild in bot.guilds:
        me = guild.me
        if me and me.voice and me.voice.channel:
            logger.info("🔇 偵測到殘留語音狀態: %s，正在斷開...", me.voice.channel)
            try:
                await guild.change_voice_state(channel=None)
            except Exception as e:
                logger.warning("斷開語音失敗: %s", e)

    # 重啟前可能有殘留的瀏覽器（session 是記憶體內的，程序沒了就找不回來）
    await browser.shutdown()
    await audio_sink.stop()

    # ── Discord Activity（語音頻道裡的操作台）──
    # client_id 就是 application id，等連上線才拿得到，所以在這裡補
    if not config.DISCORD_CLIENT_ID and bot.user:
        config.DISCORD_CLIENT_ID = str(bot.user.id)
    await sync_commands_keep_entry_point()

    # 擁有者是誰：沒設定就直接問 Discord（應用程式的擁有者）
    if not config.OWNER_ID:
        try:
            app = await bot.application_info()
            config.OWNER_ID = (app.team.owner_id if app.team else app.owner.id) or 0
            logger.info("   👑 擁有者：%s（%d）",
                        getattr(app.owner, "display_name", "?"), config.OWNER_ID)
        except Exception as e:  # noqa: BLE001
            logger.warning("查不到擁有者（/guilds 指令會不能用）：%s", e)

    await _bootstrap_guild_settings()

    bot.loop.create_task(_resume_stranded_tickets())
    bot.loop.create_task(_repost_orphan_cases())
    bot.loop.create_task(_case_sweeper())

    activity.register("resume", _activity_resume)
    activity.register("start_task", _activity_start_task)
    activity.register("sound", set_browser_sound)
    activity.register("sound_state",
                      lambda uid: bool((vc := _vc_for_user(uid)) and browser_sound_on(vc)))
    if await activity.start():
        logger.info("   🎛️ Activity 操作台：%s", config.ACTIVITY_PUBLIC_URL)

    # 瀏覽器 session 的回收巡邏。任務做完之後畫面會留著，而「沒人在看就收」
    # 這個判斷需要有人定期去檢查 —— 沒有這隻的話留著的 Chromium 會活到
    # 下一次有人開瀏覽任務為止。
    global _browser_reaper
    if _browser_reaper is None or _browser_reaper.done():
        _browser_reaper = asyncio.create_task(browser.reaper())

    if not cleanup_sessions.is_running():
        cleanup_sessions.start()
    if not deliver_reminders.is_running():
        deliver_reminders.start()
    if config.PROFILE_STATS_ENABLED and not update_profile_stats.is_running():
        update_profile_stats.start()
    if config.DIGEST_ENABLED and not post_digests.is_running():
        post_digests.start()
    if config.POLL_ENABLED and not close_polls.is_running():
        close_polls.start()


async def _activity_resume(user_id: int, **kw) -> None:
    """Activity 上按了確認／送了資料 → 接續那個任務。

    結果照樣送回原本那個頻道 —— Activity 只是另一個操作介面，
    紀錄和截圖還是要留在對話裡。
    """
    s = browser.pending_for(user_id)
    task = s.task if s else ""
    owner = s.user_id if s else user_id
    delegate = s.delegate_id if s else None
    cid = _last_channel_of.get(owner)
    dest = bot.get_channel(cid) if cid else None
    if dest is None:
        # 沒有頻道可以回報就只能悶著跑，至少不要因此不接續
        try:
            await browser.resume(user_id, **kw)
        except Exception as e:  # noqa: BLE001
            logger.warning("Activity 接續任務失敗：%s", e)
        return

    result = await resume_browse(dest, owner, task=task, delegate_id=delegate,
                                 actor_id=user_id, **kw)
    await send_browse_video(dest, owner, result)


async def _activity_start_task(user_id: int, task: str) -> None:
    """Activity 上直接交代一件新任務。

    結果送到他最近一次用奈奈的頻道；找不到就私訊他。
    """
    dest = _last_channel_of.get(user_id)
    dest = bot.get_channel(dest) if dest else None
    if dest is None:
        try:
            u = bot.get_user(user_id) or await bot.fetch_user(user_id)
            dest = u.dm_channel or await u.create_dm()
        except discord.HTTPException:
            logger.warning("Activity 交代的任務找不到可以回報的頻道")
            return
    await run_browse_task(dest, user_id, task)


async def sync_commands_keep_entry_point() -> None:
    """同步斜線指令，但保留 Activity 的 Entry Point 指令。

    Discord 在啟用 Activities 時會自動建立一個 type=4（PRIMARY_ENTRY_POINT）的
    指令。bulk 覆寫沒把它帶上就會被視為「要刪掉它」→ 400 error 50240，而且是
    整批失敗，所有指令都不會更新。py-cord 不知道這種指令的存在，所以自己來。
    """
    app_id = bot.user.id
    url = f"https://discord.com/api/v10/applications/{app_id}/commands"
    headers = {"Authorization": f"Bot {config.DISCORD_TOKEN}",
               "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            existing = (await c.get(url, headers=headers)).json()
            keep = [cmd for cmd in existing
                    if isinstance(cmd, dict) and cmd.get("type") == 4]

            payload = [cmd.to_dict() for cmd in bot.pending_application_commands]
            payload += keep

            r = await c.put(url, headers=headers, json=payload)
            if r.status_code == 200:
                logger.info("   ⌨️ 已同步 %d 個指令（保留 %d 個 Entry Point）",
                            len(payload) - len(keep), len(keep))
            else:
                logger.error("同步指令失敗：%s %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001
        logger.error("同步指令時出錯：%s", e)


@bot.event
async def on_application_command_error(
    ctx: discord.ApplicationContext, error: discord.DiscordException):
    """斜線指令出錯時給使用者一句話，並把原因記成一行 log。

    預設行為是把整個 traceback 印到 stderr、使用者只看到「應用程式沒有回應」，
    很難查。特別常見的是 10062 Unknown interaction —— 互動權杖只有 3 秒有效，
    重啟期間按下的指令一定過期，那不是指令本身壞掉。
    """
    err = getattr(error, "original", error)

    if isinstance(err, discord.NotFound) and getattr(err, "code", 0) == 10062:
        logger.warning("⌛ /%s 的互動已過期（多半是在重啟期間按的）", ctx.command.qualified_name)
        return

    logger.error("❌ /%s 出錯：%s: %s", ctx.command.qualified_name,
                 type(err).__name__, err)
    try:
        await ctx.respond(f"這個指令出錯了 😵‍💫（{type(err).__name__}）\n"
                          f"-# 我已經記錄下來了，稍後再試一次看看。", ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_message(message: discord.Message):
    """處理所有收到的訊息"""
    if message.author == bot.user or message.author.bot:
        return

    # 私訊裡在回某件舉發的說法 → 收下來，不要當成閒聊
    if config.MOD_ENABLED and isinstance(message.channel, discord.DMChannel):
        try:
            if await handle_case_dm(message):
                return
            # 沒有在回問話 → 看看是不是在申訴（他多半不知道有 /appeal）
            if await handle_appeal_dm(message):
                return
        except Exception as e:  # noqa: BLE001
            logger.warning("收舉發說法／申訴失敗：%s", e)

    # 不在白名單的伺服器一律不理（on_guild_join 通常已經讓她退出了，
    # 這裡是第二道 —— 白名單是在她已經待著的時候才被撤銷的話，要立刻停止回應）
    if not gconf.is_allowed(getattr(message.guild, "id", None)):
        return

    # 重點關注必須早於指令與任何 AI 處理；名單成員的指令也要先經人工審核。
    if await focus_review.intercept(message, bot):
        return

    # 先處理前綴指令
    await bot.process_commands(message)

    ctx = await bot.get_context(message)
    if ctx.valid:
        return

    # 記錄活躍時段 —— 主動關心要挑他平常會在線的時間才有意義
    if config.AGENT_ENABLED:
        try:
            await reminders.note_activity(message.author.id)
        except Exception as e:  # noqa: BLE001
            logger.debug("記錄活躍時段失敗（忽略）：%s", e)

    # 記一下他在哪個頻道講話 —— 之後開客服單時要靠這個跨頻道找出「他在說哪一則」
    if gconf.get(message.guild.id if message.guild else None, "TICKET_ENABLED") \
            and message.guild is not None:
        tickets.note_channel(message.author.id, message.channel.id)

    # 在客服單的討論串裡講話 → 接回那張單，而不是走一般聊天。
    #
    # 不接的話奈奈會用閒聊的口吻回他，而且這些話不會進到單的紀錄裡 ——
    # 事後管理員翻這張單會看到一段斷掉的對話。
    if isinstance(message.channel, discord.Thread):
        try:
            if gconf.get(getattr(message.guild, "id", None), "TICKET_ENABLED") \
                    and await handle_ticket_thread(message):
                return
            if config.MOD_ENABLED and await handle_case_thread(message):
                return
        except Exception as e:  # noqa: BLE001
            logger.warning("🎫 討論串回覆失敗：%s", e)

    # 轉發**只在客服單的討論串裡**才有特別意義（見 handle_ticket_thread：
    # 那是在指認「我說的就是這一則」）。以前任何頻道的任何轉發都會開一張單 ——
    # 大家在頻道裡互相轉迷因、轉公告，一則轉發換一張客服單。

    # 「以後不要用 😅 這個表情」這種話要真的被記下來。
    #
    # 放在這裡（每一則訊息都會經過）而不是放在表情判斷裡：抱怨通常是直接對她說的，
    # 那條路走的是對話流程，不會經過表情判斷。之前就是這樣 —— 她當場答應「我會學著
    # 調整」，但沒有任何地方記下來，下一則訊息又照樣按下去。
    try:
        reaction_memory.learn_from_text(message.author.id, message.content or "")
    except Exception as e:  # noqa: BLE001
        logger.debug("學表情偏好失敗（忽略）：%s", e)

    # ── 新成員審核：表單偵測或追蹤回覆 ──
    if await handle_review(message):
        return  # 已處理審核，不再做其他處理

    # ── 判斷互動模式 ──
    is_mentioned = getattr(config, "REPLY_ON_MENTION", True) and bot.user in message.mentions
    # 被回覆的那則訊息只解析一次，回覆偵測和「讓奈奈看到內容」共用同一個結果
    replied = await resolve_reference(message)
    is_reply_to_bot = bool(replied and replied.author == bot.user)
    is_dm = isinstance(message.channel, discord.DMChannel)
    _fixed_id = gconf.get(getattr(message.guild, "id", None), "FIXED_REPLY_CHANNEL_ID")
    is_fixed_channel = bool(_fixed_id and message.channel.id == _fixed_id)
    # 私人聊天室：裡面每一句她都會回，不用 @
    is_private_room = message.channel.id in config.PRIVATE_ROOMS

    # 關鍵字偵測（文字訊息中包含「奈奈」等關鍵字）
    content_lower = message.content.lower()
    has_keyword = getattr(config, "REPLY_ON_KEYWORD", True) and any(kw in content_lower for kw in config.TRIGGER_KEYWORDS)

    # 附件只在下面這些「有搭話」的情境才會被讀（見 handle_direct_conversation），
    # 一般頻道裡別人隨手貼的檔案奈奈不會去翻。

    talking_to_nana = bool(
        is_fixed_channel or is_private_room or is_mentioned or is_reply_to_bot
        or is_dm or has_keyword
    )

    if talking_to_nana:
        author_id = message.author.id

        # ── 任務進行中被問「進度？」→ 直接回報，不要丟給聊天模型 ──
        # 只有真的有任務在跑時才比對關鍵字，所以平常聊天不受影響，
        # 也不必為了這件事多打一次模型。
        if config.BROWSER_ENABLED:
            snap = browser.progress_for(author_id)
            if snap and any(k in content_lower for k in _PROGRESS_ASKS):
                logger.info("🖥️ 回報進度 │ user=%d │ 第 %d 步", author_id, snap["step_no"])
                await send_browse_progress(message, snap)
                return

        # ── 有瀏覽任務卡在「等你補資料」→ 這句話就是答案 ──
        # 放在最前面：她剛剛才問「身分證幾號」，那這句就是要拿去填的，
        # 不該再被當成一般閒聊丟給聊天模型。
        if config.BROWSER_ENABLED and browser.awaiting_input(author_id):
            answer = message.content
            for mention in message.mentions:
                answer = answer.replace(f"<@{mention.id}>", "").replace(f"<@!{mention.id}>", "")
            answer = answer.strip()
            if answer:
                logger.info("🖥️ 收到補充資料，接續瀏覽任務 │ user=%d │ %d 字",
                            author_id, len(answer))
                await message.reply("收到，我接著弄 🖥️", mention_author=False)
                asyncio.create_task(continue_browse_task(message, answer))
                return

        # ── 表情回應（這條路不做情緒偵測，所以表情要自己判斷一次）──
        # 丟背景跑：按表情要等一次模型判斷，不能讓它拖到下面的回覆。
        asyncio.create_task(reactions.maybe_react(message, is_direct=True))
        # 直接對話模式
        await handle_direct_conversation(message, replied=replied)
    else:
        # 被動情緒偵測（所有訊息）—— 表情由這一次判斷順便決定，不另外打模型
        await handle_emotion_detection(message)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """有人按了表情 → 奈奈跟著按同一個（附和）。

    用 raw 版本而不是 on_reaction_add：raw 連「不在快取裡的舊訊息」也收得到，
    重啟後別人去按舊訊息一樣跟得上。
    """
    if not config.REACTION_FOLLOW_ENABLED:
        return
    # 奈奈自己按的不能再跟，不然會自己觸發自己
    if bot.user and payload.user_id == bot.user.id:
        return
    if payload.member and payload.member.bot:
        return

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(payload.channel_id)
        except discord.HTTPException:
            return

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.HTTPException, AttributeError) as e:
        logger.debug("取不到被按表情的訊息 %s：%s", payload.message_id, e)
        return

    await reactions.follow(bot.user, message, payload.emoji)


async def resolve_reference(message: discord.Message) -> discord.Message | None:
    """取得使用者「回覆」的那則訊息。沒有回覆、或抓不到就回 None。

    多數情況 Discord 會直接把 referenced_message 塞在 gateway payload 裡
    （= reference.resolved），只有它沒給時才多打一次 API 去 fetch —— 這樣
    連「回覆一則很久以前的奈奈訊息」也認得出來，不會因為不在快取就被忽略。
    """
    ref = message.reference
    if ref is None:
        return None

    resolved = ref.resolved
    if isinstance(resolved, discord.Message):
        return resolved
    if isinstance(resolved, discord.DeletedReferencedMessage):
        return None      # 被回覆的訊息已經刪了
    if ref.message_id is None:
        return None

    try:
        return await message.channel.fetch_message(ref.message_id)
    except (discord.HTTPException, AttributeError) as e:
        logger.debug("取不到被回覆的訊息 %s：%s", ref.message_id, e)
        return None


# ═══════════════════════════════════════════════════════
# 新成員審核
# ═══════════════════════════════════════════════════════


async def handle_review(message: discord.Message) -> bool:
    """
    處理新成員審核。回傳 True 表示已攔截處理。
    1. 偵測審核頻道的表單
    2. 追蹤待確認用戶的後續訊息
    """
    user_id = message.author.id
    gid = getattr(message.guild, "id", None)
    review_channel_id = gconf.get(gid, "REVIEW_CHANNEL_ID")

    # ── 追蹤中的用戶回覆（在審核頻道內） ──
    if (
        review_manager.is_pending(user_id)
        and review_channel_id
        and message.channel.id == review_channel_id
    ):
        pending = review_manager.get_pending(user_id)
        if pending and pending.follow_up_count < pending.max_follow_ups:
            pending.conversation.append(
                {"role": "user", "content": message.content}
            )
            pending.last_activity = __import__("time").time()
            pending.follow_up_count += 1

            logger.info(
                "📝 審核追問回覆 │ %s: %s",
                message.author.display_name,
                message.content[:80],
            )

            async with message.channel.typing():
                result = await ai_followup_review(pending, guild_id=gid)

            if result:
                await process_review_result(
                    message, result, is_followup=True
                )
            else:
                await message.reply(
                    "⚠️ 審核系統暫時無法處理，請稍後重試或等待管理員人工審核。",
                    mention_author=False,
                )
            return True

    # ── 偵測新表單 ──
    if (
        review_channel_id
        and message.channel.id == review_channel_id
        and detect_form(message.content, gid)
    ):
        logger.info(
            "📋 偵測到審核表單 │ %s",
            message.author.display_name,
        )

        parsed = parse_form(message.content, gid)
        logger.info("   解析欄位: %s", list(parsed.keys()))

        async with message.channel.typing():
            result = await ai_review(message.content, guild_id=gid)

        if result:
            # 建立追蹤記錄（即使通過也先記錄）
            from review import PendingReview

            pending = PendingReview(
                user_id=user_id,
                channel_id=message.channel.id,
                form_content=message.content,
                form_message_id=message.id,
            )
            review_manager.add_pending(pending)

            await process_review_result(message, result, is_followup=False)
        else:
            await message.reply(
                "⚠️ 審核系統暫時無法處理你的申請，管理員會盡快人工審核。\n"
                "請耐心等候 🌸",
                mention_author=False,
            )
        return True

    return False


async def process_review_result(
    message: discord.Message,
    result: dict,
    is_followup: bool = False,
):
    """處理 AI 審核結果"""
    decision = result.get("decision", "follow_up")
    reason = result.get("reason", "")
    follow_up_q = result.get("follow_up_question", "")
    risk_level = result.get("risk_level", 1)

    logger.info(
        "🔍 審核結果 │ %s: %s (風險 %d) │ %s",
        message.author.display_name,
        decision,
        risk_level,
        reason,
    )

    if decision == "approve":
        # ── 通過 ──
        review_manager.remove_pending(message.author.id)
        if isinstance(message.author, discord.Member):
            await approve_member(message.author, message.channel, reason)
        else:
            embed = discord.Embed(
                title="✅ 審核通過",
                description=f"{message.author.mention} 審核通過！冒險團歡迎你！",
                color=0x4CAF50,
            )
            embed.add_field(
                name="👋 接下來",
                value="可以先到 [新人報到](https://canary.discord.com/channels/1212105433943117844/1348893805268697129) 和大家打招呼，\n"
                      "再到 [新手教學及頻道指南](https://canary.discord.com/channels/1212105433943117844/1324269864201752586) 查看頻道使用方法。",
                inline=False,
            )
            embed.set_footer(text=f"— {config.BOT_NAME}")
            await message.channel.send(f"{message.author.mention}", embed=embed)

    elif decision == "reject":
        # ── 拒絕 ──
        review_manager.remove_pending(message.author.id)
        embed = discord.Embed(
            title="❌ 審核未通過",
            description=reason,
            color=0xFF6B6B,
        )
        if risk_level >= 4:
            embed.add_field(
                name="📞 需要幫助嗎？",
                value=(
                    "• **安心專線** 1925（24小時免費）\n"
                    "• **生命線** 1995\n"
                    "• **張老師專線** 1980"
                ),
                inline=False,
            )
        embed.add_field(
            name="💡 提醒",
            value="建議先就醫或尋求專業諮商，穩定後歡迎再來申請加入 🌸",
            inline=False,
        )
        embed.set_footer(text=f"— {config.BOT_NAME}")
        await message.reply(embed=embed, mention_author=False)

    elif decision == "redirect_admin":
        # ── 轉交管理員 ──
        review_manager.remove_pending(message.author.id)
        embed = discord.Embed(
            title="📋 需要人工審核",
            description="你的申請需要管理員人工審核（陪同者申請），請耐心等候！\n管理員會盡快處理你的申請 🌸",
            color=0xFFA500,
        )
        embed.set_footer(text=f"— {config.BOT_NAME}")
        await message.reply(embed=embed, mention_author=False)
        # 如果有警告頻道，通知管理員
        alert_id = gconf.get(getattr(message.guild, "id", None), "ALERT_CHANNEL_ID")
        if alert_id:
            alert_ch = bot.get_channel(alert_id)
            if alert_ch:
                embed = discord.Embed(
                    title="📋 需要人工審核",
                    description=f"{message.author.mention} 提交的表單需要管理員手動審核（疑似陪同者）。",
                    color=0xFFA500,
                )
                embed.add_field(
                    name="原因", value=reason, inline=False
                )
                if message.guild:
                    embed.add_field(
                        name="🔗 表單連結",
                        value=f"[點擊查看]({message.jump_url})",
                        inline=False,
                    )
                await alert_ch.send(embed=embed)

    elif decision == "follow_up":
        # ── 追問 ──
        pending = review_manager.get_pending(message.author.id)
        if pending:
            pending.conversation.append(
                {"role": "assistant", "content": follow_up_q}
            )

        question = follow_up_q or "可以再告訴我更多關於你的狀況嗎？這樣我才能更好地完成審核 🌸"
        await message.reply(
            f"📝 **需要更多資訊**\n\n{question}",
            mention_author=False,
        )


# ═══════════════════════════════════════════════════════
# 直接對話處理
# ═══════════════════════════════════════════════════════


def _quote_text(msg: discord.Message) -> str:
    """把一則訊息壓成一段可讀的文字，給「被回覆的訊息」引用用。

    content 之外也看 embed 和附件名 —— 奈奈自己的回覆常常整則都是 embed
    （/help、警告卡片），只讀 content 會拿到空字串。
    """
    parts: list[str] = []

    body = (msg.content or "").strip()
    if body:
        parts.append(body)

    for em in msg.embeds[:2]:
        bits = [t for t in (em.title, em.description) if t]
        if bits:
            parts.append("（卡片）" + "：".join(bits))

    names = [a.filename for a in msg.attachments]
    if names:
        parts.append(f"（附件：{'、'.join(names[:4])}）")

    if msg.stickers:
        parts.append(f"（貼圖：{msg.stickers[0].name}）")

    return "\n".join(parts).strip()


def _recall_query(content: str, reply_block: str) -> str:
    """撈長期記憶要用的查詢字串。

    很短又全是代名詞的追問（「哪些說法」「什麼意思」「然後呢」）拿去比對記憶
    什麼都撈不到 —— 那幾個字本身沒有內容。這種時候要用「他在回覆的那則訊息」
    當查詢，指的東西才找得回來。
    實例：她主動關心說「之前聽你提到那些說法」，對方回「哪些說法」，
    用四個字去撈 → 空的 → 她只能說「抱歉我沒對上訊號」。
    """
    text = (content or "").strip()
    if not reply_block:
        return text
    if len(text) <= config.RECALL_ANAPHORA_MAX_CHARS or _ANAPHORA.search(text):
        # 把被回覆的內容接在後面（原文照樣保留 —— 他問的還是他問的）
        return f"{text}\n{reply_block[:600]}"
    return text


# 純指代、自己沒有內容的追問
_ANAPHORA = re.compile(
    r"(哪些|哪個|哪一|什麼意思|什麼啊|是什麼|怎麼說|指的是|然後呢|所以呢"
    r"|真的嗎|為什麼|怎樣|如何|誰啊|在說什麼|沒聽懂|聽不懂)")


async def build_reply_context(
    replied: discord.Message | None,
) -> tuple[str, str, list[tuple[str, str]]]:
    """使用者用 Discord 的「回覆」指著某則訊息說話時，把那則訊息整理給奈奈看。

    回傳 (接在 prompt 後面的區塊, 存進對話歷史的短摘要, 要一起送的圖片)。
    引用的全文不進歷史 —— 跟搜尋結果一樣，每輪重送 context 會爆掉，
    所以歷史裡只留一行「他在回覆某人的某句話」。
    """
    if not (replied and getattr(config, "REPLY_CONTEXT_ENABLED", True)):
        return "", "", []

    quoted = _quote_text(replied)
    if not quoted:
        return "", "", []

    limit = config.REPLY_CONTEXT_MAX_CHARS
    if len(quoted) > limit:
        quoted = quoted[:limit] + "…（後面省略）"

    is_self = replied.author == bot.user
    who = "奈奈（你自己）" if is_self else replied.author.display_name

    block = (
        f"\n\n## 他正在回覆這則訊息\n"
        f"{who} 說：\n{quoted}\n"
        f"（他接下來那句話是針對這則訊息講的，要接著這個脈絡回答，"
        f"不要問他在說什麼。）"
    )

    # 他回覆的是「奈奈主動關心他」的那則訊息時，把當初的來源接回去。
    #
    # 這一段是必要的：主動關心刻意不複述對方的原話（見 AUTO_CHECKIN_PROMPT），
    # 所以她講出來的是「之前聽你提到那些說法…」。對方回一句「哪些說法」的時候，
    # 引用的全文就是她自己那句含糊的話，而「哪些說法」四個字拿去撈長期記憶
    # 什麼都撈不到 —— 她只能回「抱歉我沒對上訊號」。實際發生過（2026-08-13）。
    if is_self:
        try:
            trigger = await reminders.proactive_trigger(replied.id)
        except Exception as e:  # noqa: BLE001
            logger.debug("查主動關心來源失敗（忽略）：%s", e)
            trigger = ""
        if trigger:
            block += (
                f"\n\n## 你當初為什麼主動找他\n"
                f"你會講那句話，是因為他先前說過這件事：\n「{trigger[:1200]}」\n"
                f"（所以他問「哪些」「什麼意思」的時候，指的就是這件事 ——"
                f"直接順著它接下去講，不要說你不記得或沒對上訊號。）"
            )

    # 被回覆的訊息裡的圖片也一起送給 vision —— 別人貼圖、他回覆那張圖問
    # 「這是什麼」的時候，看不到圖就答不出來。
    images: list[tuple[str, str]] = []
    if (
        getattr(config, "REPLY_CONTEXT_IMAGES", True)
        and config.ATTACHMENT_ENABLED
        and not is_self          # 自己貼過的圖不用再看一次
    ):
        images = await attachments.collect_images(
            replied, config.REPLY_CONTEXT_MAX_IMAGES
        )

    short = quoted.replace("\n", " ")
    short = short[:40] + "…" if len(short) > 40 else short
    hint = f"（他回覆了 {'奈奈' if is_self else who} 的訊息「{short}」）"

    return block, hint, images


class Progress:
    """對話處理中的階段提示（讀檔案／搜尋／思考）。

    只用一則訊息，一路 edit 更新，最後在真正的回覆送出前刪掉。
    每個階段都包 try —— 進度提示壞掉絕對不能影響真正的回覆。
    """

    def __init__(self, channel: discord.abc.Messageable) -> None:
        self.channel = channel
        self.msg: discord.Message | None = None

    async def set(self, text: str) -> None:
        if not config.PROGRESS_ENABLED:
            return
        try:
            if self.msg is None:
                self.msg = await self.channel.send(text)
            else:
                await self.msg.edit(content=text)
        except Exception as e:  # noqa: BLE001
            logger.debug("更新進度訊息失敗（忽略）：%s", e)

    async def clear(self) -> None:
        if self.msg is None:
            return
        try:
            await self.msg.delete()
        except Exception as e:  # noqa: BLE001
            logger.debug("刪除進度訊息失敗（忽略）：%s", e)
        finally:
            self.msg = None


async def schedule_auto_checkin(user_id: int, user_name: str, channel_id: int,
                                intensity: int, trigger_text: str,
                                guild_id: int | None = None) -> None:
    """情緒訊號 → 排一次事後追蹤關心，時間挑他平常會在線的時段。

    這裡只負責「排」，真正要不要送由投遞時的治理閘門再判斷一次 ——
    因為從現在到那個時間之間，他可能已經自己回來聊了。
    """
    # 主動關心按伺服器開關 —— 有些社群不希望機器人自己跑去找人
    if not (config.AGENT_ENABLED and gconf.get(guild_id, "AUTO_CHECKIN_ENABLED")):
        return
    if intensity < config.AUTO_CHECKIN_MIN_INTENSITY:
        return

    enabled, last_proactive, _seen = await reminders.get_prefs(user_id)
    if not enabled:
        return
    if last_proactive and (datetime.now() - last_proactive) < timedelta(
            days=config.AUTO_CHECKIN_MIN_GAP_DAYS):
        return
    if await reminders.has_pending_auto_checkin(user_id):
        return   # 已經排了一次，不要疊

    # 只主動關心奈奈真的認識的人，避免對整個伺服器發訊息
    if config.AUTO_CHECKIN_REQUIRE_MEMORY:
        try:
            if not await memory.list_memories(user_id):
                return
        except Exception:  # noqa: BLE001
            return

    not_before = datetime.now() + timedelta(hours=config.AUTO_CHECKIN_DELAY_HOURS)
    due = await reminders.next_active_time(user_id, not_before)
    rid, err = await reminders.add(
        user_id, user_name, channel_id,
        trigger_text[:150] or "關心", due, "none", kind="auto_checkin",
    )
    if err:
        logger.debug("自動關心未排入：%s", err)
        return
    logger.info("💛 已排自動關心 #%s │ %s │ %s（情緒強度 %d）",
                rid, user_name, due.strftime("%m-%d %H:%M"), intensity)


_ECHO_HEAD_RE = re.compile(r"^\s*\[[^\]\n]{1,80}\]\s*說\s*[:：]\s*")
_SEP_LINE_RE = re.compile(r"^\s*(?:-{3,}|—{2,}|\*{3,}|={3,}|─{3,})\s*$")


def strip_echo(text: str, content: str) -> str:
    """砍掉模型偶爾複製在回覆開頭的 `[暱稱] 說：原訊息`。

    Gemma 有時會把 `[暱稱] 說：` 當成要照抄的文件標頭 —— 先把使用者那句話
    重述一遍、加一條 `---`，才開始回答。實測同一句話三次有兩次會這樣。
    system prompt 已經明確交代不要這麼做，這裡是它沒聽話時的保險。

    抓不準邊界時一律原樣送出 —— 寧可讓他看到複述，也不要把真正的回覆剪掉。
    """
    if not text:
        return text
    m = _ECHO_HEAD_RE.match(text)
    if not m:
        return text          # 快路徑：正常回覆不會以這個開頭

    rest = text[m.end():]

    # 用原訊息的尾巴定位複述到哪裡結束。忽略空白比對 —— 模型常把換行併成空格，
    # 而使用者的訊息本身可能有空行，單純切「第一個空行」會切不乾淨。
    flat: list[str] = []
    pos_map: list[int] = []
    for i, ch in enumerate(rest):
        if not ch.isspace():
            flat.append(ch)
            pos_map.append(i)
    tail = re.sub(r"\s+", "", content or "")[-12:]

    cut = -1
    if tail:
        found = "".join(flat).find(tail)
        if found >= 0:
            cut = pos_map[found + len(tail) - 1] + 1
    if cut < 0:
        blank = rest.find("\n\n")     # 定位不到 → 退回切第一個空行
        cut = blank if blank >= 0 else -1
    if cut < 0:
        return text

    lines = rest[cut:].lstrip().split("\n")
    while lines and (not lines[0].strip() or _SEP_LINE_RE.match(lines[0])):
        lines.pop(0)          # 複述後面常跟一條分隔線
    body = "\n".join(lines).strip()

    if not body:
        return text           # 整則都只是複述 → 原樣送出，別送空訊息
    logger.info("✂️ 砍掉回覆開頭的複述（%d → %d 字）", len(text), len(body))
    return body


async def recall_memory(user_id: int, content: str) -> str:
    """撈出跟這句話相關的長期記憶，組成要附在 system prompt 後面的區塊。"""
    if not config.MEMORY_ENABLED or not content:
        return ""
    try:
        hits = await memory.recall(user_id, content)
        # 跨用戶（共享）記憶：關於群組/大家的事，所有人聊天時都帶上
        if config.MEMORY_SHARED_ENABLED and user_id != config.MEMORY_SHARED_ID:
            shared = await memory.recall(config.MEMORY_SHARED_ID, content)
            have = {h.id for h in hits}
            hits = hits + [h for h in shared if h.id not in have]
    except Exception as e:  # noqa: BLE001
        logger.warning("讀取長期記憶失敗：%s", e)
        return ""
    if hits:
        logger.info("🧠 想起 %d 則（含共享）關於 %s 的事", len(hits), user_id)
    return memory.format_for_prompt(hits)


async def learn_from(user_id: int, user_name: str, user_text: str, reply: str) -> None:
    """背景任務：從這一輪對話抽出值得長期記住的事。失敗只記 log，不影響聊天。"""
    if not config.MEMORY_ENABLED:
        return
    if len(user_text.strip()) < config.MEMORY_MIN_CHARS:
        return   # 太短（「你好」「嗯」）不值得跑一次 LLM
    try:
        items = await llm_client.extract_memories(f"[{user_name}] 說：{user_text}")
        if not items:
            return
        # 分流：關於群組/大家的存共享名下，個人私事存個人名下
        personal = [i for i in items if not i.get("shared")]
        shared = [i for i in items if i.get("shared")]
        if personal:
            n = await memory.remember(user_id, user_name, personal)
            if n:
                logger.info("🧠 記住 %d 則（個人）│ %s │ %s", n, user_name,
                            "；".join(i.get("content", "")[:40] for i in personal))
        if shared and config.MEMORY_SHARED_ENABLED:
            n = await memory.remember(config.MEMORY_SHARED_ID, "大家", shared)
            if n:
                logger.info("🌐 記住 %d 則（共享）│ %s", n,
                            "；".join(i.get("content", "")[:40] for i in shared))
    except Exception as e:  # noqa: BLE001
        logger.warning("記憶抽取失敗：%s", e)


async def _noop_pair() -> tuple[str, str]:
    """給 asyncio.gather 用的空佔位（已經讀了連結就不再搜尋）。"""
    return "", ""


async def maybe_fetch_urls(content: str, progress: "Progress | None" = None) -> tuple[str, list[str]]:
    """使用者訊息裡有網址就抓回來讀。回傳 (要塞進 prompt 的區塊, 圖片 data URI)。

    SSRF 防護在 webfetch 裡（擋私有位址 + 逐跳驗證轉址）—— 這台機器上跑著
    一堆內部服務，沒擋的話貼 http://127.0.0.1:10003 就能叫奈奈幫忙偵察內網。
    """
    if not config.FETCH_URL_ENABLED or not content:
        return "", []

    urls = webfetch.find_urls(content)
    if not urls:
        return "", []

    if progress is not None:
        shown = urls[0].split("//", 1)[-1][:45]
        more = f" 等 {len(urls)} 個連結" if len(urls) > 1 else ""
        await progress.set(f"🔗 正在讀取 {shown}{more}…")

    pages = await webfetch.fetch_all(urls)
    ok = [p for p in pages if not p.error]
    logger.info("🔗 讀取連結 │ %d 個成功 / %d 個", len(ok), len(pages))

    images: list[str] = []
    for p in pages:
        for uri in (p.images or []):
            if len(images) < config.MAX_IMAGES_PER_MESSAGE:
                images.append(uri)
    return webfetch.format_for_prompt(pages), images


async def _run_search(query: str, progress: "Progress | None") -> str:
    """實際執行搜尋，並更新階段提示。"""
    if progress is not None:
        await progress.set(f"🔎 正在上網查「{query[:40]}」…")
    results = await websearch.search(query)
    if progress is not None:
        await progress.set(
            f"🔎 找到 {len(results)} 筆資料，正在讀…" if results
            else f"🔎 沒查到「{query[:30]}」的結果…"
        )
    return websearch.format_for_prompt(query, results)


async def maybe_search(content: str, progress: "Progress | None" = None) -> tuple[str, str]:
    """判斷這句話要不要上網。回傳 (搜尋結果區塊, 要交給瀏覽器做的事)。

    兩段式，為了不讓「陪聊」這條主線白白多花一次 LLM 呼叫：
      1. 明確講「查一下 / 搜尋 / google」→ 直接搜，關鍵字就是去掉觸發詞的剩餘部分
      2. 看起來像在問資訊（有問號、什麼、最新…）→ 才問模型要不要上網
      3. 其餘（訴苦、打招呼、閒聊）→ 完全不碰網路

    第 2 步那次呼叫**同時**判斷「這是查資料還是要動手操作網站」——
    搭同一次便車，不為了「要不要開瀏覽器」另外打一次模型。
    """
    if not config.WEB_SEARCH_ENABLED or not content:
        return "", ""

    lowered = content.lower()

    # ① 明確要求
    for kw in config.SEARCH_TRIGGERS:
        if kw in lowered:
            query = re.sub(re.escape(kw), " ", content, flags=re.IGNORECASE)
            for extra in ("奈奈", "nana", "幫我", "一下", "好嗎", "好不好", "謝謝"):
                query = re.sub(re.escape(extra), " ", query, flags=re.IGNORECASE)
            query = re.sub(r"\s+", " ", query).strip(" ，。,.?？!！")
            if not query:
                return "", ""
            logger.info("🔎 明確要求搜尋 │ %s", query[:60])
            return await _run_search(query, progress), ""

    # ② 像在問資訊 → 交給模型判斷（順便判斷要不要開瀏覽器）
    if not any(h in lowered for h in config.QUESTION_HINTS):
        return "", ""

    need, query, want_browser, browse_task = await llm_client.decide_search(content)

    if want_browser and config.BROWSER_ENABLED:
        logger.info("🖥️ 模型判定要動手操作網站 │ %s%s", browse_task[:60],
                    f" │ 搜「{query}」" if query else "")
        # 用 \x00 把「任務」和「搜尋關鍵字」串在一起帶回去（呼叫端會拆開）
        return "", f"{browse_task}\x00{query}"
    if not need:
        return "", ""

    logger.info("🔎 模型判定需要搜尋 │ %s", query[:60])
    return await _run_search(query, progress), ""


async def handle_direct_conversation(
    message: discord.Message,
    replied: discord.Message | None = None,
):
    """處理使用者主動發起的對話（@提及、回覆、私訊、關鍵字）

    replied 是使用者用「回覆」指著的那則訊息（on_message 已經解析過就直接傳進來，
    省一次 API）。沒帶的話這裡自己補 —— !nana 前綴指令那條路不會帶。
    """
    content = message.content
    for mention in message.mentions:
        if mention == bot.user:
            # 奈奈自己的 @提及直接移除（使用者 @奈奈 只是為了觸發對話）
            content = content.replace(f"<@{mention.id}>", "").replace(f"<@!{mention.id}>", "")
        else:
            # 其他人的 @提及換成暱稱，讓 LLM 知道在講誰
            name = mention.display_name
            content = content.replace(f"<@{mention.id}>", name).replace(f"<@!{mention.id}>", name)
    content = content.strip()

    if replied is None and message.reference is not None:
        replied = await resolve_reference(message)

    progress = Progress(message.channel)

    # ── 讀取附件（文字檔 / 圖片 / PDF）──
    if config.ATTACHMENT_ENABLED and message.attachments:
        names = "、".join(a.filename for a in message.attachments[:3])
        if len(message.attachments) > 3:
            names += f" 等 {len(message.attachments)} 個檔案"
        await progress.set(f"📎 正在讀取 {names}…")
    bundle = await attachments.collect(message)

    # ── 被回覆的那則訊息（內容 + 裡面的圖片）──
    reply_block, reply_hint, reply_images = await build_reply_context(replied)

    if not content:
        if bundle.has_content:
            content = "（傳了附件過來）"
        elif reply_block:
            content = "（他回覆了那則訊息，但沒有多說什麼）"
        else:
            content = "你好"

    user_id = message.author.id
    channel_id = getattr(message.channel, 'id', 0)
    session = conv_manager.get_session(user_id, channel_id)

    logger.info(
        "💬 對話 │ %s (%d): %s%s%s",
        message.author.display_name,
        user_id,
        content[:80],
        f" │ 附件 {bundle.summary()}" if bundle.has_any else "",
        f" │ ↩ 回覆 {replied.author.display_name}" if reply_block and replied else "",
    )

    user_name = message.author.display_name
    chat_content = f"[{user_name}] 說：{content}"

    # ── Agent 工具（提醒等）──
    # 放在讀連結／搜尋之前：如果這句話是要設提醒，就不必再去抓網頁或搜尋了。
    # 管理員 @某人 → 可幫那個人設提醒
    target_user = next(
        (m for m in message.mentions if m != bot.user and not getattr(m, "bot", False)),
        None,
    )
    # ── 這件事是幫誰辦的 ──
    # 兩種講法都認：「幫 @虫合 掛號」（@提及）、或是回覆虫合的訊息說「幫他掛號」。
    # 要資料／要確認時會 tag 這個人，他回的話也能接回任務（見 browser.Session）。
    delegate = target_user
    if delegate is None and replied is not None:
        author = replied.author
        if author != bot.user and not getattr(author, "bot", False) \
                and author.id != message.author.id:
            delegate = author

    is_admin = bool(message.guild and message.author.guild_permissions.manage_guild)
    is_admin_full = bool(message.guild and message.author.guild_permissions.administrator)
    agent_text = content
    if target_user:   # 把 @提及換成名字，免得 <@id> 干擾 LLM 解析
        for tag in (f"<@{target_user.id}>", f"<@!{target_user.id}>"):
            agent_text = agent_text.replace(tag, target_user.display_name)
    # 最近做過的瀏覽任務：「換一間」「再試一次」這種跟進的話本身沒有資訊，
    # 要把上一個任務給模型看它才知道在講什麼（也才會重新開一個任務而不是純聊天）。
    last_browse = ""
    if config.BROWSER_ENABLED:
        recent = browser.recent_task(user_id)
        if recent:
            last_browse = (f"{recent['task']}（結果：{recent['status']}"
                           f"{'／' + recent['summary'][:80] if recent['summary'] else ''}）")

    # ── 他是不是在用講的改設定 ──
    # 管理員才會走到這條（權限在裡面檢查）。接手了就不再走一般聊天。
    if await handle_settings_talk(message, agent_text):
        await progress.clear()
        session.add_message("user", f"[{user_name}] 說：{content}")
        return
    # 不是管理員、但話聽起來是在要她改設定 → 不另外打模型，
    # 搭等一下那次聊天的便車，讓她自己講清楚這要管理員才改得動
    settings_note = ""
    if (config.SETTINGS_NL_ENABLED and message.guild is not None
            and not is_admin_full and settings_nl.looks_like(agent_text)):
        settings_note = ("\n\n## 說明\n他聽起來可能是想請你改這個伺服器的設定。"
                         "如果是的話，跟他說這要**管理員**才改得動，"
                         "請他找管理員、或請管理員直接跟你講一聲就可以了。"
                         "如果他其實不是在講設定，就當沒看到這段，正常回他。")

    agent_result = await agent.handle(
        agent_text, user_id=user_id, user_name=user_name, channel_id=channel_id,
        target_user_id=(target_user.id if target_user else None),
        target_user_name=(target_user.display_name if target_user else None),
        is_admin=is_admin, last_browse=last_browse,
    )
    # agent 接下了瀏覽任務 → 背景開瀏覽器，這條路先讓奈奈回一句「我去看看」。
    # 權限不足時不啟動，但仍讓她用自己的話講（context 已經交代她要說什麼）。
    browse_started = False
    if agent_result.browse_task:
        allowed = True
        if config.BROWSER_ADMIN_ONLY:
            perms = getattr(message.author, "guild_permissions", None)
            allowed = bool(perms and perms.manage_guild)
        if allowed:
            browse_started = True
            # 模型有時會漏掉 url 欄位 —— 使用者訊息裡有網址就直接用，
            # 不然會退回「先去搜」，變成把他貼的網址拿去搜尋
            browse_url = agent_result.browse_url
            if not browse_url:
                found = webfetch.find_urls(content)
                if found:
                    browse_url = found[0]
                    logger.info("🖥️ 模型沒給網址，改用訊息裡的：%s", browse_url)
            asyncio.create_task(run_browse_task(
                message.channel, user_id,
                agent_result.browse_task, browse_url,
                delegate_id=(delegate.id if delegate else None),
                delegate_name=(delegate.display_name if delegate else ""),
                search_hint=agent_result.browse_query))
        else:
            agent_result = agent.AgentResult(
                handled=True,
                context="（瀏覽器操作只開放給管理員，跟他說你這件事沒辦法幫他做）")

    # ── 投票 ──
    # 這三條都會自己回話（確認卡／結果／人數），所以直接結束這一輪
    if agent_result.poll is not None:
        await progress.clear()
        session.add_message("user", f"[{user_name}] 說：{content}")
        await handle_poll_request(message, agent_result.poll)
        return
    if agent_result.poll_seats is not None:
        await progress.clear()
        if await handle_poll_seats(message, agent_result.poll_seats):
            session.add_message("user", f"[{user_name}] 說：{content}")
            return
    if agent_result.poll_end:
        await progress.clear()
        session.add_message("user", f"[{user_name}] 說：{content}")
        await handle_poll_end(message, agent_result.poll_end)
        return
    if agent_result.poll_status:
        await progress.clear()
        session.add_message("user", f"[{user_name}] 說：{content}")
        await handle_poll_status(message, agent_result.poll_status)
        return

    if agent_result.reply:
        await progress.clear()
        session.add_message("user", f"[{user_name}] 說：{content}")
        session.add_message("assistant", agent_result.reply)
        await send_long_message(message.channel, agent_result.reply, reference=message)
        return

    # ── 撈長期記憶 + 讀連結 + 需要的話上網查 ──
    # 有貼連結就以連結為準，不再另外搜尋 —— 對方已經指定要看哪一頁了。
    async with message.channel.typing():
        fetch_block, fetch_images = await maybe_fetch_urls(content, progress)
        memory_context, (search_block, auto_browse) = await asyncio.gather(
            recall_memory(user_id, _recall_query(content, reply_block)),
            maybe_search(content, progress)
            if not fetch_block and not browse_started else _noop_pair(),
        )

    # ── 模型判定這件事要「動手操作網站」才辦得到 → 開瀏覽器 ──
    # agent 那條路已經接下任務時就不重複開（browse_started）。
    if auto_browse and not browse_started and config.BROWSER_ENABLED:
        allowed = True
        if config.BROWSER_ADMIN_ONLY:
            perms = getattr(message.author, "guild_permissions", None)
            allowed = bool(perms and perms.manage_guild)
        if allowed:
            auto_task, _, auto_query = auto_browse.partition("\x00")
            asyncio.create_task(run_browse_task(
                message.channel, user_id, auto_task,
                delegate_id=(delegate.id if delegate else None),
                delegate_name=(delegate.display_name if delegate else ""),
                search_hint=auto_query))
            extra_browse_note = (
                f"\n\n## 你正在幫他做的事\n你判斷這件事要真的上網站操作才辦得到，"
                f"已經開瀏覽器去做了：{auto_browse}\n"
                f"先回一句簡短的「我去幫你看看」讓他知道，**不要說你已經做完**，"
                f"也不要編造結果 —— 做完會另外傳截圖給他。")
        else:
            extra_browse_note = ("\n\n## 說明\n他這件事需要你上網站操作，"
                                 "但這個功能只開放給管理員，跟他說你沒辦法幫他做。")
    else:
        extra_browse_note = ""

    # 網頁裡的圖片（PDF 掃描頁、圖片連結）併進附件的圖片清單一起送
    for uri in fetch_images:
        if len(bundle.images) < config.MAX_IMAGES_PER_MESSAGE:
            bundle.images.append(("網頁圖片", uri))

    # 被回覆訊息裡的圖片也一起送
    for name, uri in reply_images:
        if len(bundle.images) < config.MAX_IMAGES_PER_MESSAGE:
            bundle.images.append((f"被回覆的圖片：{name}", uri))

    # 送給模型的 content：純文字，或含圖片的 content blocks
    payload = attachments.build_content(
        chat_content + reply_block + fetch_block + search_block, bundle
    )

    # 存進歷史的是乾淨的原句 —— 圖片 base64 和搜尋結果都不進 history，
    # 否則每一輪都會重送，context 很快就爆。
    history_text = chat_content
    if bundle.has_content:
        history_text = f"{history_text} {bundle.placeholder()}".strip()
    if reply_hint:
        # 引用全文不進歷史，只留一行提示，後面幾輪才知道剛剛在講哪則訊息
        history_text = f"{reply_hint}{history_text}"
    session.add_message("user", history_text)

    # 檔案指引只在真的有附件時才加 —— 常駐在 system prompt 會讓模型一直惦記著
    # 檔案，連暱稱裡長得像檔名的字（例如「【窮鬼】vito.ipynb」）都會被當成附件。
    extra_prompt = memory_context
    if bundle.has_any:
        extra_prompt += config.ATTACHMENT_PROMPT
    # agent 已經把事情做完了，把結果交給奈奈用自己的語氣講出來
    if agent_result.context:
        extra_prompt += f"\n\n## 你剛剛幫他做的事\n{agent_result.context}"
    # 自動判定要開瀏覽器時，讓她知道自己已經去做了（別讓她編造結果）
    extra_prompt += extra_browse_note
    extra_prompt += settings_note

    # 剛剛才上網看過的內容 —— 帶著它，追問才答得出來。
    # 少了這段的話：她捲完整個網站、截圖也傳了，使用者追問「那個演算法有什麼特點」
    # 她卻回「我還沒看到你的演算法內容」。
    if config.BROWSER_ENABLED:
        seen = browser.recent_task(user_id)
        if seen and seen.get("text"):
            extra_prompt += (
                f"\n\n## 你剛剛上網看到的內容\n"
                f"（你去做的事：{seen['task']}）\n"
                f"（網址：{seen.get('url', '')}）\n"
                f"{seen['text'][:2500]}\n\n"
                f"他如果追問這一頁上的東西（上面某個項目、某段內容的細節），"
                f"**就用上面這些內容回答，不要說你沒看到** —— 你剛剛才看完。\n"
                f"上面真的找不到答案時，才說要再去那一頁看一次。")

    async with message.channel.typing():
        if progress.msg is not None:
            await progress.set("💭 正在想怎麼回你…")
        response = await llm_client.generate_support_response(
            user_message=payload,
            conversation_history=session.history[:-1],
            memory_context=extra_prompt,
            guild_id=getattr(message.guild, "id", None),
        )

        # 圖片送失敗（例如 webp 這種 stb_image 不吃的格式）→ 退成純文字再試一次
        if not response and bundle.images:
            logger.warning("含圖片的請求失敗，改用純文字重試（%d 張圖）", len(bundle.images))
            fallback = attachments.strip_images(payload)
            fallback += f"\n\n（附帶了 {len(bundle.images)} 張圖片，但這次沒能看到）"
            response = await llm_client.generate_support_response(
                user_message=fallback,
                conversation_history=session.history[:-1],
                memory_context=extra_prompt,
                guild_id=getattr(message.guild, "id", None),
            )

    await progress.clear()

    # 模型有時會先把他那句話抄一遍才開始回答，砍掉再送出
    response = strip_echo(response, content)

    if response:
        session.add_message("assistant", response)
        await send_long_message(message.channel, response, reference=message)
        # 記憶抽取放背景跑 —— 回覆已經送出去了，不讓它影響回話速度
        asyncio.create_task(
            learn_from(user_id, user_name, content, response)
        )
    else:
        await message.reply(
            f"抱歉，{config.BOT_NAME}現在頭有點暈，等一下再試試好嗎？😵‍💫",
            mention_author=False,
        )


# ═══════════════════════════════════════════════════════
# 被動情緒偵測（所有訊息）
# ═══════════════════════════════════════════════════════


async def handle_emotion_detection(message: discord.Message):
    """偵測所有訊息中的情緒（同一次判斷順便決定要不要按表情）

    危險訊息偵測和表情判斷共用這一次模型呼叫 —— 同一則訊息只檢測一次，
    不會為了表情再打一次（見 config.EMOTION_REACTION_ADDENDUM）。
    """
    if config.MONITORED_CHANNELS and message.channel.id not in config.MONITORED_CHANNELS:
        # 這個頻道不做情緒偵測 → 沒有可以搭便車的判斷，表情走自己那條路
        asyncio.create_task(reactions.maybe_react(message))
        return

    content = message.content.strip()
    if not content:
        return

    if content.startswith(("!", "/", "http", "```")):
        return

    user_name = message.author.display_name
    # 版規判斷**搭這一次的便車**（這個專案的慣例：同一則訊息只打一次模型）。
    # guard_system 回空字串就代表這則不用判，那一次呼叫維持原樣。
    guard_sys, guard_imgs = "", []
    try:
        guard_sys = await guard.guard_system(message)
        if guard_sys:
            guard_imgs = await guard.guard_images(message)
    except Exception as e:  # noqa: BLE001
        logger.debug("🛡️ 組版規判斷失敗（忽略）：%s", e)

    # 「要不要跟著加入這個話題」也搭同一次的便車（見 chime.py）。
    # 冷卻沒過、負面字眼、她剛講過話 → 回空字串，那一次呼叫維持原樣。
    chime_sys = ""
    try:
        chime_sys = await chime.chime_system(message)
    except Exception as e:  # noqa: BLE001
        logger.debug("🎈 組加入話題判斷失敗（忽略）：%s", e)

    # 「這則需不需要補一段說明」同理（見 explain.py）。
    explain_sys = ""
    try:
        explain_sys = await explain.explain_system(message)
    except Exception as e:  # noqa: BLE001
        logger.debug("🔍 組科普判斷失敗（忽略）：%s", e)

    # 圖片只收一次，兩邊共用 —— 版規要看藥板照片，科普要看截圖裡的公式
    if not guard_imgs and explain_sys and message.attachments:
        try:
            guard_imgs = await explain.images(message)
        except Exception as e:  # noqa: BLE001
            logger.debug("🔍 讀圖片失敗（忽略）：%s", e)

    emotion_result = await llm_client.detect_emotion(
        f"[{user_name}] 說：{content}",
        # 讓它知道最近已經給過這個人哪些表情，別一直重複同一個
        extra_system=reactions.avoid_hint(message.author.id),
        guard_system=guard_sys,
        chime_system=chime_sys,
        explain_system=explain_sys,
        images=guard_imgs,
    )
    if not emotion_result:
        return

    # 版規那塊（判不出來就什麼都不做）
    if guard_sys:
        try:
            await handle_guard(message, guard.read_verdict(emotion_result))
        except Exception as e:  # noqa: BLE001
            logger.warning("🛡️ 版規處置失敗：%s", e)

    needs_support = emotion_result.get("needs_support", False)
    intensity = emotion_result.get("intensity", 1)
    emotion = emotion_result.get("emotion", "中性")
    is_danger = emotion_result.get("is_danger", False)
    reason = emotion_result.get("reason", "")

    # ── 表情回應 ──
    # 用剛剛那次判斷的結果，模型說不用按就不按。放背景跑，不擋下面的關懷回覆。
    # already_decided=True：這次判斷是搭便車來的，不必再過「問模型的節流」那關，
    # 但同串／同頻道的上下文規則照樣要過（那才是防刷表情的部分）。
    # is_danger 時無論模型說什麼都不按：prompt 已經交代過，這裡再擋一次，
    # 萬一模型出錯也絕不會在「想死」的訊息上按表情。
    picks = emotion_result.get("emojis") if emotion_result.get("react") else None
    if picks and not is_danger and reactions.wants_reaction(message, already_decided=True):
        asyncio.create_task(reactions.apply(message, picks))

    logger.info(
        "🔍 情緒偵測 │ %s: %s (強度 %d, 支持: %s, 危險: %s) │ %s",
        message.author.display_name,
        emotion,
        intensity,
        needs_support,
        is_danger,
        content[:60],
    )

    # ── 偶爾加入話題／自動科普 ──
    # 放背景跑，不擋下面的關懷回覆。**兩者互斥** —— 同一則訊息不會又祝賀
    # 又上課；要不要真的講話由各自的 approve 把關（負面情緒、needs_support、
    # is_danger 一律不講）。
    if chime_sys or explain_sys:
        asyncio.create_task(handle_sidenote(
            message, emotion_result, chime_sys, explain_sys, guard_imgs))

    # ── 危險訊息：立即警告（不受冷卻限制）──
    if is_danger:
        await send_danger_alert(message, emotion, intensity, reason)

    # ── 排一次事後追蹤關心 ──
    # 跟下面的「立即回覆」是兩回事，所以放在 EMOTION_AUTO_REPLY 檢查之前：
    # 立即回覆可能被關掉，但過幾小時回頭關心一下仍然有價值。
    if needs_support:
        await schedule_auto_checkin(
            message.author.id, message.author.display_name,
            message.channel.id, intensity, content,
            guild_id=getattr(message.guild, "id", None),
        )

    # ── 情緒支持回覆 ──
    if not needs_support or intensity < getattr(config, "EMOTION_THRESHOLD", 2) or not getattr(config, "EMOTION_AUTO_REPLY", True):
        return

    session = conv_manager.get_session(message.author.id, message.channel.id)
    if not session.can_auto_reply():
        return

    session.mark_auto_replied()

    user_name = message.author.display_name
    emotion_context = (
        f"（系統提示：偵測到使用者的情緒為「{emotion}」，強度 {intensity}/5。"
        f"請溫柔地主動關心對方，不要提到你是透過偵測得知的。"
        f"自然地加入對話，就像一個朋友剛好看到訊息一樣。）"
    )

    async with message.channel.typing():
        response = await llm_client.generate_support_response(
            user_message=f"[{user_name}] 說：{content}\n\n{emotion_context}",
            guild_id=getattr(message.guild, "id", None),
        )

    response = strip_echo(response, content)

    if response:
        if intensity >= 4:
            await send_long_message(message.channel, response, reference=message)
        else:
            await send_long_message(message.channel, response)
        logger.info("💛 已主動關懷 %s", message.author.display_name)


# ═══════════════════════════════════════════════════════
# 偶爾加入話題 🎈
# ═══════════════════════════════════════════════════════


async def handle_sidenote(message: discord.Message, emotion_result: dict,
                          chime_sys: str, explain_sys: str,
                          imgs: list[str] | None = None):
    """她要不要自己講一句 —— 加入話題，或補一段科普。

    **兩者互斥，而且加入話題優先。** 同一則訊息不可能又祝賀又上課；
    真要選的話，氣氛對的時候湊一句比補知識重要（而且科普那條的冷卻比較短，
    這次沒講到下一題還有機會）。
    """
    spoke = False
    if chime_sys:
        spoke = await handle_chime(message, emotion_result)
    if explain_sys and not spoke:
        await handle_explain(message, emotion_result, imgs)


async def handle_explain(message: discord.Message, emotion_result: dict,
                         imgs: list[str] | None = None) -> bool:
    """有人問了問題／提到知識點 → 自己補一段說明。

    判斷（含「這題我有沒有把握」）已經在情緒偵測那一次做完了。
    這裡做三件事：程式把關 → 沒把握先上網查 → 把那段寫出來貼上去。
    """
    try:
        verdict = explain.read_verdict(emotion_result)
        allowed = explain.approve(message, verdict, emotion_result)
        if not allowed.ok:
            if verdict is not None and verdict.worth:
                logger.info("🔍 想補充但沒讓她講：%s │ %s",
                            allowed.why, (verdict.topic or "")[:40])
            return False

        verdict.images = list(imgs or [])
        # 模型自己說沒把握 → 先查過再寫（查不到就照常用自己知道的講）
        source_block = await explain.sources(verdict)

        async with message.channel.typing():
            note = await explain.write_note(message, verdict, source_block)
        if not note:
            explain.release(message)
            logger.debug("🔍 寫不出補充內容，放棄")
            return False

        await send_long_message(message.channel, note, reference=message)
        logger.info("🔍 自動科普 │ %s │ %s（%.0f%%%s）│ %d 字",
                    getattr(message.channel, "name", "?"),
                    verdict.topic, verdict.confidence * 100,
                    "，查過資料" if source_block else "", len(note))
        return True
    except discord.HTTPException as e:
        explain.release(message)
        logger.warning("🔍 科普送出失敗：%s", e)
    except Exception as e:  # noqa: BLE001
        explain.release(message)
        logger.warning("🔍 自動科普失敗（忽略）：%s", e)
    return False


async def handle_chime(message: discord.Message, emotion_result: dict) -> bool:
    """沒人叫她，但大家正在為一件事高興 → 跟著說一句。

    判斷已經在情緒偵測那一次做完了（同一則訊息只打一次模型），這裡只負責
    「程式這關過不過」以及「真的要講的話，把那句話寫出來」。

    任何例外都只留 log —— 插話是加分項，絕對不能影響她的本業。
    """
    try:
        verdict = chime.read_verdict(emotion_result)
        allowed = chime.approve(message, verdict, emotion_result)
        if not allowed.ok:
            if verdict is not None and verdict.join:
                logger.info("🎈 想加入但沒讓她講：%s │ %s",
                            allowed.why, (message.content or "")[:40])
            return False

        # 到這裡才會第二次打模型 —— 以預設的冷卻來算，一個頻道一天最多 4 次
        line = await chime.write_line(message, verdict)
        if not line:
            chime.release(message)      # 沒寫出東西就把名額還回去
            logger.debug("🎈 寫不出要說的那句，放棄")
            return False

        await message.channel.send(
            line, allowed_mentions=discord.AllowedMentions.none())
        logger.info("🎈 加入話題 │ %s │ %s（%.0f%%）│ %s",
                    getattr(message.channel, "name", "?"),
                    verdict.kind, verdict.confidence * 100, line)
        return True
    except discord.HTTPException as e:
        chime.release(message)
        logger.warning("🎈 插話送出失敗：%s", e)
    except Exception as e:  # noqa: BLE001
        chime.release(message)
        logger.warning("🎈 加入話題失敗（忽略）：%s", e)
    return False


# ═══════════════════════════════════════════════════════
# 危險訊息警告
# ═══════════════════════════════════════════════════════


async def send_danger_alert(
    message: discord.Message,
    emotion: str,
    intensity: int,
    reason: str,
):
    """發送危險訊息警告到**這個伺服器自己的**警告頻道"""
    alert_id = gconf.get(getattr(message.guild, "id", None), "ALERT_CHANNEL_ID")
    if not alert_id:
        logger.warning("⚠️ 偵測到危險訊息但這個伺服器沒設警告頻道")
        return

    alert_channel = bot.get_channel(alert_id)
    if not alert_channel:
        logger.error("❌ 找不到警告頻道 ID: %d", alert_id)
        return
    stats.bump(stats.ALERTS)

    embed = discord.Embed(
        title="🚨 危險訊息警告",
        description="偵測到可能包含自傷或危險訊號的訊息，請管理員關注。",
        color=0xFF0000,
        timestamp=datetime.utcnow(),
    )
    embed.add_field(
        name="👤 使用者",
        value=f"{message.author.mention} (`{message.author.display_name}`)",
        inline=True,
    )
    embed.add_field(
        name="📍 頻道",
        value=f"{message.channel.mention}" if hasattr(message.channel, "mention") else "私訊",
        inline=True,
    )
    embed.add_field(
        name="😢 偵測到的情緒",
        value=f"{emotion}（強度 {intensity}/5）",
        inline=True,
    )

    msg_preview = message.content[:500]
    if len(message.content) > 500:
        msg_preview += "..."
    embed.add_field(name="💬 訊息內容", value=f"```{msg_preview}```", inline=False)
    embed.add_field(name="🔍 判斷原因", value=reason or "無", inline=False)

    if message.guild:
        embed.add_field(
            name="🔗 訊息連結",
            value=f"[點擊跳轉]({message.jump_url})",
            inline=False,
        )

    embed.set_footer(text="⚠️ 請管理員盡速確認 │ 安心專線 1925 ｜ 生命線 1995")

    try:
        await alert_channel.send(embed=embed)
        logger.warning("🚨 已發送危險訊息警告 │ %s", message.author.display_name)
    except Exception as e:
        logger.error("❌ 發送警告失敗: %s", e)

    # 在原頻道溫柔回覆
    try:
        await message.reply(
            f"嘿，我看到你的訊息了。不管你現在經歷什麼，你都不是一個人 💛\n\n"
            f"如果你正在很痛苦的狀態，請撥打以下專線：\n"
            f"📞 **安心專線 1925**（24小時）\n"
            f"📞 **生命線 1995**\n"
            f"📞 **張老師專線 1980**\n\n"
            f"我在這裡陪你，隨時都可以找我說話 🌸",
            mention_author=False,
        )
    except Exception as e:
        logger.error("❌ 無法回覆危險訊息: %s", e)


# ═══════════════════════════════════════════════════════
# 斜線指令（py-cord 風格）
# ═══════════════════════════════════════════════════════


@bot.slash_command(name="chat", description=f"和{config.BOT_NAME}聊天 💬")
@discord.option("message", type=str, description="你想對奈奈說的話")
async def slash_chat(
    ctx: discord.ApplicationContext,
    message: str,
):
    """透過斜線指令和奈奈聊天"""
    user_id = ctx.author.id
    channel_id = ctx.channel_id or 0
    session = conv_manager.get_session(user_id, channel_id)

    logger.info("💬 /chat │ %s: %s", ctx.author.display_name, message[:80])

    session.add_message("user", message)
    await ctx.defer()

    response = await llm_client.generate_support_response(
        user_message=message,
        conversation_history=session.history[:-1],
        guild_id=ctx.guild_id,
    )

    if response:
        session.add_message("assistant", response)
        await ctx.followup.send(response)
    else:
        await ctx.followup.send(
            f"抱歉，{config.BOT_NAME}現在頭有點暈，等一下再試試好嗎？😵‍💫"
        )


@bot.slash_command(name="mood", description="取得一則心情小提醒 🌈")
async def slash_mood(ctx: discord.ApplicationContext):
    import random

    tips = [
        "🌿 試著深呼吸 3 次，慢慢吸氣、慢慢吐氣",
        "☕ 給自己泡一杯溫暖的飲料吧",
        "🎵 聽一首你喜歡的歌",
        "🚶 起身走動一下，看看窗外的風景",
        "📝 把現在的心情寫下來，不管寫什麼都好",
        "💤 如果累了，允許自己休息一下",
        "🌸 跟一個你信任的人聊聊天",
        "🎨 做一件讓你感到快樂的小事",
        "🌙 今晚早點睡，明天又是新的一天",
        "🤗 給自己一個擁抱，你已經很努力了",
    ]

    embed = discord.Embed(title="🌈 心情小提醒", description=random.choice(tips), color=0x87CEEB)
    embed.set_footer(text=f"— {config.BOT_NAME} 💛")
    await ctx.respond(embed=embed)


@bot.slash_command(name="reset", description="重置和奈奈的對話記錄 🔄")
async def slash_reset(ctx: discord.ApplicationContext):
    conv_manager.clear_session(ctx.author.id, ctx.channel_id or 0)
    note = ""
    if config.MEMORY_ENABLED:
        note = "\n（長期記憶還留著，要一起清請用 `/forget`）"
    await ctx.respond(
        f"好的，{config.BOT_NAME}把這次的對話忘掉了～🌱\n讓我們重新開始吧！{note}",
        ephemeral=True,
    )


@bot.slash_command(name="reminders", description="查看你設定的提醒 ⏰")
async def slash_reminders(ctx: discord.ApplicationContext):
    if not config.AGENT_ENABLED:
        await ctx.respond("提醒功能目前是關閉的喔。", ephemeral=True)
        return

    items = await reminders.list_for(ctx.author.id)
    if not items:
        await ctx.respond(
            "你目前沒有任何提醒喔～\n直接跟我說「**30分鐘後提醒我倒垃圾**」就可以設定 ⏰",
            ephemeral=True,
        )
        return

    embed = discord.Embed(
        title="⏰ 你的提醒",
        description=f"共 {len(items)} 個。想取消的話跟我說「取消○○的提醒」就好。\n"
                    f"🔒 的提醒我會**私訊**給你；想改的話說「○○那則貼在頻道就好」。",
        color=0xFFB7C5,
    )
    for r in items[:25]:
        rep = f"　🔁 {r.repeat_str()}" if r.repeat_str() else ""
        label = "💛 主動關心" if r.kind == "checkin" else r.text
        icon = "💛" if r.kind == "checkin" else "⏰"
        where = ("　🔒 只有你看得到" if r.private else "　📢 會貼在頻道")
        embed.add_field(name=f"{icon} #{r.id}　{label}",
                        value=f"{r.when_str()}{rep}"
                              + (where if r.kind == "remind" else ""),
                        inline=False)
    await ctx.respond(embed=embed, ephemeral=True)


@bot.slash_command(name="voice_wake", description="開關語音喚醒模式（要不要先叫「奈奈」）🌸")
async def slash_voice_wake(
    ctx: discord.ApplicationContext,
    mode: str = "查看",
):
    mode = (mode or "查看").strip()
    if mode not in ("開啟", "關閉", "查看", "on", "off"):
        mode = "查看"
    if mode in ("on",):
        mode = "開啟"
    elif mode in ("off",):
        mode = "關閉"
    if mode == "查看":
        cur = "🌸 開啟中（要先叫「奈奈」）" if config.VOICE_WAKE_ENABLED else "🗣️ 關閉中（直接說話就回應）"
        await ctx.respond(
            f"語音喚醒目前：**{cur}**\n"
            f"喚醒詞：{'、'.join(config.VOICE_WAKE_WORDS[:6])}…\n"
            f"用 `/voice_wake 開啟` 或 `/voice_wake 關閉` 切換。",
            ephemeral=True)
        return

    on = (mode == "開啟")
    config.VOICE_WAKE_ENABLED = on
    bridge.awake_until = 0.0   # 切換時清掉喚醒視窗
    config.save_settings({"VOICE_WAKE_ENABLED": on})
    logger.info("🌸 語音喚醒模式 → %s", "開啟" if on else "關閉")
    if on:
        msg = ("🌸 **語音喚醒已開啟**\n"
               "現在要先叫「**奈奈**」(或奶奶/娜娜) 才會回應，喚醒後 60 秒內可連續對話、"
               "還能用語音設提醒／記事／總結。\n"
               "-# 提醒：辨識受環境影響，安靜、靠近麥克風、清楚說效果較好。")
    else:
        msg = ("🗣️ **語音喚醒已關閉**\n"
               "現在直接說話奈奈就會回應，不用先叫名字（一般聊天用這個比較順）。")
    await ctx.respond(msg, ephemeral=True)


@bot.slash_command(name="checkin_status", description="查看主動關心的狀態 💛")
# 一定要用 decorator 宣告選項，不能寫成 `user: discord.Option(discord.Member, …)`：
# 這個檔案開頭有 from __future__ import annotations，所有註解都變成字串，py-cord
# 讀不到裡面的 discord.Member，只好退成 string 選項 —— 結果 Discord 給的是文字框
# 而不是成員選單（tag 不到人），而且傳進來的是 str，target.id 直接 AttributeError。
@discord.option("user", type=discord.Member, description="要查誰（留空看自己）", required=False)
async def slash_checkin_status(
    ctx: discord.ApplicationContext,
    user: discord.Member = None,
):
    target = user or ctx.author
    # 只有管理員能查別人的，否則等於洩漏他人的作息。
    # guild_permissions 用 getattr 取 —— 私訊裡 ctx.author 是 User，沒有這個屬性，
    # 直接取會噴 AttributeError，使用者只會看到「該申請未受回應」。
    perms = getattr(ctx.author, "guild_permissions", None)
    if target.id != ctx.author.id and not (perms and perms.manage_guild):
        await ctx.respond("只能查自己的喔～", ephemeral=True)
        return

    enabled, last_pro, last_seen = await reminders.get_prefs(target.id)
    hours = await reminders.active_hours(target.id)
    mems = len(await memory.list_memories(target.id))
    pending = [r for r in await reminders.list_for(target.id)
               if r.kind in ("checkin", "auto_checkin")]

    if hours:
        hrs_txt = "、".join(f"{h:02d}點" for h in sorted(hours))
    else:
        hrs_txt = (f"樣本不足，會用預設 "
                   f"{config.AUTO_CHECKIN_FALLBACK_HOURS[0]:02d}–"
                   f"{config.AUTO_CHECKIN_FALLBACK_HOURS[-1]:02d}點")

    nxt = await reminders.next_active_time(
        target.id, datetime.now() + timedelta(hours=config.AUTO_CHECKIN_DELAY_HOURS))

    embed = discord.Embed(title=f"💛 主動關心狀態 — {target.display_name}",
                          color=0xFFB7C5)
    embed.add_field(name="開關", value="✅ 開啟" if enabled else "🚫 已關閉", inline=True)
    embed.add_field(name="奈奈記得的事", value=f"{mems} 則", inline=True)
    embed.add_field(name="待送的關心", value=f"{len(pending)} 個", inline=True)
    embed.add_field(name="學到的活躍時段", value=hrs_txt, inline=False)
    embed.add_field(name="若現在觸發，會挑這個時間",
                    value=f"{nxt:%Y-%m-%d %H:%M}", inline=False)
    embed.add_field(
        name="上次主動關心",
        value=f"{last_pro:%Y-%m-%d %H:%M}" if last_pro else "還沒有過", inline=True)
    embed.add_field(
        name="最後出現", value=f"{last_seen:%Y-%m-%d %H:%M}" if last_seen else "無紀錄",
        inline=True)

    blockers = []
    if not enabled:
        blockers.append("已關閉主動關心")
    if config.AUTO_CHECKIN_REQUIRE_MEMORY and not mems:
        blockers.append("奈奈還不認識他（沒有長期記憶）")
    if last_pro and (datetime.now() - last_pro) < timedelta(
            days=config.AUTO_CHECKIN_MIN_GAP_DAYS):
        blockers.append(f"距上次不足 {config.AUTO_CHECKIN_MIN_GAP_DAYS} 天")
    if blockers:
        embed.add_field(name="⚠️ 目前不會送出的原因",
                        value="\n".join(f"• {b}" for b in blockers), inline=False)

    await ctx.respond(embed=embed, ephemeral=True)


# ═══════════════════════════════════════════════════════
# 私人聊天室
# ═══════════════════════════════════════════════════════

# ── AI 客服單 🎫 ────────────────────────────────────────
# 設計與硬規則見 tickets.py 的開頭說明。這裡只負責「把 Discord 的入口接上去」。

ticket_group = bot.create_group("ticket", "找奈奈處理事情 🎫")


async def _repost_orphan_cases() -> None:
    """把「建了但沒貼到管理頻道」的舉發補貼上去。

    卡片是案子建完之後才貼的，中間出錯（或重啟）就會留下一件**沒有人看得到**
    的舉發 —— 當事人已經被私訊問話了，管理員那邊卻完全不知道有這件事。
    """
    for guild in bot.guilds:
        try:
            for case in moderation.open_cases(guild.id, limit=20):
                if case.staff_message_id:
                    continue
                await moderation.post_case(bot, case)
                logger.info("🚩 #%d 補貼管理頻道（先前沒貼成）", case.id)
        except Exception as e:  # noqa: BLE001
            logger.debug("補貼舉發卡片失敗（忽略）：%s", e)


async def _resume_stranded_tickets() -> None:
    """接回「開了單卻沒有下文」的單（多半是中途重啟）。

    單在跑到一半程序沒了的話，它會永遠停在「🟢 處理中」：開單的人以為還在跑，
    管理員那邊也沒有通知（通知是判斷完才發的），沒有任何人會再碰它。
    實測單 #12 就是這樣，最後是使用者自己來問「為啥沒有討論串」。

    做法是把那一輪重跑一次，並且**先開討論串**，讓他有地方看得到進度。
    重跑是安全的：判斷那一輪還沒寫進任何動作，硬規則（次數上限、時效）照樣會擋。
    """
    try:
        rows = tickets.stranded(min_age_seconds=120)
    except Exception as e:  # noqa: BLE001
        logger.debug("🎫 掃殘單失敗（忽略）：%s", e)
        return
    if not rows:
        return

    logger.info("🎫 有 %d 張單在重啟時斷掉了，接回來處理", len(rows))
    for ticket in rows:
        try:
            channel = bot.get_channel(ticket.channel_id) if ticket.channel_id else None
            guild = bot.get_guild(ticket.guild_id) if ticket.guild_id else None
            reporter = (guild.get_member(ticket.user_id) if guild else None) \
                or bot.get_user(ticket.user_id)
            if reporter is None:
                continue

            target = None
            if ticket.target_message_id and channel is not None:
                with contextlib.suppress(discord.HTTPException):
                    target = await channel.fetch_message(ticket.target_message_id)

            # 找一個能回話的地方。原本的回覆是 ephemeral 的，早就沒了，
            # 所以一律開（或接回）討論串；連串都開不成就私訊他。
            thread = bot.get_channel(ticket.thread_id) if ticket.thread_id else None
            if thread is None and isinstance(channel, discord.TextChannel):
                thread = await tickets.open_thread(
                    ticket, parent=channel, opener=reporter)
            if thread is not None:
                await thread.send(
                    "抱歉，我剛剛重新啟動，這張單卡在半路了 🙏 我現在接著看。")
                respond = thread.send
            else:
                dm = await reporter.create_dm()
                respond = dm.send

            await _run_ticket(ticket, reporter=reporter, target=target,
                              respond=respond)
        except Exception as e:  # noqa: BLE001
            logger.warning("🎫 #%d 接不回來：%s", ticket.id, e)


async def _bootstrap_guild_settings() -> None:
    """把「目前的狀態」搬成每個伺服器自己的設定，並建立白名單。

    這支只在**升級到多伺服器版本的第一次啟動**做事，之後就什麼都不做。

    為什麼需要：舊版的頻道、角色、開關都是一份全域值，直接改成「每個伺服器自己設」
    的話，原本設好的東西會一夜之間全部變成未設定 —— 審核不動、警告不發、客服單
    找不到管理頻道。所以先把每個舊設定**認回它本來屬於的那個伺服器**：
    頻道 id 查得到就是那個伺服器的，角色 id 也一樣。

    白名單同理：把**現在已經在的伺服器**全部加進去，這條規則上線不會把她從任何
    地方踢出去；之後新加入的才要擁有者點頭。
    """
    if gconf.get(0, "__bootstrapped__"):
        return

    by_guild: dict[int, dict] = {}

    def _claim(key: str, value, guild_id: int | None) -> None:
        if value and guild_id:
            by_guild.setdefault(guild_id, {})[key] = value

    for key in ("ALERT_CHANNEL_ID", "REVIEW_CHANNEL_ID", "TICKET_STAFF_CHANNEL_ID",
                "FOCUS_REVIEW_CHANNEL_ID", "FIXED_REPLY_CHANNEL_ID"):
        cid = getattr(config, key, None)
        ch = bot.get_channel(cid) if cid else None
        _claim(key, cid, getattr(getattr(ch, "guild", None), "id", None))

    for key in ("REVIEW_ADD_ROLE_ID", "REVIEW_REMOVE_ROLE_ID"):
        rid = getattr(config, key, None)
        if not rid:
            continue
        for g in bot.guilds:
            if g.get_role(rid):
                _claim(key, rid, g.id)
                break

    # 受保護頻道可能分散在不同伺服器，逐一認
    for cid in getattr(config, "TICKET_PROTECTED_CHANNELS", ()) or ():
        ch = bot.get_channel(cid)
        gid = getattr(getattr(ch, "guild", None), "id", None)
        if gid:
            by_guild.setdefault(gid, {}).setdefault("TICKET_PROTECTED_CHANNELS", []).append(cid)

    # 只有明確設過（非預設）的開關才搬，不然會把預設值寫死成自訂值
    for gid, values in by_guild.items():
        for key, value in values.items():
            if not gconf.is_set(gid, key):
                gconf.set(gid, key, value)
        logger.info("🏠 舊設定已歸戶到 %s：%s",
                    (bot.get_guild(gid) or gid), "、".join(values))

    for g in bot.guilds:
        gconf.allow_guild(g.id)
    logger.info("🏠 白名單建立：目前的 %d 個伺服器全部保留", len(bot.guilds))

    gconf.set(0, "__bootstrapped__", True)


@bot.event
async def on_guild_join(guild: discord.Guild):
    """有人把她加進新的伺服器。

    她有刪訊息、禁言、讀聊天紀錄的權限，所以**不是誰都能把她拉走用**。
    邀請她的人是擁有者才留下，否則直接退出 —— 留在裡面「但不回應」更糟，
    那個伺服器的人會以為她壞了，而且權限還掛在那邊。
    """
    inviter = None
    try:
        async for entry in guild.audit_logs(limit=5,
                                            action=discord.AuditLogAction.bot_add):
            if entry.target and entry.target.id == bot.user.id:
                inviter = entry.user
                break
    except discord.HTTPException:
        pass        # 沒有查看稽核紀錄的權限就查不到，下面照樣擋

    if config.OWNER_ID and inviter and inviter.id == config.OWNER_ID:
        gconf.allow_guild(guild.id, by=inviter.id)
        logger.info("🏠 加入新伺服器 %s（%d），邀請人是擁有者，已允許",
                    guild.name, guild.id)
        return

    if gconf.is_allowed(guild.id):
        logger.info("🏠 加入新伺服器 %s（%d），已在白名單內", guild.name, guild.id)
        return

    logger.warning("🚪 離開 %s（%d）—— 邀請人 %s 不是擁有者",
                   guild.name, guild.id,
                   getattr(inviter, "display_name", "（查不到）"))
    with contextlib.suppress(discord.HTTPException):
        owner = guild.owner or (await guild.fetch_owner())
        await owner.send(
            f"抱歉，{config.BOT_NAME} 只在她的擁有者邀請的伺服器裡服務 🌸\n"
            "想使用的話，請直接聯絡她的擁有者。")
    await guild.leave()


async def _run_ticket(ticket: tickets.Ticket, *, reporter, target, respond,
                      thread_parent: discord.TextChannel | None = None) -> None:
    """跑一張單並把結果回給開單的人。

    整支包 try：客服單壞掉也不能讓開單的人卡在那裡沒有回應 —— 他是來求助的。

    **討論串不等模型。** 本機模型一次只跑一個請求，前面排了一則長訊息就可能等上
    好幾分鐘；原本的寫法是「判斷完 → 開串 → 回話」，於是那幾分鐘裡開單的人只看得到
    一個「🟢 處理中」，沒有地方講話，也不知道是不是壞了（實測單 #12 卡了兩分鐘，
    最後是被重啟打斷，那張單就這樣沒了下文）。改成等 TICKET_THINK_GRACE 秒還沒結果
    就先把串開起來，判斷回來再送進串裡。
    """
    task = asyncio.create_task(
        tickets.handle(ticket, bot=bot, reporter=reporter, target=target))
    thread: discord.Thread | None = None
    early = False           # 串是「等太久」先開的，後面就不要再開一次

    async def _fail(note: str) -> None:
        tickets.set_status(ticket.id, tickets.WAITING)
        msg = "我這邊出了點狀況，已經把這件事留下來請管理員看 🙏"
        if thread is not None:
            with contextlib.suppress(discord.HTTPException):
                await thread.send(msg)
        else:
            await respond(msg)
        logger.warning("🎫 #%d 處理失敗：%s", ticket.id, note)

    try:
        # shield：逾時的是這次等待，不是那個判斷 —— 它還在跑，等下要接它的結果
        outcome = await asyncio.wait_for(
            asyncio.shield(task), config.TICKET_THINK_GRACE)
    except asyncio.TimeoutError:
        if thread_parent is not None and \
                gconf.get(ticket.guild_id, "TICKET_THREAD_MODE") != "off":
            thread = await tickets.open_thread(
                ticket, parent=thread_parent, opener=reporter)
        if thread is not None:
            early = True
            logger.info("🎫 #%d 想太久，先開討論串 %d", ticket.id, thread.id)
            await respond(f"我開了一個只有你和管理員看得到的地方，"
                          f"後續在那邊談 → {thread.mention}")
            with contextlib.suppress(discord.HTTPException):
                await thread.send("我正在看你說的事情，看完馬上回你 🌸")
        try:
            outcome = await asyncio.wait_for(task, config.TICKET_DECIDE_TIMEOUT)
        except asyncio.TimeoutError:
            task.cancel()
            await _fail("判斷超時")
            return
        except Exception as e:  # noqa: BLE001
            await _fail(str(e))
            return
    except Exception as e:  # noqa: BLE001
        await _fail(str(e))
        return

    text = outcome.decision.reply

    # 只講「做了什麼」，不講判斷細節 —— 那些是給管理員看的
    if outcome.deleted:
        text += "\n\n-# 我已經把那則訊息移除了。如果判斷有誤，管理員可以還原。"
    elif outcome.timed_out:
        text += f"\n\n-# 我讓對方先冷靜 {outcome.timed_out} 分鐘。"
    elif outcome.notified_staff:
        text += "\n\n-# 我已經把這件事轉給管理員了。"

    # 他在檢舉，但我不知道是哪一則 —— 直接教他怎麼指，不要只說「已轉交」。
    # 截圖沒用（我刪不了圖片裡的訊息），要能處理得看得到原訊息。
    if outcome.needs_target:
        text += ("\n\n**要我直接處理那則訊息的話，讓我看到它：**\n"
                 "• 右鍵（手機長按）那則訊息 → 應用程式 → 「回報這則訊息」\n"
                 "• 或把它**轉發到這張單的討論串裡**\n"
                 "-# 貼截圖沒辦法喔 —— 我刪不了圖片裡的訊息。")

    # 還要繼續談的話開一個私密討論串，讓當事人和管理員可以來回。
    # ephemeral 的回覆關掉就找不回來了，不適合拿來談後續。
    if thread is None and thread_parent is not None and tickets.wants_thread(ticket, outcome):
        thread = await tickets.open_thread(ticket, parent=thread_parent, opener=reporter)

    if thread is not None:
        try:
            await thread.send(embed=tickets.thread_intro(ticket, outcome))
            await thread.send(text)
        except discord.HTTPException as e:
            logger.debug("🎫 #%d 發討論串開場失敗（忽略）：%s", ticket.id, e)
        if not early:        # 先開的那次已經給過連結了，不要再洗一次版
            await respond(f"我開了一個只有你和管理員看得到的地方，"
                          f"後續在那邊談 → {thread.mention}")
        return

    await respond(text)


async def handle_ticket_thread(message: discord.Message) -> bool:
    """客服單討論串裡的後續對話。

    管理員在串裡講話時**奈奈不插嘴** —— 那時候是人在跟當事人談，
    機器人再回一句只會打斷。但還是會把內容記進單裡，紀錄要完整。
    """
    ticket = tickets.by_thread(message.channel.id)
    if ticket is None:
        return False

    # 在討論串裡「轉發」一則訊息 → 那就是他要指的那一則，綁上去再重跑判斷。
    #
    # 這條一定要在這裡處理：奈奈在找不到目標時會叫他「把那則訊息轉發到這個串裡」，
    # 而**只有這裡**認得那個動作 —— 一般頻道的轉發是他們彼此在轉東西，
    # 不是在檢舉（早期版本每一則轉發都開一張單，頻道很快就被洗掉）。
    forwarded = await tickets.resolve_forward(bot, message)
    if forwarded is not None:
        if forwarded.author.id == ticket.user_id:
            await message.reply("那是你自己的訊息喔 🌸", mention_author=False)
            return True

        await _attach_target(ticket, forwarded)
        tickets.add_message(ticket.id, "user", message.author.display_name,
                            f"（轉發了 {forwarded.author.display_name} 的訊息）")
        logger.info("🎫 #%d 從討論串的轉發綁定目標訊息 %d（作者 %s）",
                    ticket.id, forwarded.id, forwarded.author.display_name)

        fresh = tickets.get(ticket.id) or ticket
        async with message.channel.typing():
            await _run_ticket(
                fresh, reporter=message.author, target=forwarded,
                respond=lambda t: message.reply(t, mention_author=False))
        return True

    perms = getattr(message.author, "guild_permissions", None)
    is_staff = bool(perms and (perms.manage_messages or perms.manage_guild))
    role = "staff" if is_staff else "user"

    tickets.add_message(ticket.id, role, message.author.display_name,
                        message.content or "（附件）")

    if is_staff and message.author.id != ticket.user_id:
        return True      # 管理員接手了，奈奈安靜

    if ticket.status in (tickets.RESOLVED, tickets.CLOSED):
        await message.reply(
            "這張單已經結案了。還有事的話用 `/ticket open` 再開一張就好 🌸",
            mention_author=False)
        return True

    target = None
    if ticket.target_message_id and ticket.channel_id:
        channel = bot.get_channel(ticket.channel_id)
        if channel is not None:
            try:
                target = await channel.fetch_message(ticket.target_message_id)
            except discord.HTTPException:
                target = None

    async with message.channel.typing():
        await _run_ticket(
            ticket, reporter=message.author, target=target,
            respond=lambda t: message.reply(t, mention_author=False))
    return True


async def _attach_target(ticket: tickets.Ticket, message: discord.Message) -> None:
    """把一張已經開好的單綁到某則訊息上。"""
    with tickets._connect() as c:
        c.execute("UPDATE tickets SET target_message_id=?, target_user_id=?,"
                  " target_user_name=?, channel_id=?, updated_at=? WHERE id=?",
                  (message.id, message.author.id, message.author.display_name,
                   message.channel.id, time.time(), ticket.id))


async def _ticket_gate(user, detail: str, respond, *, guild_id: int | None = None) -> bool:
    """建單之前的守門：被禁止開單的人擋掉，垃圾內容擋掉並記點。

    回傳 True 代表可以繼續建單。

    擋下來的時候**一定要回話**（見 tickets.looks_like_junk 的說明）——
    沉默會讓真的有事的人以為機器人壞了。
    """
    until = tickets.banned_until(user.id)
    if until:
        await respond(
            f"你目前被暫停開單，<t:{int(until)}:R>會自動恢復。\n"
            "-# 真的有急事請直接找管理員 🙏")
        return False

    junk = tickets.looks_like_junk(detail, user_id=user.id, guild_id=guild_id)
    if not junk.is_junk:
        return True

    # 空白、只有符號這種多半是手滑，不記點；重複洗單才記
    countable = junk.log not in ("空白", "只有符號")
    if countable:
        n, banned = tickets.add_strike(user.id, junk.log)
        logger.info("🎫 垃圾單擋下 │ %s（%d）│ %s │ 累計 %d 次",
                    user.display_name, user.id, junk.log, n)
        await respond(junk.reply + "\n\n" + tickets.abuse_notice(n, banned))
    else:
        await respond(junk.reply)
    return False


async def _maybe_report(*, user, guild, channel, detail: str,
                        respond, followup) -> bool:
    """開單的內容看起來是在舉發某個人 → 改走舉發流程。回傳是否接手了。

    刻意不打模型：這只是「要走哪條路」，而且兩條路的入口都在同一顆按鈕上，
    判斷錯的話使用者一眼就看得出來（她會問「你是要舉發他嗎」）。
    真正需要判斷的是後面那一層 —— 那裡才問模型。
    """
    if guild is None or not gconf.get(guild.id, "MOD_ENABLED"):
        return False
    if not tickets.looks_like_report(detail):
        return False          # 連像都不像 → 不用花一次模型呼叫

    # **由模型判斷在講誰。** 字串比對永遠會漏：使用者打的是綽號、名字的一小段、
    # 或把字拆開寫（「蛤」對上顯示名稱「虫合」）。模型看得到最近在這個頻道
    # 講過話的人，認得出那是同一個人；比對不到時它也會說不知道。
    guesses, victim, _is_report, ai_witnesses = await moderation.find_parties_ai(
        guild, channel, detail, user)
    if not guesses:
        return False          # 認不出是誰 → 當成一般的單（她還會去找候選訊息）

    if len(guesses) == 1 and guesses[0].sure:
        await _start_case(
            guild=guild, reporter=user, target=guesses[0].member, victim=victim,
            subject=detail, witnesses=[],
            channel_id=getattr(channel, "id", None), respond=respond)
        return True

    names = "、".join(_who(g.member) for g in guesses[:4])
    await followup(
        content=(f"你這件事是要**舉發 {names}** 嗎？🚩\n"
                 f"-# {guesses[0].why}。舉發的話我會分別私訊他和證人問說法；"
                 f"選「只是問問題」的話就當成一般的客服單。"),
        view=ReportOrTicketView(user=user, guild=guild, channel=channel,
                                detail=detail, guesses=guesses, victim=victim,
                                witnesses=ai_witnesses))
    return True


class ReportOrTicketView(discord.ui.View):
    """「你是要舉發他，還是只是問問題？」

    這顆確認不能省：舉發會讓對方收到私訊，而猜到人只是靠名字比對。
    但兩個選項都給得很明白，按哪個都只要一下。
    """

    def __init__(self, *, user, guild, channel, detail: str, guesses: list,
                 victim=None, witnesses: list | None = None) -> None:
        super().__init__(timeout=300)
        self.user, self.guild, self.channel = user, guild, channel
        self.detail = detail
        self.victim = victim
        self.witnesses_hint = witnesses or []
        for g in guesses[:3]:
            self.add_item(self._report_btn(g))
        self.add_item(self._ticket_btn())

    def _report_btn(self, guess) -> discord.ui.Button:
        btn = discord.ui.Button(label=f"🚩 舉發 {_who(guess.member)}"[:80],
                                style=discord.ButtonStyle.danger)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await _confirm_parties(
                interaction, guild=self.guild, reporter=self.user,
                target=guess.member, victim=self.victim, subject=self.detail,
                channel_id=getattr(self.channel, "id", None),
                witnesses=getattr(self, "witnesses_hint", None))

        btn.callback = go
        return btn

    def _ticket_btn(self) -> discord.ui.Button:
        btn = discord.ui.Button(label="🎫 只是問問題",
                                style=discord.ButtonStyle.secondary)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await _open_general_ticket(
                user=self.user, guild=self.guild, channel=self.channel,
                detail=self.detail,
                respond=lambda t: interaction.followup.send(t, ephemeral=True),
                followup=lambda **kw: interaction.followup.send(ephemeral=True, **kw),
                skip_report_check=True)

        btn.callback = go
        return btn


async def _open_general_ticket(*, user, guild, channel, detail: str, respond,
                               followup, skip_report_check: bool = False) -> None:
    """開一張「一般問題」的單，並在描述指向某則訊息時請他確認是哪一則。

    /ticket open 和公告面板的按鈕共用這一段 —— 兩個入口的行為必須一致，
    不然使用者從不同地方進來會得到不一樣的結果。
    """
    if not await _ticket_gate(user, detail, respond,
                              guild_id=getattr(guild, "id", None)):
        return

    # 這是在**檢舉某個人**還是在問問題？同一顆按鈕，走的路不一樣。
    #
    # 兩條路差很多：客服單是處理「某一則訊息」，舉發會**私訊當事人和證人**問說法。
    # 所以判斷錯的代價不對稱 —— 把問題當成舉發，會有個毫不知情的人收到私訊。
    # 因此分成兩種強度：
    #   • @ 到了人、而且話裡在講他做了什麼 → 直接走舉發（訊號很確定）
    #   • 只是提到某個名字 → 先問「你是要舉發他嗎」，他點頭才算
    if not skip_report_check and await _maybe_report(
            user=user, guild=guild, channel=channel, detail=detail,
            respond=respond, followup=followup):
        return

    ticket = tickets.create(
        user_id=user.id, user_name=user.display_name, subject=detail,
        guild_id=getattr(guild, "id", None),
        channel_id=getattr(channel, "id", None),
    )

    # 他有提到某個人（或描述得夠具體）→ 先幫他找出是哪一則，讓他確認。
    #
    # **一定要他點頭才綁定**：找候選是靠 @ 和關鍵字比對，會猜錯；猜錯的話後面
    # 整條處置鏈（包含刪除）就會打到無辜的人身上。「要動哪一則」得留在人手上。
    candidates = []
    if guild is not None:
        try:
            candidates = await tickets.find_candidates(
                detail, channel=channel, reporter_id=user.id, bot_id=bot.user.id,
                guild=guild, reporter=guild.get_member(user.id) if guild else None)
        except Exception as e:  # noqa: BLE001
            logger.debug("🎫 找候選訊息失敗（忽略）：%s", e)

    if not candidates:
        await _run_ticket(ticket, reporter=user, target=None, respond=respond,
                          thread_parent=channel)
        return

    # 這張單是在檢舉某個人嗎（決定要不要順便開一件舉發）
    is_report = bool(guild is not None
                     and gconf.get(guild.id, "MOD_ENABLED")
                     and tickets.looks_like_report(detail))

    async def picked(interaction: discord.Interaction,
                     message: discord.Message | None) -> None:
        if message is None:
            fresh = tickets.get(ticket.id) or ticket
            # 他說「都不是」，但話本身聽起來就是在檢舉某個人 → 直接請他指認。
            #
            # 這一步很重要：從文字認人本來就會失敗（實測「ob 口頭性騷擾蛤」——
            # 那個人的顯示名稱是「虫合」，字被拆開了，怎麼比都比不到）。
            # 比對不到就沉默地當成一般問題的話，一件性騷擾檢舉會變成一張沒人處理的單。
            if is_report:
                await interaction.followup.send(
                    "那你直接指認是誰？我會分別私訊他和證人問說法 🚩\n"
                    "-# 只是想問問題的話關掉這個就好，我已經把你說的事記成單了。",
                    view=ReportPickView(detail), ephemeral=True)
            else:
                await interaction.followup.send("好，那我就當成一般的問題來看 🌸",
                                                ephemeral=True)
            await _run_ticket(
                fresh, reporter=user, target=None,
                respond=lambda t: interaction.followup.send(t, ephemeral=True),
                thread_parent=channel)
            return

        await _attach_target(ticket, message)
        tickets.add_message(ticket.id, "user", user.display_name,
                            f"（指定了 {message.author.display_name} 的訊息）")
        fresh = tickets.get(ticket.id) or ticket
        await _run_ticket(
            fresh, reporter=user, target=message,
            respond=lambda t: interaction.followup.send(t, ephemeral=True),
            thread_parent=channel)

        # **選完訊息就等於指認了人。** 名字比對不到沒關係 ——
        # 他點的那一則的作者是誰，完全確定。
        if is_report and message.author.id != user.id:
            await _start_case(
                guild=guild, reporter=user, target=message.author, victim=user,
                subject=detail, witnesses=[], channel_id=message.channel.id,
                message_id=message.id, message_text=message.content or "",
                respond=lambda t: interaction.followup.send(t, ephemeral=True))

    await followup(
        embed=tickets.candidates_embed(candidates),
        view=tickets.ConfirmTargetView(ticket, candidates, on_pick=picked))


async def _panel_open(interaction: discord.Interaction, detail: str) -> None:
    """公告面板那顆按鈕按下去之後。"""
    await interaction.response.defer(ephemeral=True)
    await _open_general_ticket(
        user=interaction.user, guild=interaction.guild, channel=interaction.channel,
        detail=detail,
        respond=lambda t: interaction.followup.send(t, ephemeral=True),
        followup=lambda **kw: interaction.followup.send(ephemeral=True, **kw),
    )


def ticket_panel_view() -> tickets.PanelView:
    """面板 View。註冊持久化與實際張貼都用這個，行為才會一致。"""
    return tickets.PanelView(on_open=_panel_open)


@ticket_group.command(name="panel",
                      description="在頻道貼一則帶「開單」按鈕的公告（管理員）🎫")
@discord.default_permissions(manage_guild=True)
@discord.option("channel", type=discord.TextChannel, required=False,
                description="要貼在哪個頻道（不填就是現在這個）")
async def ticket_panel(ctx: discord.ApplicationContext,
                       channel: discord.TextChannel = None):
    perms = getattr(ctx.author, "guild_permissions", None)
    if not (perms and perms.manage_guild):
        await ctx.respond("這個要有「管理伺服器」權限才能用。", ephemeral=True)
        return

    target = channel or ctx.channel
    me = ctx.guild.me if ctx.guild else None
    if me is not None and not target.permissions_for(me).send_messages:
        await ctx.respond(f"我在 {target.mention} 沒有發言權限，貼不上去。",
                          ephemeral=True)
        return

    try:
        sent = await target.send(embed=tickets.panel_embed(), view=ticket_panel_view())
    except discord.HTTPException as e:
        await ctx.respond(f"貼不上去：{e}", ephemeral=True)
        return

    logger.info("🎫 客服單面板已張貼 │ #%s │ 由 %s",
                getattr(target, "name", target.id), ctx.author.display_name)
    await ctx.respond(
        f"貼好了 → {sent.jump_url}\n"
        "-# 這顆按鈕重啟之後照樣能按，不用重貼。",
        ephemeral=True)


@ticket_group.command(name="open", description="開一張單，跟奈奈說你遇到的問題 🎫")
@discord.option("內容", description="你想處理的事情（提到某人的話我會幫你找出是哪則訊息）")
async def ticket_open(ctx: discord.ApplicationContext, 內容: str):
    if not gconf.get(ctx.guild_id, "TICKET_ENABLED"):
        await ctx.respond("客服單功能目前關閉。", ephemeral=True)
        return

    await ctx.defer(ephemeral=True)
    await _open_general_ticket(
        user=ctx.author, guild=ctx.guild, channel=ctx.channel, detail=內容,
        respond=lambda t: ctx.followup.send(t, ephemeral=True),
        followup=lambda **kw: ctx.followup.send(ephemeral=True, **kw),
    )


@ticket_group.command(name="list", description="看看我開過的單 🎫")
async def ticket_list(ctx: discord.ApplicationContext):
    # 和面板上的「📋 查看客服單」共用同一套顯示 —— 兩個入口長得不一樣只會讓人困惑
    rows = tickets.open_for_all(ctx.author.id, ctx.guild_id)
    await ctx.respond(
        embed=tickets.list_embed(rows, as_staff=False, guild_id=ctx.guild_id,
                                 viewer_id=ctx.author.id),
        ephemeral=True)


@ticket_group.command(name="staff", description="最近的客服單（管理員）🎫")
@discord.default_permissions(manage_messages=True)
async def ticket_staff(ctx: discord.ApplicationContext):
    perms = getattr(ctx.author, "guild_permissions", None)
    if not (perms and (perms.manage_messages or perms.manage_guild)):
        await ctx.respond("這個要有「管理訊息」權限才能看。", ephemeral=True)
        return

    rows = tickets.all_for_staff(ctx.guild_id)
    await ctx.respond(
        embed=tickets.list_embed(rows, as_staff=True, guild_id=ctx.guild_id,
                                 viewer_id=ctx.author.id),
        ephemeral=True)


class ReportModal(discord.ui.Modal):
    """右鍵回報時填原因。

    刻意要他打字說明：一來 AI 需要知道「他覺得哪裡有問題」才判斷得準，
    二來多這一步能擋掉隨手亂檢舉。
    """

    def __init__(self, message: discord.Message) -> None:
        super().__init__(title="回報這則訊息")
        self.message = message
        self.reason = discord.ui.InputText(
            label="發生什麼事？",
            placeholder="例如：他一直針對我講難聽的話，讓我很不舒服",
            style=discord.InputTextStyle.long,
            max_length=900,
        )
        self.add_item(self.reason)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)

        if not await _ticket_gate(
                interaction.user, self.reason.value or "",
                lambda t: interaction.followup.send(t, ephemeral=True),
                guild_id=interaction.guild_id):
            return

        ticket = tickets.create(
            user_id=interaction.user.id,
            user_name=interaction.user.display_name,
            subject=self.reason.value or "（沒有填原因）",
            guild_id=getattr(interaction.guild, "id", None),
            channel_id=self.message.channel.id,
            target_message_id=self.message.id,
            target_user_id=self.message.author.id,
            target_user_name=self.message.author.display_name,
        )
        await _run_ticket(
            ticket, reporter=interaction.user, target=self.message,
            respond=lambda t: interaction.followup.send(t, ephemeral=True),
            thread_parent=interaction.channel)


@bot.message_command(name="回報這則訊息")
async def report_message(ctx: discord.ApplicationContext, message: discord.Message):
    if not gconf.get(ctx.guild_id, "TICKET_ENABLED"):
        await ctx.respond("客服單功能目前關閉。", ephemeral=True)
        return
    if message.author.id == ctx.author.id:
        await ctx.respond("這是你自己的訊息 —— 想刪的話直接刪就好 🌸", ephemeral=True)
        return
    await ctx.send_modal(ReportModal(message))


room_group = bot.create_group("room", "和奈奈的私人聊天室 🌸")


def _register_room(channel_id: int) -> None:
    if channel_id not in config.PRIVATE_ROOMS:
        config.PRIVATE_ROOMS.append(channel_id)
        config.save_settings()


def _unregister_room(channel_id: int) -> None:
    if channel_id in config.PRIVATE_ROOMS:
        config.PRIVATE_ROOMS.remove(channel_id)
        config.save_settings()


def _my_open_rooms(user_id: int) -> list[int]:
    """這個人名下還活著的房間 id。順手把已經被刪掉的從名單清掉。

    靠討論串名字結尾的 `-{user_id}` 認人 —— 重啟後記憶體是空的，
    但名字還在，這樣才認得出哪一間是誰的。
    """
    alive: list[int] = []
    for cid in list(config.PRIVATE_ROOMS):
        ch = bot.get_channel(cid)
        if ch is None:
            _unregister_room(cid)          # 頻道已刪 → 名單也清掉
            continue
        if isinstance(ch, discord.Thread) and ch.archived:
            continue
        if f"-{user_id}" in (getattr(ch, "name", "") or ""):
            alive.append(cid)
    return alive


@room_group.command(name="open", description="開一間只有你和奈奈的私人聊天室 🌸")
@discord.option("topic", type=str, description="想聊什麼（選填，會寫在開場）", required=False)
async def room_open(ctx: discord.ApplicationContext, topic: str = ""):
    """在目前頻道底下開一個私密討論串，裡面奈奈會回應每一句話。"""
    if ctx.guild is None:
        await ctx.respond(
            f"你現在就是在私訊我了，這裡本來就只有我們兩個 🌸\n直接說吧，我在聽。",
            ephemeral=True)
        return

    parent = ctx.channel
    # 討論串裡不能再開討論串
    if isinstance(parent, discord.Thread):
        parent = parent.parent
    if not isinstance(parent, discord.TextChannel):
        await ctx.respond("這個頻道沒辦法開討論串，換一個文字頻道試試 🌸", ephemeral=True)
        return

    mine = _my_open_rooms(ctx.author.id)
    if len(mine) >= config.PRIVATE_ROOM_MAX_PER_USER:
        existing = bot.get_channel(mine[0])
        await ctx.respond(
            f"你已經有一間了：{existing.mention}\n聊完想關掉的話在裡面用 `/room close` 🌸",
            ephemeral=True)
        return

    await ctx.defer(ephemeral=True)

    # 名字裡帶 id，重啟後才認得出哪一間是誰的
    name = f"🌸 奈奈與{ctx.author.display_name}-{ctx.author.id}"[:100]
    try:
        thread = await parent.create_thread(
            name=name,
            type=discord.ChannelType.private_thread,
            auto_archive_duration=config.PRIVATE_ROOM_ARCHIVE_MINUTES,
            invitable=False,
        )
    except discord.Forbidden:
        await ctx.respond(
            "我沒有在這個頻道開私密討論串的權限 😢\n"
            "請管理員給我「建立私人討論串」和「在討論串中發送訊息」兩個權限，"
            "或是直接**私訊我**也一樣可以聊。", ephemeral=True)
        return
    except discord.HTTPException as e:
        logger.warning("開私人聊天室失敗：%s", e)
        await ctx.respond(f"開不起來 😵‍💫（{str(e)[:100]}）\n直接私訊我也可以喔。",
                          ephemeral=True)
        return

    _register_room(thread.id)
    logger.info("🌸 開了私人聊天室 #%d │ %s（%d）", thread.id,
                ctx.author.display_name, ctx.author.id)

    try:
        await thread.add_user(ctx.author)
    except discord.HTTPException:
        pass

    embed = discord.Embed(
        title="🌸 這裡只有我們兩個",
        description=(
            f"{ctx.author.mention} 這是你的私人聊天室。\n"
            f"**在這裡你不用 @我**，講什麼我都會回你。"
        ),
        color=0xFFB7C5,
    )
    embed.add_field(
        name="可以做的事",
        value=("• 直接說話就好，想聊什麼都可以\n"
               "• 傳檔案、圖片、貼網址給我看\n"
               "• 「30分鐘後提醒我吃藥」這類也照樣有用\n"
               "• 要我幫你上網辦事（掛號、查詢）也可以，"
               "**身分證這類資料在這裡給比較安全**"),
        inline=False,
    )
    embed.add_field(
        name="聊完了",
        value="用 `/room close` 關掉，或就放著 —— "
              f"{config.PRIVATE_ROOM_ARCHIVE_MINUTES // 60} 小時沒講話會自動封存。",
        inline=False,
    )
    embed.set_footer(text=f"— {config.BOT_NAME}")

    opener = f"{ctx.author.mention}"
    await thread.send(content=opener, embed=embed)

    if topic:
        # 有講主題就讓她直接接話，不要讓人再打一次
        session = conv_manager.get_session(ctx.author.id, thread.id)
        session.add_message("user", f"[{ctx.author.display_name}] 說：{topic}")
        async with thread.typing():
            reply = await llm_client.generate_support_response(
                user_message=f"[{ctx.author.display_name}] 說：{topic}",
                memory_context=await recall_memory(ctx.author.id, topic),
                guild_id=ctx.guild_id,
            )
        reply = strip_echo(reply, topic)
        if reply:
            session.add_message("assistant", reply)
            await send_long_message(thread, reply)

    await ctx.respond(f"開好了 → {thread.mention} 🌸", ephemeral=True)


@room_group.command(name="close", description="關掉這間私人聊天室 👋")
@discord.option("delete", type=bool, required=False,
                description="連整個房間一起刪掉（預設只封存，紀錄還留著）")
async def room_close(ctx: discord.ApplicationContext, delete: bool = False):
    ch = ctx.channel
    if not isinstance(ch, discord.Thread) or ch.id not in config.PRIVATE_ROOMS:
        await ctx.respond("這裡不是私人聊天室喔。要在房間裡面用這個指令 🌸", ephemeral=True)
        return

    _unregister_room(ch.id)
    conv_manager.clear_session(ctx.author.id, ch.id)
    logger.info("🌸 關閉私人聊天室 #%d │ %s │ delete=%s",
                ch.id, ctx.author.display_name, delete)

    if delete:
        await ctx.respond("好，那我把這間整個收掉 👋 想聊隨時再開一間 💛")
        try:
            await ch.delete()
            return
        except discord.HTTPException as e:
            logger.warning("刪除討論串失敗：%s", e)
            await ctx.followup.send(
                "我刪不掉這個討論串（少了「管理討論串」權限）😢\n"
                "不過我已經不會在這裡回話了，你可以手動刪除它。", ephemeral=True)
            return

    await ctx.respond("好，那我把這裡收起來 👋 想聊隨時再開一間就好 💛")

    # 一定要 lock：只封存的話任何人再講一句話就會自動解除封存，
    # 但那時我已經不在這裡回話了 —— 會變成一間沒人應答的空房間。
    try:
        await ch.edit(archived=True, locked=True)
    except discord.HTTPException as e:
        # 之前這裡是 logger.debug，失敗完全看不出來，使用者只會覺得「指令沒用」
        logger.warning("封存討論串失敗：%s", e)
        try:
            await ctx.followup.send(
                f"我沒辦法把這個討論串封存起來（{str(e)[:80]}）—— "
                f"少了「管理討論串」權限。\n"
                f"**但我已經不會在這裡回話了**，你可以自己把它封存或刪掉，"
                f"或用 `/room close delete:true` 讓我直接刪。",
                ephemeral=True)
        except discord.HTTPException:
            pass


# ═══════════════════════════════════════════════════════
# 瀏覽器操作
# ═══════════════════════════════════════════════════════


_URL_IN_TEXT = re.compile(r"(https?://\S+)")


def _safe_links(text: str) -> str:
    """把網址用 <> 包起來。

    Discord 的自動連結會把網址後面緊接的中文一起吃進去（「開了 https://…?q=在嘉義找診所
    （這件事是幫…）」整段變成一個藍色連結）。<> 同時也不會產生預覽卡片。
    """
    return _URL_IN_TEXT.sub(lambda m: f"<{m.group(1)}>", text or "")


def _browse_embed(result: browser.Result, task: str) -> discord.Embed:
    """把瀏覽結果做成 embed。截圖另外用 discord.File 附上。"""
    look = {
        "done": ("✅ 幫你弄好了", 0x4CAF50),
        "need_confirm": ("✋ 送出前先問你一下", 0xFFA500),
        "need_input": ("❓ 我需要一點資料", 0xFFA500),
        "blocked": ("🚧 這裡我沒辦法幫你", 0xFF6B6B),
        "max_steps": ("⏳ 還沒做完就先停下來了", 0xFFA500),
        "error": ("😵‍💫 中途出錯了", 0xFF6B6B),
    }
    title, color = look.get(result.status, ("🖥️ 瀏覽結果", 0xFFB7C5))

    desc = result.question or result.summary or "（沒有補充說明）"
    if result.status == "need_input":
        desc += ("\n\n-# 🔒 不想讓別人看到的話按下面的「私密輸入」，"
                 "打的內容不會出現在頻道裡；直接在頻道打也可以。")
    embed = discord.Embed(title=title, description=desc[:3800], color=color)
    embed.add_field(name="你交代的事", value=task[:1000] or "—", inline=False)

    if result.steps:
        lines = [f"{s.n}. {_safe_links(s.detail)}" for s in result.steps[-6:]]
        embed.add_field(name=f"我做了什麼（共 {len(result.steps)} 步）",
                        value="\n".join(lines)[:1000], inline=False)
    if result.url:
        embed.add_field(name="現在停在", value=f"<{result.url[:900]}>", inline=False)
    if result.linger:
        # 做完不等於畫面沒了 —— 不講的話沒人知道還可以接著自己用
        embed.add_field(
            name="🖥️ 畫面我先留著",
            value=("到語音頻道的「活動」→ 奈奈的操作台，可以繼續看這一頁，"
                   "也可以自己點、自己打字（她已經停手了，不會跟你搶）。\n"
                   f"-# 沒人在看就會自動收掉，最多留 "
                   f"{config.BROWSER_LINGER_MAX_S // 60} 分鐘。"),
            inline=False)
    if result.shot:
        embed.set_image(url="attachment://nana-browse.png")
        embed.set_footer(text=f"— {config.BOT_NAME}｜畫面截圖如上")
    else:
        # 不要在沒有圖的時候還寫「畫面截圖如上」—— 會讓人以為圖掉了
        embed.set_footer(text=f"— {config.BOT_NAME}｜這次沒能拍到畫面")
    return embed


class ConfirmBrowse(discord.ui.View):
    """送出前的確認按鈕。

    交代任務的人、以及「這件事是幫誰辦的」那個人，兩邊都按得動 ——
    幫別人掛號時，讓當事人自己點頭比較合理。其他人一律按不動。
    """

    def __init__(self, user_id: int, task: str, delegate_id: int | None = None):
        super().__init__(timeout=config.BROWSER_SESSION_IDLE_S)
        self.user_id = user_id
        self.task = task
        self.delegate_id = delegate_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = {self.user_id} | ({self.delegate_id} if self.delegate_id else set())
        if interaction.user and interaction.user.id in allowed:
            return True
        await interaction.response.send_message(
            "這是別人的事情，只有當事人能決定要不要送出喔 🌸", ephemeral=True)
        return False

    async def _finish(self, interaction: discord.Interaction, *,
                      confirmed: bool, always: bool = False):
        for child in self.children:
            child.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            pass
        self.stop()
        if always:
            try:
                await interaction.channel.send(
                    f"<@{self.user_id}> 好，這個任務接下來我就不再一個一個問了 🏃\n"
                    f"-# 但**需要你給資料的時候還是會停下來問你**（身分證、生日這類我不會自己填）。")
            except discord.HTTPException:
                pass
        await resume_browse(interaction.channel, self.user_id, task=self.task,
                            delegate_id=self.delegate_id,
                            confirmed=confirmed, always=always)

    @discord.ui.button(label="確認送出", style=discord.ButtonStyle.danger, emoji="✅")
    async def yes(self, _button: discord.ui.Button, interaction: discord.Interaction):
        await self._finish(interaction, confirmed=True)

    @discord.ui.button(label="一律允許", style=discord.ButtonStyle.primary, emoji="🏃")
    async def always(self, _button: discord.ui.Button, interaction: discord.Interaction):
        """這個任務剩下的送出都不再問。

        只放行「要不要按下去」；缺資料一樣會停下來問本人，
        個資不能自己編、內網不能去這些紅線也都還在。
        """
        await self._finish(interaction, confirmed=True, always=True)

    @discord.ui.button(label="不要送出", style=discord.ButtonStyle.secondary, emoji="✋")
    async def no(self, _button: discord.ui.Button, interaction: discord.Interaction):
        await self._finish(interaction, confirmed=False)


class BrowseInputModal(discord.ui.Modal):
    """私密輸入視窗：打進去的字只有他自己看得到，不會出現在頻道裡。

    身分證、生日、驗證碼這種東西不該叫人在公開頻道打出來 ——
    modal 送出後直接進瀏覽器，訊息紀錄裡什麼都不留。
    """

    def __init__(self, owner_id: int, delegate_id: int | None,
                 task: str, question: str):
        super().__init__(title="🔒 私密輸入（只有你看得到）")
        self.owner_id = owner_id
        self.delegate_id = delegate_id
        self.task = task
        self.add_item(discord.ui.InputText(
            label=(question[:44] or "請輸入奈奈需要的資料"),
            placeholder="打在這裡，別人看不到",
            style=discord.InputTextStyle.short,
            max_length=200,
            required=True,
        ))

    async def callback(self, interaction: discord.Interaction):
        value = (self.children[0].value or "").strip()
        if not value:
            await interaction.response.send_message("沒收到內容，再試一次好嗎？",
                                                    ephemeral=True)
            return
        logger.info("🔒 收到私密輸入 │ user=%d │ %d 字", interaction.user.id, len(value))
        await interaction.response.send_message(
            "收到了，我繼續弄 🔒（你剛剛打的東西沒有出現在頻道裡）", ephemeral=True)

        await resume_browse(interaction.channel, self.owner_id, task=self.task,
                            delegate_id=self.delegate_id,
                            actor_id=interaction.user.id,
                            confirmed=True, extra=value)


class PrivateInput(discord.ui.View):
    """「🔒 私密輸入」按鈕。只有當事人（或交代的人）按得動。"""

    def __init__(self, owner_id: int, task: str, question: str,
                 delegate_id: int | None = None):
        super().__init__(timeout=config.BROWSER_SESSION_IDLE_S)
        self.owner_id = owner_id
        self.delegate_id = delegate_id
        self.task = task
        self.question = question

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = {self.owner_id} | ({self.delegate_id} if self.delegate_id else set())
        if interaction.user and interaction.user.id in allowed:
            return True
        await interaction.response.send_message(
            "這是別人的事情，只有當事人能填喔 🌸", ephemeral=True)
        return False

    @discord.ui.button(label="私密輸入", style=discord.ButtonStyle.primary, emoji="🔒")
    async def private(self, _button: discord.ui.Button,
                      interaction: discord.Interaction):
        await interaction.response.send_modal(
            BrowseInputModal(self.owner_id, self.delegate_id,
                             self.task, self.question))


async def deliver_browse(dest, user_id: int, result: browser.Result, *, task: str,
                         delegate_id: int | None = None):
    """把結果（含截圖）送到頻道。停在確認點時附上確認按鈕。

    delegate_id：這件事是幫誰辦的。需要資料或要確認送出時，**tag 的是他**
    —— 別人的身分證只有本人給得出來，也只有本人該點頭。
    """
    if dest is None:
        return
    embed = _browse_embed(result, task)

    # 畫面上已經有個資（身分證／生日填進去了）→ 公開頻道就不貼那張圖
    private_here = isinstance(dest, discord.DMChannel) or (
        getattr(dest, "id", 0) in config.PRIVATE_ROOMS)
    shot = result.shot
    if shot and result.sensitive and not private_here:
        shot = None
        embed.set_image(url=None)
        embed.add_field(
            name="🔒 截圖沒有貼出來",
            value=("畫面上有你的個人資料，這裡是公開頻道所以我不貼。\n"
                   "想看畫面的話用 `/room open` 開個私人聊天室，或直接私訊我 🌸"),
            inline=False)

    files = []
    if shot:
        files.append(discord.File(io.BytesIO(shot), filename="nana-browse.png"))

    view = None
    if result.status == "need_confirm":
        view = ConfirmBrowse(user_id, task, delegate_id=delegate_id)
    elif result.status == "need_input":
        # 給一個私密輸入的入口 —— 身分證這種不該叫人在頻道裡打出來
        view = PrivateInput(user_id, task, result.question, delegate_id=delegate_id)

    # 要資料／要確認 → 找當事人；純粹報告結果 → 回報給交代的人
    needs_person = result.status in ("need_input", "need_confirm")
    if needs_person and delegate_id:
        who = f"<@{delegate_id}>"
        note = f"\n-# 這是 <@{user_id}> 請我幫你處理的，需要你本人回覆才能繼續 🌸"
    else:
        who = f"<@{user_id}>"
        note = ""

    try:
        await dest.send(content=who + note, embed=embed, files=files, view=view)
    except discord.HTTPException as e:
        logger.warning("送出瀏覽結果失敗：%s", e)
        try:
            await dest.send(f"{who} {result.summary or result.question}"[:1900])
        except discord.HTTPException:
            pass


def render_todo(items: list[str], at: int, *, done: bool = False,
                failed: bool = False) -> str:
    """把進度清單畫成 ntnu-gdg 助理那種待辦卡。

    那邊的視覺語言（resources/js/components/ai/AgentTodoList.vue）是：
    標題說整體狀態、右邊 `已完成/總數`、每一項前面一個狀態圖示 ——
    ✅ 做完、🔄 正在做、⚪ 還沒開始、✖ 失敗後沒做到的。
    這裡用 Discord 版的同一套，差別只在沒有動畫（Discord 沒有 CSS）。

    為什麼要有：多步驟任務中間會沉默好幾十秒，只有「第 7 步」的話使用者不知道
    還剩多少、也不知道它有沒有跑偏。攤開清單之後，等待就從「是不是當機了」
    變成「還剩兩項」。

    **任務結束後清單不刪掉**：使用者回頭想看的是「它到底幫我做了哪幾件事」，
    留一句「做完了」等於什麼都沒留下。
    """
    if not items:
        return ""

    at = max(0, min(at, len(items)))
    finished = len(items) if (done and not failed) else max(at - 1, 0)

    head = "已中止" if failed else ("完成" if done else "進行中…")
    lines = [f"**{head}**　`{finished}/{len(items)}`"]

    for i, label in enumerate(items, 1):
        if i <= finished:
            icon = "✅"
        elif failed:
            icon = "✖"
        elif i == at:
            icon = "🔄"
        else:
            icon = "⚪"
        text = label[:60]
        # 做完的畫刪節號等於在說「這件事過去了」，跟那邊的淡化效果同一個意思
        lines.append(f"{icon} {'~~' + text + '~~' if i <= finished else text}")

    return "\n".join(lines)


class BrowseProgress(discord.ui.View):
    """任務進度：**整個過程只用一則訊息**，用 ◀ ▶ 翻頁看每一步。

    以前是每一步發一則帶截圖的訊息 —— 看得到過程，但十幾步就把頻道洗掉了。
    現在所有步驟收在同一則裡：跑的時候自動停在最新一步，想回頭看就按方向鍵，
    紀錄全部留著（任務結束後按鈕還能繼續翻）。
    """

    def __init__(self, dest, user_id: int, task: str) -> None:
        super().__init__(timeout=None)      # 任務結束後還要能翻，不設逾時
        self.dest = dest
        self.user_id = user_id
        self.task = task
        self.msg: discord.Message | None = None
        self.pages: list[tuple[browser.Step, bytes | None]] = []
        self.cursor = -1          # -1 = 跟著最新一步跑
        self.done = False
        self.failed = False
        self.plan: list[str] = []
        self.plan_at = 0
        self._last_live = 0.0     # 即時畫面的節流時間戳

    # ── 內部：組出目前那一頁 ──

    def _at(self) -> int:
        return len(self.pages) - 1 if self.cursor < 0 else min(
            self.cursor, len(self.pages) - 1)

    def _todo(self) -> str:
        return render_todo(self.plan, self.plan_at,
                           done=self.done, failed=self.failed)

    def _render(self) -> tuple[str, discord.File | None]:
        if not self.pages:
            todo = self._todo()
            return (f"<@{self.user_id}> 🖥️ 開始了…\n"
                    + (todo + "\n" if todo else "")
                    + f"-# 「{self.task[:110]}」｜想知道進度隨時問我「進度？」"), None

        i = self._at()
        step, shot = self.pages[i]
        head = ("✖ **已中止**" if self.failed
                else "✅ **做完了**" if self.done else "🖥️ **進行中**")
        pos = f"第 {step.n} 步" + (f"（共 {len(self.pages)} 步，看第 {i + 1} 頁）"
                                   if len(self.pages) > 1 else "")
        follow = "" if self.cursor < 0 else "　·　⏭ 回到最新"

        # 清單放在最上面（正在做的那一項），下面才是這一步的細節與畫面 ——
        # 跟 ntnu-gdg 一樣：先看到「整體到哪」，再看到「現在在幹嘛」。
        todo = self._todo()
        body = (f"<@{self.user_id}> {head}　{pos}{follow}\n"
                + (todo + "\n" if todo else "")
                + f"-# {_safe_links(step.detail[:200])}\n"
                + f"-# 「{self.task[:110]}」")
        f = (discord.File(io.BytesIO(shot), filename=f"step-{step.n}.png")
             if shot else None)
        return body, f

    def _sync_buttons(self) -> None:
        i = self._at()
        many = len(self.pages) > 1
        self.prev.disabled = not many or i <= 0
        self.next.disabled = not many or i >= len(self.pages) - 1
        self.latest.disabled = self.cursor < 0

    async def _paint(self, interaction: discord.Interaction | None = None) -> None:
        content, f = self._render()
        self._sync_buttons()

        # 附件的用法很容易寫錯（我第一版就錯了，訊息永遠停在「開始了…」）：
        #   • attachments= 只吃 discord.Attachment（會呼叫 a.to_dict()），
        #     塞 discord.File 進去會噴 AttributeError —— 而且不是 HTTPException，
        #     很容易被漏接、然後靜靜地什麼都不做
        #   • 要換成新圖：file=<File> 再配 attachments=[] 清掉舊的
        #     （只給 file 的話 py-cord 會「保留舊附件再加一張」，會越疊越多）
        kw: dict = {"content": content, "view": self, "attachments": []}
        if f is not None:
            kw["file"] = f

        try:
            if interaction is not None:
                await interaction.response.edit_message(**kw)
            elif self.msg is not None:
                await self.msg.edit(**kw)
        except Exception as e:  # noqa: BLE001
            # 這裡刻意用 warning 不用 debug —— 上一版壓成 debug，
            # 結果進度不動卻完全查不到原因
            logger.warning("更新進度訊息失敗：%s: %s", type(e).__name__, e)

    # ── 對外 ──

    async def start(self) -> None:
        content, _ = self._render()
        self._sync_buttons()
        try:
            self.msg = await self.dest.send(content=content, view=self)
        except discord.HTTPException:
            self.msg = None

    async def update(self, step: browser.Step, shot: bytes | None = None,
                     plan: list[str] | None = None) -> None:
        """做完一步就更新那一則訊息（不發新訊息，所以不會洗頻）。"""
        if plan:
            self.plan = list(plan)
        if step.plan_at:
            self.plan_at = max(self.plan_at, step.plan_at)
        self.pages.append((step, shot))
        if len(self.pages) > config.BROWSER_MAX_KEPT_SHOTS:
            self.pages.pop(0)      # 太舊的丟掉，避免無限長
        if self.cursor >= 0:
            return                 # 使用者正在回頭翻，不要把畫面搶走
        await self._paint()

    async def live(self, shot: bytes) -> None:
        """等模型想下一步的空檔送來的即時畫面 —— 就地換圖，不發新訊息。

        使用者正在回頭翻頁時不要動（cursor >= 0），否則畫面會被搶走。
        也做節流：Discord 的訊息編輯是 5 次/5 秒。
        """
        if self.cursor >= 0 or not self.pages or self.msg is None:
            return
        now = time.time()
        if now - self._last_live < max(config.BROWSER_LIVE_INTERVAL, 2.0):
            return
        self._last_live = now
        step, _old = self.pages[-1]
        self.pages[-1] = (step, shot)      # 把最後一頁的畫面換成最新的
        await self._paint()

    async def finish(self, *, plan: list[str] | None = None,
                     plan_at: int = 0, failed: bool = False) -> None:
        """任務結束 —— 訊息留著當紀錄，按鈕還能翻，**清單也留著**。"""
        self.done = True
        self.failed = failed
        if plan:
            self.plan = list(plan)
        if plan_at:
            self.plan_at = max(self.plan_at, plan_at)
        if self.plan and not failed:
            self.plan_at = len(self.plan)     # 做完了就整張打勾
        if self.pages:
            await self._paint()
        elif self.msg is not None:
            try:
                await self.msg.delete()   # 一步都沒跑就沒有紀錄價值
            except discord.HTTPException:
                pass

    # ── 按鈕 ──

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(
            "這是別人的任務紀錄喔 🌸", ephemeral=True)
        return False

    @discord.ui.button(emoji="◀", style=discord.ButtonStyle.secondary)
    async def prev(self, _b: discord.ui.Button, interaction: discord.Interaction):
        self.cursor = max(0, self._at() - 1)
        await self._paint(interaction)

    @discord.ui.button(emoji="▶", style=discord.ButtonStyle.secondary)
    async def next(self, _b: discord.ui.Button, interaction: discord.Interaction):
        self.cursor = min(len(self.pages) - 1, self._at() + 1)
        await self._paint(interaction)

    @discord.ui.button(emoji="⏭", label="最新", style=discord.ButtonStyle.primary)
    async def latest(self, _b: discord.ui.Button, interaction: discord.Interaction):
        self.cursor = -1
        await self._paint(interaction)


def _voice_for(dest) -> "discord.VoiceClient | None":
    """這個頻道所在的伺服器裡，奈奈有沒有在語音頻道。"""
    guild = getattr(dest, "guild", None)
    if guild is None:
        return None
    vc = guild.voice_client
    return vc if vc and vc.is_connected() else None


async def narrate_step(dest, step: browser.Step) -> None:
    """在語音頻道用聲音講一句她正在做什麼。

    只有奈奈已經在語音頻道（有人 /join 過）才會念，而且句子要短 ——
    TTS 一句 2~4 秒，太長會排隊排到下一步都做完了。
    """
    if not config.BROWSER_NARRATE:
        return
    if _voice_for(dest) is None:
        return
    line = re.sub(r"https?://\S+", "網址", step.detail)      # 別把網址念出來
    line = re.sub(r"（[^）]*）", "", line).strip()             # 去掉括號註記
    line = line[:60]
    if not line:
        return
    try:
        await asyncio.to_thread(bridge.speak, f"第{step.n}步，{line}")
    except Exception as e:  # noqa: BLE001
        logger.debug("旁白失敗（忽略）：%s", e)


async def run_browse_task(dest, user_id: int, task: str, url: str = "",
                          delegate_id: int | None = None,
                          delegate_name: str = "", search_hint: str = "",
                          secret: str = "", redact: tuple = ()):
    """背景執行一次瀏覽任務，做完把結果和截圖送到頻道。

    delegate_id：這件事是幫誰辦的（「幫 @虫合 掛號」時就是虫合）。
    需要資料或要確認送出時會 tag 他，他回的話也能接回這個任務。

    secret：**task 裡面有個資的時候一定要帶**。帶了之後 task 原文就不會
    進 log、也不會被寫進對話歷史（不然他的電話會變成聊天記錄，下一輪模型
    還會自己複述出來）。傳一句不含個資的描述進來替代它。

    redact：回報裡不准出現的字串（就是那些個資）。畫面和錄影 `browser.py`
    自己擋得住，但 **summary 是模型寫的** —— 它很可能順手把訂位人姓名
    念出來。公開頻道貼那個等於前面擋的都白擋了，所以在這裡再塗一次。
    """
    if getattr(dest, "id", None):
        _last_channel_of[user_id] = dest.id
    shown = secret or task
    logger.info("🖥️ 開始瀏覽任務 │ user=%d │ %s%s%s", user_id, shown[:60],
                f" │ {url}" if url else "",
                f" │ 幫 {delegate_name}({delegate_id}) 辦" if delegate_id else "")
    stats.bump(stats.BROWSE)
    prog = BrowseProgress(dest, user_id, task)
    await prog.start()
    # on_closed 有可能在任務結束「之後」才被呼叫（畫面留著的情況），
    # 那時候 result 這個區域變數已經不在它的閉包範圍裡了，所以用一個小盒子帶過去
    result_holder: dict = {}
    try:
        private_here = isinstance(dest, discord.DMChannel) or (
            getattr(dest, "id", 0) in config.PRIVATE_ROOMS)
        async def on_step(step, shot=None, plan=None):
            await prog.update(step, shot, plan=plan)
            await narrate_step(dest, step)

        # 做完之後畫面會留著（見 browser._finish），所以錄影不是在任務結束時
        # 拿得到 —— Playwright 要等 context 關掉才把 webm 寫完。真的收掉的時候
        # 再把影片補送過來。
        async def on_closed(_uid: int, video: str | None):
            # 瀏覽器沒了就不該再往語音頻道送它的聲音
            try:
                await set_browser_sound(user_id, False)
            except Exception as e:  # noqa: BLE001
                logger.debug("關瀏覽器聲音失敗（忽略）：%s", e)
            if not video:
                return
            await send_browse_video(
                dest, user_id,
                browser.Result(status="done", video=video,
                               sensitive=result_holder.get("sensitive", False)))

        result = await browser.start(user_id, task, start_url=url or None,
                                     delegate_id=delegate_id,
                                     delegate_name=delegate_name,
                                     private_channel=private_here,
                                     search_hint=search_hint,
                                     on_step=on_step,
                                     on_frame=prog.live,
                                     on_closed=on_closed)
        # 影片是任務結束後才收掉的，那時候要知道畫面上有沒有個資才決定能不能傳
        result_holder["sensitive"] = result.sensitive
    except Exception as e:  # noqa: BLE001
        logger.warning("瀏覽任務失敗：%s", e)
        result = browser.Result(status="error", summary=f"中途出錯了：{str(e)[:150]}")
    # blocked／error／max_steps 代表沒做完 —— 清單剩下的要標成中止，
    # 不能全部打勾（那等於騙人說做完了）。need_confirm / need_input 是
    # 「停下來等你回話」，不算失敗。
    await prog.finish(plan=result.plan, plan_at=result.plan_at,
                      failed=result.status in ("blocked", "error", "max_steps"))
    # 把「她停下來要問什麼」一起記下來 —— 只記 need_input 這個狀態的話，
    # 事後根本查不出她為什麼會在「看yt」這種任務上要人給資料。
    logger.info("🖥️ 瀏覽任務結束 │ user=%d │ %s%s%s%s", user_id, result.status,
                f" │ 停在 {result.url[:80]}" if result.url else "",
                f" │ 問：{result.question[:120]}" if result.question else "",
                f" │ 錄影 {result.video}" if result.video else "")
    for word in redact:
        word = (word or "").strip()
        if len(word) < 2:
            continue
        result.summary = (result.summary or "").replace(word, "（他給的資料）")
        result.question = (result.question or "").replace(word, "（他給的資料）")
    await deliver_browse(dest, user_id, result, task=task, delegate_id=delegate_id)
    await send_browse_video(dest, user_id, result)

    # 把「她剛剛去看了什麼、看到什麼」寫進對話歷史 ——
    # 沒有這個的話使用者追問「那個 XX 有什麼特點」時她會說「我還沒看到」，
    # 明明十二步前才剛捲完整頁。
    try:
        u = bot.get_user(user_id)
        name = u.display_name if u else "他"
        session = conv_manager.get_session(user_id, getattr(dest, "id", 0))
        session.add_message("user", f"[{name}] 說：（請你上網幫我：{shown}）")
        session.add_message("assistant",
                            "（我去幫他辦完了，細節不留在聊天記錄裡）" if secret
                            else (result.summary or result.question
                                  or "（我去看過了，把畫面傳給你了）"))
    except Exception as e:  # noqa: BLE001
        logger.debug("寫入瀏覽對話歷史失敗（忽略）：%s", e)

    asyncio.create_task(learn_from_browse(user_id, task, result))
    return result


async def send_browse_video(dest, user_id: int, result: browser.Result) -> None:
    """把操作錄影傳上去（太大就只說有錄但傳不了）。

    Discord 不讓機器人開螢幕分享，所以「事後可以倒回去看」的錄影是最接近的東西。
    畫面上有個資又在公開頻道時不傳 —— 影片裡什麼都看得到。
    """
    path = result.video
    if not path:
        return
    try:
        if result.sensitive and not (
                isinstance(dest, discord.DMChannel)
                or getattr(dest, "id", 0) in config.PRIVATE_ROOMS):
            logger.info("🎥 錄影含個資且在公開頻道，不傳")
            return
        size_mb = os.path.getsize(path) / 1024 / 1024
        if size_mb > config.BROWSER_MAX_VIDEO_MB:
            await dest.send(f"-# 🎥 這次的操作錄影 {size_mb:.1f} MB，超過上限傳不上來。")
            return
        await dest.send(
            content=f"-# 🎥 剛剛的操作錄影（{size_mb:.1f} MB）—— 可以倒回去看每一步",
            file=discord.File(path, filename="nana-browse.webm"))
    except discord.HTTPException as e:
        logger.warning("傳錄影失敗：%s", e)
    except OSError as e:
        logger.warning("讀錄影檔失敗：%s", e)
    finally:
        browser.cleanup_video(path)


async def learn_from_browse(user_id: int, task: str, result: browser.Result) -> None:
    """把「奈奈幫他上網做了什麼」記進長期記憶。

    只記真的做完的（done）—— 半途卡住的紀錄下來只會變雜訊。
    **個資一定先遮掉**：使用者交代的話裡很常直接帶著身分證和生日
    （「幫我掛號，身分證 A1234…」），那種東西不該寫進資料庫。
    """
    if not (config.MEMORY_ENABLED and result.status == "done"):
        return
    user = bot.get_user(user_id)
    name = user.display_name if user else str(user_id)
    desc = (f"（他請你用瀏覽器幫他辦事：{browser.redact(task)}）"
            f"結果：{browser.redact(result.summary)}")
    # 沿用一般聊天那條記憶抽取的路（含去重、個人/共享分流）
    await learn_from(user_id, name, desc, result.summary)


# 任務進行中被問「進度？」時的關鍵字。只有真的有任務在跑才會比對，
# 所以不會影響平常聊天（也不必為此多打一次模型）。
_PROGRESS_ASKS = (
    "進度", "怎樣了", "怎麼樣了", "好了嗎", "弄好了嗎", "做完了嗎", "完成了嗎",
    "到哪了", "弄到哪", "還要多久", "還沒好", "在做什麼", "在幹嘛", "現在如何",
    "status", "progress",
)


async def send_browse_progress(message: discord.Message, snap: dict) -> None:
    """把目前進度和最後看到的畫面回給使用者。"""
    step_no, mx = snap["step_no"], snap["max_steps"]
    elapsed = snap["elapsed"]
    waiting = snap.get("awaiting")

    if waiting == "confirm":
        head = "我停在**等你確認送出**那一步了，上面那則訊息按一下就會繼續 🌸"
    elif waiting == "input":
        head = "我在**等你給我資料**，你直接打給我就好 🌸"
    else:
        head = f"還在弄，已經做了 **{step_no}** 步（上限 {mx}），花了 {elapsed} 秒。"

    embed = discord.Embed(title="🖥️ 目前進度", description=head, color=0xFFB7C5)
    embed.add_field(name="你交代的事", value=snap["task"][:1000] or "—", inline=False)
    # 問「進度？」的人想知道的是「還剩多少」，清單比「做了 7 步」直觀得多
    todo = render_todo(snap.get("plan") or [], snap.get("plan_at") or 0)
    if todo:
        embed.add_field(name="進度", value=todo[:1000], inline=False)
    if snap["steps"]:
        lines = [f"{s.n}. {_safe_links(s.detail)}" for s in snap["steps"][-6:]]
        embed.add_field(name="做過的步驟", value="\n".join(lines)[:1000], inline=False)
    if snap["url"]:
        embed.add_field(name="現在這一頁",
                        value=f"{snap['title'][:80]}\n<{snap['url'][:400]}>", inline=False)

    files = []
    if snap["shot"]:
        files.append(discord.File(io.BytesIO(snap["shot"]), filename="nana-progress.png"))
        embed.set_image(url="attachment://nana-progress.png")
        embed.set_footer(text=f"— {config.BOT_NAME}｜這是我最後看到的畫面")
    else:
        embed.set_footer(text=f"— {config.BOT_NAME}")

    try:
        await message.reply(embed=embed, files=files, mention_author=False)
    except discord.HTTPException as e:
        logger.warning("回報進度失敗：%s", e)


async def resume_browse(dest, owner_id: int, *, task: str,
                        delegate_id: int | None = None,
                        actor_id: int | None = None, **kw):
    """接續一個停住的任務，**並且照樣把進度清單畫出來**。

    以前接續的那一段完全沒有進度顯示：使用者回答了驗證碼之後，畫面就停在
    「我繼續弄」，接下來可能還要跑十步，中間什麼都看不到 —— 清單偏偏在這時候不見。
    現在接續的那一段也開一個進度訊息，清單接著原本的進度往下走。
    """
    actor = actor_id if actor_id is not None else owner_id
    prog = BrowseProgress(dest, owner_id, task)
    # 接續之前先把清單接回來，不然新的進度訊息會從空白開始
    session = browser.pending_for(actor) or browser.awaiting_input(actor)
    if session is not None:
        prog.plan = list(getattr(session, "plan", []) or [])
        prog.plan_at = getattr(session, "plan_at", 0) or 0
    await prog.start()

    async def on_step(step, shot=None, plan=None):
        await prog.update(step, shot, plan=plan)
        await narrate_step(dest, step)

    try:
        result = await browser.resume(actor, on_step=on_step,
                                      on_frame=prog.live, **kw)
    except Exception as e:  # noqa: BLE001
        logger.warning("接續瀏覽任務失敗：%s", e)
        result = browser.Result(status="error", summary=f"中途出錯了：{str(e)[:150]}")

    await prog.finish(plan=result.plan, plan_at=result.plan_at,
                      failed=result.status in ("blocked", "error", "max_steps"))
    await deliver_browse(dest, owner_id, result, task=task,
                         delegate_id=delegate_id)
    return result


async def continue_browse_task(message: discord.Message, answer: str):
    """有人補了資料 → 接續那個停住的瀏覽任務。

    回話的可能是交代的人，也可能是「被代辦的當事人」（他來給自己的身分證），
    所以 session 是用參與者找的，結果也要回報給原本交代的人。
    """
    s = browser.awaiting_input(message.author.id)
    task = s.task if s else ""
    owner_id = s.user_id if s else message.author.id
    delegate_id = s.delegate_id if s else None
    await resume_browse(message.channel, owner_id, task=task,
                        delegate_id=delegate_id, actor_id=message.author.id,
                        confirmed=True, extra=answer)


@bot.slash_command(name="browse", description="請奈奈用瀏覽器幫你操作或查詢（例如掛號）🖥️")
@discord.option("task", type=str, description="你要她做什麼，例如「掛台大心臟科下週三下午」")
@discord.option("url", type=str, description="知道網址就給她（選填）", required=False)
@discord.option("for_user", type=discord.Member, required=False,
                description="這是幫誰辦的？需要資料時會直接問他（選填）")
async def slash_browse(
    ctx: discord.ApplicationContext,
    task: str,
    url: str = "",
    for_user: discord.Member = None,
):
    if not config.BROWSER_ENABLED:
        await ctx.respond("瀏覽器操作功能目前是關閉的，請管理員用 `/settings browser` 打開 🌸",
                          ephemeral=True)
        return
    if not browser.AVAILABLE:
        await ctx.respond("這台機器還沒裝好 Playwright，我沒辦法開瀏覽器 😵‍💫", ephemeral=True)
        return

    perms = getattr(ctx.author, "guild_permissions", None)
    if config.BROWSER_ADMIN_ONLY and not (perms and perms.manage_guild):
        await ctx.respond("這個功能目前只開放給管理員使用喔 🌸", ephemeral=True)
        return

    who = f"幫 {for_user.display_name} " if for_user else "幫你"
    await ctx.respond(
        f"好，我去{who}看看 🖥️\n-# 「{task[:120]}」— 操作網站要一點時間，"
        f"做完（或需要問資料）我會把畫面截圖傳上來。"
        + (f"\n-# 需要 {for_user.mention} 的資料時我會直接問他。" if for_user else "")
    )
    # 不要 await 在 interaction 上 —— 瀏覽動輒好幾分鐘，早就逾時了
    asyncio.create_task(run_browse_task(
        ctx.channel, ctx.author.id, task, url,
        delegate_id=(for_user.id if for_user else None),
        delegate_name=(for_user.display_name if for_user else "")))


@bot.slash_command(name="todos", description="查看你的待辦清單 📝")
async def slash_todos(ctx: discord.ApplicationContext):
    if not config.AGENT_ENABLED:
        await ctx.respond("待辦功能目前是關閉的喔。", ephemeral=True)
        return

    items = await reminders.todo_list(ctx.author.id)
    if not items:
        await ctx.respond(
            "你的待辦清單是空的～\n跟我說「**幫我記一下要買牛奶**」就會記下來 📝",
            ephemeral=True,
        )
        return

    lines = "\n".join(f"`#{i}`　{t}" for i, t in items[:40])
    embed = discord.Embed(
        title="📝 你的待辦清單",
        description=f"{lines}\n\n完成的話跟我說「**○○做完了**」就會劃掉。",
        color=0xFFB7C5,
    )
    await ctx.respond(embed=embed, ephemeral=True)


@bot.slash_command(name="memories", description=f"看看{config.BOT_NAME}記得你哪些事 🧠")
async def slash_memories(ctx: discord.ApplicationContext):
    if not config.MEMORY_ENABLED:
        await ctx.respond("長期記憶目前是關閉的喔。", ephemeral=True)
        return

    items = await memory.list_memories(ctx.author.id)
    if not items:
        await ctx.respond(
            f"{config.BOT_NAME}還沒記住關於你的事呢～多跟我聊聊吧 💛", ephemeral=True
        )
        return

    embed = discord.Embed(
        title=f"🧠 {config.BOT_NAME}記得關於你的事",
        description=f"共 {len(items)} 則。想全部刪掉的話用 `/forget`。",
        color=0xFFB7C5,
    )
    grouped: dict[str, list[str]] = {}
    for m in items:
        grouped.setdefault(memory._KIND_LABEL.get(m.kind, "其他"), []).append(m.content)
    for label, contents in grouped.items():
        # Discord 單一欄位上限 1024 字
        text = "\n".join(f"• {c}" for c in contents)
        embed.add_field(name=label, value=text[:1020], inline=False)

    await ctx.respond(embed=embed, ephemeral=True)


@bot.slash_command(name="forget", description=f"讓{config.BOT_NAME}忘掉關於你的所有記憶 🗑️")
async def slash_forget(ctx: discord.ApplicationContext):
    if not config.MEMORY_ENABLED:
        await ctx.respond("長期記憶目前是關閉的喔。", ephemeral=True)
        return

    n = await memory.forget(ctx.author.id)
    conv_manager.clear_all_user_sessions(ctx.author.id)
    logger.info("🧠 清除記憶 │ %s │ %d 則", ctx.author.display_name, n)
    await ctx.respond(
        f"好，{config.BOT_NAME}把關於你的 {n} 則記憶都刪掉了，對話也重新開始 🌱"
        if n else f"{config.BOT_NAME}本來就沒記住關於你的事喔～",
        ephemeral=True,
    )


@bot.slash_command(name="help", description=f"了解{config.BOT_NAME}的所有功能 📖")
async def slash_help(ctx: discord.ApplicationContext):
    await ctx.respond(embed=build_help_embed())


@bot.slash_command(name="support", description="取得心理健康支持資源 📞")
async def slash_support(ctx: discord.ApplicationContext):
    embed = discord.Embed(
        title="📞 心理健康支持資源",
        description="如果你或身邊的人正在經歷困難，以下是可以提供幫助的專業資源：",
        color=0xFF8C00,
    )
    embed.add_field(
        name="🇹🇼 台灣",
        value=(
            "• **安心專線** 1925（24小時免費）\n"
            "• **生命線** 1995\n"
            "• **張老師專線** 1980\n"
            "• **家暴專線** 113\n"
            "• **男性關懷專線** 0800-013-999"
        ),
        inline=False,
    )
    embed.add_field(
        name="🌐 線上資源",
        value=(
            "• [台灣自殺防治安心專線](https://www.tsos.org.tw/)\n"
            "• [心理衛生中心](https://mental-health.gov.tw/)"
        ),
        inline=False,
    )
    embed.add_field(
        name="💡 提醒",
        value="尋求幫助是勇敢的表現，不是軟弱。\n記得，你不是一個人 💛",
        inline=False,
    )
    embed.set_footer(text=f"— {config.BOT_NAME} 🌸 | 你值得被好好對待")
    await ctx.respond(embed=embed)


# ── 重點關注用戶與審核控制台 ───────────────────────────


focus_group = bot.create_group("focus", "重點關注用戶訊息審核 🔎")


@focus_group.command(name="channel", description="設定重點關注訊息的審核頻道")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="管理員接收審核卡片的頻道")
async def focus_channel(ctx: discord.ApplicationContext, channel: discord.TextChannel):
    gconf.set(ctx.guild_id, "FOCUS_REVIEW_CHANNEL_ID", channel.id, by=ctx.author.id)
    await ctx.respond(f"✅ 重點關注審核頻道已設為 {channel.mention}。", ephemeral=True)


@focus_group.command(name="add", description="加入重點關注用戶")
@discord.default_permissions(administrator=True)
@discord.option("member", type=discord.Member, description="所有發言都必須經過審核的成員")
async def focus_add(ctx: discord.ApplicationContext, member: discord.Member):
    if not gconf.get(ctx.guild_id, "FOCUS_REVIEW_CHANNEL_ID"):
        await ctx.respond("請先用 `/focus channel` 設定審核頻道，再加入重點關注用戶。",
                          ephemeral=True)
        return
    if member.bot:
        await ctx.respond("不能把機器人加入重點關注名單。", ephemeral=True)
        return
    if member.id not in config.FOCUS_WATCHED_USERS:
        config.FOCUS_WATCHED_USERS.append(member.id)
        config.save_settings()
    await ctx.respond(
        f"🔎 已將 {member.mention} 加入重點關注名單；之後的發言都會先進入審核。",
        ephemeral=True,
    )


@focus_group.command(name="remove", description="移除重點關注用戶")
@discord.default_permissions(administrator=True)
@discord.option("member", type=discord.Member, description="要解除重點關注的成員")
async def focus_remove(ctx: discord.ApplicationContext, member: discord.Member):
    if member.id in config.FOCUS_WATCHED_USERS:
        config.FOCUS_WATCHED_USERS.remove(member.id)
        config.save_settings()
        text = f"✅ 已將 {member.mention} 移出重點關注名單。"
    else:
        text = f"{member.mention} 不在重點關注名單中。"
    await ctx.respond(text, ephemeral=True)


@focus_group.command(name="mode", description="切換 AI 或人工訊息審核")
@discord.default_permissions(administrator=True)
@discord.option("mode", type=str, description="選擇審核方式", choices=["人工審核", "AI 審核"])
async def focus_mode(ctx: discord.ApplicationContext, mode: str):
    config.FOCUS_REVIEW_MODE = "ai" if mode == "AI 審核" else "manual"
    config.save_settings()
    note = "（含附件的訊息仍會轉人工審核）" if config.FOCUS_REVIEW_MODE == "ai" else ""
    await ctx.respond(f"✅ 已切換為 **{mode}** {note}", ephemeral=True)


@focus_group.command(name="list", description="查看重點關注用戶名單")
@discord.default_permissions(administrator=True)
async def focus_list(ctx: discord.ApplicationContext):
    users = config.FOCUS_WATCHED_USERS
    text = "\n".join(f"• <@{uid}> (`{uid}`)" for uid in users) or "目前沒有重點關注用戶。"
    await ctx.respond(embed=discord.Embed(title="🔎 重點關注名單", description=text,
                                          color=0x5865F2), ephemeral=True)


@focus_group.command(name="pending", description="查看待人工審核訊息")
@discord.default_permissions(administrator=True)
async def focus_pending(ctx: discord.ApplicationContext):
    items = focus_review.pending_summary()
    text = "\n".join(
        f"• `#{item.id}` <@{item.author_id}> → <#{item.channel_id}>" for item in items
    ) or "目前沒有待審訊息。"
    await ctx.respond(embed=discord.Embed(title="📨 待審佇列", description=text,
                                          color=0xF0A500), ephemeral=True)


@focus_group.command(name="panel", description="開啟重點關注管理控制台")
@discord.default_permissions(administrator=True)
async def focus_panel(ctx: discord.ApplicationContext):
    await ctx.respond(embed=focus_review.control_embed(ctx.guild_id),
                      view=focus_review.FocusControlView(), ephemeral=True)


# ── 設定指令 ───────────────────────────────────────────


# ── 自訂提示詞（每個伺服器一份）────────────────────────
#
# 用 Modal 而不是指令參數：角色設定動輒幾百字，塞進斜線指令的參數裡沒辦法換行、
# 也看不到原本寫了什麼。Modal 可以**預先填好目前正在用的內容**，改哪一句改哪一句。

_PROMPT_KINDS = {
    "角色設定": ("PERSONA_PROMPT", "奈奈在這個伺服器的個性與說話方式"),
    "入群審核規則": ("REVIEW_RULES", "審核入群表單時的判斷標準"),
    "入群表單欄位": ("REVIEW_FORM_FIELDS", "一行一個欄位名稱"),
    "版規": ("RULE_GUARD_RULES", "自傷相關貼文的判斷依據（版規守門用）"),
}


def _current_text(guild_id: int | None, key: str) -> str:
    """目前實際生效的內容 —— 沒改過就是程式的預設值。

    **一定要預填**：叫人在空白框裡重寫一份角色設定，等於逼他從零開始，
    多半會漏掉原本寫得好好的東西。
    """
    if key == "REVIEW_FORM_FIELDS":
        return "\n".join(gconf.form_fields(guild_id))
    if key == "PERSONA_PROMPT":
        return gconf.get(guild_id, key) or config.PERSONA_PROMPT
    if key == "REVIEW_RULES":
        return gconf.get(guild_id, key) or review_module.REVIEW_RULES
    if key == "RULE_GUARD_RULES":
        return gconf.get(guild_id, key) or config.RULE_GUARD_RULES
    return str(gconf.get(guild_id, key) or "")


class PromptModal(discord.ui.Modal):
    """改提示詞的那個視窗。"""

    def __init__(self, guild_id: int, key: str, label: str, current: str) -> None:
        super().__init__(title=f"編輯：{label}"[:45])
        self.guild_id = guild_id
        self.key = key
        self.label = label
        self.add_item(discord.ui.InputText(
            label=label[:45],
            style=discord.InputTextStyle.long,
            value=current[:4000],          # Discord 的上限
            max_length=4000,
            required=True,
        ))

    async def callback(self, interaction: discord.Interaction) -> None:
        text = (self.children[0].value or "").strip()
        if not text:
            await interaction.response.send_message("內容不能是空的。", ephemeral=True)
            return

        if self.key == "REVIEW_FORM_FIELDS":
            fields = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(fields) < 3:
                # detect_form 要對上 3 個欄位才算表單，少於 3 個永遠偵測不到
                await interaction.response.send_message(
                    "至少要 3 個欄位喔 —— 訊息裡對上 3 個才會被當成表單。",
                    ephemeral=True)
                return
            gconf.set(self.guild_id, self.key, fields, by=interaction.user.id)
            done = "、".join(fields)
        else:
            gconf.set(self.guild_id, self.key, text, by=interaction.user.id)
            done = f"{len(text)} 字"

        logger.info("⚙️ %s 更新了「%s」│ %s │ %s",
                    interaction.user.display_name, self.label,
                    interaction.guild.name if interaction.guild else "?", done)

        note = ""
        if self.key == "PERSONA_PROMPT":
            note = ("\n-# 安全底線（不做診斷、自傷求助給專線、訊息格式）"
                    "由程式固定接在後面，改不掉也不用自己寫。")
        elif self.key == "REVIEW_RULES":
            note = "\n-# 回覆格式（那段 JSON）由程式固定接上，不用自己寫。"
        elif self.key == "RULE_GUARD_RULES":
            note = ("\n-# 判斷怎麼回、語氣要關心、以及「不確定就交給人」"
                    "這些由程式固定接上，改不掉。")

        await interaction.response.send_message(
            f"✅ 「{self.label}」已更新（{done}）。{note}", ephemeral=True)


# ── 版規守門 🛡️ ────────────────────────────────────────

async def _guard_channel(guild_id: int):
    """版規的事情要貼到哪 —— 沒單獨設就借客服單／警告頻道。"""
    cid = (gconf.get(guild_id, "RULE_VOTE_CHANNEL_ID")
           or gconf.get(guild_id, "MOD_CHANNEL_ID")
           or gconf.get(guild_id, "TICKET_STAFF_CHANNEL_ID")
           or gconf.get(guild_id, "ALERT_CHANNEL_ID"))
    return bot.get_channel(cid) if cid else None


async def handle_guard(message: discord.Message, verdict) -> None:
    """同一次判斷裡的版規結果 → 照規則處置。

    三條路差很多，而且**不對稱是刻意的**：
      • 明確違規 → 刪、頻道留一句、私訊他怎麼改寫、管理員收到附還原鈕的卡片
      • 說不準   → **不刪**，到管理頻道開投票，訊息留在原地
      • 沒問題   → 什麼都不做（連紀錄都不留，不然等於在建檔監控每個人）
    """
    if verdict is None or verdict.result == guard.OK:
        return

    allowed = guard.may_act(message)
    if not allowed.ok:
        # 不能自己動手不代表沒事 —— 交給人看（管理員自己的貼文除外，
        # 那種事不該由機器人把人叫出來公審）
        if verdict.violating and "管理員" not in allowed.why:
            await _guard_vote(message, verdict, note=f"（我不能自己處理：{allowed.why}）")
        return

    if verdict.result == guard.UNSURE:
        await _guard_vote(message, verdict)
        return

    # ── 明確違規 ──
    gid = message.guild.id
    author = message.author
    action_id, payload = await guard.take_down(bot, message, verdict)

    # ① 頻道留一句（安靜刪掉會讓人以為自己看錯，發文者也會覺得被偷偷處理）
    with contextlib.suppress(discord.HTTPException):
        notice = await message.channel.send(
            guard.notice_text(verdict, author.id), view=guard.NoticeView())
        if action_id:
            guard.set_notice_message(action_id, notice.id)

    # ② 私訊他本人：關心的口氣 + 怎麼改寫 + 申訴
    with contextlib.suppress(discord.HTTPException):
        dm = author.dm_channel or await author.create_dm()
        await dm.send(guard.dm_text(verdict, message.guild.name))

    # ③ 管理員（附「↩ 放回去」）
    channel = await _guard_channel(gid)
    if channel is not None and action_id:
        row = guard.action_row(action_id) or {}
        with contextlib.suppress(discord.HTTPException):
            card = await channel.send(
                f"{moderation.ping_staff(gid)} 🛡️ 我移除了一則貼文".strip(),
                embed=guard.staff_embed(row), view=guard.StaffView())
            guard.set_staff_message(action_id, card.id)


async def _guard_vote(message: discord.Message, verdict, note: str = "") -> None:
    """說不準 → 開投票。**訊息留在原地**，投票期間不動它。"""
    gid = message.guild.id
    channel = await _guard_channel(gid)
    if channel is None:
        logger.info("🛡️ 想開投票但沒有管理頻道（#%d）", message.id)
        return

    vote_id = guard.open_vote(guild_id=gid, message=message, verdict=verdict)
    if not vote_id:
        return
    row = {"id": vote_id, "guild_id": gid, "channel_id": message.channel.id,
           "message_id": message.id, "author_id": message.author.id,
           "author_name": message.author.display_name,
           "excerpt": (message.content or "")[:500],
           "reason": (verdict.reason + (" " + note if note else ""))[:600],
           "status": guard.VOTING}
    with contextlib.suppress(discord.HTTPException):
        card = await channel.send(
            f"{moderation.ping_staff(gid)} 🛡️ 有一則我判不準，請你們看一下".strip(),
            embed=guard.vote_embed(row), view=guard.VoteView())
        guard.set_vote_message(vote_id, card.id)
    logger.info("🛡️ 開投票 #%d │ %s │ %s", vote_id,
                message.author.display_name, verdict.reason[:60])


async def _guard_vote_cast(interaction: discord.Interaction, row: dict,
                           counts: dict) -> None:
    """有人投票了 → 更新票數；到門檻就執行。"""
    need = int(config.RULE_GUARD_VOTES_NEEDED)
    keep, remove = counts.get("keep", 0), counts.get("remove", 0)
    status = guard.VOTING
    if remove >= need:
        status = guard.REMOVED
    elif keep >= need:
        status = guard.KEPT

    if status != guard.VOTING:
        guard.close_vote(row["id"], status)
        row = {**row, "status": status}

    if status == guard.REMOVED:
        channel = bot.get_channel(row["channel_id"])
        msg = None
        if channel is not None:
            with contextlib.suppress(discord.HTTPException):
                msg = await channel.fetch_message(row["message_id"])
        if msg is not None:
            v = guard.Verdict(result=guard.VIOLATION, category="投票決定",
                              reason=f"管理員投票：{remove} 票移除",
                              confidence=1.0)
            action_id, _payload = await guard.take_down(bot, msg, v)
            with contextlib.suppress(discord.HTTPException):
                notice = await channel.send(
                    guard.notice_text(v, row["author_id"]),
                    view=guard.NoticeView())
                if action_id:
                    guard.set_notice_message(action_id, notice.id)
            user = bot.get_user(row["author_id"])
            if user is not None:
                with contextlib.suppress(discord.HTTPException):
                    dm = user.dm_channel or await user.create_dm()
                    await dm.send(
                        "管理員看過之後，把你稍早在群裡那則收起來了 🌸\n"
                        "-# 不是因為你講的事情不重要 —— 是那樣的寫法"
                        "可能會影響到其他正在撐著的人。\n"
                        "-# 覺得弄錯了的話，在那個頻道按「↩ 我覺得弄錯了」跟我說。")

    with contextlib.suppress(discord.HTTPException):
        await interaction.message.edit(
            embed=guard.vote_embed(row),
            view=None if status != guard.VOTING else guard.VoteView())


async def _guard_appeal(interaction: discord.Interaction, action_id: int) -> None:
    await interaction.response.send_modal(GuardAppealModal(action_id))


class GuardAppealModal(discord.ui.Modal):
    """他說「我覺得弄錯了」時要寫的那段。

    一定要他寫：管理員需要知道**他原本想講什麼**才判得出來是不是誤刪，
    而且他寫的那段會變成「以後不要再擋這類」的依據（見 guard.learn_allow）。
    """

    def __init__(self, action_id: int) -> None:
        super().__init__(title="跟我說哪裡弄錯了")
        self.action_id = action_id
        self.add_item(discord.ui.InputText(
            label="你原本想講的是什麼？",
            style=discord.InputTextStyle.long,
            placeholder="例如：我是在說我撐過來了，不是在推薦方法。",
            max_length=800, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        reason = (self.children[0].value or "").strip()
        guard.open_appeal(self.action_id, interaction.user.id, reason)

        row = guard.action_row(self.action_id) or {}
        channel = await _guard_channel(row.get("guild_id") or 0)
        if channel is not None:
            with contextlib.suppress(discord.HTTPException):
                card = await channel.send(
                    f"{moderation.ping_staff(row.get('guild_id'))} "
                    f"🛡️ <@{interaction.user.id}> 說我剛剛那則判錯了".strip(),
                    embed=guard.staff_embed(guard.action_row(self.action_id) or row),
                    view=guard.StaffView())
                # **這張也要綁**，不然它上面的「放回去」會說找不到紀錄
                guard.link_message(self.action_id, card.id, "appeal_card")
        await interaction.followup.send(
            "我收到了，已經請管理員再看一次 🌸\n"
            "-# 他們覺得你說得有道理的話，我會把那則**連圖片一起**放回原頻道，"
            "而且以後不會再擋類似的寫法。", ephemeral=True)


async def _guard_staff_done(interaction: discord.Interaction, action_id: int,
                            outcome: str, note: str) -> None:
    """管理員按了放回去／維持移除。"""
    guard.decide_appeal(action_id, outcome, interaction.user.id)
    row = guard.action_row(action_id) or {}
    with contextlib.suppress(discord.HTTPException):
        await interaction.message.edit(embed=guard.staff_embed(row), view=None)

    user = bot.get_user(row.get("author_id") or 0)
    if user is not None:
        with contextlib.suppress(discord.HTTPException):
            dm = user.dm_channel or await user.create_dm()
            await dm.send(
                ("↩ 管理員看過了，你說得有道理 —— 我把那則放回原頻道了 🌸\n"
                 "-# 以後類似的寫法我不會再擋。抱歉這次弄錯了。")
                if outcome == "restored" else
                ("管理員看過了，這次還是先收著 🙏\n"
                 "-# 不是說你講的事不重要。想聊的話我都在。"))
    logger.info("🛡️ 申訴處理 #%d → %s（由 %d）│ %s",
                action_id, outcome, interaction.user.id, note)


# ── 警告與舉發 ⚠️ ──────────────────────────────────────

async def _case_sweeper() -> None:
    """定期把「卡住」的案子往下推。

    沒有這個的話，**一個不回話的人就能讓整件事永遠停在那裡** ——
    而在那裡等的是來求助的那一個人。三種卡法各有各的處理：

      1. 問了沒人回 → 標成「沒有回應」，照現有的說法判一次
      2. 和解沒下文 → 當作沒有和解（私訊裡本來就寫「不回覆就當作不和解」）
      3. 判完了但管理員也沒處理 → 結案，**但不是判定不成立**

    第 3 點的措辭很重要：「先收起來」跟「你講的不算數」是兩回事，
    而後者會讓人再也不想講。
    """
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            await _sweep_cases_once()
        except Exception as e:  # noqa: BLE001
            logger.warning("🚩 掃卡住的案子失敗（忽略）：%s", e)
        await asyncio.sleep(max(config.MOD_SWEEP_MINUTES, 1) * 60)


async def _sweep_cases_once() -> None:
    # ① 和解沒下文 → 當作不和解，然後重判
    for case in moderation.settlements_timed_out():
        moderation.decline_settlement(
            case.id, reply=f"超過 {config.MOD_SETTLE_TIMEOUT_HOURS} 小時沒有回應")
        logger.info("🤝 #%d 和解等太久，當作沒有和解", case.id)
        await _settle_step(case.id)

    # ② 問了沒人回 → 標記之後照現有的說法判
    for case in moderation.asks_timed_out():
        n = moderation.mark_unanswered(case.id, config.MOD_ASK_TIMEOUT_HOURS)
        if not n:
            continue
        logger.info("🚩 #%d %d 個人超過 %d 小時沒回，先往下走",
                    case.id, n, config.MOD_ASK_TIMEOUT_HOURS)
        moderation.set_status(case.id, moderation.WAITING)
        fresh = moderation.get_case(case.id)
        if fresh is None:
            continue
        await moderation.notify_progress(
            bot, fresh, f"有人一直沒有回覆，我先照目前收到的說法整理給管理員。")
        await _judge_case(fresh)
        await _sync_case(case.id)

    # ③ 有人寫了申訴卻沒有下文（畫面死掉、他沒按「開始複審」）→ 直接複審。
    #    他已經把話講了，**不能因為一顆沒按到的按鈕就當作沒發生**。
    for case, _appeal in moderation.appeals_awaiting_review(minutes=10):
        logger.info("⚖️ #%d 申訴寫了但沒開始，我直接複審", case.id)
        await _finish_appeal(case.id)

    # ④ 申訴證人不回 → 照現有的東西複審，不要讓人一直被罰著等
    for case in moderation.appeal_asks_timed_out():
        n = moderation.mark_unanswered(case.id, config.MOD_ASK_TIMEOUT_HOURS)
        if n:
            logger.info("⚖️ #%d 申訴證人超過 %d 小時沒回，先複審",
                        case.id, config.MOD_ASK_TIMEOUT_HOURS)
            await _finish_appeal(case.id)

    # ⑤ 判完也沒人處理 → 結案（不是不成立）
    for case in moderation.staff_timed_out():
        moderation.set_status(
            case.id, moderation.CLOSED,
            verdict=(f"超過 {config.MOD_STAFF_TIMEOUT_HOURS} 小時沒有人處理，"
                     f"自動結案。**這不是判定不成立** —— "
                     f"還要處理的話按「成立」或重新開一件。"))
        logger.info("🚩 #%d 管理員超時未處理，自動結案", case.id)
        fresh = moderation.get_case(case.id)
        if fresh is None:
            continue
        await moderation.notify_progress(
            bot, fresh,
            "這件事等了幾天都沒有管理員處理，我先把它收起來了。\n"
            "-# 這不代表你講的不算數。還沒解決的話跟我說一聲，我可以重新開一件。")
        await _sync_case(case.id)


async def _sync_case(case_id: int) -> None:
    """管理頻道那張卡和討論串那張進度卡一起更新。"""
    await moderation.refresh_case(bot, case_id)
    await moderation.refresh_progress(bot, case_id)


#: 討論串裡「他才是受害者」這類話的線索。先用字串擋掉絕大多數的閒聊，
#: 命中了才去對人 —— 這條路每一則補充都會經過。
_ROLE_HINTS = ("受害者", "被害者", "被害人", "受害人", "當事人", "證人",
               "才是", "其實是", "改成", "換成", "不是他", "搞錯")


def _match_participant(case, guild, text: str):
    """從一句話裡找出他在講案子裡的哪一個人。

    只在**這件案子的參與者**裡找（通常三五個人），所以用字串比對就夠準，
    不需要再打一次模型。認不出來就回 None，上面會列出所有人讓他點。
    """
    lowered = (text or "").lower()
    ids = {int(m) for m in re.findall(r"<@!?(\d+)>", text or "")}
    best = None
    for uid, name, _role in moderation.participants(case):
        if uid in ids:
            return guild.get_member(uid) if guild else None
        plain = moderation._norm_name(name)
        if len(plain) >= 2 and plain in lowered:
            best = uid
    return (guild.get_member(best) if guild and best else None)


class RoleChangeView(discord.ui.View):
    """「要把 X 改成受害者嗎？」

    一定要確認：改角色會**重新私訊那個人**，用的是另一套問法。
    認錯人的話，一個只是被提到的人會突然收到「你被影響到了嗎」。
    """

    def __init__(self, case_id: int, member, new_role: str) -> None:
        super().__init__(timeout=300)
        self.case_id, self.member, self.new_role = case_id, member, new_role

    @discord.ui.button(label="✅ 對，改", style=discord.ButtonStyle.primary)
    async def yes(self, _b: discord.ui.Button, interaction: discord.Interaction):
        case = moderation.get_case(self.case_id)
        if case is None:
            await interaction.response.send_message("找不到這件案子。", ephemeral=True)
            return
        if interaction.user.id != case.reporter_id:
            await interaction.response.send_message(
                "只有提出這件事的人能改 🌸", ephemeral=True)
            return
        await interaction.response.defer()
        ok, why = await moderation.reassign(bot, case, self.member, self.new_role)
        await _sync_case(self.case_id)
        for c in self.children:
            c.disabled = True
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(view=self)
        await interaction.followup.send(
            (f"✅ {_who(self.member)} 改成"
             f"**{moderation._ROLE_LABEL.get(self.new_role, self.new_role)}**了。{why}")
            if ok else f"沒有改：{why}")

    @discord.ui.button(label="不用", style=discord.ButtonStyle.secondary)
    async def no(self, _b: discord.ui.Button, interaction: discord.Interaction):
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(view=self)


async def _maybe_role_change(message: discord.Message, case) -> bool:
    """舉發人在討論串裡說「其實 X 才是受害者」→ 問他要不要改。

    只有**提出這件事的人**能改：他是唯一知道當時發生什麼的人，
    而角色決定了誰會收到道歉、誰會被問話。
    """
    if message.author.id != case.reporter_id:
        return False
    text = (message.content or "").strip()
    if not any(h in text for h in _ROLE_HINTS):
        return False

    new_role = (moderation.WITNESS
                if ("證人" in text and "受害" not in text and "被害" not in text)
                else moderation.VICTIM)
    member = _match_participant(case, message.guild, text)
    if member is None:
        return False          # 認不出在講誰 → 當成一般補充記下來

    old = moderation.role_of(case, member.id)
    if old == new_role:
        return False

    label = moderation._ROLE_LABEL
    await message.reply(
        f"你是說 **{_who(member)}** 其實是"
        f"**{label.get(new_role, new_role)}**嗎？\n"
        f"-# 改的話我會用{label.get(new_role, new_role)}的問法**重新私訊他**，"
        f"他先前以{label.get(old, old or '其他身分')}講過的話我會留著。",
        view=RoleChangeView(case.id, member, new_role), mention_author=False)
    return True


async def handle_case_thread(message: discord.Message) -> bool:
    """舉發的討論串裡有人講話。

    舉發人補充的內容要進到案子裡（管理員看得到），管理員在裡面講話時
    奈奈不插嘴 —— 那時候是人在跟當事人談。
    """
    case = moderation.by_thread(message.channel.id)
    if case is None:
        return False

    perms = getattr(message.author, "guild_permissions", None)
    is_staff = bool(perms and (perms.manage_messages or perms.manage_guild))
    if is_staff and message.author.id != case.reporter_id:
        return True          # 管理員接手了，不記成「舉發人的補充」也不回話

    text = (message.content or "").strip()
    if not text:
        return True

    # 「其實 X 才是受害者」這種補充要當成**角色調整**，不是普通留言
    if await _maybe_role_change(message, case):
        return True

    moderation.add_note(case.id, message.author.id,
                        message.author.display_name, text)
    await _sync_case(case.id)
    with contextlib.suppress(discord.HTTPException):
        await message.add_reaction("📝")      # 收到了，但不洗版
    logger.info("🚩 #%d 補充（%d 字）│ %s", case.id, len(text),
                message.author.display_name)
    return True


async def _case_answer_arrived(case_id: int) -> None:
    """有人回了說法 → 更新卡片；收齊了就把狀態推到「等你裁決」並問和解。"""
    case = moderation.get_case(case_id)
    if case is None:
        return

    # 申訴證人回話了 → 收齊就複審（案子本身已經結案，不走下面那段）
    appeal = moderation.appeal_of(case_id)
    if appeal is not None and not appeal.decided:
        if moderation.appeal_ready(case):
            await _finish_appeal(case_id)
        await _sync_case(case_id)
        return
    if case.status == moderation.ASKING and moderation.all_answered(case):
        moderation.set_status(case_id, moderation.WAITING)
        case = moderation.get_case(case_id) or case

        await moderation.notify_progress(
            bot, case, "相關的人都回覆了，我正在整理給管理員看。")

        # 說法收齊了 → 請模型給一個判斷（它說了不算，見 may_auto_apply）
        await _judge_case(case)
        case = moderation.get_case(case_id) or case

        # **先收說法，才談和解。** 一開口就問「要不要和解」等於在他還沒講完話
        # 之前就先幫他決定這件事沒那麼嚴重。
        if case.open:
            why = await moderation.offer_settlement(bot, case)
            if why:
                logger.info("🤝 #%d 不提和解：%s", case_id, why)
    await _sync_case(case_id)


async def _judge_case(case: moderation.Case) -> None:
    """三方說法收齊 → 讓模型判一次，能自動生效的就直接生效。

    能不能自動是**程式**決定的（moderation.may_auto_apply）：
    成立且夠有把握才自動；不成立一律只寫成建議等人按 ——
    自動駁回對來求助的人是不可逆的傷害，而自動成立錯了還救得回來
    （警告可撤銷、點數會退、處置能解除，當事人也會收到可以申訴的通知）。
    """
    j = await moderation.judge(case)
    if j is None:
        return

    label = {"upheld": "成立", "rejected": "不成立", "unclear": "說不準"}.get(
        j.verdict, j.verdict)
    note = (f"**{label}**（信心 {j.confidence:.0%}"
            + (f"，建議記 {j.points} 點" if j.points else "") + f"）\n{j.reason}")

    check = moderation.may_auto_apply(case, j)
    if not check.allowed:
        moderation.set_ai_note(case.id, note + f"\n-# 沒有自動執行：{check.reason}")
        return

    guild = bot.get_guild(case.guild_id)
    member = guild.get_member(case.target_id) if guild else None
    w = moderation.warn(guild_id=case.guild_id, user_id=case.target_id,
                        user_name=case.target_name, reason=case.subject,
                        points=j.points, case_id=case.id)
    points = moderation.points_of(case.guild_id, case.target_id)
    done = await moderation.enforce(guild, member, points=points,
                                    case_id=case.id, reason=case.subject) \
        if guild is not None else moderation.Enforced()

    verdict = f"我判定成立，記 {w.points} 點（累計 {points} 點）"
    if done.done:
        mins = f" {done.minutes} 分鐘" if done.minutes else ""
        verdict += (f"\n→ 已自動"
                    f"{moderation._ACTION_LABEL.get(done.action, done.action)}{mins}")
    elif done.why and done.why != "還沒踩到門檻":
        verdict += f"\n→ 該處置但沒做成：{done.why}"
    verdict += "\n-# 判斷有誤的話按「不成立」，或用 `/mod unwarn` 撤銷（點數會退回去）"

    moderation.set_ai_note(case.id, note)
    moderation.set_status(case.id, moderation.UPHELD, verdict=verdict)
    await _tell_punished(guild, case.target_id, case.subject, points, done)
    await moderation.notify_progress(
        bot, case, "這件事判定成立了，已經按規則處理。謝謝你願意講出來 🌸")
    logger.info("🚩 #%d 自動判定成立 │ %d 點 │ 信心 %.0f%%",
                case.id, points, j.confidence * 100)


async def _settle_step(case_id: int) -> None:
    """和解流程往前走了一步（寫了話、或有人說不要）。"""
    case = moderation.get_case(case_id)
    if case is None:
        return
    st = moderation.settlement_of(case_id)
    if st is not None and st.apology_at and not (st.accepted_at or st.declined_at):
        await moderation.relay_apology(bot, case)
        await _sync_case(case_id)
        return

    # **和解破局 → 重判一次。**
    #
    # 第一次判是在收齊說法的當下，那時候還不知道和解會怎麼收場。
    # 受害者不接受道歉是很強的證據：他不認為這件事沒事 ——
    # 少了這條，模型只看得到當事人那句「開玩笑的而已」，然後判不成立
    # （實測單 #1 就是這樣）。
    if st is not None and st.declined and case.open:
        await _judge_case(moderation.get_case(case_id) or case)
    await _sync_case(case_id)


async def _settled(case_id: int) -> None:
    """和解成立 → 減免。

    兩種情況都要處理：
      • 還沒裁決就和解 → 這件事以和解結案，記 0 點（紀錄留著）
      • 已經裁決處置過才和解 → **退點並解除禁言**，不然「和解降低懲罰」是空話
    """
    case = moderation.get_case(case_id)
    if case is None:
        return
    guild = bot.get_guild(case.guild_id)

    # 這件事如果已經開過警告，把它撤掉再補一張和解後的（點數照設定減免）
    base = 1
    for w in moderation.warnings_of(case.guild_id, case.target_id,
                                    include_expired=True):
        if w.case_id == case.id and w.active:
            base = w.points
            moderation.revoke(w.id, staff_id=0)
    points = moderation.settle_points(case.guild_id, base)
    moderation.warn(guild_id=case.guild_id, user_id=case.target_id,
                    user_name=case.target_name,
                    reason=f"[和解結案] {case.subject}", points=points,
                    case_id=case.id)
    moderation.set_discount(case.id, base - points)

    lifted = ""
    if guild is not None:
        # 只解除這件案子造成的處置 —— 別件的禁言沒有人同意要解
        aid = moderation.last_action(case.guild_id, case.target_id,
                                     case_id=case.id)
        if aid:
            lifted = await moderation.undo_action(guild, aid, staff_id=0)

    moderation.set_status(
        case.id, moderation.SETTLED,
        verdict=(f"雙方和解。原本 {base} 點 → 記 {points} 點"
                 + (f"\n→ {lifted}" if lifted else "")))
    await _sync_case(case.id)
    logger.info("🤝 #%d 和解成立 │ %d 點 → %d 點%s",
                case.id, base, points, f" │ {lifted}" if lifted else "")

    # 兩邊都告訴一聲，不然他們不知道這件事收在哪裡
    for uid, text in (
        (case.target_id,
         f"對方接受了你的話，這件事就到這裡了 🤝\n"
         f"-# 紀錄還是會留著（記 {points} 點）"
         + ("，剛剛的處置也解除了。" if lifted.startswith("已撤銷") else "。")),
        (case.reporter_id,
         "謝謝你願意接受和解，這件事我記成和解結案了 🌸\n"
         "-# 之後如果又發生類似的事，管理員看得到這一次的紀錄。"),
    ):
        user = bot.get_user(uid)
        if user is None:
            continue
        try:
            dm = user.dm_channel or await user.create_dm()
            await dm.send(text)
        except discord.HTTPException:
            pass


async def _case_upheld(case: moderation.Case,
                       interaction: discord.Interaction) -> None:
    """管理員按了「成立」→ 發警告，點數踩到門檻就**自動執行**處置。"""
    guild = interaction.guild
    member = guild.get_member(case.target_id) if guild else None

    w = moderation.warn(
        guild_id=case.guild_id, user_id=case.target_id,
        user_name=case.target_name, reason=case.subject,
        issued_by=interaction.user.id, case_id=case.id)
    points = moderation.points_of(case.guild_id, case.target_id)

    done = await moderation.enforce(guild, member, points=points,
                                    case_id=case.id, reason=case.subject)

    verdict = f"由 <@{interaction.user.id}> 判定成立，記 {w.points} 點（累計 {points} 點）"
    await moderation.notify_progress(
        bot, case, "管理員判定成立了，已經按規則處理。謝謝你願意講出來 🌸")
    if done.done:
        mins = f" {done.minutes} 分鐘" if done.minutes else ""
        verdict += f"\n→ 已自動{moderation._ACTION_LABEL.get(done.action, done.action)}{mins}"
    elif done.why and done.why != "還沒踩到門檻":
        verdict += f"\n→ 該處置但沒做成：{done.why}"
    moderation.set_status(case.id, moderation.UPHELD, verdict=verdict)

    await _sync_case(case.id)
    await _tell_punished(guild, case.target_id, case.subject, points, done)
    logger.info("🚩 #%d 成立 │ %s │ 累計 %d 點", case.id, case.target_name, points)


async def _tell_punished(guild, user_id: int, reason: str, points: int,
                         done: moderation.Enforced) -> None:
    """告訴被處置的人發生什麼事、可以怎麼申訴。

    不講的話他只會看到自己突然不能說話 —— 那是最容易讓人炸掉的做法。
    """
    user = bot.get_user(user_id)
    if user is None:
        return
    lines = [f"關於先前反映的事，判定成立了：{reason[:200]}",
             f"你目前累計 **{points} 點**警告。"]
    if done.done:
        mins = f" {done.minutes} 分鐘" if done.minutes else ""
        lines.append(
            f"依這個伺服器設定的規則，已經自動"
            f"**{moderation._ACTION_LABEL.get(done.action, done.action)}{mins}**。")
    lines.append("")
    lines.append("**你覺得這個判斷有誤嗎？**")
    lines.append(f"-# 申訴的話我會重新看一次，**不會讓處置變重**。"
                 f"也可以直接在這裡用你自己的話跟我說，"
                 f"{config.MOD_APPEAL_WINDOW_DAYS} 天內都可以。")
    try:
        dm = user.dm_channel or await user.create_dm()
        await dm.send("\n".join(lines),
                      view=AppealButton() if config.MOD_APPEAL_ENABLED else None)
    except discord.HTTPException:
        pass


async def handle_case_dm(message: discord.Message) -> bool:
    """私訊裡直接打字回覆某件舉發的說法。

    按鈕開的框比較可靠，但很多人就是會直接打字 —— 那條路不接的話，
    他以為自己講了，管理員卻永遠等不到（卡片上寫著「還在等他回覆」）。
    """
    if not isinstance(message.channel, discord.DMChannel):
        return False
    case = moderation.pending_answer_for(message.author.id)
    if case is None:
        return False
    text = (message.content or "").strip()
    if not text:
        return False
    if not moderation.record_answer(case.id, message.author.id, text):
        return False

    await message.reply("收到了，我會轉給管理員 🌸 謝謝你願意講。",
                        mention_author=False)
    logger.info("🚩 #%d 收到 %s 的說法（私訊，%d 字）",
                case.id, message.author.display_name, len(text))
    await _case_answer_arrived(case.id)
    return True


async def _start_case(*, guild, reporter, target, subject: str,
                      witnesses: list, victim=None, no_victim: bool = False,
                      channel_id: int | None = None,
                      message_id: int | None = None, message_text: str = "",
                      respond=None) -> None:
    """開一件舉發並把該問的人都問一輪。"""
    case, blocked = moderation.open_case(
        guild_id=guild.id, reporter_id=reporter.id,
        reporter_name=reporter.display_name,
        target_id=target.id, target_name=target.display_name,
        victim_id=(0 if no_victim else getattr(victim, "id", None)),
        victim_name=("（沒有特定受害者）" if no_victim
                     else getattr(victim, "display_name", "")),
        subject=subject, channel_id=channel_id, message_id=message_id,
        message_text=message_text)
    if case is None:
        if respond:
            await respond(blocked)
        return

    # 從這裡開始整段包起來：案子已經建了、當事人可能也已經收到私訊，
    # 中間任何一步壞掉都不能讓舉發的人**完全沒有回應**
    # （實測就發生過：一個打錯的模組別名讓它靜靜地停在這裡，
    # 使用者只看到「點了舉發沒反應」，但當事人其實已經被私訊了）。
    asked = []
    try:
        if gconf.get(guild.id, "MOD_ASK_ACCUSED"):
            if await moderation.ask(bot, case, target, moderation.ACCUSED):
                asked.append("當事人")
        # 受害者不是來講的那個人 → 一定要問他。
        # 他才是真正的當事人，而整件事到目前為止都是別人替他說的。
        if victim is not None and victim.id != reporter.id \
                and victim.id != target.id \
                and gconf.get(guild.id, "MOD_ASK_VICTIM"):
            if await moderation.ask(bot, case, victim, moderation.VICTIM):
                asked.append(f"{victim.display_name}（被影響到的人）")

        if gconf.get(guild.id, "MOD_ASK_WITNESS"):
            for w in witnesses[:config.MOD_MAX_WITNESSES]:
                if await moderation.ask(bot, case, w, moderation.WITNESS):
                    asked.append(w.display_name)

        fresh = moderation.get_case(case.id) or case
        if moderation.all_answered(fresh):      # 一個都問不到 → 直接交給管理員
            moderation.set_status(case.id, moderation.WAITING)
            fresh = moderation.get_case(case.id) or fresh
        await moderation.post_case(bot, fresh)
        thread = await moderation.open_case_thread(bot, fresh, reporter)
    except Exception as e:  # noqa: BLE001
        logger.exception("🚩 #%d 建立後的流程出錯：%s", case.id, e)
        if respond:
            await respond(f"這件事我記成 **#{case.id}** 了 🚩，"
                          f"但中間出了點狀況，我已經把它留給管理員看。")
        return

    if respond:
        note = ("我已經分別私訊了 " + "、".join(asked) + "，收到說法就會轉給管理員。"
                if asked else "我問不到當事人（他可能關閉了私訊），已經直接交給管理員。")
        if victim is not None and victim.id != reporter.id:
            note += f"\n這件事我記成是 **{victim.display_name}** 被影響到的。"
        where = (f"\n後續在這裡談，進度也會更新在那邊 → {thread.mention}"
                 if thread is not None else
                 "\n進度我會私訊通知你，也可以隨時用 `/report_status` 查。")
        await respond(
            f"收到了，這件事我記成 **#{case.id}** 🚩\n{note}{where}\n"
            f"-# 你的說法和他們的說法只有管理員看得到，彼此看不到。")


class ReportPickView(discord.ui.View):
    """認不出來時請他自己挑人。

    挑人選單挑到的是**帳號本身**，不會因為暱稱重複或改名而認錯。
    """

    def __init__(self, subject: str) -> None:
        super().__init__(timeout=300)      # 當下的互動，不用持久化
        self.subject = subject

    @discord.ui.user_select(placeholder="你要舉發誰？", min_values=1, max_values=1)
    async def pick(self, select: discord.ui.Select,
                   interaction: discord.Interaction) -> None:
        target = select.values[0]
        if getattr(target, "bot", False) or target.id == interaction.user.id:
            await interaction.response.send_message(
                "不能舉發機器人或你自己喔 🌸", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _confirm_parties(
            interaction, guild=interaction.guild, reporter=interaction.user,
            target=target, victim=interaction.user, subject=self.subject,
            channel_id=interaction.channel_id)


class ReportConfirmView(discord.ui.View):
    """「你是說他嗎？」—— 猜到的人一定要他點頭。

    舉發會讓對方收到私訊。認錯人的話，一個毫不知情的人會突然被問
    「有人反映了一件跟你有關的事」—— 這種錯不能自動發生。
    """

    def __init__(self, subject: str, guesses: list, victim=None,
                 witnesses: list | None = None) -> None:
        super().__init__(timeout=300)
        self.subject = subject
        self.victim = victim
        # 存在 instance 上，不能放 class 上 ——
        # 兩個人同時舉發的話會互相蓋掉對方的證人名單
        self.witnesses_hint = witnesses or []
        for g in guesses[:4]:
            self.add_item(self._button(g))
        self.add_item(self._other())

    def _button(self, guess) -> discord.ui.Button:
        btn = discord.ui.Button(label=f"是 {_who(guess.member)}"[:80],
                                style=discord.ButtonStyle.primary)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await _confirm_parties(
                interaction, guild=interaction.guild, reporter=interaction.user,
                target=guess.member, victim=self.victim, subject=self.subject,
                channel_id=interaction.channel_id,
                witnesses=self.witnesses_hint)

        btn.callback = go
        return btn

    def _other(self) -> discord.ui.Button:
        btn = discord.ui.Button(label="都不是，我自己挑",
                                style=discord.ButtonStyle.secondary)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(
                "那你挑一下是誰 🚩", view=ReportPickView(self.subject),
                ephemeral=True)

        btn.callback = go
        return btn


def _who(member) -> str:
    """名字＋帳號。**名字像的時候一定要這樣寫**。

    伺服器裡叫「小黑」「小黑貓」「小黑🖤」的可能是三個人，光看暱稱分不出來，
    而舉發按錯人的代價是一個無關的人收到私訊。帳號名稱（@handle）不會重複。
    """
    name = getattr(member, "display_name", "") or ""
    handle = getattr(member, "name", "") or ""
    return f"{name}（@{handle}）" if handle and handle != name else name


def _looks_alike(guesses: list) -> bool:
    """這幾個猜到的人名字是不是很像（像到要特別提醒他看清楚）。"""
    names = [moderation._norm_name(getattr(g.member, "display_name", ""))
             for g in guesses]
    return any(a != b and (a in b or b in a) for a in names for b in names) \
        or len(set(names)) < len(names)


class PartyConfirmView(discord.ui.View):
    """確認「受害者是誰」，順便挑證人。

    **開案之前一定要問清楚。** 受害者和證人都會收到私訊：
    受害者會拿到對方的道歉（那是別人的私事），證人會被要求講出他看到什麼。
    名字認錯的話，那兩則私訊會送到完全不相干的人手上。

    當事人已經在上一步確認過了，這裡只處理剩下的兩個角色。
    """

    def __init__(self, *, guild, reporter, target, subject: str,
                 channel_id: int | None, victims: list, witnesses: list,
                 victim=None, message_id: int | None = None,
                 message_text: str = "") -> None:
        super().__init__(timeout=300)
        self.guild, self.reporter, self.target = guild, reporter, target
        self.subject, self.channel_id = subject, channel_id
        self.message_id, self.message_text = message_id, message_text
        # **預設值一定要有。** 一開始寫成「沒有候選就是 None」，結果模型判定
        # 受害者就是舉發人時，整件案子被記成「沒有受害者」——
        # 而那是最常見的情況（他自己來講他自己的事）。
        self.victim = victim or (victims[0].member if victims else reporter)
        self.witnesses: list = []

        for g in victims[:2]:
            self.add_item(self._victim_btn(g))
        self.add_item(self._victim_btn(None, label="受害者是我"))
        self.add_item(self._no_victim_btn())
        for g in witnesses[:2]:
            self.add_item(self._witness_btn(g))
        self.add_item(self._go())

    def _victim_btn(self, guess, label: str = "") -> discord.ui.Button:
        btn = discord.ui.Button(
            label=(label or f"受害者是 {_who(guess.member)}")[:80],
            style=discord.ButtonStyle.secondary, row=1)

        async def go(interaction: discord.Interaction) -> None:
            self.victim = guess.member if guess else self.reporter
            who = _who(self.victim) if guess else "你自己"
            await interaction.response.send_message(
                f"好，受害者記成 **{who}** 🌸", ephemeral=True)

        btn.callback = go
        return btn

    def _no_victim_btn(self) -> discord.ui.Button:
        """洗版、廣告這種沒有特定受害者的案子。

        要有這顆是因為**和解是兩個人之間的事**：沒有受害者的話沒有人能接受道歉，
        硬把舉發人放到那個位置，等於要一個路過的人代替整個社群原諒。
        """
        btn = discord.ui.Button(label="沒有特定受害者（洗版／廣告）",
                                style=discord.ButtonStyle.secondary, row=1)

        async def go(interaction: discord.Interaction) -> None:
            self.victim = None
            await interaction.response.send_message(
                "好，這件事我記成沒有特定受害者 🌸\n"
                "-# 這種案子不會提和解，會直接交給管理員判。", ephemeral=True)

        btn.callback = go
        return btn

    def _witness_btn(self, guess) -> discord.ui.Button:
        btn = discord.ui.Button(label=f"＋證人 {_who(guess.member)}"[:80],
                                style=discord.ButtonStyle.secondary, row=2)

        async def go(interaction: discord.Interaction) -> None:
            if guess.member not in self.witnesses:
                self.witnesses.append(guess.member)
            await interaction.response.send_message(
                f"好，我會問 **{_who(guess.member)}** 🌸", ephemeral=True)

        btn.callback = go
        return btn

    @discord.ui.user_select(placeholder="受害者是誰？（預設：你自己）",
                            min_values=0, max_values=1, row=0)
    async def pick_victim(self, select: discord.ui.Select,
                          interaction: discord.Interaction) -> None:
        picked = select.values[0] if select.values else None
        if picked is not None and getattr(picked, "bot", False):
            await interaction.response.send_message("那是機器人喔 🌸", ephemeral=True)
            return
        self.victim = picked or self.reporter
        await interaction.response.send_message(
            f"好，受害者記成 **{_who(self.victim)}** 🌸", ephemeral=True)

    @discord.ui.user_select(placeholder="還有誰在場？（可選，最多 3 位）",
                            min_values=0, max_values=3, row=3)
    async def pick_witness(self, select: discord.ui.Select,
                           interaction: discord.Interaction) -> None:
        self.witnesses = [u for u in select.values
                          if not getattr(u, "bot", False)
                          and u.id not in (self.reporter.id, self.target.id)]
        names = "、".join(_who(u) for u in self.witnesses) or "（沒有）"
        await interaction.response.send_message(f"證人：{names}", ephemeral=True)

    def _go(self) -> discord.ui.Button:
        btn = discord.ui.Button(label="✅ 就這樣，送出",
                                style=discord.ButtonStyle.primary, row=4)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            for child in self.children:
                child.disabled = True
            with contextlib.suppress(discord.HTTPException):
                await interaction.edit_original_response(view=self)
            await _start_case(
                guild=self.guild, reporter=self.reporter, target=self.target,
                victim=self.victim, no_victim=self.victim is None,
                subject=self.subject,
                witnesses=self.witnesses, channel_id=self.channel_id,
                message_id=self.message_id, message_text=self.message_text,
                respond=lambda t: interaction.followup.send(t, ephemeral=True))
            self.stop()

        btn.callback = go
        return btn


async def _confirm_parties(interaction: discord.Interaction, *, guild, reporter,
                           target, victim, subject: str,
                           channel_id: int | None = None,
                           message_id: int | None = None,
                           message_text: str = "",
                           witnesses: list | None = None) -> None:
    """當事人確定之後，把受害者和證人也確認一遍再開案。

    名字沒有疑義（受害者就是他自己、也沒有其他人被提到）就直接開案 ——
    沒必要為了問而問。
    """
    exclude = (reporter.id, target.id)
    third_party = victim is not None and victim.id != reporter.id
    victims = moderation.victim_options(guild, victim, exclude_ids=exclude) \
        if third_party else []
    skip = exclude + ((victim.id,) if victim is not None else ())
    if witnesses:
        # 模型已經初步篩過了 —— 它挑的比字串比對準得多
        witnesses = [moderation.Guess(w, "我判斷他當時可能在場", False)
                     for w in witnesses if w.id not in skip]
    else:
        witnesses = moderation.witness_options(guild, subject, exclude_ids=skip)

    hurt = victim or reporter
    who = "你自己" if hurt.id == reporter.id else _who(hurt)

    bits = [f"**被影響到的是**：{who}"
            + ("（我判斷的）" if hurt.id != reporter.id else "")]
    if len(victims) > 1:
        bits.append("有名字很像的人，不是他的話按下面改。")
    if witnesses:
        bits.append("事由裡還提到別人，他們如果在場可以加成證人（我會分別問他們）。")
    else:
        bits.append("有其他人在場的話用下面的選單加證人（可以不加）。")

    await interaction.followup.send(
        "開案之前確認一下 🚩\n" + "\n".join(bits)
        + "\n-# 受害者會收到對方的道歉、證人會被問看到什麼，所以要挑對人。",
        view=PartyConfirmView(
            guild=guild, reporter=reporter, target=target, subject=subject,
            channel_id=channel_id, victims=victims, witnesses=witnesses,
            victim=hurt, message_id=message_id, message_text=message_text),
        ephemeral=True)


async def _report_resolve_target(*, guild, author, channel_id: int | None,
                                 subject: str, send, respond=None,
                                 channel=None, interaction=None) -> None:
    """從事由裡認出當事人；認不出來或不只一個就問他。

    send(content=..., view=...) 由呼叫端給 —— 這條路同時服務斜線指令、
    面板按鈕和「開單時判斷出是舉發」，三邊回話的方式都不一樣。
    """
    guesses, victim, _, ai_witnesses = await moderation.find_parties_ai(
        guild, channel, subject, author)

    # @ 到的人是確定的，不用再問「是不是他」——
    # 但受害者和證人還是要確認（他們也會收到私訊）
    if len(guesses) == 1 and guesses[0].sure and interaction is not None:
        await _confirm_parties(
            interaction, guild=guild, reporter=author, target=guesses[0].member,
            victim=victim, subject=subject, channel_id=channel_id,
            witnesses=ai_witnesses)
        return
    if len(guesses) == 1 and guesses[0].sure:
        await _start_case(
            guild=guild, reporter=author, target=guesses[0].member,
            victim=victim, subject=subject, witnesses=[], channel_id=channel_id,
            respond=respond or (lambda t: send(content=t)))
        return

    if guesses:
        alike = _looks_alike(guesses)
        names = "、".join(_who(g.member) for g in guesses[:4])
        hurt = ("　受害者：**" + _who(victim) + "**（我判斷的，不對的話按「都不是」重來）"
                if victim is not None and victim.id != author.id else "")
        head = ("這裡有幾個名字很像的人，你要舉發的是哪一位？🚩"
                if alike else f"你說的是**{names}**嗎？🚩{hurt}")
        body = (f"\n{names}" if alike else "")
        await send(content=f"{head}{body}\n-# {guesses[0].why}"
                           + ("　選錯的話對方會收到不相干的私訊，請看一下 @ 後面的帳號。"
                              if alike else ""),
                   view=ReportConfirmView(subject, guesses, victim,
                                          ai_witnesses))
        return

    await send(content="我從你的描述認不出是誰，你挑一下 🚩\n"
                       "-# 我會分別私訊他和證人，各自的說法互相看不到。",
               view=ReportPickView(subject))


#: 私訊裡一看就是在申訴的話 —— **只是快速通道**，用來省下一次模型呼叫。
#: 真正的判斷交給模型（見 handle_appeal_dm）：使用者的用字不會照著清單走，
#: 實測有人講「我想申請人工複核」「希望有真人再次審閱」，
#: 這些字一個都不在清單裡，整條申訴路徑就這樣沒被觸發，掉回閒聊。
_APPEAL_HINTS = (
    "申訴", "上訴", "不服", "冤枉", "很冤", "不公平", "不公正", "誤會", "搞錯",
    "弄錯", "我沒有", "不是我", "憑什麼", "為什麼要", "為什麼會", "為何",
    "解除", "撤銷", "取消", "解禁", "禁言", "警告", "處罰", "懲罰", "被罰",
    "判錯", "冤", "誤判", "申請解除", "複核", "複審", "審閱", "再次審",
    "重新審", "重新看", "人工", "真人", "太重", "不合理", "我方說法",
)


class AppealConfirmView(discord.ui.View):
    """「你是要申訴嗎？」—— 他在私訊裡講了，用他原本那句話當理由。

    要確認是因為這條路是**寬鬆偵測**：他可能只是在抱怨、在講別人的事，
    或只是想找人說話。沒問就直接開一件申訴，等於把他的情緒當成程序文件。
    """

    def __init__(self, case_id: int, text: str) -> None:
        super().__init__(timeout=600)
        self.case_id, self.text = case_id, text

    @discord.ui.button(label="✅ 對，我要申訴", style=discord.ButtonStyle.primary)
    async def yes(self, _b: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.defer()
        for c in self.children:
            c.disabled = True
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(view=self)
        await _run_appeal(interaction, self.case_id, self.text)

    @discord.ui.button(label="✍️ 我想再說清楚一點",
                       style=discord.ButtonStyle.secondary)
    async def more(self, _b: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.send_modal(AppealModal(self.case_id))

    @discord.ui.button(label="不是，只是聊聊", style=discord.ButtonStyle.secondary)
    async def no(self, _b: discord.ui.Button, interaction: discord.Interaction):
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            content="好，那我們繼續聊 🌸", view=self)


async def handle_appeal_dm(message: discord.Message) -> bool:
    """私訊裡用自己的話說「這個處罰不對」→ 問他要不要當成申訴。

    為什麼要接這條：知道有 `/appeal` 這個指令的人本來就會用它。
    真正需要申訴管道的那些人，通常是直接跑來跟她說「為什麼我被禁言」——
    那句話如果只換來一句安慰，他就只剩下去找管理員吵這條路了。

    **回 False 就會照常走聊天流程** —— 沒有攔截任何東西。
    """
    if not config.MOD_APPEAL_ENABLED:
        return False
    text = (message.content or "").strip()
    if not text:
        return False

    # **先查有沒有可以申訴的處置**（一次便宜的資料庫查詢）。
    # 沒有的話不管他說什麼都不是申訴，也就不用花模型。
    case = moderation.appealable_for(message.author.id)
    if case is None:
        return False

    # **回覆那則通知本身就是在講那件事。**
    #
    # 他最自然的動作就是對著「你覺得這個判斷有誤嗎？」按回覆然後打字 ——
    # 那時候他打的可能只是「是」「對啊」「我要」，任何偵測都認不出那是申訴，
    # 但被回覆的那則訊息講得清清楚楚。
    replied_to_notice = False
    ref = message.reference
    quoted = getattr(ref, "resolved", None) if ref is not None else None
    if quoted is not None and getattr(quoted, "author", None) is not None \
            and quoted.author.id == bot.user.id:
        body = quoted.content or ""
        replied_to_notice = any(
            k in body for k in ("你覺得這個判斷有誤嗎", "要申訴的話按下面",
                                "判定成立了", "我要申訴"))

    # 其餘情況：關鍵字命中就直接算（省一次呼叫），沒命中才問模型 ——
    # 使用者的用字永遠不會照著清單走。
    if not replied_to_notice and not any(h in text for h in _APPEAL_HINTS):
        try:
            if not await llm_client.detect_appeal(text):
                return False
        except Exception as e:  # noqa: BLE001
            logger.debug("申訴意圖判斷失敗（當成不是）：%s", e)
            return False
        logger.info("⚖️ 模型認出這是申訴 │ %s：%s",
                    message.author.display_name, text[:60])

    await message.reply(
        f"你是說**舉發 #{case.id}** 那次的處置嗎？我可以幫你申訴 ⚖️\n"
        f"-# 事由是「{case.subject[:80]}」。\n"
        f"按下面的話，我會把你剛剛說的當成申訴理由重新看一次 ——"
        f"**申訴不會讓處置變重**。",
        view=AppealConfirmView(case.id, text), mention_author=False)
    return True


class AppealAddWitnessModal(discord.ui.Modal):
    """申訴送出之後才想到「那個誰也在場」。"""

    def __init__(self, case_id: int) -> None:
        super().__init__(title="補充證人")
        self.case_id = case_id
        self.add_item(discord.ui.InputText(
            label="誰當時也在場？",
            style=discord.InputTextStyle.long,
            placeholder="打名字就好，例如：Momo　或　「Momo 當時也在」",
            max_length=300, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        case = moderation.get_case(self.case_id)
        appeal = moderation.appeal_of(self.case_id) if case else None
        if case is None or appeal is None:
            await interaction.followup.send("找不到那件申訴。", ephemeral=True)
            return
        if appeal.decided:
            await interaction.followup.send(
                "那件申訴已經有結果了 🌸\n-# 還有新的情況的話，直接跟管理員說。",
                ephemeral=True)
            return

        text = (self.children[0].value or "").strip()
        guild = bot.get_guild(case.guild_id)
        channel = bot.get_channel(case.channel_id) if case.channel_id else None
        found = []
        with contextlib.suppress(Exception):
            found = await moderation.find_witnesses_ai(
                guild, channel, text, interaction.user,
                exclude_ids=(case.reporter_id, case.target_id),
                explicit=True)      # 他直接打了名字 → 認真去找這個名字

        # 模型挑不出來的話，退回「名字像的都列出來讓他點」——
        # 直接回「找不到」等於把問題丟回給他，而他已經照實打了名字。
        if not found and guild is not None:
            with contextlib.suppress(Exception):
                members = await moderation.search_members(guild, text)
                found = [moderation.Guess(m, "名字符合你打的", False)
                         for m in members
                         if m.id not in (case.reporter_id, case.target_id,
                                         interaction.user.id)][:5]
        if not found:
            await interaction.followup.send(
                f"我在這個伺服器裡找不到叫「{text[:20]}」的人 🥲\n"
                "-# 可以打他的完整暱稱，或直接 @ 他一次（在伺服器裡任何頻道都行），"
                "我就認得出來了。",
                ephemeral=True)
            return

        # **一律讓他點一下確認是哪一位。**
        # 「Momo」可能同時對到 MOMO、Momoko、Momiji —— 問錯人的話，
        # 一個完全不相干的人會收到「你當時在場嗎」。
        await interaction.followup.send(
            "你說的是這位嗎？點一下我就去問他 ⚖️",
            view=AppealPickWitnessView(case.id, found[:5]), ephemeral=True)


class AppealPickWitnessView(discord.ui.View):
    """名字對到好幾個人時，讓他點是哪一位。"""

    def __init__(self, case_id: int, found: list) -> None:
        super().__init__(timeout=600)
        self.case_id = case_id
        for g in found:
            self.add_item(self._btn(g))

    def _btn(self, guess) -> discord.ui.Button:
        btn = discord.ui.Button(label=_who(guess.member)[:80],
                                style=discord.ButtonStyle.secondary)

        async def go(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            case = moderation.get_case(self.case_id)
            appeal = moderation.appeal_of(self.case_id) if case else None
            if case is None or appeal is None or appeal.decided:
                await interaction.followup.send("那件申訴已經結束了 🌸",
                                                ephemeral=True)
                return
            if moderation.role_of(case, guess.member.id) == moderation.APPEAL_WITNESS:
                await interaction.followup.send(
                    f"**{_who(guess.member)}** 我已經問過了 🌸", ephemeral=True)
                return
            ok = await moderation.ask(bot, case, guess.member,
                                      moderation.APPEAL_WITNESS)
            await interaction.followup.send(
                (f"好，我去問 **{_who(guess.member)}** 了 ⚖️\n"
                 "-# 收到他的說法之後我會**重新看一次**，結果私訊你。")
                if ok else
                f"**{_who(guess.member)}** 關閉了私訊，我問不到他 🥲\n"
                "-# 這件事我會如實寫在給管理員的卡片上。",
                ephemeral=True)
            fresh = moderation.get_case(case.id) or case
            await moderation.refresh_appeal(
                bot, fresh, moderation.appeal_of(case.id) or appeal)
            await _sync_case(case.id)

        btn.callback = go
        return btn


class AppealAddWitnessView(discord.ui.View):
    """「補充證人」。**持久化** —— 他可能隔天才想到誰在場，
    而那時候原本那個臨時畫面早就死了。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="＋ 補充證人", style=discord.ButtonStyle.secondary,
                       custom_id="mod:appeal:addwit")
    async def add(self, _b: discord.ui.Button,
                  interaction: discord.Interaction) -> None:
        got = moderation.appeal_status_for(interaction.user.id)
        if got is None:
            await interaction.response.send_message(
                "你目前沒有進行中的申訴 🌸", ephemeral=True)
            return
        case, appeal = got
        if appeal.decided:
            await interaction.response.send_message(
                f"那件申訴已經有結果了：{moderation.appeal_progress(case, appeal)}",
                ephemeral=True)
            return
        await interaction.response.send_modal(AppealAddWitnessModal(case.id))


async def _appeal_entry(interaction_or_ctx, user, *, send_modal, respond) -> None:
    """respond(text, view=None) —— 呼叫端要能帶 view（補充證人那顆按鈕）。"""
    """按下「我要申訴」／`/appeal` 之後的分流。

    **三種情況要講不一樣的話。** 一開始三種都回「你目前沒有可以申訴的處置」，
    結果他明明剛剛才申訴過，看到的卻是「你沒有東西可以申訴」——
    那會讓人以為剛剛寫的東西根本沒送出去（實測就是這樣）。
    """
    case = moderation.appealable_for(user.id)
    if case is not None:
        await send_modal(AppealModal(case.id))
        return

    got = moderation.appeal_status_for(user.id)
    if got is None:
        await respond("你目前沒有可以申訴的處置 🌸\n"
                      "-# 已經超過期限的話，請直接跟管理員說。")
        return

    old_case, appeal = got
    if appeal.decided:
        await respond(
            f"這件事你已經申訴過了（舉發 #{old_case.id}）⚖️\n"
            f"{moderation.appeal_progress(old_case, appeal)}\n"
            "-# 還有新的情況的話，直接跟管理員說。")
        return

    await respond(
        f"**你的申訴我收到了**（舉發 #{old_case.id}）⚖️\n"
        f"{moderation.appeal_progress(old_case, appeal)}\n"
        f"-# 你寫的是：「{appeal.reason[:80]}」\n"
        "有結果我會私訊你，不用再按一次。"
        "想到還有誰在場的話，按下面補上去。",
        view=AppealAddWitnessView())


class AppealModal(discord.ui.Modal):
    """申訴要寫的那段話。"""

    def __init__(self, case_id: int) -> None:
        super().__init__(title="我要申訴")
        self.case_id = case_id
        self.add_item(discord.ui.InputText(
            label="為什麼你覺得判斷有誤？",
            style=discord.InputTextStyle.long,
            placeholder="當時的前後文、有沒有什麼是我不知道的。",
            max_length=1200, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        text = (self.children[0].value or "").strip()

        case = moderation.get_case(self.case_id)
        if case is None:
            await interaction.followup.send("找不到那件處置。", ephemeral=True)
            return
        check = moderation.may_appeal(case, interaction.user.id)
        if not check.allowed:
            await interaction.followup.send(f"沒辦法受理：{check.reason}",
                                            ephemeral=True)
            return

        # **先把申訴存下來，再問證人。**
        #
        # 原本是等他按「開始複審」才建 —— 結果那個畫面只要死掉（機器人重啟、
        # 逾時、他關掉），他打的那段理由就整個消失，而他以為自己已經申訴了。
        # 實測就發生過：他寫完理由，我在那分鐘重啟部署，資料庫裡一筆都沒有。
        appeal = moderation.open_appeal(case.id, interaction.user.id, text)

        # **建立當下就通知管理員。**
        #
        # 原本是複審跑完才貼卡片，結果他寫完之後沒按「開始複審」（或那個畫面死了），
        # 管理頻道那邊**完全看不到有人在申訴** —— 連那張舉發卡都沒有任何變化。
        # 對被處置的人來說，那等於他的申訴從來沒有存在過。
        with contextlib.suppress(Exception):
            await moderation.post_appeal(bot, case, appeal)
            await _sync_case(case.id)

        # 接著問有沒有人可以作證 —— 申訴最常見的新證據就是「當時還有誰在場」。
        # **名字直接從他寫的那段話裡認**（「阿明看到了」）：會來申訴的人
        # 多半正在氣頭上，再叫他從幾百人的選單裡翻出那個人，他就不弄了。
        #
        # 要用**案子所在的伺服器**：申訴多半是在私訊裡按的，
        # 那裡 interaction.guild 是 None，成員也查不到。
        guild = bot.get_guild(case.guild_id)
        channel = bot.get_channel(case.channel_id) if case.channel_id else None

        found = []
        with contextlib.suppress(Exception):
            found = await moderation.find_witnesses_ai(
                guild, channel, text, interaction.user,
                exclude_ids=(case.reporter_id,))

        hint = ("我從你的描述看到這幾個人可能在場，按一下就加進去："
                if found else
                "有人能說明前後文的話，按「✍️ 打名字給我」跟我說是誰。")
        await interaction.followup.send(
            f"收到了，你的申訴我記下來了 ⚖️（#{appeal.id}）\n"
            f"**當時還有誰在場嗎？**\n{hint}\n"
            "-# 沒有的話直接按「開始複審」。**沒按也沒關係**，"
            "過幾分鐘我會自己開始看。",
            view=AppealWitnessView(self.case_id, text, found, guild=guild,
                                   channel=channel,
                                   in_dm=interaction.guild is None),
            ephemeral=True)


class WitnessNameModal(discord.ui.Modal):
    """打名字說「誰當時在場」。

    私訊裡挑不到人（成員選單只看得到自己和奈奈），所以這是那邊唯一的路。
    打進來的名字交給模型去對 —— 他會打綽號、打一半、打拆開的字，
    而那正是模型比字串比對強的地方。
    """

    def __init__(self, parent) -> None:
        super().__init__(title="誰當時在場？")
        self.parent = parent
        self.add_item(discord.ui.InputText(
            label="他們的名字（一行一個，或直接寫一句話）",
            style=discord.InputTextStyle.long,
            placeholder="例如：阿明、小美　或　「阿明跟小美當時都在」",
            max_length=300, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        text = (self.children[0].value or "").strip()
        case = moderation.get_case(self.parent.case_id)

        found = []
        with contextlib.suppress(Exception):
            found = await moderation.find_witnesses_ai(
                self.parent.guild, self.parent.channel, text, interaction.user,
                exclude_ids=((case.reporter_id,) if case else ()))
        if not found:
            await interaction.followup.send(
                "我在這個伺服器裡找不到你說的人 🥲\n"
                "-# 可以換個講法（例如他的完整暱稱），或直接按「開始複審」，"
                "你寫的理由我一樣會交上去。", ephemeral=True)
            return

        added = []
        for g in found:
            if g.member not in self.parent.witnesses:
                self.parent.witnesses.append(g.member)
                added.append(_who(g.member))
        await interaction.followup.send(
            f"好，我會問 **{'、'.join(added)}** 🌸\n"
            f"-# 不是他們的話再打一次名字，或直接按「開始複審」。",
            ephemeral=True)


class AppealWitnessView(discord.ui.View):
    """申訴時加證人。"""

    def __init__(self, case_id: int, reason: str,
                 found: list | None = None, *, guild=None, channel=None) -> None:
        super().__init__(timeout=600)
        self.case_id, self.reason = case_id, reason
        self.guild, self.channel = guild, channel
        self.witnesses: list = []
        for g in (found or [])[:3]:
            self.add_item(self._found_btn(g))

        # **私訊裡的成員選單只挑得到自己和奈奈**，等於沒用 ——
        # 而申訴幾乎都是在私訊裡按的。所以那裡改成用打字的。
        if guild is None:
            self.remove_item(self.pick)

    def _found_btn(self, guess) -> discord.ui.Button:
        """模型從他的描述裡認出來的人。一律要他按一下確認 ——
        認錯人的話，一個沒關係的人會收到「你當時在場嗎」。"""
        btn = discord.ui.Button(label=f"＋{_who(guess.member)}"[:80],
                                style=discord.ButtonStyle.secondary, row=1)

        async def go(interaction: discord.Interaction) -> None:
            if guess.member not in self.witnesses:
                self.witnesses.append(guess.member)
            await interaction.response.send_message(
                f"好，我會問 **{_who(guess.member)}** 🌸", ephemeral=True)

        btn.callback = go
        return btn

    @discord.ui.user_select(placeholder="當時還有誰在場？（可選，最多 3 位）",
                            min_values=0, max_values=3)
    async def pick(self, select: discord.ui.Select,
                   interaction: discord.Interaction) -> None:
        case = moderation.get_case(self.case_id)
        skip = {interaction.user.id} | ({case.reporter_id} if case else set())
        self.witnesses = [u for u in select.values
                          if not getattr(u, "bot", False) and u.id not in skip]
        names = "、".join(_who(u) for u in self.witnesses) or "（沒有）"
        await interaction.response.send_message(f"證人：{names}", ephemeral=True)

    @discord.ui.button(label="✍️ 打名字給我", style=discord.ButtonStyle.secondary,
                       row=2)
    async def by_name(self, _b: discord.ui.Button,
                      interaction: discord.Interaction):
        await interaction.response.send_modal(WitnessNameModal(self))

    @discord.ui.button(label="⚖️ 開始複審", style=discord.ButtonStyle.primary,
                       row=2)
    async def go(self, _b: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        for c in self.children:
            c.disabled = True
        with contextlib.suppress(discord.HTTPException):
            await interaction.edit_original_response(view=self)
        await _run_appeal(interaction, self.case_id, self.reason,
                          witnesses=self.witnesses)


class AppealButton(discord.ui.View):
    """處置通知私訊底下的「要不要申訴」。**持久化**（他可能過幾天才想申訴）。

    為什麼要**主動問**而不是寫在小字裡：被處置的當下人是慌的，
    那種時候沒有人會去讀註解、更不會去查有沒有 `/appeal` 這種指令。
    把問題直接擺在他面前，他才知道這件事還有得談。
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="⚖️ 我要申訴", style=discord.ButtonStyle.primary,
                       custom_id="mod:appeal:open")
    async def open_appeal(self, _b: discord.ui.Button,
                          interaction: discord.Interaction) -> None:
        await _appeal_entry(
            interaction, interaction.user,
            send_modal=interaction.response.send_modal,
            respond=lambda t, view=None: interaction.response.send_message(
                t, view=view, ephemeral=True) if view is not None
            else interaction.response.send_message(t, ephemeral=True))

    @discord.ui.button(label="沒有，我知道了", style=discord.ButtonStyle.secondary,
                       custom_id="mod:appeal:ack")
    async def ack(self, _b: discord.ui.Button,
                  interaction: discord.Interaction) -> None:
        """他接受了。按鈕收起來，但**申訴的路不關** ——
        人常常是過了一晚才想清楚自己想講什麼。"""
        for c in self.children:
            c.disabled = True
        with contextlib.suppress(discord.HTTPException):
            await interaction.response.edit_message(view=self)
        with contextlib.suppress(discord.HTTPException):
            await interaction.followup.send(
                f"好 🌸 之後改變想法的話，隨時用 `/appeal`，"
                f"或直接在這裡跟我說也可以"
                f"（{config.MOD_APPEAL_WINDOW_DAYS} 天內都算）。",
                ephemeral=True)


async def _run_appeal(interaction: discord.Interaction, case_id: int,
                      reason: str, witnesses: list | None = None) -> None:
    """跑一次申訴：複審 → 能自動生效就生效，否則交給管理員。"""
    case = moderation.get_case(case_id)
    if case is None:
        await interaction.followup.send("找不到那件處置。", ephemeral=True)
        return
    check = moderation.may_appeal(case, interaction.user.id)
    if not check.allowed:
        await interaction.followup.send(f"沒辦法受理：{check.reason}", ephemeral=True)
        return

    appeal = moderation.open_appeal(case.id, interaction.user.id, reason)

    asked = []
    for w in (witnesses or [])[:config.MOD_MAX_WITNESSES]:
        if await moderation.ask(bot, case, w, moderation.APPEAL_WITNESS):
            asked.append(w.display_name)
    if asked:
        # **不能在證人回覆之前就複審** —— 那等於把他找來的證據丟掉
        await interaction.followup.send(
            f"我去問 {'、'.join(asked)} 了 ⚖️\n"
            f"收到他們的說法之後我會一起重新看，結果私訊你。", ephemeral=True)
        fresh_case = moderation.get_case(case.id) or case
        fresh_appeal = moderation.appeal_of(case.id) or appeal
        if fresh_appeal.staff_message_id:
            await moderation.refresh_appeal(bot, fresh_case, fresh_appeal)
        else:
            await moderation.post_appeal(bot, fresh_case, fresh_appeal)
        return

    result, why, confidence = await moderation.review_appeal(case, appeal)
    auto = moderation.may_auto_appeal(case, result, confidence)

    if auto.allowed:
        did = await moderation.apply_appeal(bot, case, result, by=0)
        moderation.decide_appeal(appeal.id, result, by=0)
        label = moderation._APPEAL_LABEL.get(result, result)
        await interaction.followup.send(
            f"我重新看過了，**{label}** ⚖️\n{why}\n-# {did}", ephemeral=True)
        await _sync_case(case.id)
    else:
        await interaction.followup.send(
            "收到了，我把你的說法和我重新看過的結果一起交給管理員了 ⚖️\n"
            f"-# {why}\n處理完我會私訊你。", ephemeral=True)

    fresh_case = moderation.get_case(case.id) or case
    fresh_appeal = moderation.appeal_of(case.id) or appeal
    if fresh_appeal.staff_message_id:
        await moderation.refresh_appeal(bot, fresh_case, fresh_appeal)
    else:
        await moderation.post_appeal(bot, fresh_case, fresh_appeal)
    await _sync_case(case.id)


async def _finish_appeal(case_id: int) -> None:
    """申訴證人都回覆了（或問不到）→ 複審並把結果送出去。"""
    case = moderation.get_case(case_id)
    appeal = moderation.appeal_of(case_id)
    if case is None or appeal is None or appeal.decided:
        return

    result, why, confidence = await moderation.review_appeal(case, appeal)
    auto = moderation.may_auto_appeal(case, result, confidence)
    did = ""
    if auto.allowed:
        did = await moderation.apply_appeal(bot, case, result, by=0)
        moderation.decide_appeal(appeal.id, result, by=0)

    user = bot.get_user(appeal.user_id)
    if user is not None:
        label = moderation._APPEAL_LABEL.get(result, result)
        text = (f"⚖️ 我重新看過了（含你找的證人說法）：**{label}**\n{why}"
                + (f"\n-# {did}" if did else
                   "\n-# 我把結果交給管理員了，他們決定之後我會再跟你說。"))
        with contextlib.suppress(discord.HTTPException):
            dm = user.dm_channel or await user.create_dm()
            # 還沒定案就還能補證人 —— 補進來我會重新看一次
            await dm.send(text, view=(AppealAddWitnessView()
                                      if not did else None))

    fresh_case = moderation.get_case(case_id) or case
    fresh_appeal = moderation.appeal_of(case_id) or appeal
    if fresh_appeal.staff_message_id:
        await moderation.refresh_appeal(bot, fresh_case, fresh_appeal)
    else:
        await moderation.post_appeal(bot, fresh_case, fresh_appeal)


async def _appeal_done(case_id: int, result: str, did: str) -> None:
    """管理員按完申訴的按鈕 → 告訴申訴的人結果。

    **不論結果都要講。** 申訴之後沒有下文，比一開始就不能申訴更傷人。
    """
    case = moderation.get_case(case_id)
    appeal = moderation.appeal_of(case_id)
    if case is None or appeal is None:
        return
    user = bot.get_user(appeal.user_id)
    if user is None:
        return
    label = moderation._APPEAL_LABEL.get(result, result)
    text = (f"⚖️ 你的申訴管理員看過了：**{label}**\n"
            + (f"-# {did}" if result != moderation.APPEAL_KEEP else
               "-# 原本的處置維持。還有新的情況再跟我說。"))
    with contextlib.suppress(discord.HTTPException):
        dm = user.dm_channel or await user.create_dm()
        await dm.send(text)
    await _sync_case(case_id)


@bot.slash_command(name="appeal", description="對處置提出申訴 ⚖️")
async def slash_appeal(ctx: discord.ApplicationContext):
    await _appeal_entry(
        ctx, ctx.author, send_modal=ctx.send_modal,
        respond=lambda t, view=None: ctx.respond(t, view=view, ephemeral=True)
        if view is not None else ctx.respond(t, ephemeral=True))


mod_group = bot.create_group("mod", "警告與舉發 ⚠️")


@mod_group.command(name="warn", description="給某人一次警告 ⚠️")
@discord.default_permissions(manage_messages=True)
@discord.option("member", type=discord.Member, description="要警告誰")
@discord.option("原因", description="為什麼警告他（他會收到這句話）")
@discord.option("點數", type=int, description="這次記幾點（預設 1）", default=1,
                min_value=1, max_value=10)
async def mod_warn(ctx: discord.ApplicationContext, member: discord.Member,
                   原因: str, 點數: int = 1):
    check = moderation.may_punish(member, ctx.guild.me, moderation.ACT_TIMEOUT)
    if not check.allowed and "權限" not in check.reason:
        await ctx.respond(f"不能警告他：{check.reason}", ephemeral=True)
        return

    w = moderation.warn(guild_id=ctx.guild_id, user_id=member.id,
                        user_name=member.display_name, reason=原因,
                        points=點數, issued_by=ctx.author.id)
    points = moderation.points_of(ctx.guild_id, member.id)
    done = await moderation.enforce(ctx.guild, member, points=points, reason=原因)

    text = (f"⚠️ 已警告 {member.mention}（記 {w.points} 點，累計 **{points} 點**）"
            f"　`#{w.id}`")
    if done.done:
        mins = f" {done.minutes} 分鐘" if done.minutes else ""
        text += (f"\n→ 踩到門檻，已自動"
                 f"**{moderation._ACTION_LABEL.get(done.action, done.action)}{mins}**")
    elif done.why and done.why != "還沒踩到門檻":
        text += f"\n→ 該處置但沒做成：{done.why}"
    await ctx.respond(text)
    await _tell_punished(ctx.guild, member.id, 原因, points, done)


@mod_group.command(name="warnings", description="看某人的警告紀錄 📋")
@discord.default_permissions(manage_messages=True)
@discord.option("member", type=discord.Member, description="要看誰")
async def mod_warnings(ctx: discord.ApplicationContext, member: discord.Member):
    rows = moderation.warnings_of(ctx.guild_id, member.id, include_expired=True)
    live = [w for w in rows if w.active]
    embed = discord.Embed(
        title=f"📋 {member.display_name} 的警告",
        description=f"目前有效 **{sum(w.points for w in live)} 點**"
                    f"（共 {len(rows)} 筆紀錄）",
        color=0xF0B232)
    for w in rows[:10]:
        when = datetime.fromtimestamp(w.created_at).strftime("%m/%d %H:%M")
        state = "" if w.active else ("（已撤銷）" if w.revoked_at else "（已失效）")
        embed.add_field(name=f"#{w.id}　{w.points} 點　{when}{state}",
                        value=w.reason[:300] or "—", inline=False)
    embed.add_field(name="這個伺服器的門檻",
                    value=moderation.ladder_text(ctx.guild_id), inline=False)
    embed.set_footer(text="用 /mod unwarn 撤銷某一筆（點數會退回去）")
    await ctx.respond(embed=embed, ephemeral=True)


@mod_group.command(name="unwarn", description="撤銷一筆警告 ↩")
@discord.default_permissions(manage_messages=True)
@discord.option("編號", type=int, description="警告編號（/mod warnings 看得到）")
@discord.option("解除處置", description="順便解除因此自動執行的禁言／停權",
                choices=["要", "不用"], default="要")
async def mod_unwarn(ctx: discord.ApplicationContext, 編號: int, 解除處置: str = "要"):
    w = moderation.revoke(編號, ctx.author.id)
    if w is None:
        await ctx.respond("找不到這筆警告。", ephemeral=True)
        return
    points = moderation.points_of(ctx.guild_id, w.user_id)
    text = f"↩ 已撤銷警告 `#{w.id}`（<@{w.user_id}> 剩 **{points} 點**）"

    if 解除處置 == "要":
        # 那筆警告如果來自某件舉發，就只解除那件造成的處置；
        # 管理員自己下的警告（沒有案子）才看最近一次。
        aid = moderation.last_action(ctx.guild_id, w.user_id, case_id=w.case_id) \
            or (moderation.last_action(ctx.guild_id, w.user_id)
                if w.case_id is None else None)
        if aid:
            text += "\n→ " + await moderation.undo_action(ctx.guild, aid, ctx.author.id)
    await ctx.respond(text)


@mod_group.command(name="ladder", description="設定累積幾點做什麼處置 ⚖️")
@discord.default_permissions(administrator=True)
@discord.option("點數", type=int, description="累積到幾點", min_value=1, max_value=50)
@discord.option("處置", description="到了做什麼",
                choices=["禁言", "踢出", "停權", "移除這一階"])
@discord.option("分鐘", type=int, description="禁言多久（只有禁言要填）",
                default=60, min_value=1, max_value=40320)
async def mod_ladder(ctx: discord.ApplicationContext, 點數: int, 處置: str,
                     分鐘: int = 60):
    rungs = [r for r in moderation.ladder(ctx.guild_id) if r["points"] != 點數]
    if 處置 != "移除這一階":
        action = {"禁言": moderation.ACT_TIMEOUT, "踢出": moderation.ACT_KICK,
                  "停權": moderation.ACT_BAN}[處置]
        rungs.append({"points": 點數, "action": action,
                      "minutes": 分鐘 if action == moderation.ACT_TIMEOUT else 0})
    rungs.sort(key=lambda r: r["points"])
    gconf.set(ctx.guild_id, "MOD_LADDER", rungs, by=ctx.author.id)
    logger.info("⚖️ %s 改了警告門檻 │ %s │ %s", ctx.author.display_name,
                ctx.guild.name if ctx.guild else "?", rungs)

    embed = discord.Embed(
        title="⚖️ 警告門檻已更新",
        description=moderation.ladder_text(ctx.guild_id),
        color=0x00CC66)
    embed.add_field(
        name="怎麼運作",
        value="警告點數**剛好踩到**某一階時，奈奈會自動執行那一階的處置。\n"
              "-# 管理員、身分組比她高的人她碰不到；每次處置都留紀錄，"
              "`/mod unwarn` 撤銷警告時可以順便解除。",
        inline=False)
    await ctx.respond(embed=embed, ephemeral=True)


@mod_group.command(name="ping_role", description="有事要管理員看時通知哪個身分組 🔔")
@discord.default_permissions(administrator=True)
@discord.option("role", type=discord.Role, required=False,
                description="留空就取消通知")
async def mod_ping_role(ctx: discord.ApplicationContext, role: discord.Role = None):
    gconf.set(ctx.guild_id, "MOD_PING_ROLE_ID",
              role.id if role else None, by=ctx.author.id)
    await ctx.respond(
        (f"🔔 之後申訴、需要裁決的舉發會 @ {role.mention}。"
         if role else "🔔 取消了，之後只會安靜地貼卡片。"),
        ephemeral=True)


@mod_group.command(name="cases", description="看還沒處理完的舉發 🚩")
@discord.default_permissions(manage_messages=True)
async def mod_cases(ctx: discord.ApplicationContext):
    rows = moderation.open_cases(ctx.guild_id)
    if not rows:
        await ctx.respond("目前沒有進行中的舉發 🌸", ephemeral=True)
        return
    embed = discord.Embed(title="🚩 進行中的舉發", color=0xF0B232)
    for c in rows:
        waiting = [a.user_name for a in c.asks if not a.answered_at and not a.failed]
        embed.add_field(
            name=f"#{c.id}　{moderation._STATUS_LABEL.get(c.status, c.status)}",
            value=(f"<@{c.reporter_id}> → <@{c.target_id}>\n{c.subject[:150]}"
                   + (f"\n-# 還在等：{'、'.join(waiting)}" if waiting else "")),
            inline=False)
    await ctx.respond(embed=embed, ephemeral=True)


@bot.slash_command(name="report_status", description="看你提出的舉發處理到哪了 🚩")
async def slash_report_status(ctx: discord.ApplicationContext):
    """舉發的人自己查進度。

    這支指令的存在本身就是功能的一部分：檢舉之後最讓人放棄的不是結果不如意，
    而是**完全不知道有沒有人在看**。
    """
    rows = moderation.cases_for(ctx.author.id, ctx.guild_id)
    if not rows:
        await ctx.respond(
            "你目前沒有進行中的舉發 🌸\n"
            "-# 要舉發的話用 `/report`，或右鍵那則訊息 →「🚩 舉發這則訊息」。",
            ephemeral=True)
        return

    embeds = [moderation.progress_embed(c, ctx.author.id) for c in rows[:3]]
    more = ("\n-# 你還有 %d 件比較舊的，需要的話跟管理員說。" % (len(rows) - 3)
            if len(rows) > 3 else "")
    await ctx.respond(content=more or None, embeds=embeds, ephemeral=True)


@bot.slash_command(name="report", description="舉發某個人的行為 🚩")
@discord.option("事由", description="發生了什麼事（講得出名字我就自己認得出是誰）")
@discord.option("member", type=discord.Member, required=False,
                description="要舉發誰（不填的話我從事由裡找）")
@discord.option("證人1", type=discord.Member, required=False,
                description="當時在場的人（我會分別私訊問他們）")
@discord.option("證人2", type=discord.Member, required=False, description="（選填）")
@discord.option("證人3", type=discord.Member, required=False, description="（選填）")
async def slash_report(ctx: discord.ApplicationContext, 事由: str,
                       member: discord.Member = None,
                       證人1: discord.Member = None,
                       證人2: discord.Member = None, 證人3: discord.Member = None):
    if ctx.guild is None:
        await ctx.respond("這個指令要在伺服器裡用 🌸", ephemeral=True)
        return
    if not gconf.get(ctx.guild_id, "MOD_ENABLED"):
        await ctx.respond("這個伺服器沒有開啟舉發功能。", ephemeral=True)
        return
    await ctx.defer(ephemeral=True)

    if member is None:
        # 沒指定人 → 從事由裡認（認不出來會請他挑）
        await _report_resolve_target(
            guild=ctx.guild, author=ctx.author, channel_id=ctx.channel_id,
            channel=ctx.channel, subject=事由, interaction=ctx.interaction,
            send=lambda **kw: ctx.followup.send(ephemeral=True, **kw),
            respond=lambda t: ctx.followup.send(t, ephemeral=True))
        return

    witnesses = [w for w in (證人1, 證人2, 證人3)
                 if w and not w.bot and w.id not in (ctx.author.id, member.id)]
    await _start_case(
        guild=ctx.guild, reporter=ctx.author, target=member, subject=事由,
        witnesses=witnesses, channel_id=ctx.channel_id,
        respond=lambda t: ctx.followup.send(t, ephemeral=True))


@bot.message_command(name="🚩 舉發這則訊息")
async def report_message_cmd(ctx: discord.ApplicationContext,
                             message: discord.Message):
    """右鍵某則訊息直接舉發 —— 不用再描述「是哪一則」。"""
    if ctx.guild is None:
        await ctx.respond("這個指令要在伺服器裡用 🌸", ephemeral=True)
        return
    if message.author.id == ctx.author.id:
        await ctx.respond("那是你自己的訊息喔 🌸", ephemeral=True)
        return
    await ctx.send_modal(CaseReportModal(message))


class CaseReportModal(discord.ui.Modal):
    """右鍵舉發時問「發生什麼事」。

    **名字不能跟客服單那個 ReportModal 一樣** —— 同名的話後定義的會把前面的
    蓋掉，右鍵「回報這則訊息」會靜靜地跑成舉發流程。

    一定要問：只有原文沒有前因後果的話，管理員看不出哪裡有問題 ——
    同一句話在不同脈絡裡可能是玩笑也可能是攻擊。
    """

    def __init__(self, message: discord.Message) -> None:
        super().__init__(title=f"舉發 {message.author.display_name} 的訊息"[:45])
        self.target_message = message
        self.add_item(discord.ui.InputText(
            label="發生了什麼事？",
            style=discord.InputTextStyle.long,
            placeholder="這則訊息讓你不舒服的地方、前後發生了什麼。",
            max_length=800, required=True))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        m = self.target_message
        await _start_case(
            guild=interaction.guild, reporter=interaction.user,
            target=m.author, subject=(self.children[0].value or "").strip(),
            witnesses=[], channel_id=m.channel.id, message_id=m.id,
            message_text=m.content or "（沒有文字）",
            respond=lambda t: interaction.followup.send(t, ephemeral=True))



prompt_group = bot.create_group("prompt", "自訂奈奈在這個伺服器的提示詞 ✏️")


@prompt_group.command(name="edit", description="改這個伺服器的提示詞 ✏️")
@discord.default_permissions(administrator=True)
@discord.option("項目", description="要改哪一個", choices=list(_PROMPT_KINDS))
async def prompt_edit(ctx: discord.ApplicationContext, 項目: str):
    if ctx.guild_id is None:
        await ctx.respond("這個指令要在伺服器裡用。", ephemeral=True)
        return
    key, desc = _PROMPT_KINDS[項目]
    await ctx.send_modal(PromptModal(ctx.guild_id, key, 項目,
                                     _current_text(ctx.guild_id, key)))


@prompt_group.command(name="show", description="看這個伺服器目前用的提示詞 📄")
@discord.default_permissions(administrator=True)
@discord.option("項目", description="要看哪一個", choices=list(_PROMPT_KINDS))
async def prompt_show(ctx: discord.ApplicationContext, 項目: str):
    key, desc = _PROMPT_KINDS[項目]
    text = _current_text(ctx.guild_id, key)
    custom = gconf.is_set(ctx.guild_id, key)

    embed = discord.Embed(
        title=f"✏️ {項目}",
        description=desc + ("　**（這個伺服器自訂）**" if custom else "　（預設值）"),
        color=0xFFB7C5,
    )
    # 太長就用檔案送 —— embed 只塞得下 4096 字，截斷等於看不到後半段
    if len(text) <= 3800:
        embed.add_field(name="目前內容", value=f"```\n{text[:1000]}\n```"
                        if len(text) <= 1000 else f"```\n{text[:1000]}…\n```",
                        inline=False)
    if key != "REVIEW_FORM_FIELDS":
        embed.add_field(
            name="程式固定接在後面的部分（改不掉）",
            value=("安全底線 + 訊息格式" if key == "PERSONA_PROMPT" else "回覆的 JSON 格式"),
            inline=False)
    embed.set_footer(text="用 /prompt edit 修改；/prompt reset 改回預設")

    file = discord.File(io.BytesIO(text.encode("utf-8")),
                        filename=f"{key.lower()}.txt")
    await ctx.respond(embed=embed, file=file, ephemeral=True)


@prompt_group.command(name="reset", description="把提示詞改回預設 ↩")
@discord.default_permissions(administrator=True)
@discord.option("項目", description="要重設哪一個", choices=list(_PROMPT_KINDS))
async def prompt_reset(ctx: discord.ApplicationContext, 項目: str):
    key, _ = _PROMPT_KINDS[項目]
    if ctx.guild_id is None or not gconf.is_set(ctx.guild_id, key):
        await ctx.respond(f"「{項目}」本來就是預設值。", ephemeral=True)
        return
    gconf.clear(ctx.guild_id, key)
    logger.info("⚙️ %s 把「%s」改回預設 │ %s", ctx.author.display_name, 項目,
                ctx.guild.name if ctx.guild else "?")
    await ctx.respond(f"↩ 「{項目}」已改回預設。", ephemeral=True)


# ── 她待在哪些伺服器（只有擁有者能用）──────────────────

def _is_owner(user_id: int) -> bool:
    return config.OWNER_ID and user_id == config.OWNER_ID


guild_group = bot.create_group("guilds", "管理奈奈待在哪些伺服器 🏠")


@guild_group.command(name="list", description="列出她目前在哪些伺服器 🏠")
async def guilds_list(ctx: discord.ApplicationContext):
    if not _is_owner(ctx.author.id):
        await ctx.respond("這個指令只有擁有者能用。", ephemeral=True)
        return

    allowed = gconf.allowed_guilds()
    lines = []
    for g in sorted(bot.guilds, key=lambda x: -(x.member_count or 0)):
        mark = "✅" if (not allowed or g.id in allowed) else "🚫"
        lines.append(f"{mark} **{g.name}**　`{g.id}`　{g.member_count or '?'} 人")

    embed = discord.Embed(
        title=f"🏠 目前在 {len(bot.guilds)} 個伺服器",
        description="\n".join(lines) or "（一個都沒有）",
        color=0x5865F2)
    embed.set_footer(text="🚫 = 不在白名單，她不會在那裡回應｜/guilds leave 可以讓她退出")
    await ctx.respond(embed=embed, ephemeral=True)


@guild_group.command(name="allow", description="允許某個伺服器使用奈奈 ✅")
@discord.option("guild_id", description="伺服器 ID（/guilds list 看得到）")
async def guilds_allow(ctx: discord.ApplicationContext, guild_id: str):
    if not _is_owner(ctx.author.id):
        await ctx.respond("這個指令只有擁有者能用。", ephemeral=True)
        return
    try:
        gid = int(guild_id.strip())
    except ValueError:
        await ctx.respond("伺服器 ID 要是數字。", ephemeral=True)
        return
    gconf.allow_guild(gid, by=ctx.author.id)
    g = bot.get_guild(gid)
    await ctx.respond(f"✅ 已允許 **{g.name if g else gid}**。", ephemeral=True)


@guild_group.command(name="leave", description="讓她退出某個伺服器 👋")
@discord.option("guild_id", description="伺服器 ID")
async def guilds_leave(ctx: discord.ApplicationContext, guild_id: str):
    if not _is_owner(ctx.author.id):
        await ctx.respond("這個指令只有擁有者能用。", ephemeral=True)
        return
    try:
        gid = int(guild_id.strip())
    except ValueError:
        await ctx.respond("伺服器 ID 要是數字。", ephemeral=True)
        return
    if gid == ctx.guild_id:
        await ctx.respond("不能從那個伺服器裡面叫她退出那個伺服器 🌸", ephemeral=True)
        return

    g = bot.get_guild(gid)
    gconf.disallow_guild(gid, by=ctx.author.id)
    if g is not None:
        await g.leave()
        logger.info("👋 已退出伺服器 %s（%d）│ 由 %s", g.name, gid, ctx.author.display_name)
        await ctx.respond(f"👋 已退出 **{g.name}** 並移出白名單。", ephemeral=True)
    else:
        await ctx.respond(f"她本來就不在 `{gid}`，已從白名單移除。", ephemeral=True)



# ═══════════════════════════════════════════════════════
# 用講的開投票 🗳️（模組在 polls.py）
# ═══════════════════════════════════════════════════════


def _poll_preview(sp: polls.Spec, channel, opener, seats=None) -> discord.Embed:
    embed = discord.Embed(
        title="🗳️ 這樣開可以嗎？",
        description=f"**{sp.question}**",
        color=0xFFB7C5)
    embed.add_field(
        name=f"選項（{len(sp.options)} 個）",
        value="\n".join(f"{i}. {o}" for i, o in enumerate(sp.options, 1)),
        inline=False)
    embed.add_field(name="開在哪", value=channel.mention, inline=True)
    embed.add_field(name="投多久", value=polls.duration_text(sp.hours), inline=True)
    embed.add_field(name="可不可以複選", value="可以" if sp.multi else "只能選一個",
                    inline=True)
    if sp.after:
        embed.add_field(
            name="🤖 開之前我會先去查有沒有位子",
            value=("**有位子才開投票** —— 訂不到的話，叫大家投也沒什麼用。\n"
                   "-# 查的過程就在這個頻道跑，大家看得到。"
                   "這一趟**只查不訂**。"),
            inline=False)
        embed.add_field(
            name="🗳️ 投完之後我會接著做",
            value=(f"{polls.preview(sp.after)}\n"
                   f"-# 只有在**有人投票而且沒有平手**的時候才會做。\n"
                   f"-# 訂位要填的資料我用**只有你看得到的表單**問，"
                   f"**送出前也一定會先問過你**才按下去。"),
            inline=False)
    if seats:
        embed.add_field(
            name=f"🪑 先記下來的人數（{sum(n for _, n in seats)} 位）",
            value="\n".join(
                f"・**{m.display_name}** → "
                + ("不算人數" if n == 0 else f"{n} 位") for m, n in seats)
            + "\n-# 他們**投了才算**。少了誰、算錯了，投票開了之後再跟我說就好。",
            inline=False)
    embed.set_footer(text=f"{opener.display_name} 要開的｜"
                          f"貼出去之後就不能改內容了，所以先給你看一眼")
    return embed


class PollConfirmView(discord.ui.View):
    """貼出去之前的那一道確認。

    Discord 的投票**貼出去就不能改**（只能結束或刪掉），題目或選項被聽岔了
    就是在頻道留一則錯的投票，而且所有人都收到通知了。
    一個按鍵的成本，比刪掉重開低得多。
    """

    def __init__(self, sp: polls.Spec, channel, opener_id: int,
                 seats: list | None = None) -> None:
        super().__init__(timeout=config.POLL_CONFIRM_TTL)
        self.sp = sp
        self.channel = channel
        self.opener_id = opener_id
        #: 開的時候就講好的席次，已經對應成 member：[(member, 幾位), ...]
        self.seats = seats or []
        self.msg: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opener_id:
            await interaction.response.send_message(
                "這是別人要開的投票喔 🌸", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.msg is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.msg.edit(content="-# 太久沒回應，這個投票就先不開了 🌸",
                                    view=self)

    @property
    def heads(self) -> int:
        """開之前先講好的人數（查位子要用，實際人數等投票結果）。"""
        return sum(n for _, n in self.seats)

    async def post(self):
        """真的把投票貼出去。回 (訊息, 要補在後面的字)；貼不出來就 (None, 原因)。"""
        sp = self.sp
        try:
            sent = await self.channel.send(
                content=polls.OPENER_MARK.format(user_id=self.opener_id),
                poll=polls.build(sp))
        except discord.HTTPException as e:
            logger.warning("🗳️ 開投票失敗：%s", e)
            return None, f"開不成 🥲（{e}）"

        polls.take_slot(self.opener_id, self.channel.id)
        logger.info("🗳️ %s 開了投票 │ #%s │ %s │ %d 個選項 │ %s%s",
                    self.channel.guild.get_member(self.opener_id)
                    or self.opener_id, self.channel.name,
                    sp.question[:40], len(sp.options),
                    polls.duration_text(sp.hours),
                    f" │ 後續：{sp.after[:40]}" if sp.after else "")

        # 開的時候就講好的席次（「目前的人有橋本、我、毛毛（會再帶一位朋友）」）
        # —— 不要丟掉害他投完還要再講一次。名字在出預覽卡時就對好了。
        seat_lines: list[str] = []
        for member, n in self.seats:
            polls.set_seats(sent.id, member.id, n, self.opener_id)
            seat_lines.append(f"**{member.display_name}** "
                              + ("不算人數" if n == 0 else f"{n} 位"))

        extra = ""
        if sp.after or seat_lines:
            ends = datetime.now() + timedelta(hours=sp.hours)
            polls.remember(sent.id, self.channel.id, self.channel.guild.id,
                           self.opener_id, sp.question, sp.after, ends)
        if sp.after:
            # 給人看的一律走 preview() —— 直接貼原文會把 {結果} 露出來
            extra = (f"\n🤖 投完之後我會接著去「{polls.preview(sp.after)}」，"
                     f"到時候私訊你。")
        if seat_lines:
            extra += ("\n🪑 " + "、".join(seat_lines)
                      + "\n-# 他們投了才算進人數。")
        return sent, extra

    @discord.ui.button(label="🗳️ 開下去", style=discord.ButtonStyle.success)
    async def go(self, _b: discord.ui.Button,
                 interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        # 按下去的這一刻再檢查一次權限 —— 從送出預覽到他按確認之間，
        # 權限可能已經被改掉了
        allowed = polls.may_open(interaction.user, self.channel,
                                 self.channel.guild.me)
        if not allowed.ok:
            await interaction.response.edit_message(
                content=f"開不成 🥲 {allowed.why}", embed=None, view=self)
            return

        # **有後續任務的話，先去查有沒有位子再說。**
        # 那天根本訂不到的話，叫一千個人投票是白費工 —— 投完也只能回來講沒位。
        #
        # 但 after 裡還有 {結果} 的話就**不先查** —— 那代表要去哪一家是
        # 這場投票要決定的事，現在根本不知道要查誰。那種投票照常開，
        # 查位子留到收盤後當第一步做（工單本來就是那樣寫的）。
        if self.sp.after and not polls.has_placeholder(self.sp.after):
            await interaction.response.edit_message(
                content="🔎 好，我**先去查有沒有位子**，查完私訊你。\n"
                        "-# 有位子才開投票，順便先問你訂位要填的資料，"
                        "這樣投完我就能直接訂下去。",
                embed=None, view=self)
            asyncio.create_task(_poll_precheck(self, interaction.user))
            return

        sent, extra = await self.post()
        await interaction.response.edit_message(
            content=(f"🗳️ 開好了 → {sent.jump_url}{extra}"
                     if sent else extra), embed=None, view=self)

    @discord.ui.button(label="算了", style=discord.ButtonStyle.secondary)
    async def cancel(self, _b: discord.ui.Button,
                     interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.edit_message(
            content="好，那就不開 🌸", embed=None, view=self)


# ── 開投票之前：先查有沒有位 → 問訂位資料 → 才開 ──────────

async def _read_precheck(result) -> tuple[str, str]:
    """那一趟到底查到有沒有位。看不出來就回 unknown，**不要猜**。"""
    report = ((getattr(result, "summary", "") or "")
              + "\n" + (getattr(result, "question", "") or "")).strip()
    if getattr(result, "status", "") in ("error", "blocked"):
        return "unknown", "這趟沒跑完"
    if not report:
        return "unknown", "沒查到東西"
    try:
        raw = await llm_client.chat_completion(
            [{"role": "user",
              "content": config.POLL_PRECHECK_PROMPT.format(report=report[:2500])}],
            force_json=True, base_url=config.GEMMA4_BASE_URL,
            model=config.GEMMA4_MODEL)
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
        v = str(d.get("verdict") or "unknown").strip().lower()
        return (v if v in ("ok", "full", "unknown") else "unknown",
                str(d.get("why") or "")[:40])
    except Exception as e:  # noqa: BLE001
        logger.warning("🔎 查位結果判讀失敗：%s", e)
        return "unknown", "判讀不出來"


class BookingIdentityModal(discord.ui.Modal):
    """訂位要填的資料。

    **用 Modal 而不是叫他回一則訊息**，因為訊息會變成聊天記錄 ——
    會進頻道、進對話歷史、也可能被我寫進 log。Modal 填的東西只在
    這一次互動裡，只有他自己看得到，直接進資料庫，中間不經過任何訊息。
    """

    def __init__(self, view: "PollConfirmView", done) -> None:
        super().__init__(title="訂位要填的資料")
        self._view = view
        self._done = done
        self.add_item(discord.ui.InputText(
            label="訂位人姓名", placeholder="店家要填的那個名字",
            max_length=40))
        self.add_item(discord.ui.InputText(
            label="聯絡電話", placeholder="09xx-xxx-xxx", max_length=30))
        self.add_item(discord.ui.InputText(
            label="還有什麼要我填的嗎？（選填）",
            placeholder="例：靠窗、有素食、小孩要兒童椅",
            style=discord.InputTextStyle.long, required=False, max_length=200))

    async def callback(self, interaction: discord.Interaction) -> None:
        # **這三個值從頭到尾不進 log。** 只有「存了沒」這件事會被記下來。
        vals = [(i.value or "").strip() for i in self.children]
        data = "\n".join(f"{k}：{v}" for k, v in
                          zip(("訂位人", "電話", "備註"), vals) if v)
        await interaction.response.defer()
        sent, extra = await self._view.post()
        if sent is None:
            await interaction.followup.send(extra)
            return
        kept = polls.save_identity(sent.id, interaction.user.id, data)
        logger.info("🗳️ 投票 #%d 的訂位資料：%s", sent.id,
                    "記下來了" if kept else "存不起來，到時候再問一次")
        await interaction.followup.send(
            f"🗳️ 投票開好了 → {sent.jump_url}{extra}\n"
            + ("-# 訂位資料我記著了，投完直接幫你訂，**送出前還是會先問過你**。\n"
               "-# 訂完（或這個投票取消、被刪掉）我就把它刪掉。"
               if kept else "-# 資料沒存起來 🥲 到時候要訂的時候我再問你一次。"))
        self._done.set()


class BookingIdentityView(discord.ui.View):
    """「要先把訂位資料給我嗎？」—— 給了投完就能直接訂，不給也不擋。"""

    def __init__(self, view: "PollConfirmView", done) -> None:
        super().__init__(timeout=config.POLL_IDENTITY_WAIT_MIN * 60)
        self._view = view
        self._done = done

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._view.opener_id:
            await interaction.response.send_message(
                "這是別人的投票喔 🌸", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="📝 填訂位資料", style=discord.ButtonStyle.primary)
    async def fill(self, _b: discord.ui.Button,
                   interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.send_modal(
            BookingIdentityModal(self._view, self._done))

    @discord.ui.button(label="先不填，投完再問我",
                       style=discord.ButtonStyle.secondary)
    async def later(self, _b: discord.ui.Button,
                    interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.defer()
        await _open_without_identity(self._view, interaction.followup.send)
        self._done.set()


class PollPrecheckView(discord.ui.View):
    """查到沒位（或查不出來）時問他：還是要開嗎？"""

    def __init__(self, view: "PollConfirmView", done) -> None:
        super().__init__(timeout=config.POLL_IDENTITY_WAIT_MIN * 60)
        self._view = view
        self._done = done

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self._view.opener_id

    @discord.ui.button(label="還是開", style=discord.ButtonStyle.primary)
    async def anyway(self, _b: discord.ui.Button,
                     interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.defer()
        await _open_without_identity(self._view, interaction.followup.send)
        self._done.set()

    @discord.ui.button(label="那就算了", style=discord.ButtonStyle.secondary)
    async def drop(self, _b: discord.ui.Button,
                   interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.edit_message(
            content="好，那就先不開 🌸\n"
                    "-# 想換時間或換一家再跟我說一次就可以。", view=self)
        self._done.set()


async def _open_without_identity(view: "PollConfirmView", say) -> None:
    sent, extra = await view.post()
    if sent is None:
        await say(extra)
        return
    await say(f"🗳️ 投票開好了 → {sent.jump_url}{extra}\n"
              f"-# 要訂的時候我再私訊問你要填什麼資料。")


async def _poll_precheck(view: "PollConfirmView", user) -> None:
    """**先查有沒有位 → 再問訂位資料 → 才開投票。**

    順序是有道理的：那天根本訂不到的話，叫一千個人投一場訂不到的票是
    白費工，投完也只能回來跟他說沒位。資料先問好，投完才不用再把他挖起來。

    **查位子這一趟是公開跑的**（就在那個頻道裡，大家看得到她一步一步操作）——
    這一趟本來就不碰任何個人資料，work order 裡白紙黑字寫著不准填、不准送出。
    唯一藏起來的是後面那張**填訂位資料的表單**，那個走 Modal，只有他看得到。
    """
    sp = view.sp
    done = asyncio.Event()
    dest = view.channel
    with contextlib.suppress(discord.HTTPException):
        await dest.send(
            f"<@{view.opener_id}> 🔎 開投票之前，我先去看看"
            f"「{polls.preview(sp.after)}」現在有沒有位子。\n"
            f"-# 這一趟**只查不訂** —— 人數要等投票結果才知道。")

    result = await run_browse_task(
        dest, user.id,
        polls.precheck_task(sp.after, sp.question, view.heads),
        # **一定要給。** 不給的話 browser.py 會拿整張工單去搜，
        # 而工單是寫給模型看的一大段指示，丟進搜尋引擎只有垃圾
        search_hint=polls.search_hint(sp.after))
    verdict, why = await _read_precheck(result)
    logger.info("🔎 查位子 │ 投票「%s」 │ %s（%s）", sp.question[:30], verdict, why)

    if verdict != "ok":
        head = ("🥲 查到的是**那天沒位子**" if verdict == "full"
                else "🤔 我**查不出來**有沒有位子")
        await dest.send(
            f"<@{view.opener_id}> {head}{f'（{why}）' if why else ''}。\n"
            f"投票我先**沒有開**——訂不到的話，叫大家投也沒什麼用。\n"
            f"-# 要換時間、換一家，直接跟我講一次就好；"
            f"或是你要照開也可以。",
            view=PollPrecheckView(view, done))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(done.wait(),
                                   config.POLL_IDENTITY_WAIT_MIN * 60)
        return

    await dest.send(
        f"<@{view.opener_id}> ✅ 查到**有位子**{f'（{why}）' if why else ''}！\n"
        f"那在開投票之前，先把訂位要填的資料給我吧 —— "
        f"投完我就能直接訂下去，不用再把你挖起來。\n"
        f"-# 點下面那個按鈕，**表單只有你看得到**，"
        f"填的東西不會變成訊息、也不會進我的記錄。",
        view=BookingIdentityView(view, done))
    try:
        await asyncio.wait_for(done.wait(), config.POLL_IDENTITY_WAIT_MIN * 60)
    except asyncio.TimeoutError:
        # 他跑去忙了 —— 不要因此就不開投票，那更糟
        logger.info("🗳️ 等訂位資料逾時，先把投票開了")
        await _open_without_identity(view, dest.send)



async def handle_poll_request(message: discord.Message, spec: dict) -> None:
    """他要開投票。先把頻道對出來、檢查他有沒有資格，再給他看預覽。"""
    sp = polls.read_spec(spec)
    if not sp.ok:
        await message.reply(f"這個投票我開不出來 🥲 {sp.error}", mention_author=False)
        return
    if message.guild is None:
        await message.reply("投票要在伺服器的頻道裡開喔，私訊沒辦法 🌸",
                            mention_author=False)
        return

    target = message.channel
    if sp.channel:
        cid, err = _GuildLookup(message.guild).channel(sp.channel)
        if cid is None:
            await message.reply(f"找不到「{sp.channel}」這個頻道 🥲 {err}",
                                mention_author=False)
            return
        target = message.guild.get_channel(cid) or message.channel

    allowed = polls.may_open(message.author, target, message.guild.me)
    if not allowed.ok:
        await message.reply(f"{allowed.why} 🥲", mention_author=False)
        return

    # 名字在這裡就對好 —— 對不到的要在預覽卡上講，不要等投完才發現少算人
    seats, unknown = [], []
    for row in sp.people:
        member, _why = _who_is(message.guild, row["who"], set(),
                               author=message.author)
        if member is None:
            unknown.append(row["who"])
            continue
        seats.append((member, row["seats"]))

    view = PollConfirmView(sp, target, message.author.id, seats)
    note = ("\n-# 🪑 這幾個我對不到人：" + "、".join(unknown[:4])
            + "——投票開了之後 @ 他們跟我講一聲就好。") if unknown else None
    view.msg = await message.reply(
        content=note,
        embed=_poll_preview(sp, target, message.author, seats), view=view,
        mention_author=False)


async def _find_poll(channel, keyword: str = "*",
                    *, only_live: bool = True) -> discord.Message | None:
    """在這個頻道最近的訊息裡，找奈奈開的那個投票。

    往回翻而不是查資料庫 —— 她開的投票就在頻道裡，Discord 已經存了。
    """
    try:
        async for m in channel.history(limit=config.POLL_SEARCH_BACK):
            if m.author.id != bot.user.id or m.poll is None:
                continue
            if only_live and m.poll.has_ended():
                continue
            if keyword in ("*", "") or keyword in (m.poll.question.text or ""):
                return m
    except discord.HTTPException as e:
        logger.warning("🗳️ 翻頻道歷史找投票失敗：%s", e)
    return None


#: 「我」「你」這種代名詞。拿去跟成員名單比對只會比到一堆無關的人
#: （「我」會命中任何名字裡有「我」的人），所以要先攔下來自己解。
_ME_WORDS = ("我", "我自己", "本人", "俺", "me", "myself", "自己")
_YOU_WORDS = ("你", "妳", "奈奈", "nana", "你自己")
_THEM_WORDS = ("他", "她", "他本人", "那個人", "樓上")


def _who_is(guild, name: str, voters: set[int], *,
            author=None, replied=None):
    """他講的「毛毛」「我」是誰。

    三層：

      1. **代名詞**自己解 —— 「我」就是講這句話的人。
         這個一定要先擋下來：拿「我」去比對成員名單，會命中每一個
         名字裡有「我」的人，然後把朋友算到不相干的人頭上。
      2. 「你」= 奈奈自己 → 直接擋掉。她不會去吃飯，不佔位子。
      3. 其他名字交給舉發那套比對（`moderation.find_target`）—— 它已經在處理
         「超偉大的黑暗魔女毛毛」「【窮鬼】vito.ipynb」這種**滿是裝飾的暱稱**，
         沒道理為了投票再寫第二套：兩套比對一定會有結果不一樣的那天。

    最後多一條投票專屬的消歧義：**比到好幾個人時，先選投過票的那個。**
    會被調整席次的本來就是投票的人，這一條幾乎都對。
    """
    probe = str(name or "").strip().strip("＠@ ").casefold()
    if probe in _ME_WORDS:
        if author is None:
            return None, "我不確定「我」是指誰"
        return author, ""
    if probe in _YOU_WORDS:
        return None, "我自己就不用算位子了啦 🌸"
    if probe in _THEM_WORDS:
        # 「他也要去」通常是在回覆某個人的訊息
        if replied is not None and not getattr(replied, "bot", False):
            return replied, ""
        return None, "「他」是指誰呢？直接 @ 他或打名字就可以"

    guesses = moderation.find_target(guild, name, expand_similar=False)
    if not guesses:
        return None, f"找不到「{name}」"
    if len(guesses) == 1:
        return guesses[0].member, ""
    voted = [g for g in guesses if g.member.id in voters]
    if len(voted) == 1:
        return voted[0].member, ""
    names = "、".join(g.member.display_name for g in guesses[:4])
    return None, f"「{name}」對得上好幾個人（{names}），你說的是哪一位？"


async def _poll_voters(poll) -> dict[int, str]:
    """投了票的人：id → 他選的選項。拿來消歧義，也拿來講「他還沒投」。"""
    out: dict[int, str] = {}
    try:
        for a in getattr(poll, "answers", []) or []:
            async for voter in a.voters():
                out[voter.id] = str(a.text)
    except Exception as e:  # noqa: BLE001
        logger.warning("🗳️ 撈投票者失敗：%s", e)
    return out


async def handle_poll_seats(message: discord.Message, spec: dict) -> bool:
    """「毛毛、vito、橋本都各帶一位」—— 調整誰代表幾個人。

    做法是**換掉**那一票的權重，不是另外加一票：
    毛毛原本算 1 位，設成 2 之後就是 2 位，不會變成 3 位。
    所以同一句話講兩次不會愈加愈多。

    回 False 代表「這句不是在講投票」，交回一般聊天流程。
    """
    if message.guild is None:
        return False
    poll_msg = await _find_poll(message.channel)
    if poll_msg is None:
        # 「我不去了」這種話，沒投票的時候就只是普通聊天 —— 不要插嘴。
        # 除非他自己講了「投票」，那才值得回一句找不到。
        if "投票" not in (message.content or ""):
            return False
        await message.reply(
            "這個頻道裡沒有進行中的投票耶 🥲\n"
            "-# 要先有投票，才有「誰代表幾位」這回事。", mention_author=False)
        return True

    opener = polls.opener_of(poll_msg)
    voters = await _poll_voters(poll_msg.poll)
    done, missing, pending = [], [], []
    replied = None
    ref = message.reference
    if ref is not None and getattr(ref, "resolved", None) is not None:
        replied = getattr(ref.resolved, "author", None)
    for row in spec.get("people", []):
        member, err = _who_is(message.guild, row["who"], set(voters),
                              author=message.author, replied=replied)
        if member is None:
            missing.append(err)
            continue
        # 改別人的席次要有資格；改自己的永遠可以
        ok = polls.may_set_seats(message.author, member.id, opener,
                                 message.channel)
        if not ok.ok:
            missing.append(f"{member.display_name}（{ok.why}）")
            continue
        polls.set_seats(poll_msg.id, member.id, row["seats"],
                        by=message.author.id)
        done.append((member, row["seats"], member.id in voters))
        # 0 位＝他說不去了，那「還沒投」就不用提醒了
        if member.id not in voters and row["seats"] > 0:
            pending.append(member.display_name)

    if not done:
        await message.reply(
            "這個我沒辦法調 🥲\n" + "\n".join(f"・{m}" for m in missing[:5]),
            mention_author=False)
        return True

    # 設了席次就把這場投票納入追蹤，收盤時才會公布人數
    if polls.tracked(poll_msg.id) is None:
        ends = poll_msg.poll.expiry
        polls.remember(poll_msg.id, message.channel.id, message.guild.id,
                       opener or message.author.id,
                       poll_msg.poll.question.text or "", "",
                       ends.astimezone().replace(tzinfo=None) if ends
                       else datetime.now() + timedelta(hours=24))

    seats = polls.seats_for(poll_msg.id)
    head = sum(seats.get(v, 1) for v in voters) or 0
    lines = [f"・**{m.display_name}** → "
             + ("不算人數" if n == 0 else f"{n} 位")
             + ("" if voted or n == 0 else "（他還沒投，投了才算）")
             for m, n, voted in done]
    extra = ""
    if missing:
        extra = "\n-# 這幾個我沒處理：" + "、".join(missing[:4])
    note = ""
    if pending:
        note = (f"\n-# {('、'.join(pending))} 還沒投票 —— "
                f"他那一位朋友要等他投了才知道算到哪個選項。")
    await message.reply(
        f"🪑 好，這場投票的人數我記起來了：\n" + "\n".join(lines)
        + f"\n-# 目前投票的人加起來是 **{head} 位**。"
        + note + extra,
        mention_author=False)
    logger.info("🪑 %s 調整投票 #%d 的席次：%s", message.author.display_name,
                poll_msg.id,
                "、".join(f"{m.display_name}={n}" for m, n, _ in done))
    return True


async def handle_poll_status(message: discord.Message, keyword: str) -> None:
    """「現在幾個人要去？」—— 投票還在跑的時候看目前狀況。

    **要訂位的人在意的是人數不是票數**，所以把兩個都講，
    有人代表多位的時候特別標出來。
    """
    if message.guild is None:
        await message.reply("投票在伺服器的頻道裡才有 🌸", mention_author=False)
        return
    poll_msg = await _find_poll(message.channel, keyword)
    if poll_msg is None:
        # 進行中的找不到 → 看看是不是剛結束的那個
        poll_msg = await _find_poll(message.channel, keyword, only_live=False)
    if poll_msg is None:
        await message.reply("這個頻道裡沒有我開的投票耶 🥲", mention_author=False)
        return

    seats = polls.seats_for(poll_msg.id)
    result = await polls.tally(poll_msg.poll, seats)
    ended = poll_msg.poll.has_ended() is True

    embed = discord.Embed(
        title="🗳️ 投票結束了" if ended else "🗳️ 目前的狀況",
        description=f"**{poll_msg.poll.question.text}**\n\n{result.text()}",
        color=0xFFB7C5)
    if not result.nobody_voted:
        heads = result.winner_heads
        lead = "、".join(result.winners)
        embed.add_field(
            name="現在領先的",
            value=(f"**{lead}**"
                   + (f"　→　**{heads} 位**" if result.weighted else
                      f"　→　**{heads} 票**")
                   + ("\n-# 最高票平手，還沒分出來。" if result.tied else "")),
            inline=False)
    if seats:
        voted = await _poll_voters(poll_msg.poll)
        extra = [f"<@{uid}> {n} 位" for uid, n in seats.items() if uid in voted]
        waiting = [f"<@{uid}>" for uid in seats if uid not in voted]
        bits = []
        if extra:
            bits.append("、".join(extra))
        if waiting:
            bits.append("還沒投：" + "、".join(waiting))
        if bits:
            embed.add_field(name="🪑 代表多位的人", value="\n".join(bits),
                            inline=False)
    if not ended and poll_msg.poll.expiry:
        embed.add_field(name="什麼時候截止",
                        value=f"<t:{int(poll_msg.poll.expiry.timestamp())}:R>",
                        inline=False)
    embed.set_footer(
        text=("票數已經定案" if ended
              else "投票還在進行，票數可能還會變")
             + "｜想調人數就說「某某帶一位朋友」")
    await message.reply(embed=embed, mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none())


async def handle_poll_end(message: discord.Message, keyword: str) -> None:
    """提前把一個投票收掉。在這個頻道最近的訊息裡找她開的投票。"""
    if message.guild is None:
        await message.reply("投票只在伺服器的頻道裡 🌸", mention_author=False)
        return
    found = await _find_poll(message.channel, keyword)
    if found is None:
        await message.reply("在這個頻道找不到我開的投票耶 🥲", mention_author=False)
        return

    allowed = polls.may_end(found, message.author, bot.user.id)
    if not allowed.ok:
        await message.reply(f"{allowed.why} 🌸", mention_author=False)
        return
    try:
        await found.end_poll()
    except discord.HTTPException as e:
        await message.reply(f"收不掉 🥲（{e}）", mention_author=False)
        return
    logger.info("🗳️ %s 提前結束投票 #%d", message.author.display_name, found.id)
    await message.reply(f"🗳️ 收掉了 → {found.jump_url}\n"
                        f"-# 票數要等 Discord 結算一下才會定案。",
                        mention_author=False)


# ═══════════════════════════════════════════════════════
# 每日／每週匯報 📰（模組在 digest.py）
# ═══════════════════════════════════════════════════════

digest_group = bot.create_group("digest", "每日／每週匯報 📰")


def _digest_summary(guild_id: int) -> str:
    cid = gconf.get(guild_id, "DIGEST_CHANNEL_ID")
    hhmm = digest.parse_time(gconf.get(guild_id, "DIGEST_TIME"))
    wd = int(gconf.get(guild_id, "DIGEST_WEEKLY_DAY") or -1)
    src_ids = gconf.get(guild_id, "DIGEST_SOURCE_CHANNELS") or []
    return (
        f"• 狀態：{'✅ 開啟' if digest.enabled(guild_id) else '❌ 關閉'}\n"
        f"• 貼到：{f'<#{cid}>' if cid else '❌ 還沒設（沒設就等於沒開）'}\n"
        f"• 日報：每天 {('%02d:%02d' % hhmm) if hhmm else '❌ 時間沒設好'}\n"
        f"• 週報：{digest.weekday_name(wd)}\n"
        f"• 讀哪些頻道："
        + ("、".join(f"<#{c}>" for c in src_ids[:8])
           if src_ids else f"自動挑最熱鬧的 {config.DIGEST_MAX_CHANNELS} 個公開頻道")
    )


@digest_group.command(name="setup", description="開啟每日匯報 📰")
@discord.default_permissions(administrator=True)
@discord.option("頻道", discord.TextChannel, description="匯報要貼到哪")
@discord.option("時間", description="每天幾點（例：22:00）", default="")
@discord.option("週報", description="每週的總整理要在星期幾發",
                choices=["星期一", "星期二", "星期三", "星期四", "星期五",
                         "星期六", "星期日", "不發"], default="")
async def digest_setup(ctx: discord.ApplicationContext,
                       頻道: discord.TextChannel, 時間: str = "",
                       週報: str = ""):
    g = ctx.guild_id
    if 時間:
        hhmm = digest.parse_time(時間)
        if hhmm is None:
            await ctx.respond("時間看不懂耶，像 `22:00` 這樣寫就可以 🌸",
                              ephemeral=True)
            return
        gconf.set(g, "DIGEST_TIME", "%02d:%02d" % hhmm, by=ctx.author.id)
    if 週報:
        wd = -1 if 週報 == "不發" else "一二三四五六日".index(週報[-1])
        gconf.set(g, "DIGEST_WEEKLY_DAY", wd, by=ctx.author.id)
    gconf.set(g, "DIGEST_CHANNEL_ID", 頻道.id, by=ctx.author.id)
    gconf.set(g, "DIGEST_ENABLED", True, by=ctx.author.id)
    logger.info("📰 %s 開了匯報 → #%s │ %s", ctx.author.display_name,
                頻道.name, ctx.guild.name if ctx.guild else "?")

    embed = discord.Embed(title="📰 每日匯報已開啟", color=0x00CC66,
                          description=_digest_summary(g))
    embed.add_field(
        name="她會寫什麼",
        value="大家花時間聊的話題、值得記一下的好事（生日、考上了、揪活動）。\n"
              "用她自己的話講，**不會引用任何人的原句**。",
        inline=False)
    embed.add_field(
        name="她不會寫什麼",
        value="• 只讀**公開頻道** —— 私訊、私人聊天室、討論串、管理頻道都不讀\n"
              "• 難過、求助、生病、感情、金錢的內容**在送進模型之前就被丟掉**\n"
              "• 爭執、檢舉、處置一個字都不提\n"
              "• 那段時間沒什麼事 → 那天就不發（不會貼「今天很安靜」洗頻）",
        inline=False)
    embed.set_footer(text="先用 /digest now 看一眼她會寫成什麼樣子")
    await ctx.respond(embed=embed, ephemeral=True)


@digest_group.command(name="off", description="關掉每日匯報 📰")
@discord.default_permissions(administrator=True)
async def digest_off(ctx: discord.ApplicationContext):
    gconf.set(ctx.guild_id, "DIGEST_ENABLED", False, by=ctx.author.id)
    await ctx.respond("📰 匯報關掉了，她不會再自己貼 🌸\n"
                      "-# 頻道和時間都留著，`/digest setup` 可以再打開。",
                      ephemeral=True)


@digest_group.command(name="status", description="看匯報目前的設定 📰")
@discord.default_permissions(administrator=True)
async def digest_status(ctx: discord.ApplicationContext):
    g = ctx.guild_id
    embed = discord.Embed(title="📰 匯報設定", color=0xFFB7C5,
                          description=_digest_summary(g))
    last_d = digest.last_sent(g, digest.DAILY) or "還沒發過"
    last_w = digest.last_sent(g, digest.WEEKLY) or "還沒發過"
    embed.add_field(name="上次發送",
                    value=f"• 日報：{last_d}\n• 週報：{last_w}", inline=False)
    if ctx.guild:
        picked = digest.source_channels(ctx.guild)
        embed.add_field(
            name=f"現在會讀這 {len(picked)} 個頻道",
            value="、".join(f"<#{c.id}>" for c in picked) or "（一個都沒有）",
            inline=False)
    embed.set_footer(text="用講的也可以改：「匯報改到晚上十一點」")
    await ctx.respond(embed=embed, ephemeral=True)


@digest_group.command(name="now", description="現在就產一份來看看 📰")
@discord.default_permissions(administrator=True)
@discord.option("範圍", choices=["今天", "這一週"], default="今天")
@discord.option("公開", description="要不要真的貼到匯報頻道",
                choices=["只給我看", "貼出去"], default="只給我看")
async def digest_now(ctx: discord.ApplicationContext, 範圍: str = "今天",
                     公開: str = "只給我看"):
    """先看過再決定貼不貼。

    測試一個會公告給全伺服器的東西，預設不該真的公告出去 ——
    管理員想看的是「她會寫成什麼樣」，不是「幫我發一則」。
    """
    kind = digest.DAILY if 範圍 == "今天" else digest.WEEKLY
    await ctx.defer(ephemeral=(公開 == "只給我看"))
    try:
        got = await digest.build(ctx.guild, kind)
    except Exception as e:  # noqa: BLE001
        logger.warning("📰 手動產匯報失敗：%s", e)
        await ctx.followup.send(f"產不出來 🥲（{e}）", ephemeral=True)
        return

    if got.embed is None:
        await ctx.followup.send(f"這次沒有匯報：{got.why} 🌸", ephemeral=True)
        return
    if 公開 == "只給我看":
        await ctx.followup.send(
            content="-# 這是預覽，還沒貼出去。要貼的話把「公開」選成「貼出去」。",
            embed=got.embed, ephemeral=True)
        return

    cid = gconf.get(ctx.guild_id, "DIGEST_CHANNEL_ID")
    target = bot.get_channel(cid) if cid else ctx.channel
    await target.send(embed=got.embed)
    await ctx.followup.send(f"📰 貼到 {target.mention} 了 🌸", ephemeral=True)


# ═══════════════════════════════════════════════════════
# 用講的改設定 🗣️（模組在 settings_nl.py）
# ═══════════════════════════════════════════════════════


class _GuildLookup(settings_nl.Lookup):
    """把模型講的名字對回這個伺服器裡**真正存在**的頻道／身分組。

    模型只會回一個名字（它被明確要求不要自己編 ID）。對應不上就讓它失敗 ——
    猜一個名字很像的頻道，結果是把警告往錯的地方送。

    比對本身在 `settings_nl.pick()`（那裡測得到），這裡只負責提供
    「這個伺服器有哪些頻道／身分組」。
    """

    def __init__(self, guild: discord.Guild) -> None:
        self.guild = guild

    def channel(self, raw: str) -> tuple[int | None, str]:
        return settings_nl.pick(raw, list(self.guild.text_channels), "#")

    def role(self, raw: str) -> tuple[int | None, str]:
        pool = [r for r in self.guild.roles if not r.is_default()]
        return settings_nl.pick(raw, pool, "@&")


def _changes_embed(changes: list, author: discord.abc.User) -> discord.Embed:
    embed = discord.Embed(
        title="⚙️ 這樣改可以嗎？",
        description="按下確認之前**還沒有改到任何東西**。",
        color=0xFFB7C5)
    warns = []
    for c in changes:
        embed.add_field(
            name=c.knob.label,
            value=f"`{c.before}` → **{c.after}**"
                  + (f"\n-# {c.knob.note}" if c.knob.note else ""),
            inline=False)
        if c.knob.warn and c.knob.warn not in warns:
            warns.append(c.knob.warn)
    for w in warns:
        embed.add_field(name="\u200b", value=w, inline=False)
    embed.set_footer(text=f"{author.display_name} 要改的｜"
                          f"{config.SETTINGS_NL_CONFIRM_TTL // 60} 分鐘內有效")
    return embed


class SettingsConfirmView(discord.ui.View):
    """改設定之前的那一道確認。

    **刻意不做成「講了就改」。** 設定影響的是整個伺服器裡的每一個人，
    一句聽岔的話（「把表情關掉」到底是哪一個表情開關）不該直接生效。
    多按一下的成本，比改錯了要查半天低得多。

    不做持久化：重啟之後這張卡就按不動了，再講一次就好 ——
    留一張能改設定的卡在頻道裡過夜，不值得。
    """

    def __init__(self, changes: list, guild_id: int, author_id: int) -> None:
        super().__init__(timeout=config.SETTINGS_NL_CONFIRM_TTL)
        self.changes = changes
        self.guild_id = guild_id
        self.author_id = author_id
        self.msg: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "這是別人要改的設定喔 🌸", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.msg is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.msg.edit(
                    content="-# 太久沒回應，這次就不改了。要改的話再跟我說一次 🌸",
                    view=self)

    @discord.ui.button(label="✅ 確認", style=discord.ButtonStyle.success)
    async def confirm(self, _b: discord.ui.Button,
                      interaction: discord.Interaction) -> None:
        done = []
        for c in self.changes:
            try:
                settings_nl.apply(c, self.guild_id, interaction.user.id)
                done.append(c)
            except Exception as e:  # noqa: BLE001
                logger.warning("🗣️ 寫入設定 %s 失敗：%s", c.knob.key, e)
        for item in self.children:
            item.disabled = True
        self.stop()

        lines = [f"・**{c.knob.label}**：{c.before} → **{c.after}**" for c in done]
        embed = discord.Embed(
            title="✅ 改好了",
            description="\n".join(lines) or "一個都沒改成功 🥲",
            color=0x00CC66)
        if any(c.knob.scope == "global" for c in done):
            embed.set_footer(text="其中有全域設定，會影響奈奈待的每一個伺服器")
        await interaction.response.edit_message(content=None, embed=embed, view=self)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, _b: discord.ui.Button,
                     interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()
        await interaction.response.edit_message(
            content="好，那就先不改 🌸", embed=None, view=self)


async def handle_settings_talk(message: discord.Message, text: str) -> bool:
    """管理員用講的改設定。真的接手了就回 True（這則不再走一般聊天）。

    權限**在呼叫模型之前**就檢查完 —— 誰改得動設定不是模型判斷的事。
    非管理員一律回 False，由呼叫端決定要不要提一句。
    """
    if not config.SETTINGS_NL_ENABLED or message.guild is None:
        return False
    if not settings_nl.looks_like(text):
        return False
    perms = getattr(message.author, "guild_permissions", None)
    if not (perms and perms.administrator):
        return False

    try:
        async with message.channel.typing():
            intent = await settings_nl.read(text, message.guild.id)
    except Exception as e:  # noqa: BLE001
        logger.warning("🗣️ 判斷設定意圖失敗（當成一般聊天）：%s", e)
        return False

    if intent.ask:
        await message.reply(f"🗣️ {intent.ask}", mention_author=False)
        return True
    if not intent.changes:
        return False          # 只是在問、或根本不是在調設定 → 照常聊天

    changes = settings_nl.plan(intent, message.guild.id, _GuildLookup(message.guild))
    good = [c for c in changes if c.ok]
    bad = [c for c in changes if not c.ok]

    if not good:
        why = "\n".join(f"・**{c.knob.label}**：{c.error}" for c in bad)
        await message.reply(
            f"這個我沒辦法照做 🥲\n{why}\n"
            f"-# 也可以用 `/settings` 慢慢挑", mention_author=False)
        return True

    view = SettingsConfirmView(good, message.guild.id, message.author.id)
    extra = ""
    if bad:
        extra = "\n-# 另外這幾個沒處理：" + "、".join(
            f"{c.knob.label}（{c.error}）" for c in bad)
    view.msg = await message.reply(content=extra or None,
                                   embed=_changes_embed(good, message.author),
                                   view=view, mention_author=False)
    logger.info("🗣️ %s 想改 %s │ %s", message.author.display_name,
                "、".join(c.knob.key for c in good), message.guild.name)
    return True


settings_group = bot.create_group("settings", "奈奈機器人設定 ⚙️")


@settings_group.command(name="ticket_channel", description="設定客服單的管理員頻道 🎫")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="處置結果與待決定的單會貼到這裡")
async def settings_ticket_channel(ctx: discord.ApplicationContext,
                                  channel: discord.TextChannel):
    gconf.set(ctx.guild_id, "TICKET_STAFF_CHANNEL_ID", channel.id, by=ctx.author.id)
    logger.info("⚙️ 客服單管理頻道已更新: #%s (%d) │ 設定者: %s",
                channel.name, channel.id, ctx.author.display_name)

    embed = discord.Embed(
        title="⚙️ 設定已更新",
        description=f"客服單的管理員頻道設定為 {channel.mention}",
        color=0x00CC66,
    )
    embed.add_field(
        name="📋 這個頻道會收到什麼",
        value="• 奈奈刪掉訊息之後的通知（附「↩ 還原」按鈕）\n"
              "• 她判斷過但**沒有權限自己動手**的單（附「🗑️ 我來刪」）\n"
              "• 需要人介入調解的單",
        inline=False,
    )
    embed.set_footer(text=f"設定者: {ctx.author.display_name}")
    await ctx.respond(embed=embed, ephemeral=True)


@settings_group.command(name="ticket_protect",
                        description="把這個頻道設成客服單不能自動刪訊息的保護頻道 🛡️")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="公告、規則這類頻道")
@discord.option("開關", description="加入或移除", choices=["加入", "移除"], default="加入")
async def settings_ticket_protect(ctx: discord.ApplicationContext,
                                  channel: discord.TextChannel, 開關: str = "加入"):
    current = list(gconf.get(ctx.guild_id, "TICKET_PROTECTED_CHANNELS") or ())

    if 開關 == "加入":
        if channel.id in current:
            await ctx.respond(f"{channel.mention} 本來就在保護名單裡了。", ephemeral=True)
            return
        current.append(channel.id)
        msg = f"{channel.mention} 加入保護名單，奈奈不會自動刪這裡的訊息。"
    else:
        if channel.id not in current:
            await ctx.respond(f"{channel.mention} 不在保護名單裡。", ephemeral=True)
            return
        current.remove(channel.id)
        msg = f"{channel.mention} 已移出保護名單。"

    gconf.set(ctx.guild_id, "TICKET_PROTECTED_CHANNELS", current, by=ctx.author.id)
    logger.info("⚙️ 客服單保護頻道：%s #%s │ 目前 %s",
                開關, channel.name, current)

    listed = "、".join(f"<#{c}>" for c in current) or "（沒有）"
    await ctx.respond(f"{msg}\n-# 目前的保護名單：{listed}", ephemeral=True)


@settings_group.command(name="ticket_delete",
                        description="要不要讓奈奈自己刪違規訊息 🗑️")
@discord.default_permissions(administrator=True)
@discord.option("開關", description="關掉的話她一樣會判斷，但一律交給管理員按",
                choices=["開", "關"])
async def settings_ticket_delete(ctx: discord.ApplicationContext, 開關: str):
    gconf.set(ctx.guild_id, "TICKET_AI_CAN_DELETE", 開關 == "開", by=ctx.author.id)
    logger.info("⚙️ 奈奈可否自己刪訊息：%s │ %s │ 設定者: %s",
                開關, ctx.guild.name if ctx.guild else "?", ctx.author.display_name)

    if 開關 == "開":
        text = (f"奈奈可以自己刪違規訊息了（信心要達 "
                f"{config.TICKET_DELETE_MIN_CONFIDENCE:.0%} 以上）。\n"
                "-# 管理員／版主的訊息、受保護頻道、超過 "
                f"{config.TICKET_DELETE_MAX_AGE_HOURS} 小時的訊息她一律不碰，"
                "刪掉的都留有備份可以還原。")
    else:
        text = "關掉了。她一樣會判斷，但所有處置都改成貼到管理頻道等人按。"

    await ctx.respond(text, ephemeral=True)


@settings_group.command(name="ticket_thread",
                        description="客服單要不要開私密討論串 🧵")
@discord.default_permissions(administrator=True)
@discord.option("模式", description="needed=需要時才開／always=每張都開／off=都不開",
                choices=["needed", "always", "off"])
async def settings_ticket_thread(ctx: discord.ApplicationContext, 模式: str):
    gconf.set(ctx.guild_id, "TICKET_THREAD_MODE", 模式, by=ctx.author.id)
    logger.info("⚙️ 客服單討論串模式：%s │ 設定者: %s", 模式, ctx.author.display_name)

    text = {
        "needed": "需要繼續談的時候才開（刪了訊息、要轉管理員、被擋下來）。\n"
                  "-# 一句話回完的問題不會開，免得頻道列表積一堆沒人再回的串。",
        "always": "每一張單都會開一個私密討論串。",
        "off": "都不開，全部用只有本人看得到的回覆。",
    }[模式]
    await ctx.respond(f"設定好了：**{模式}**\n{text}", ephemeral=True)


@settings_group.command(name="ticket_timeout",
                        description="要不要讓奈奈禁言洗版的人 🔇")
@discord.default_permissions(administrator=True)
@discord.option("開關", description="預設是關的 —— 禁言比刪訊息重得多",
                choices=["開", "關"])
async def settings_ticket_timeout(ctx: discord.ApplicationContext, 開關: str):
    gconf.set(ctx.guild_id, "TICKET_AI_CAN_TIMEOUT", 開關 == "開", by=ctx.author.id)
    logger.info("⚙️ 奈奈可否禁言：%s │ %s │ 設定者: %s",
                開關, ctx.guild.name if ctx.guild else "?", ctx.author.display_name)

    if 開關 == "開":
        text = (f"打開了。她只會在對方**正在洗版或連續攻擊**時用，"
                f"最長 {config.TICKET_TIMEOUT_MAX_MINUTES} 分鐘。\n"
                "-# 管理員／身分組比她高的人她碰不到；每次禁言都會通知你們，"
                "附「🔊 解除禁言」。")
    else:
        text = "關掉了。她最多只會刪訊息，禁言一律交給管理員決定。"
    await ctx.respond(text, ephemeral=True)


@settings_group.command(name="ticket_unban", description="解除某個人的開單限制 🎫")
@discord.default_permissions(manage_messages=True)
@discord.option("user", type=discord.Member, description="要解除限制的人")
async def settings_ticket_unban(ctx: discord.ApplicationContext,
                                user: discord.Member):
    perms = getattr(ctx.author, "guild_permissions", None)
    if not (perms and (perms.manage_messages or perms.manage_guild)):
        await ctx.respond("這個要有「管理訊息」權限才能用。", ephemeral=True)
        return

    n, until = tickets.strikes_of(user.id)
    if not n and not until:
        await ctx.respond(f"{user.mention} 沒有被限制。", ephemeral=True)
        return

    tickets.clear_strikes(user.id)
    logger.info("🎫 解除開單限制 │ %s（%d）│ 由 %s",
                user.display_name, user.id, ctx.author.display_name)
    await ctx.respond(f"已經解除 {user.mention} 的開單限制（原本累計 {n} 次）。",
                      ephemeral=True)


@settings_group.command(name="ticket_status", description="看客服單目前的設定 🎫")
@discord.default_permissions(administrator=True)
async def settings_ticket_status(ctx: discord.ApplicationContext):
    g = ctx.guild_id
    own_staff = gconf.get(g, "TICKET_STAFF_CHANNEL_ID")
    staff = own_staff or gconf.get(g, "ALERT_CHANNEL_ID")
    embed = discord.Embed(title=f"🎫 客服單設定｜{ctx.guild.name if ctx.guild else ''}",
                          color=0x5865F2)
    embed.add_field(name="功能",
                    value="開啟" if gconf.get(g, "TICKET_ENABLED") else "關閉", inline=True)
    embed.add_field(
        name="管理頻道",
        value=(f"<#{staff}>" + ("（借用警告頻道）" if not own_staff else ""))
              if staff else "⚠️ 沒設定",
        inline=True)
    embed.add_field(name="可自己刪訊息",
                    value="是" if gconf.get(g, "TICKET_AI_CAN_DELETE") else "否（一律人工）",
                    inline=True)
    embed.add_field(name="信心門檻",
                    value=f"{config.TICKET_DELETE_MIN_CONFIDENCE:.0%}", inline=True)
    embed.add_field(name="訊息年齡上限",
                    value=f"{config.TICKET_DELETE_MAX_AGE_HOURS} 小時", inline=True)
    embed.add_field(name="刪除上限",
                    value=f"每單 {config.TICKET_MAX_DELETES_PER_TICKET}／"
                          f"每小時 {config.TICKET_MAX_DELETES_PER_HOUR}",
                    inline=True)
    embed.add_field(name="可禁言",
                    value=("是（上限 "
                           f"{config.TICKET_TIMEOUT_MAX_MINUTES} 分）"
                           if gconf.get(g, "TICKET_AI_CAN_TIMEOUT") else "否（預設關閉）"),
                    inline=True)
    embed.add_field(name="垃圾單處置",
                    value=f"累計 {config.TICKET_STRIKE_BAN_AT} 次 → 停權 "
                          f"{config.TICKET_BAN_HOURS} 小時",
                    inline=True)
    embed.add_field(name="私密討論串",
                    value={"needed": "需要時才開", "always": "每張都開",
                           "off": "不開"}.get(gconf.get(g, "TICKET_THREAD_MODE"),
                                              gconf.get(g, "TICKET_THREAD_MODE")),
                    inline=True)
    embed.add_field(
        name="保護頻道（不自動刪）",
        value="、".join(f"<#{c}>" for c in (gconf.get(g, "TICKET_PROTECTED_CHANNELS") or ()))
              or "（沒有）",
        inline=False)
    await ctx.respond(embed=embed, ephemeral=True)


@settings_group.command(name="rule_guard", description="版規守門（自傷相關貼文）🛡️")
@discord.default_permissions(administrator=True)
@discord.option("開關", description="關掉的話她只會判斷危險訊息，不會動任何貼文",
                choices=["開", "關"])
async def settings_rule_guard(ctx: discord.ApplicationContext, 開關: str):
    on = 開關 == "開"
    gconf.set(ctx.guild_id, "RULE_GUARD_ENABLED", on, by=ctx.author.id)
    logger.info("🛡️ 版規守門：%s │ %s │ %s", 開關,
                ctx.guild.name if ctx.guild else "?", ctx.author.display_name)

    embed = discord.Embed(
        title="🛡️ 版規守門" + ("已開啟" if on else "已關閉"),
        description=("談自己的痛苦不會被動；把自傷變成邀請、教學或炫耀的才會。"
                     if on else "她不會再自己移除任何貼文。"),
        color=0x00CC66 if on else 0x99AAB5)
    if on:
        embed.add_field(
            name="她會怎麼做",
            value=f"• **明確違規**（信心 ≥ "
                  f"{config.RULE_GUARD_MIN_CONFIDENCE:.0%}）→ 移除、"
                  f"在頻道留一句、私訊他怎麼改寫就能重發\n"
                  f"• **說不準** → **不刪**，到管理頻道開投票"
                  f"（{config.RULE_GUARD_VOTES_NEEDED} 票成案，"
                  f"{config.RULE_GUARD_VOTE_HOURS} 小時沒人投就保留）\n"
                  f"• 只是在求助 → 完全不動",
            inline=False)
        embed.add_field(
            name="弄錯了怎麼辦",
            value="他可以按「↩ 我覺得弄錯了」說明原因 → 管理員按放回去，"
                  "**連圖片一起重貼**，而且我會學起來不再擋類似的寫法。",
            inline=False)
        embed.add_field(
            name="紅線",
            value=f"管理員的貼文不自動刪 · 受保護頻道不動 · "
                  f"同一個人一小時最多 {config.RULE_GUARD_MAX_PER_HOUR} 則 · "
                  f"刪之前一定先備份（含圖片本體）",
            inline=False)
        embed.add_field(name="版規內容",
                        value="用 `/prompt edit 項目:版規` 改成你社群的規則。",
                        inline=False)
    await ctx.respond(embed=embed, ephemeral=True)


@settings_group.command(name="rule_channel", description="版規投票要貼到哪 🛡️")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel,
                description="說不準的貼文會在這裡開投票")
async def settings_rule_channel(ctx: discord.ApplicationContext,
                                channel: discord.TextChannel):
    gconf.set(ctx.guild_id, "RULE_VOTE_CHANNEL_ID", channel.id, by=ctx.author.id)
    await ctx.respond(
        f"🛡️ 版規的投票與通知會貼到 {channel.mention}。\n"
        f"-# 明確違規的移除通知也會貼在這裡（附「↩ 放回去」）。",
        ephemeral=True)


@settings_group.command(name="speak_up", description="她什麼時候會自己開口（加入話題／自動科普）🎈")
@discord.default_permissions(administrator=True)
@discord.option("項目", description="要調哪一個",
                choices=["加入話題", "自動科普", "兩個都"])
@discord.option("開關", description="開或關", choices=["開", "關"])
async def settings_speak_up(ctx: discord.ApplicationContext, 項目: str, 開關: str):
    """「沒人叫她，她自己講話」的兩個開關。

    合成一個指令是因為 Discord 一個指令群組最多 25 個子指令 ——
    而這兩件事本來就是同一類：她什麼時候可以自己開口。
    """
    on = 開關 == "開"
    keys = {"加入話題": ["CHIME_ENABLED"], "自動科普": ["EXPLAIN_ENABLED"],
            "兩個都": ["CHIME_ENABLED", "EXPLAIN_ENABLED"]}[項目]
    for k in keys:
        gconf.set(ctx.guild_id, k, on, by=ctx.author.id)
    logger.info("🎈 %s：%s │ %s │ 設定者 %s", 項目, 開關,
                ctx.guild.name if ctx.guild else "?", ctx.author.display_name)

    embed = discord.Embed(
        title=f"{'🎈' if 項目 != '自動科普' else '🔍'} {項目}"
              + ("已開啟" if on else "已關閉"),
        color=0x00CC66 if on else 0x99AAB5,
        description=("**被叫到時一樣會回**，有人需要關心時也照常 —— "
                     "這裡只調「沒人叫她、她自己開口」的部分。"))

    if "CHIME_ENABLED" in keys:
        embed.add_field(
            name="🎈 加入話題" + ("：開" if on else "：關"),
            value=("大家在慶生、恭喜人、過節、在鬧的時候跟著說一句。\n"
                   f"同頻道 {config.CHIME_CHANNEL_COOLDOWN_S // 60} 分鐘最多一次、"
                   f"一天 {config.CHIME_MAX_PER_DAY} 次。\n"
                   "**抱怨、吵架、壞消息、政治一律不參與。**"
                   if on else "她不會再自己加入話題。"),
            inline=False)
    if "EXPLAIN_ENABLED" in keys:
        embed.add_field(
            name="🔍 自動科普" + ("：開" if on else "：關"),
            value=("有人問問題、或提到一個可以講清楚的知識點時，她自己補一段。\n"
                   f"同頻道 {config.EXPLAIN_CHANNEL_COOLDOWN_S // 60} 分鐘最多一次、"
                   f"一天 {config.EXPLAIN_MAX_PER_DAY} 次，{config.EXPLAIN_MAX_CHARS} 字以內。\n"
                   "**沒把握的題目會先上網查過再講**；前面有人答過了就不插嘴。\n"
                   "用藥、劑量、診斷、法律、投資、政治**不碰**。"
                   if on else "她不會再自己補充說明。"),
            inline=False)
    if on:
        embed.set_footer(text="不會多花模型：這兩個判斷都跟情緒偵測同一次完成")
    await ctx.respond(embed=embed, ephemeral=True)


@settings_group.command(name="checkin", description="這個伺服器要不要讓奈奈主動關心 💛")
@discord.default_permissions(administrator=True)
@discord.option("開關", description="關掉之後她不會再自己跑來找人", choices=["開", "關"])
async def settings_checkin(ctx: discord.ApplicationContext, 開關: str):
    on = 開關 == "開"
    gconf.set(ctx.guild_id, "AUTO_CHECKIN_ENABLED", on, by=ctx.author.id)
    logger.info("💛 主動關心：%s │ %s │ 設定者 %s", 開關,
                ctx.guild.name if ctx.guild else "?", ctx.author.display_name)

    embed = discord.Embed(
        title="💛 主動關心" + ("已開啟" if on else "已關閉"),
        description=("她會在偵測到有人心情不好之後，挑對方平常在線的時段"
                     "回頭關心一次。" if on else
                     "她不會再自己跑來找人了。**別人傳訊息給她時她一樣會回**，"
                     "只是不會主動開話題。"),
        color=0x00CC66 if on else 0x99AAB5)
    if on:
        embed.add_field(
            name="她本來就不會亂送",
            value=f"• 同一個人 {config.AUTO_CHECKIN_MIN_GAP_DAYS} 天內只會一次\n"
                  f"• 他正在線上聊天就跳過（那時候主動關心是打擾）\n"
                  f"• 每個人都可以自己說「不要主動找我」把自己關掉",
            inline=False)
    embed.set_footer(text="這是這個伺服器的設定，不影響其他伺服器")
    await ctx.respond(embed=embed, ephemeral=True)


checkin_group = bot.create_group("checkin", "奈奈要不要主動來找你 💛")


@checkin_group.command(name="off", description="以後不要主動來找我 🚫")
async def checkin_off(ctx: discord.ApplicationContext):
    """關掉**自己**的主動關心。

    跟跟她說「不要主動找我」是同一件事（見 agent._tool_checkin_off）——
    只是有些人不知道可以用講的，或者不想在對話裡開這個話題。
    """
    items = [r for r in await reminders.list_for(ctx.author.id)
             if r.kind in ("checkin", "auto_checkin")]
    for r in items:
        await reminders.cancel(ctx.author.id, r.id)
    await reminders.set_auto_checkin(ctx.author.id, False)
    logger.info("💛 關閉主動關心（指令）│ user=%d │ 取消 %d 個",
                ctx.author.id, len(items))

    await ctx.respond(
        "好，我以後不會主動來找你了 🌸"
        + (f"\n-# 順便取消了已經排好的 {len(items)} 個關心。" if items else "")
        + "\n-# 你想聊的時候我隨時都在，`/checkin on` 可以再打開。",
        ephemeral=True)


@checkin_group.command(name="on", description="可以偶爾主動來找我 💛")
async def checkin_on(ctx: discord.ApplicationContext):
    await reminders.set_auto_checkin(ctx.author.id, True)
    logger.info("💛 開啟主動關心（指令）│ user=%d", ctx.author.id)
    await ctx.respond(
        "好 💛 之後如果看到你心情不好，我會挑你方便的時間回頭問一下。\n"
        f"-# 最多 {config.AUTO_CHECKIN_MIN_GAP_DAYS} 天一次，"
        "你正在聊天的時候我不會插話。",
        ephemeral=True)


@checkin_group.command(name="status", description="看看目前的狀態 💛")
async def checkin_status_cmd(ctx: discord.ApplicationContext):
    enabled, last_pro, _seen = await reminders.get_prefs(ctx.author.id)
    server_on = gconf.get(ctx.guild_id, "AUTO_CHECKIN_ENABLED")
    pending = [r for r in await reminders.list_for(ctx.author.id)
               if r.kind in ("checkin", "auto_checkin")]

    lines = [f"**你的設定**：{'✅ 開著' if enabled else '🚫 關掉了'}"]
    if ctx.guild is not None:
        lines.append(f"**這個伺服器**：{'✅ 開著' if server_on else '🚫 管理員關掉了'}")
    lines.append(f"**待送的關心**：{len(pending)} 個")
    if last_pro:
        lines.append(f"**上次主動找你**：{last_pro:%Y-%m-%d %H:%M}")
    await ctx.respond(
        "\n".join(lines) + "\n-# `/checkin off` 關掉、`/checkin on` 打開。"
        "詳細的（活躍時段之類）可以用 `/checkin_status`。",
        ephemeral=True)


@settings_group.command(name="alert_channel", description="設定危險訊息警告頻道 🚨")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="選擇要接收危險訊息警告的頻道")
async def settings_alert_channel(
    ctx: discord.ApplicationContext,
    channel: discord.TextChannel,
):
    """設定危險訊息警告頻道（僅管理員）"""
    gconf.set(ctx.guild_id, "ALERT_CHANNEL_ID", channel.id, by=ctx.author.id)
    logger.info("⚙️ 警告頻道已更新: #%s (%d) │ 設定者: %s", channel.name, channel.id, ctx.author.display_name)

    embed = discord.Embed(
        title="⚙️ 設定已更新",
        description=f"危險訊息警告頻道已設定為 {channel.mention}",
        color=0x00CC66,
    )
    embed.add_field(
        name="📋 效果",
        value="當偵測到包含自傷或危險訊號的訊息時，\n警告將自動發送到此頻道。",
        inline=False,
    )
    embed.set_footer(text=f"設定者: {ctx.author.display_name}")
    await ctx.respond(embed=embed, ephemeral=True)


@settings_group.command(name="disable_alert", description="停用危險訊息警告 ⚠️")
@discord.default_permissions(administrator=True)
async def settings_disable_alert(ctx: discord.ApplicationContext):
    """停用危險訊息警告（僅管理員）"""
    gconf.set(ctx.guild_id, "ALERT_CHANNEL_ID", None, by=ctx.author.id)
    logger.info("⚙️ 警告頻道已停用 │ 設定者: %s", ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 警告已停用",
            description="危險訊息警告功能已停用。\n使用 `/settings alert_channel` 重新啟用。",
            color=0xFF8C00,
        ),
        ephemeral=True,
    )


@settings_group.command(name="view", description="查看目前的設定 📋")
@discord.default_permissions(administrator=True)
async def settings_view(ctx: discord.ApplicationContext):
    """查看目前的機器人設定（僅管理員）"""
    g = ctx.guild_id
    _alert_id = gconf.get(g, "ALERT_CHANNEL_ID")
    alert_ch = bot.get_channel(_alert_id) if _alert_id else None
    alert_text = alert_ch.mention if alert_ch else "❌ 未設定"

    embed = discord.Embed(
        title=f"⚙️ {config.BOT_NAME} 在「{ctx.guild.name if ctx.guild else '這裡'}」的設定",
        description="這些設定**只影響這個伺服器**；標了 ✏️ 的是你們自己改過的。",
        color=0xFFB7C5,
    )
    embed.add_field(name="🚨 警告頻道", value=alert_text, inline=True)
    embed.add_field(name="⏱️ 冷卻時間", value=f"{config.COOLDOWN_SECONDS} 秒", inline=True)
    embed.add_field(name="🔑 觸發關鍵字", value=", ".join(config.TRIGGER_KEYWORDS), inline=True)
    embed.add_field(name="🤖 文字模型", value=f"`{config.LM_STUDIO_MODEL}`", inline=True)
    embed.add_field(name="🎙️ 語音 AI", value=f"`{config.VOICE_SERVER_URL}`", inline=True)
    embed.add_field(name="🎚️ 情緒門檻", value=f"強度 >= {getattr(config, 'EMOTION_THRESHOLD', 2)}", inline=True)

    # 審核設定
    _rv, _rm, _ad = (gconf.get(g, "REVIEW_CHANNEL_ID"),
                     gconf.get(g, "REVIEW_REMOVE_ROLE_ID"),
                     gconf.get(g, "REVIEW_ADD_ROLE_ID"))
    review_ch = bot.get_channel(_rv) if _rv else None
    review_ch_text = review_ch.mention if review_ch else "❌ 未設定"
    remove_role = ctx.guild.get_role(_rm) if _rm and ctx.guild else None
    add_role = ctx.guild.get_role(_ad) if _ad and ctx.guild else None

    def _mark(key: str) -> str:
        return " ✏️" if gconf.is_set(g, key) else ""

    embed.add_field(
        name="📋 入群審核",
        value=(
            f"• 審核頻道: {review_ch_text}{_mark('REVIEW_CHANNEL_ID')}\n"
            f"• 移除角色: {remove_role.mention if remove_role else '❌ 未設定'}"
            f"{_mark('REVIEW_REMOVE_ROLE_ID')}\n"
            f"• 加上角色: {add_role.mention if add_role else '❌ 未設定'}"
            f"{_mark('REVIEW_ADD_ROLE_ID')}\n"
            f"• 審核規則: {'✏️ 自訂' if gconf.is_set(g, 'REVIEW_RULES') else '預設'}"
            f"（`/prompt show 入群審核規則` 看內容）\n"
            f"• 表單欄位: {'、'.join(gconf.form_fields(g))}"
            f"{_mark('REVIEW_FORM_FIELDS')}"
        ),
        inline=False,
    )
    embed.add_field(
        name="🌸 角色設定",
        value=("✏️ 這個伺服器有自己的角色設定"
               if gconf.is_set(g, "PERSONA_PROMPT") else "預設的奈奈")
              + "（`/prompt show 角色設定` 看內容）",
        inline=False,
    )

    _fc = gconf.get(g, "FOCUS_REVIEW_CHANNEL_ID")
    focus_ch = bot.get_channel(_fc) if _fc else None
    embed.add_field(
        name="🔎 重點關注審核",
        value=(
            f"• 審核頻道: {focus_ch.mention if focus_ch else '❌ 未設定'}\n"
            f"• 審核模式: {'🤖 AI' if gconf.get(g, 'FOCUS_REVIEW_MODE') == 'ai' else '👤 人工'}\n"
            f"• 關注人數: {len(config.FOCUS_WATCHED_USERS)}\n"
            f"• 待審訊息: {focus_review.pending_count()}"
        ),
        inline=False,
    )
    
    # 聊天與回覆設定
    _fx = gconf.get(g, "FIXED_REPLY_CHANNEL_ID")
    fixed_ch = bot.get_channel(_fx) if _fx else None
    embed.add_field(
        name="💬 聊天與偏好",
        value=(
            f"• 專屬回覆頻道: {fixed_ch.mention if fixed_ch else '❌ 未設定'}\n"
            f"• @提及時回覆: {'✅ 啟用' if getattr(config, 'REPLY_ON_MENTION', True) else '❌ 停用'}\n"
            f"• 關鍵字時回覆: {'✅ 啟用' if getattr(config, 'REPLY_ON_KEYWORD', True) else '❌ 停用'}\n"
            f"• 自動情緒安慰: {'✅ 啟用' if getattr(config, 'EMOTION_AUTO_REPLY', True) else '❌ 僅警告'}\n"
            f"• 主動按表情: "
            f"{'✅ 啟用（AI 判斷該不該按）' if getattr(config, 'REACTION_ENABLED', True) else '❌ 停用'}"
            + (
                f"，節流 {int(getattr(config, 'REACTION_PROBABILITY', 1.0) * 100)}%"
                if getattr(config, "REACTION_PROBABILITY", 1.0) < 1.0 else ""
            )
            + "\n"
            f"• 跟著別人按: "
            f"{'✅ 啟用' if getattr(config, 'REACTION_FOLLOW_ENABLED', True) else '❌ 停用'}\n"
            f"• 看得到被回覆的訊息: "
            f"{'✅ 啟用' if getattr(config, 'REPLY_CONTEXT_ENABLED', True) else '❌ 停用'}"
            f"\n• 偶爾加入話題: "
            f"{'✅ 啟用' if gconf.get(g, 'CHIME_ENABLED') else '❌ 停用'}"
            f"{_mark('CHIME_ENABLED')}"
            f"\n• 自動科普: "
            f"{'✅ 啟用' if gconf.get(g, 'EXPLAIN_ENABLED') else '❌ 停用'}"
            f"{_mark('EXPLAIN_ENABLED')}"
        ),
        inline=False,
    )

    _dg = gconf.get(g, "DIGEST_CHANNEL_ID")
    embed.add_field(
        name="📰 每日匯報",
        value=(
            f"• 狀態: {'✅ 開啟' if digest.enabled(g) else '❌ 關閉'}"
            f"{_mark('DIGEST_ENABLED')}\n"
            f"• 貼到: {f'<#{_dg}>' if _dg else '❌ 未設定'}{_mark('DIGEST_CHANNEL_ID')}\n"
            f"• 時間: 每天 {gconf.get(g, 'DIGEST_TIME')}{_mark('DIGEST_TIME')}"
            f"｜週報 {digest.weekday_name(gconf.get(g, 'DIGEST_WEEKLY_DAY'))}"
            f"{_mark('DIGEST_WEEKLY_DAY')}\n"
            f"-# 只讀公開頻道；難過、爭執、私事不會寫進去"
        ),
        inline=False,
    )

    if config.MONITORED_CHANNELS:
        channels = [f"<#{c}>" for c in config.MONITORED_CHANNELS]
        embed.add_field(name="📡 監聽頻道", value=", ".join(channels), inline=False)
    else:
        embed.add_field(name="📡 監聽頻道", value="全部頻道", inline=True)

    await ctx.respond(embed=embed, ephemeral=True)


# ── 審核設定 ───────────────────────────────────────────


@settings_group.command(name="review_channel", description="設定新成員審核頻道 📋")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="選擇審核表單的頻道")
async def settings_review_channel(
    ctx: discord.ApplicationContext,
    channel: discord.TextChannel,
):
    """設定新成員審核頻道（僅管理員）"""
    gconf.set(ctx.guild_id, "REVIEW_CHANNEL_ID", channel.id, by=ctx.author.id)
    logger.info("⚙️ 審核頻道已更新: #%s (%d) │ 設定者: %s", channel.name, channel.id, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 審核頻道已設定",
            description=f"新成員表單將在 {channel.mention} 自動審核",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="review_remove_role", description="設定審核通過後要移除的角色 🏷️")
@discord.default_permissions(administrator=True)
@discord.option("role", type=discord.Role, description="審核通過後要移除的角色")
async def settings_review_remove_role(
    ctx: discord.ApplicationContext,
    role: discord.Role,
):
    """設定審核通過後要移除的角色（僅管理員）"""
    gconf.set(ctx.guild_id, "REVIEW_REMOVE_ROLE_ID", role.id, by=ctx.author.id)
    logger.info("⚙️ 審核移除角色: %s (%d) │ 設定者: %s", role.name, role.id, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 移除角色已設定",
            description=f"審核通過後將移除 {role.mention}",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="review_add_role", description="設定審核通過後要加上的角色 🏷️")
@discord.default_permissions(administrator=True)
@discord.option("role", type=discord.Role, description="審核通過後要加上的角色")
async def settings_review_add_role(
    ctx: discord.ApplicationContext,
    role: discord.Role,
):
    """設定審核通過後要加上的角色（僅管理員）"""
    gconf.set(ctx.guild_id, "REVIEW_ADD_ROLE_ID", role.id, by=ctx.author.id)
    logger.info("⚙️ 審核加上角色: %s (%d) │ 設定者: %s", role.name, role.id, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 加上角色已設定",
            description=f"審核通過後將加上 {role.mention}",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


# ── 進階對話與情緒設定 ────────────────────────────────────


@settings_group.command(name="fixed_channel", description="設定專屬對話頻道（任何發言強制作答）💬")
@discord.default_permissions(administrator=True)
@discord.option("channel", type=discord.TextChannel, description="選擇要作為專屬聊天的頻道（留空則移除）", required=False)
async def settings_fixed_channel(
    ctx: discord.ApplicationContext,
    channel: discord.TextChannel = None,
):
    """設定專屬對話頻道（僅管理員）"""
    gconf.set(ctx.guild_id, "FIXED_REPLY_CHANNEL_ID",
              channel.id if channel else None, by=ctx.author.id)
    logger.info("⚙️ 專屬回覆頻道已更新: %s │ 設定者: %s", channel.name if channel else "無", ctx.author.display_name)

    desc = f"未來在 {channel.mention} 裡的任何發言，都會直接觸發奈奈回覆！" if channel else "已取消專屬對話頻道設定。"
    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 專屬對話頻道設定",
            description=desc,
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="reply_on_mention", description="設定是否在被提及(@)時自動回覆 🔔")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (是) 或 False (否)")
async def settings_reply_on_mention(
    ctx: discord.ApplicationContext,
    enable: bool,
):
    """設定是否在被提及時回覆（僅管理員）"""
    config.REPLY_ON_MENTION = enable
    config.save_settings()
    logger.info("⚙️ @提及回覆功能: %s │ 設定者: %s", enable, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 提及回覆設定",
            description=f"已{'開啟' if enable else '關閉'}被 @ 提及時的回覆功能。",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="reply_on_keyword", description="設定是否在提到關鍵字(例如:奈奈)時自動回覆 🔔")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (是) 或 False (否)")
async def settings_reply_on_keyword(
    ctx: discord.ApplicationContext,
    enable: bool,
):
    """設定是否在被提及關鍵字時回覆（僅管理員）"""
    config.REPLY_ON_KEYWORD = enable
    config.save_settings()
    logger.info("⚙️ 關鍵字回覆功能: %s │ 設定者: %s", enable, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 關鍵字回覆設定",
            description=f"已{'開啟' if enable else '關閉'}文字內含關鍵字（{', '.join(config.TRIGGER_KEYWORDS)}）時的自動回覆功能。",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="emotion_support", description="設定是否開啟自動情緒安慰功能 💛")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (開啟主動安慰) 或 False (只偵測危險不主動閒聊)")
async def settings_emotion_support(
    ctx: discord.ApplicationContext,
    enable: bool,
):
    """設定主動情緒安慰功能（僅管理員）"""
    config.EMOTION_AUTO_REPLY = enable
    config.save_settings()
    logger.info("⚙️ 情緒主動安慰: %s │ 設定者: %s", enable, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 自動情緒安慰設定",
            description=f"已{'開啟' if enable else '關閉'}自動情緒安慰功能。\n（注意：即使關閉，嚴重危險訊息仍會發送至警告頻道）",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="emotion_threshold", description="設定自動安慰的情緒強度門檻 🎚️")
@discord.default_permissions(administrator=True)
@discord.option("threshold", type=int, choices=[1, 2, 3, 4, 5], description="情緒觸發門檻 (1最敏感~5最嚴重)")
async def settings_emotion_threshold(
    ctx: discord.ApplicationContext,
    threshold: int,
):
    """設定情緒偵測觸發門檻（僅管理員）"""
    config.EMOTION_THRESHOLD = threshold
    config.save_settings()
    logger.info("⚙️ 情緒觸發門檻: %d │ 設定者: %s", threshold, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 情緒觸發門檻設定",
            description=f"已將自動安慰的情緒強度門檻調整為 **{threshold}**\n\n*(1: 微小情緒即可觸發, 5: 僅極度崩潰才觸發)*",
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="reactions", description="設定奈奈要不要自己按表情回應訊息 🌸")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (幫訊息按表情) 或 False (完全不按)")
@discord.option("節流", type=int, required=False,
                description="0~100，預設 100（每則都讓 AI 判斷）。調低=先隨機跳過一些，省算力")
async def settings_reactions(
    ctx: discord.ApplicationContext,
    enable: bool,
    節流: int = None,
):
    """設定自動表情回應（僅管理員）

    節流原本是獨立的 `/settings reaction_rate` —— 併進來是因為 Discord 一個
    指令群組最多 25 個子指令，而這兩個本來就是同一個功能的兩個旋鈕。
    """
    config.REACTION_ENABLED = enable
    if 節流 is not None:
        config.REACTION_PROBABILITY = max(0, min(100, 節流)) / 100
    config.save_settings()
    logger.info("⚙️ 自動表情回應: %s（節流 %d%%）│ 設定者: %s", enable,
                int(config.REACTION_PROBABILITY * 100), ctx.author.display_name)

    passive = int(config.REACTION_PROBABILITY * 100)
    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 自動表情回應設定",
            description=(
                (
                    "已**開啟**自動表情回應。\n\n"
                    "不管有沒有在跟奈奈講話，她都會看過訊息內容再決定要不要按表情：\n"
                    "• **不是每則都按** —— 由 AI 判斷值不值得回應，平淡的日常對話不會按\n"
                    "• 明確的自傷／危險訊息不會按表情（改用文字好好回應）\n"
                    "• 吵架、貼連結、指令、事務性訊息也不會按\n"
                    f"• 同一個人 {config.REACTION_BURST_WINDOW_S} 秒內不會被連按\n"
                    f"• 同一頻道 {config.REACTION_CHANNEL_WINDOW_S} 秒內最多回應 "
                    f"{config.REACTION_CHANNEL_MAX_IN_WINDOW} 則，最近的同類表情也會避開\n"
                    + (
                        f"• 目前另外設了 {passive}% 節流"
                        f"（這個指令的 `節流` 參數可調回 100）\n"
                        if passive < 100 else ""
                    )
                )
                if enable else
                "已**關閉**自動表情回應，奈奈不會再幫訊息按表情。"
            ),
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="browser", description="開關瀏覽器操作功能 🖥️")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (可以幫人操作網站) 或 False (完全關閉)")
@discord.option("admin_only", type=bool,
                description="只有管理員能用（選填，預設維持現狀）", required=False)
async def settings_browser(
    ctx: discord.ApplicationContext,
    enable: bool,
    admin_only: bool = None,
):
    """開關瀏覽器操作（僅管理員）"""
    config.BROWSER_ENABLED = enable
    if admin_only is not None:
        config.BROWSER_ADMIN_ONLY = admin_only
    config.save_settings()
    logger.info("⚙️ 瀏覽器操作: %s（僅管理員=%s）│ 設定者: %s",
                enable, config.BROWSER_ADMIN_ONLY, ctx.author.display_name)

    if not enable:
        await browser.shutdown()

    allow = config.BROWSER_ALLOW_DOMAINS
    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 瀏覽器操作設定",
            description=(
                (
                    "已**開啟**。奈奈可以用 `/browse` 或直接被交代（「幫我掛…」）"
                    "去操作網站，做完傳截圖回來。\n\n"
                    f"• 使用權限：{'🔒 只有管理員' if config.BROWSER_ADMIN_ONLY else '👥 所有人'}\n"
                    f"• 可去的網站：{'、'.join(allow) if allow else '除內網以外都可以'}\n"
                    f"• 一個任務上限 {config.BROWSER_MAX_STEPS} 步 / "
                    f"{config.BROWSER_MAX_SECONDS} 秒，同時最多 "
                    f"{config.BROWSER_MAX_SESSIONS} 個人在用\n"
                    "• **送出／付款／掛號這類按鈕一定先問本人**才會按\n"
                    "• 身分證、生日這種資料只會用本人給的，不會自己編\n"
                    "• 內網網址一律不去；遇到驗證碼或要登入會停下來交還給本人"
                )
                if enable else
                "已**關閉**瀏覽器操作，並收掉所有還開著的瀏覽器。"
            ),
            color=0x00CC66,
        ),
        ephemeral=True,
    )


@settings_group.command(name="reaction_follow", description="設定奈奈要不要跟著別人按表情 🫱")
@discord.default_permissions(administrator=True)
@discord.option("enable", type=bool, description="True (別人按了就跟著按同一個) 或 False (不跟)")
async def settings_reaction_follow(
    ctx: discord.ApplicationContext,
    enable: bool,
):
    """設定要不要跟著別人按表情（僅管理員）"""
    config.REACTION_FOLLOW_ENABLED = enable
    config.save_settings()
    logger.info("⚙️ 跟著按表情: %s │ 設定者: %s", enable, ctx.author.display_name)

    await ctx.respond(
        embed=discord.Embed(
            title="⚙️ 跟著按表情設定",
            description=(
                (
                    "已**開啟**附和。別人在某則訊息上按了表情，奈奈會跟著按同一個：\n"
                    f"• 要 **{config.REACTION_FOLLOW_MIN_COUNT}** 個人按了才跟\n"
                    f"• 同一則訊息最多跟 **{config.REACTION_FOLLOW_MAX_PER_MESSAGE}** 種表情\n"
                    f"• 跟之前會等 {config.REACTION_FOLLOW_DELAY:g} 秒，比較自然\n"
                    "• 提到自傷／想死的訊息不會跟（那種要用文字好好回應）\n"
                    "• 這條不花模型算力，和「主動判斷要不要按」是各自獨立的功能"
                )
                if enable else
                "已**關閉**附和，別人按表情奈奈不會再跟著按。\n"
                "（主動判斷要不要按表情的功能不受影響，用 `/settings reactions` 調）"
            ),
            color=0x00CC66,
        ),
        ephemeral=True,
    )


# ═══════════════════════════════════════════════════════
# 手動審核指令
# ═══════════════════════════════════════════════════════


@bot.slash_command(name="approve", description="手動通過新成員審核 ✅")
@discord.default_permissions(administrator=True)
@discord.option("member", type=discord.Member, description="要通過審核的成員")
@discord.option("reason", type=str, description="通過原因（選填）", required=False)
async def slash_approve(
    ctx: discord.ApplicationContext,
    member: discord.Member,
    reason: str = "管理員手動審核通過",
):
    """手動通過新成員審核（僅管理員）"""
    await ctx.defer(ephemeral=True)

    # 移除追蹤記錄
    review_manager.remove_pending(member.id)

    # 執行角色變更和通過訊息
    await approve_member(member, ctx.channel, reason)

    await ctx.followup.send(
        embed=discord.Embed(
            title="✅ 手動審核完成",
            description=f"已通過 {member.mention} 的審核\n原因: {reason}",
            color=0x00CC66,
        ),
        ephemeral=True,
    )
    logger.info("✅ 手動審核通過 │ %s │ 設定者: %s │ 原因: %s", member.display_name, ctx.author.display_name, reason)


# ═══════════════════════════════════════════════════════


async def _flash_speaking(vc, times: int = 2) -> None:
    """加入語音後閃 speaking 燈幾下，當「已就緒」提示。"""
    try:
        from discord.enums import SpeakingState
        for _ in range(times):
            await vc.ws.speak(SpeakingState.voice)
            await asyncio.sleep(0.15)
            await vc.ws.speak(SpeakingState.none)
            await asyncio.sleep(0.13)
    except Exception as e:  # noqa: BLE001
        logger.debug("閃燈失敗（忽略）：%s", e)


def _vc_for_user(user_id: int):
    """找出「這個人在、奈奈也在」的那個語音頻道。"""
    for vc in bot.voice_clients:
        ch = getattr(vc, "channel", None)
        if ch and any(m.id == user_id for m in getattr(ch, "members", [])):
            return vc
    return None


def browser_sound_on(vc) -> bool:
    return isinstance(getattr(vc, "source", None), MixedAudioSource)


async def set_browser_sound(user_id: int, on: bool) -> str:
    """把瀏覽器的聲音接進語音頻道／收掉。回傳給人看的一句話。"""
    vc = _vc_for_user(user_id)
    if vc is None:
        return "你要先跟我在同一個語音頻道裡（用 `/join` 叫我進去）才聽得到 🎙️"

    if not on:
        if browser_sound_on(vc):
            vc.stop()          # 停掉混音；她要說話時 play monitor 會自己重新 play
        return "瀏覽器的聲音關掉了"

    if browser_sound_on(vc):
        return "已經在放了 🔊"
    if not await audio_sink.ensure():
        return "這台機器的音效環境起不來，沒辦法給聲音（要 pipewire）"

    try:
        # 從假裝置的 monitor 錄 —— 沒有聲音在播的時候它就是一片靜音，不會出錯
        src = discord.FFmpegPCMAudio(
            audio_sink.monitor_source(),
            before_options="-f pulse -fflags nobuffer -flags low_delay",
            options=None)
    except Exception as e:  # noqa: BLE001
        logger.warning("🔊 開不了 ffmpeg：%s", e)
        return f"開不了音訊來源：{str(e)[:100]}"

    vc.stop()
    vc.play(MixedAudioSource(src, AIAudioSource(bridge)))
    logger.info("🔊 瀏覽器聲音已接進語音頻道 │ user=%d │ 頻道=%s",
                user_id, getattr(vc.channel, "name", "?"))
    return "接上了 —— 現在語音頻道聽得到瀏覽器的聲音 🔊"


async def _remember_proactive(sent, user_id: int, trigger: str,
                              msg: str, target) -> None:
    """主動關心送出去之後的收尾：記住來源，並寫進對話歷史。

    兩件事都是為了「對方回過來的時候她接得上」：
      • proactive_sent：對方**回覆**那則訊息時，把當初的來源接回去
        （session 可能早就過期了，所以這筆一定要落地）
      • 對話歷史：對方在同一個頻道直接接話時，至少知道自己剛講過什麼
    兩個都失敗也不能讓這則關心變成錯誤 —— 訊息已經送出去了。
    """
    try:
        if sent is not None and trigger:
            await reminders.remember_proactive(sent.id, user_id, trigger)
    except Exception as e:  # noqa: BLE001
        logger.debug("記主動關心來源失敗（忽略）：%s", e)
    try:
        session = conv_manager.get_session(user_id, getattr(target, "id", 0))
        session.add_message("assistant", msg)
    except Exception as e:  # noqa: BLE001
        logger.debug("主動關心寫入對話歷史失敗（忽略）：%s", e)


async def _ai_play_monitor(vc) -> None:
    """按需播放：只有奈奈真的有話要說時才 play，播完 source 回 b"" 自動停止。

    這樣 Discord 的 speaking 指示燈就只在奈奈說話時亮，不會恆亮
    （原本是無條件持續 play 靜音 → 燈一直亮）。
    """
    while vc and vc.is_connected():
        try:
            if bridge.ai_audio_queue and not vc.is_playing():
                vc.play(AIAudioSource(bridge))
        except Exception as e:  # noqa: BLE001
            logger.debug("play monitor（忽略）：%s", e)
        await asyncio.sleep(0.1)


@bot.slash_command(name="join", description="加入你的語音頻道 🎙️")
async def slash_join(ctx: discord.ApplicationContext):
    """加入語音頻道並啟動語音 AI"""
    # 私訊裡 ctx.author 是 User 而不是 Member，而 User 沒有 .voice ——
    # 直接讀會 AttributeError，指令整個爛掉（使用者只看到「應用程式沒有回應」）。
    # 語音狀態是「伺服器裡」的概念，所以私訊要講清楚，不是丟一句請先加入語音頻道。
    if ctx.guild is None:
        await ctx.respond("❌ 語音頻道只有在伺服器裡才有喔，到伺服器再叫我 🎙️",
                          ephemeral=True)
        return
    voice = getattr(ctx.author, "voice", None)
    if not voice or not voice.channel:
        await ctx.respond("❌ 請先加入語音頻道！", ephemeral=True)
        return

    channel = voice.channel
    await ctx.defer()

    # 連接語音頻道（不自動重連，避免重啟後無限重試）
    try:
        if ctx.voice_client:
            await ctx.voice_client.move_to(channel)
        else:
            await channel.connect(timeout=15.0, reconnect=False)
    except Exception as e:
        logger.error("語音連接失敗: %s", e)
        await ctx.followup.send(f"⚠️ 語音連接失敗: {e}\n請稍後再試！")
        return

    # 確認連接
    if not ctx.voice_client or not ctx.voice_client.is_connected():
        await ctx.followup.send("⚠️ 語音連接失敗，請重試！")
        return

    # 連接語音伺服器
    bridge.guild_id = getattr(ctx.guild, "id", None)   # 語音也要用這個伺服器的角色設定
    if not bridge.is_connected:
        threading.Thread(target=bridge.connect, daemon=True).start()
        for _ in range(20):
            if bridge.is_connected:
                break
            await asyncio.sleep(0.5)

    if bridge.is_connected:
        bridge.start_polling()
        status_msg = f"✅ {config.BOT_NAME}已加入語音頻道！直接說話就可以和我聊天 🎤\n用 `/leave` 讓我離開"
    else:
        status_msg = f"⚠️ 語音 AI 連線失敗，{config.BOT_NAME}只能聽但不能說話"

    await ctx.followup.send(status_msg)

    # 加入後燈閃兩下（就緒提示），再啟動「僅奈奈說話時亮」的按需播放
    if ctx.voice_client:
        await _flash_speaking(ctx.voice_client, times=2)
        bot.loop.create_task(_ai_play_monitor(ctx.voice_client))

    # 開始接收使用者語音
    try:
        sink = OmniSink(bridge)
        sink.init(ctx.voice_client)
        ctx.voice_client.start_recording(sink, recording_done, ctx.channel)
        logger.info("🎤 語音錄音已啟動")
    except Exception as e:
        logger.error("語音接收啟動失敗: %s", e)
        await ctx.followup.send(f"⚠️ 語音接收啟動失敗: {e}")


@bot.slash_command(name="sound",
                   description="把奈奈瀏覽器的聲音接進語音頻道 🔊（例如聽 YouTube）")
@discord.option("開關", description="要開還是要關", choices=["開", "關"], default="開")
async def slash_sound(ctx: discord.ApplicationContext, 開關: str = "開"):
    """瀏覽器聲音的開關。

    面板上也有同一顆鈕，但不是每個人都會開著操作台 ——
    在頻道打一行字比較快。
    """
    await ctx.defer(ephemeral=True)
    msg = await set_browser_sound(ctx.author.id, 開關 == "開")
    await ctx.followup.send(msg, ephemeral=True)


@bot.slash_command(name="leave", description="離開語音頻道 👋")
async def slash_leave(ctx: discord.ApplicationContext):
    """離開語音頻道"""
    if not ctx.voice_client:
        await ctx.respond("❌ 我不在語音頻道中", ephemeral=True)
        return

    try:
        ctx.voice_client.stop_recording()
    except Exception:
        pass

    if ctx.voice_client.is_playing():
        ctx.voice_client.stop()

    bridge.disconnect()
    await ctx.voice_client.disconnect()
    await ctx.respond(f"👋 {config.BOT_NAME}離開了～下次再聊！")


@bot.slash_command(name="status", description="查看機器人狀態 📊")
async def slash_status(ctx: discord.ApplicationContext):
    """顯示機器人狀態"""
    voice_status = "✅ 已連接" if bridge.is_connected else "❌ 未連接"
    vc = ctx.voice_client
    vc_status = "✅ 在語音頻道中" if vc and vc.is_connected() else "❌ 不在語音頻道"

    embed = discord.Embed(
        title=f"📊 {config.BOT_NAME} 狀態",
        color=0xFFB7C5,
    )
    embed.add_field(name="🤖 文字 AI", value=f"模型: `{config.LM_STUDIO_MODEL}`", inline=True)
    embed.add_field(name="🎙️ 語音 AI", value=voice_status, inline=True)
    embed.add_field(name="🔊 語音頻道", value=vc_status, inline=True)

    if bridge.is_connected:
        embed.add_field(
            name="📈 語音統計",
            value=(
                f"AI 音訊: {bridge.audio_received_count} 段\n"
                f"AI 佇列: {len(bridge.ai_audio_queue)} 段\n"
                f"使用者佇列: {len(bridge.user_audio_queue)} 段"
            ),
            inline=False,
        )

    await ctx.respond(embed=embed)


# ═══════════════════════════════════════════════════════
# 前綴指令
# ═══════════════════════════════════════════════════════


@bot.command(name="nana", aliases=["奈奈"])
async def cmd_nana(ctx: commands.Context, *, text: str = ""):
    if not text:
        await ctx.reply(
            f"嗨～我是{config.BOT_NAME}！💛\n"
            f"你可以直接 @我 或在訊息中提到「奈奈」和我聊天喔～\n"
            f"輸入 `/help` 查看更多功能 ✨",
            mention_author=False,
        )
        return
    message = ctx.message
    message.content = text
    await handle_direct_conversation(message)


@bot.command(name="reset", aliases=["重置"])
async def cmd_reset(ctx: commands.Context):
    conv_manager.clear_session(ctx.author.id, ctx.channel.id)
    await ctx.reply(
        f"好的，{config.BOT_NAME}把之前的對話忘掉了～🌱\n讓我們重新開始吧！",
        mention_author=False,
    )


@bot.command(name="help", aliases=["幫助"])
async def cmd_help(ctx: commands.Context):
    await ctx.reply(embed=build_help_embed(), mention_author=False)


@bot.command(name="mood", aliases=["心情"])
async def cmd_mood(ctx: commands.Context):
    import random

    tips = [
        "🌿 試著深呼吸 3 次，慢慢吸氣、慢慢吐氣",
        "☕ 給自己泡一杯溫暖的飲料吧",
        "🎵 聽一首你喜歡的歌",
        "🚶 起身走動一下，看看窗外的風景",
        "📝 把現在的心情寫下來，不管寫什麼都好",
        "💤 如果累了，允許自己休息一下",
        "🌸 跟一個你信任的人聊聊天",
        "🎨 做一件讓你感到快樂的小事",
    ]

    embed = discord.Embed(title="🌈 心情小提醒", description=random.choice(tips), color=0x87CEEB)
    embed.set_footer(text=f"— {config.BOT_NAME} 💛")
    await ctx.reply(embed=embed, mention_author=False)


@bot.command(name="support", aliases=["支援"])
async def cmd_support(ctx: commands.Context):
    embed = discord.Embed(
        title="📞 心理健康支持資源",
        description="如果你或身邊的人正在經歷困難，以下是可以提供幫助的專業資源：",
        color=0xFF8C00,
    )
    embed.add_field(
        name="🇹🇼 台灣",
        value=(
            "• **安心專線** 1925（24小時免費）\n"
            "• **生命線** 1995\n"
            "• **張老師專線** 1980\n"
            "• **家暴專線** 113\n"
            "• **男性關懷專線** 0800-013-999"
        ),
        inline=False,
    )
    embed.add_field(
        name="💡 提醒",
        value="尋求幫助是勇敢的表現，不是軟弱。\n記得，你不是一個人 💛",
        inline=False,
    )
    embed.set_footer(text=f"— {config.BOT_NAME} 🌸")
    await ctx.reply(embed=embed, mention_author=False)


# ═══════════════════════════════════════════════════════
# 工具函式
# ═══════════════════════════════════════════════════════


def build_help_embed() -> discord.Embed:
    """建立通用的幫助 Embed"""
    embed = discord.Embed(
        title=f"🌸 {config.BOT_NAME} — 你的情緒支持夥伴",
        description=(
            f"{config.BOT_NAME}會在這裡陪伴你，傾聽你的心聲。\n"
            f"無論是開心或難過，都可以和我聊聊～"
        ),
        color=0xFFB7C5,
    )

    embed.add_field(
        name="💬 和我聊天（文字）",
        value=(
            f"• **@{config.BOT_NAME}** + 你想說的話\n"
            f"• 訊息中提到「**奈奈**」\n"
            f"• **回覆**我的訊息繼續對話\n"
            f"• **私訊**我也可以喔\n"
            f"• 用 Discord 的**回覆**指著某則訊息問我，我看得到那則訊息的內容 ↩️\n"
            f"• 沒找我聊的時候，我也可能順手幫訊息按個表情 🌸\n"
            f"• 看到別人按了表情，我也會跟著按一個 🫱"
        ),
        inline=False,
    )

    embed.add_field(
        name="📎 傳檔案 / 圖片給我",
        value=(
            "搭話時一起附上就好，我會看內容再回你\n"
            f"• 🖼️ 圖片（png / jpg / gif / bmp）最多 {config.MAX_IMAGES_PER_MESSAGE} 張\n"
            f"• 📄 文字檔（txt / md / json / 程式碼…）最多 {config.MAX_TEXT_FILES_PER_MESSAGE} 個\n"
            "• 沒搭話的話我不會偷看頻道裡的檔案喔"
        ),
        inline=False,
    )

    embed.add_field(
        name="⏰ 幫你記著事情",
        value=(
            "**有時間的 → 提醒**\n"
            "• 「**30分鐘後**提醒我倒垃圾」\n"
            "• 「**每天晚上10點**提醒我吃藥」（平日／每週也可以）\n"
            "**沒時間的 → 待辦**\n"
            "• 「幫我**記一下**要買牛奶」／「買牛奶**做完了**」\n"
            "**要我主動找你**\n"
            "• 「每天晚上9點**來關心我**一下」"
        ),
        inline=False,
    )

    embed.add_field(
        name="🌤️ 其他小幫手",
        value=(
            "• 「**台北明天會下雨嗎**」— 查天氣\n"
            "• 「幫我**算** 1234 乘以 56」— 精確計算"
        ),
        inline=False,
    )

    embed.add_field(
        name="🔎 幫你上網查",
        value=(
            "• 直接說「**查一下** ○○」「**搜尋** ○○」我就去查\n"
            "• 問到時事、天氣、股價這類即時的事，我也會自己去查\n"
            "• **貼網址**給我，我會去把那一頁讀完再回你\n"
            "• 單純聊天、訴苦的時候我不會亂查，就好好陪你 💛"
        ),
        inline=False,
    )

    embed.add_field(
        name="🌸 私人聊天室",
        value=(
            "• `/room open` — 開一間只有你和我的房間，**裡面不用 @我**，講什麼我都回\n"
            "• `/room close` — 聊完關掉\n"
            "• 敏感的事（身分證、病歷、心裡話）在裡面講比較安全"
        ),
        inline=False,
    )

    embed.add_field(
        name="🖥️ 幫你上網辦事",
        value=(
            "• `/browse` 或直接說「**幫我掛台大心臟科下週三下午**」\n"
            "• 我會自己開瀏覽器點按鈕、填表單，做完**把畫面截圖傳給你**\n"
            "• **送出前一定先問你**，你按確認我才按下去\n"
            "• 身分證、生日這些我不會自己編，缺了會問你\n"
            "• 遇到圖形驗證碼或要登入帳號，我會停下來把畫面給你接手"
        ),
        inline=False,
    )

    embed.add_field(
        name="⌨️ 斜線指令",
        value=(
            "• `/chat` — 和奈奈聊天\n"
            "• `/help` — 顯示此說明\n"
            "• `/mood` — 心情小提醒\n"
            "• `/reset` — 重新開始對話\n"
            "• `/memories` — 看我記得你什麼\n"
            "• `/forget` — 清掉我對你的記憶\n"
            "• `/reminders` — 看你設的提醒\n"
            "• `/todos` — 看你的待辦清單\n"
            "• `/support` — 心理健康資源"
        ),
        inline=True,
    )

    embed.add_field(
        name="🎙️ 語音指令",
        value=(
            "• `/join` — 加入語音頻道\n"
            "• `/leave` — 離開語音頻道\n"
            "• `/status` — 查看狀態"
        ),
        inline=True,
    )

    embed.add_field(
        name="⚙️ 管理員設定",
        value=(
            "• `/settings alert_channel` — 設定警告頻道\n"
            "• `/settings disable_alert` — 停用警告\n"
            "• `/settings view` — 查看設定"
        ),
        inline=False,
    )

    embed.add_field(
        name="🤗 自動功能",
        value=(
            f"• {config.BOT_NAME}會關注所有訊息的情緒 💛\n"
            f"• 偵測到需要支持時會主動關心\n"
            f"• 偵測到危險訊號時通知管理員 🚨"
        ),
        inline=False,
    )

    embed.set_footer(text="你不是一個人。需要專業協助：安心專線 1925 ｜ 生命線 1995")
    return embed


async def send_long_message(
    channel: discord.abc.Messageable,
    content: str,
    reference: discord.Message | None = None,
    max_length: int = 1900,
):
    """將過長的訊息分段發送"""
    if len(content) <= max_length:
        if reference:
            await reference.reply(content, mention_author=False)
        else:
            await channel.send(content)
        return

    chunks = []
    while content:
        if len(content) <= max_length:
            chunks.append(content)
            break
        split_pos = max_length
        for sep in ["\n", "。", "！", "？", ".", "!", "?", " "]:
            pos = content.rfind(sep, 0, max_length)
            if pos > max_length // 2:
                split_pos = pos + 1
                break
        chunks.append(content[:split_pos])
        content = content[split_pos:]

    for i, chunk in enumerate(chunks):
        if i == 0 and reference:
            await reference.reply(chunk, mention_author=False)
        else:
            await channel.send(chunk)
        if i < len(chunks) - 1:
            await asyncio.sleep(0.5)


# ═══════════════════════════════════════════════════════
# 定時任務
# ═══════════════════════════════════════════════════════


def _fmt_stats_block(d: dict[str, int]) -> str:
    """把統計數字排成簡介裡的那一段。

    只放「有發生過」的項目 —— 全新的機器人簡介上掛一排 0 很難看，
    而且會讓人以為功能是壞的。
    """
    bits = []
    if d["people"]:
        bits.append(f"陪 {d['people']:,} 個人")
    if d["messages"]:
        bits.append(f"聊了 {d['messages']:,} 句")
    if d["memories"]:
        bits.append(f"記住 {d['memories']:,} 件事")
    if d["cares"]:
        bits.append(f"主動關心 {d['cares']:,} 次")
    if d["reminders"]:
        bits.append(f"提醒 {d['reminders']:,} 次")
    if d["browse"]:
        bits.append(f"上網幫忙 {d['browse']:,} 趟")
    if d["reactions"]:
        bits.append(f"貼了 {d['reactions']:,} 個表情")
    if not bits:
        return ""
    return f"{config.PROFILE_STATS_MARK} " + "、".join(bits)


# 固定的介紹文字。第一次更新時從 Discord 上現有的簡介讀回來（把統計那段切掉），
# 之後每次更新都用它重新組 —— 不然統計會一段一段往後疊。
_profile_base: str | None = None


@tasks.loop(minutes=config.PROFILE_STATS_INTERVAL_MIN)
async def update_profile_stats():
    """把累計統計寫進機器人的簡介（個人資料那段描述）。"""
    if not config.PROFILE_STATS_ENABLED:
        return

    global _profile_base
    try:
        headers = {"Authorization": f"Bot {config.DISCORD_TOKEN}"}
        async with httpx.AsyncClient(timeout=20) as c:
            if _profile_base is None:
                r = await c.get("https://discord.com/api/v10/applications/@me",
                                headers=headers)
                if r.status_code != 200:
                    logger.warning("📊 讀不到現在的簡介（%s），這次跳過", r.status_code)
                    return
                current = (r.json().get("description") or "").strip()
                # 切掉上一次寫進去的統計，留下人寫的介紹文字
                _profile_base = current.split(config.PROFILE_STATS_MARK)[0].rstrip()
                logger.info("📊 簡介的固定內容記下來了（%d 字）", len(_profile_base))

            block = _fmt_stats_block(stats.collect())
            if not block:
                return
            desc = f"{_profile_base}\n\n{block}" if _profile_base else block
            if len(desc) > config.PROFILE_MAX_LEN:
                # 超過上限就砍統計那段，不要砍介紹 —— 介紹是人寫的，統計是附加的
                room = config.PROFILE_MAX_LEN - len(_profile_base or "") - 2
                if room < 20:
                    logger.warning("📊 簡介本文已經佔滿 400 字，放不下統計")
                    return
                desc = f"{_profile_base}\n\n{block[:room - 1]}…"

            r = await c.patch("https://discord.com/api/v10/applications/@me",
                              headers=headers, json={"description": desc})
            if r.status_code != 200:
                logger.warning("📊 更新簡介失敗：%s %s", r.status_code, r.text[:200])
                return
        logger.info("📊 簡介統計已更新：%s", block)
    except Exception as e:  # noqa: BLE001
        logger.warning("📊 更新簡介出錯（忽略）：%s", e)


@tasks.loop(minutes=30)
async def cleanup_sessions():
    count = conv_manager.cleanup_stale()
    if count:
        logger.info("🧹 已清除 %d 個過期 session", count)


#: 私訊送不出去時，上一次在頻道提醒他的時間（使用者 → timestamp）。
#: 每天的吃藥提醒如果私訊是關的，沒有這個節流就會變成每天在頻道提醒一次，
#: 等於換一個方式洗版。
_dm_notice_at: dict[int, float] = {}


async def _deliver_reminder(rem, channel, late: str) -> str:
    """把提醒送到該去的地方。回傳送到哪（寫 log 用）。

    私訊的提醒**內容絕對不會落到頻道**。私訊被關掉時只在頻道留一句
    「你有一則提醒，但我傳不到你的私訊」—— 不講內容，他看得懂就好。
    不然就本末倒置了：為了讓他收到吃藥提醒，反而把他在吃藥這件事公告出去。
    """
    body = f"⏰ <@{rem.user_id}> 提醒你：**{rem.text}**{late}"
    if not rem.private:
        await channel.send(body)
        return "頻道"

    try:
        user = bot.get_user(rem.user_id) or await bot.fetch_user(rem.user_id)
        dm = user.dm_channel or await user.create_dm()
        await dm.send(body)
        _dm_notice_at.pop(rem.user_id, None)
        return "私訊"
    except (discord.Forbidden, discord.HTTPException, AttributeError) as e:
        logger.info("⏰ 提醒 #%d 私訊送不出去（%s），改在頻道提示", rem.id, e)

    now = time.time()
    last = _dm_notice_at.get(rem.user_id, 0)
    if now - last < config.REMINDER_DM_NOTICE_COOLDOWN_H * 3600:
        return "私訊失敗（最近提示過了，這次不吵）"
    _dm_notice_at[rem.user_id] = now
    with contextlib.suppress(discord.HTTPException):
        await channel.send(
            f"⏰ <@{rem.user_id}> 你有一則提醒，但我傳不到你的私訊 🥺\n"
            f"-# 內容我先留著不公開。到伺服器設定把「允許伺服器成員私訊」"
            f"打開就收得到了；或是跟我說「這則提醒貼在頻道就好」。")
    return "私訊失敗（已在頻道提示）"


@tasks.loop(seconds=config.REMINDER_CHECK_SECONDS)
async def deliver_reminders():
    """把到期的提醒送出去。

    包含機器人離線期間錯過的 —— 那些會照樣送出並註明遲到，總比默默消失好。
    無論送出成功與否都要 mark_fired，否則失敗的提醒會每 30 秒重試一次洗版。
    """
    try:
        due = await reminders.due_now()
    except Exception as e:  # noqa: BLE001
        logger.warning("讀取到期提醒失敗：%s", e)
        return

    for rem in due:
        try:
            target = bot.get_channel(rem.channel_id)
            if target is None:
                # 私訊或抓不到快取 → 改用使用者 DM
                user = bot.get_user(rem.user_id) or await bot.fetch_user(rem.user_id)
                target = user.dm_channel or await user.create_dm()

            if rem.kind == "auto_checkin":
                # 治理閘門 —— 排進來不代表一定要送
                enabled, last_proactive, last_seen = await reminders.get_prefs(rem.user_id)
                now = datetime.now()
                skip = None
                # 投遞時再看一次：排的時候是開的，中間可能被關掉
                _gid = getattr(getattr(target, "guild", None), "id", None)
                if not (config.AGENT_ENABLED
                        and gconf.get(_gid, "AUTO_CHECKIN_ENABLED")):
                    skip = "功能已關閉"
                elif not enabled:
                    skip = "使用者已退出"
                elif last_proactive and (now - last_proactive) < timedelta(
                        days=config.AUTO_CHECKIN_MIN_GAP_DAYS):
                    skip = "距上次主動關心太近"
                elif last_seen and (now - last_seen) < timedelta(
                        minutes=config.AUTO_CHECKIN_SKIP_IF_ACTIVE_MINUTES):
                    # 他人就在線上講話，這時候「主動關心」是打擾而不是關心
                    skip = "他正在線上聊天"
                if skip:
                    logger.info("💛 自動關心 #%d 跳過：%s", rem.id, skip)
                    continue

                mem_ctx = await recall_memory(rem.user_id, rem.text)
                msg = await llm_client.generate_support_response(
                    user_message=config.AUTO_CHECKIN_PROMPT.format(trigger=rem.text),
                    memory_context=mem_ctx,
                    guild_id=getattr(getattr(target, "guild", None), "id", None),
                )
                if not msg:
                    logger.warning("💛 自動關心 #%d 生成失敗，跳過", rem.id)
                    continue
                sent = await target.send(f"<@{rem.user_id}> {msg}")
                await reminders.mark_proactive(rem.user_id)
                # 記下「這句話是為了哪件事講的」。她被要求不要複述原話，所以
                # 講出來會是「之前聽你提到那些說法」——對方回一句「哪些說法」時
                # 沒有這筆對照，她就只能說「抱歉我沒對上訊號」（實際發生過）。
                await _remember_proactive(sent, rem.user_id, rem.text, msg, target)
                logger.info("💛 已送出自動關心 #%d", rem.id)

            elif rem.kind == "checkin":
                # 主動關心：不念字面，讓奈奈依長期記憶臨場想一句開場白。
                # 遲到太多就跳過 —— 半夜補一句「早安」很怪。
                if rem.late_minutes > config.CHECKIN_SKIP_LATE_MINUTES:
                    logger.info("💛 主動關心 #%d 遲到 %d 分，跳過這次",
                                rem.id, rem.late_minutes)
                    continue

                mem_ctx = await recall_memory(rem.user_id, "最近過得如何")
                msg = await llm_client.generate_support_response(
                    user_message=config.CHECKIN_PROMPT,
                    memory_context=mem_ctx,
                    guild_id=getattr(getattr(target, "guild", None), "id", None),
                )
                if not msg:
                    logger.warning("💛 主動關心 #%d 生成失敗，跳過", rem.id)
                    continue
                sent = await target.send(f"<@{rem.user_id}> {msg}")
                stats.bump(stats.CARES)
                # 這條路沒有單一 trigger，改存當時手上的長期記憶摘要 ——
                # 她那句開場白就是從這些東西想出來的
                await _remember_proactive(sent, rem.user_id, mem_ctx, msg, target)
                logger.info("💛 已送出主動關心 #%d", rem.id)
            else:
                late = ""
                if rem.late_minutes >= config.REMINDER_LATE_NOTICE_MINUTES:
                    hrs, mins = divmod(rem.late_minutes, 60)
                    ago = f"{hrs} 小時 {mins} 分" if hrs else f"{mins} 分"
                    late = f"\n-# 抱歉晚了 {ago}，我剛才離線了 🥺"

                where = await _deliver_reminder(rem, target, late)
                logger.info("⏰ 已送出提醒 #%d │ %s │ %s │ 遲到 %d 分",
                            rem.id, rem.text, where, rem.late_minutes)
        except Exception as e:  # noqa: BLE001
            logger.warning("送出提醒 #%d 失敗：%s", rem.id, e)
        finally:
            # 一定要推進，否則失敗的提醒會每輪重試造成洗版
            try:
                await reminders.mark_fired(rem)
            except Exception as e:  # noqa: BLE001
                logger.error("提醒 #%d 狀態更新失敗：%s", rem.id, e)


@deliver_reminders.before_loop
async def _before_reminders():
    await bot.wait_until_ready()


@tasks.loop(minutes=config.DIGEST_TICK_MINUTES)
async def post_digests():
    """到點了就把匯報貼出去。

    每幾分鐘問一次「該發了沒」，而不是算出下一次再 sleep 到那時候 ——
    設定隨時會被改（`/digest setup`、或是用講的），睡死的排程不會知道。

    **週報優先。** 兩個同一天同一個時間時只發週報 ——
    同一批內容寫兩次貼兩則，第二則沒有人會看。
    """
    if not config.DIGEST_ENABLED:
        return
    now = datetime.now()
    for guild in bot.guilds:
        try:
            g = guild.id
            if not digest.enabled(g):
                continue
            hhmm = digest.parse_time(gconf.get(g, "DIGEST_TIME"))
            if hhmm is None:
                continue

            wd = int(gconf.get(g, "DIGEST_WEEKLY_DAY") or -1)
            kind = None
            if 0 <= wd <= 6 and digest.due(
                    now, hhmm, digest.last_sent(g, digest.WEEKLY), weekday=wd):
                kind = digest.WEEKLY
            elif digest.due(now, hhmm, digest.last_sent(g, digest.DAILY)):
                kind = digest.DAILY
            if kind is None:
                continue

            cid = gconf.get(g, "DIGEST_CHANNEL_ID")
            target = bot.get_channel(cid) if cid else None
            if target is None:
                logger.warning("📰 %s 的匯報頻道不見了（%s），這次跳過",
                               guild.name, cid)
                continue

            # 先記起來再去寫。模型要跑一兩分鐘，這期間下一輪排程會再進來一次 ——
            # 不先記的話同一則匯報會被寫兩遍貼兩次。
            digest.mark_sent(g, kind, now.date().isoformat())
            got = await digest.build(guild, kind)
            if got.embed is None:
                logger.info("📰 %s 的%s沒發：%s", guild.name,
                            "週報" if kind == digest.WEEKLY else "日報", got.why)
                continue
            await target.send(embed=got.embed)
            logger.info("📰 %s 的%s已貼到 #%s", guild.name,
                        "週報" if kind == digest.WEEKLY else "日報", target.name)
        except Exception as e:  # noqa: BLE001
            # 一個伺服器出事不能拖垮其他伺服器的匯報
            logger.warning("📰 %s 的匯報出錯（忽略）：%s", guild.name, e)


@post_digests.before_loop
async def _before_digests():
    await bot.wait_until_ready()


@tasks.loop(minutes=config.POLL_TICK_MINUTES)
async def close_polls():
    """投票到期 → 公布結果 → 有掛後續任務就接著去做。

    只看 `polls.watchlist()` 那張小清單（掛了後續任務、或有人設過席次的
    投票），不是去掃所有頻道的歷史。**還沒到期的也要看** —— 投票可以被
    提前收掉，那一刻就該接著做事了。
    """
    if not config.POLL_ENABLED:
        return
    for row in polls.watchlist():
        mid = row["message_id"]
        try:
            channel = bot.get_channel(row["channel_id"])
            if channel is None:
                polls.settle(mid, polls.SKIPPED, "頻道不見了")
                continue
            try:
                msg = await channel.fetch_message(mid)
            except discord.NotFound:
                # 投票被刪掉了 —— 後續任務跟著取消，不要對著一個不存在的
                # 投票結果去訂位
                polls.forget(mid)
                logger.info("🗳️ 投票 #%d 被刪掉了，後續任務一起取消", mid)
                continue

            poll = msg.poll
            if poll is None:
                polls.settle(mid, polls.SKIPPED, "那則訊息上已經沒有投票了")
                continue
            # has_ended() 沒有結果可看時會回 None —— **None 也算「還沒確定結束」**。
            # 當成已結束的話會拿到一張全零的票數，然後宣布「沒有人投票」。
            if poll.has_ended() is not True:
                # 還沒結束，或 Discord 還沒結算完。給它一點時間，太久就自己
                # 收掉 —— 太早動手會拿到不準的票數。
                # （還沒到期的 late 是負的，所以會一直等，正是我們要的）
                late = datetime.now() - datetime.fromisoformat(row["ends_at"])
                if late.total_seconds() < config.POLL_FINALIZE_GRACE_MIN * 60:
                    continue
                with contextlib.suppress(discord.HTTPException):
                    await msg.end_poll()
                    msg = await channel.fetch_message(mid)
                    poll = msg.poll

            result = await polls.tally(poll, polls.seats_for(mid))
            await _announce_poll(channel, row, msg, result)
        except Exception as e:  # noqa: BLE001
            logger.warning("🗳️ 投票 #%d 收尾出錯：%s", mid, e)
            polls.settle(mid, polls.SKIPPED, str(e)[:200])


async def _announce_poll(channel, row, msg, result: polls.Tally) -> None:
    """公布結果，該接著做事就去做。"""
    mid, opener_id, task = row["message_id"], row["opener_id"], row["task"]
    embed = discord.Embed(
        title="🗳️ 投票結束了",
        description=f"**{msg.poll.question.text}**\n\n{result.text()}",
        color=0xFFB7C5)
    if result.weighted and not result.nobody_voted:
        embed.set_footer(text="括號裡是人數 —— 有人代表不只一位")

    go, why = polls.should_run(result)
    if task and not go:
        embed.add_field(name="🤖 後續的事我先不做",
                        value=f"{why}。\n-# 決定好再跟我說一聲就可以。",
                        inline=False)
    polls.settle(mid, polls.DONE, "" if go else why)
    with contextlib.suppress(discord.HTTPException):
        await channel.send(content=f"<@{opener_id}>" if task else None,
                           embed=embed, reference=msg)
    if not task or not go:
        return

    winner = result.winners[0]
    heads = result.winner_heads
    # 開投票之前先問好的訂位資料（有的話）。**用完就刪。**
    identity = polls.identity_for(mid)

    # **資料已經有了 → 公開在頻道裡跑**，大家看得到她怎麼訂。
    # 她不需要再開口問任何個資，而真的打進欄位的那幾步 browser.py 自己
    # 會停播、停截圖、不傳錄影；模型寫的 summary 再由 redact 塗一次。
    #
    # **還沒有資料 → 整趟回私訊跑。** 那種情況她一定要開口問姓名電話，
    # 在一千人的頻道問就是幫他公開個資。
    if identity:
        logger.info("🗳️ 投票 #%d 收盤 → %s（%d 位），"
                    "資料先問過了，後續任務公開在 #%s 跑",
                    mid, winner, heads, getattr(channel, "name", "?"))
        with contextlib.suppress(discord.HTTPException):
            await channel.send(
                f"<@{opener_id}> 🤖 我這就去「{polls.fill(task, winner)}」"
                + (f"，**{heads} 位**。" if heads else "。")
                + "\n-# 你先給過我的資料我直接填，"
                  "**填到那幾格畫面會停下來**（不公開你的個資）。"
                  "\n-# **送出之前一樣會先問過你。**")
        asyncio.create_task(_run_poll_followup(
            channel, opener_id,
            polls.task_with_result(task, winner, msg.poll.question.text, heads,
                                   identity, public=True),
            winner=winner, heads=heads, mid=mid, secret=True,
            redact=tuple(identity.splitlines()),
            hint=polls.search_hint(polls.fill(task, winner))))
        return

    dm = None
    try:
        user = bot.get_user(opener_id) or await bot.fetch_user(opener_id)
        dm = user.dm_channel or await user.create_dm()
        await dm.send(
            f"🗳️ 「{msg.poll.question.text}」投完了，大家選的是 **{winner}**"
            + (f"，加起來 **{heads} 位**。" if heads else "。")
            + f"\n我這就去幫你「{polls.fill(task, winner)}」。\n"
            f"-# 要填你的資料時我會在這裡問你，**送出之前也一定先問過你**。")
    except (discord.Forbidden, discord.HTTPException, AttributeError) as e:
        logger.info("🗳️ 投票 #%d 的後續任務：私訊不通（%s）", mid, e)
        with contextlib.suppress(discord.HTTPException):
            await channel.send(
                f"<@{opener_id}> 我想接著幫你處理，但**私訊傳不到你** 🥺\n"
                f"-# 這件事要用到你的個人資料，我不會在這個頻道問。"
                f"把「允許伺服器成員私訊」打開再跟我說一聲就好。")
        polls.settle(mid, polls.SKIPPED, "私訊不通，沒有在公開頻道問個資")
        return

    asyncio.create_task(_run_poll_followup(
        dm, opener_id,
        polls.task_with_result(task, winner, msg.poll.question.text, heads),
        winner=winner, heads=heads, mid=mid,
        hint=polls.search_hint(polls.fill(task, winner))))
    logger.info("🗳️ 投票 #%d 收盤 → %s（%d 位），後續任務已在私訊開跑",
                mid, winner, heads)


async def _run_poll_followup(dm, opener_id: int, task: str, *,
                             winner: str, heads: int, mid: int = 0,
                             secret: bool = False, redact: tuple = (),
                             hint: str = "") -> None:
    """跑投票的後續任務，**不管成不成功都要回報下令的人**。

    `run_browse_task` 本來就會把結果送回來，但它自己整個掛掉的時候不會 ——
    而那正是最需要講一聲的時候：他交代了一件事、等了半小時，
    然後什麼都沒發生，連「失敗了」都沒有。沉默是最糟的回報。
    """
    try:
        # task 裡有他的姓名電話時一定要帶 secret —— 不然會進 log、進對話歷史
        await run_browse_task(
            dm, opener_id, task, redact=redact, search_hint=hint,
            secret=f"（去處理「{winner}」的訂位，內容裡有他的個資所以不記）"
            if secret else "")
    except Exception as e:  # noqa: BLE001
        logger.exception("🗳️ 投票後續任務整個失敗：%s", e)
        with contextlib.suppress(discord.HTTPException):
            await dm.send(
                f"🥺 我去處理「{winner}」"
                + (f"（{heads} 位）" if heads else "")
                + f"的時候整個卡住了，這次沒辦法幫你弄完。\n"
                f"-# 出錯的地方：{str(e)[:300]}\n"
                f"-# **沒有送出任何東西**，你再跟我說一次我可以重來。")
    finally:
        # 不管成功、失敗、還是整個炸掉，**他的個資到這裡就沒用了**
        if mid:
            polls.drop_identity(mid)


@close_polls.before_loop
async def _before_polls():
    await bot.wait_until_ready()


# ═══════════════════════════════════════════════════════
# 啟動
# ═══════════════════════════════════════════════════════


def main():
    if not config.DISCORD_TOKEN:
        logger.error("❌ 請在 .env 中設定 DISCORD_TOKEN")
        return

    logger.info("🌸 正在啟動 %s...", config.BOT_NAME)
    logger.info("   LM Studio: %s", config.LM_STUDIO_BASE_URL)
    logger.info("   模型: %s", config.LM_STUDIO_MODEL)
    logger.info("   語音 AI: %s", config.VOICE_SERVER_URL)

    bot.run(config.DISCORD_TOKEN)


if __name__ == "__main__":
    main()
