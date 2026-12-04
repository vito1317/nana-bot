# 奈奈 🌸 — Discord 情緒支持機器人

一位溫暖、有同理心的 Discord 情緒支持夥伴。文字跑本機的 **Gemma 4 26B**
（llama-server，`127.0.0.1:10003`），語音跑 **MiniCPM-o 4.5**（`:8891`，
講 Freeze-Omni 的 Socket.IO 協定）。

> **📖 完整功能說明在 [FEATURES.md](FEATURES.md)。**
> 這份 README 只放快速開始跟架構；她現在會做的每一件事（聊天、長期記憶、
> 讀 PDF／Word／Excel、加入話題、自動科普、每日匯報、瀏覽器操作、
> 版規守門、客服單、警告與舉發、用講的改設定…）和全部 80 多個指令都在那裡。

## 功能摘要

### 💬 文字功能
- **自動情緒偵測**：監聽所有訊息，偵測到負面情緒時主動關心
- **關鍵字觸發**：訊息中包含「奈奈」時自動回應
- **對話模式**：@奈奈、回覆、私訊均可直接對話
- **危險訊息警告**：偵測到自傷等訊號時，發送警告到指定頻道
- **每日匯報**：一天結束時把公開頻道聊過的事整理成一則（`/digest setup`）
- **用講的改設定**：管理員直接說「把自動科普關掉」就會改（有確認卡）

### 🎙️ 語音功能
- **語音頻道**：透過 `/join` 加入語音頻道
- **即時語音 AI**：橋接 MiniCPM-o 4.5，支援全雙工語音對話
- **自動打斷**：使用者說話時自動中斷 AI 語音

### ⌨️ 指令
| 斜線指令 | 前綴指令 | 說明 |
|---------|---------|------|
| `/chat` | `!nana` | 和奈奈聊天 |
| `/help` | `!help` | 顯示說明 |
| `/mood` | `!mood` | 心情小提醒 |
| `/reset` | `!reset` | 重置對話 |
| `/support` | `!support` | 心理健康資源 |
| `/digest` | — | 每日／每週匯報 📰 |
| `/join` | — | 加入語音頻道 |
| `/leave` | — | 離開語音頻道 |
| `/status` | — | 查看狀態 |

### 🔎 重點關注訊息審核

管理員可將成員加入重點關注名單。名單成員在伺服器內的訊息會立即移除，通過審核後才由機器人重新發佈。

| 管理員指令 | 說明 |
|---|---|
| `/focus channel` | 設定接收審核卡片的管理員頻道 |
| `/focus add` | 將成員加入重點關注名單 |
| `/focus remove` | 將成員移出名單 |
| `/focus mode` | 切換人工審核或 AI 審核 |
| `/focus list` | 查看名單 |
| `/focus pending` | 查看待人工審核佇列 |
| `/focus panel` | 開啟互動式管理控制台 |

AI 模式會自動核准或拒絕純文字訊息；模型無法使用或訊息含附件時，會安全地轉入人工審核。機器人需要「管理訊息」、「讀取訊息歷史」及「傳送訊息／嵌入連結／附加檔案」權限。

## 快速開始

### 前置需求
- Python 3.10+
- llama-server 跑 Gemma 4 26B（OpenAI 相容 API，預設 `127.0.0.1:10003`）
- MiniCPM-o 4.5 語音伺服器（選用，語音功能需要，預設 `127.0.0.1:8891`）
- Discord Bot Token

### 安裝

```bash
cd /home/vito/nana-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 設定

```bash
cp .env.example .env
# 編輯 .env，至少設定 DISCORD_TOKEN
# 設定 ALERT_CHANNEL_ID 以啟用危險訊息警告
```

### 啟動

```bash
source venv/bin/activate
python main.py
```

## 架構

```
nana-bot/
├── main.py             # 主程式（Discord 事件、指令）
├── config.py           # 設定載入
├── llm_client.py       # 模型 API 客戶端
├── conversation.py     # 對話歷史管理
├── guild_config.py     # 每個伺服器自己的設定
├── settings_nl.py      # 用講的改設定
├── digest.py           # 每日／每週匯報
├── chime.py            # 偶爾加入話題
├── explain.py          # 自動科普
├── docreader.py        # 讀 PDF／Word／Excel／PPT…
├── guard.py            # 版規守門
├── tickets.py          # 客服單
├── moderation.py       # 警告、舉發、和解、申訴
├── agent.py            # 工具層（提醒、待辦、天氣、瀏覽器…）
├── browser.py          # Playwright 瀏覽器操作
├── memory.py           # 長期記憶
├── focus_review.py     # 重點關注訊息審核與控制台
├── voice_bridge.py     # 語音橋接
├── tests/run.sh        # 測試（跑之前先跑 pyflakes）
├── requirements.txt    # Python 依賴
├── .env                # 環境變數（不入版控）
└── .env.example        # 環境變數範本
```

## 技術棧

- **Discord**: py-cord 2.8+
- **文字 AI**: llama-server + Gemma 4 26B（OpenAI 相容 API，含 vision）
- **語音 AI**: MiniCPM-o 4.5（Socket.IO 全雙工語音）
- **情緒偵測**: 被動偵測，一則訊息只打一次模型（見 FEATURES.md）
- **測試**: `bash tests/run.sh`（pyflakes + 659 條斷言）
