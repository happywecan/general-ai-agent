# General AI Agent

從零打造的 AI agent 平台（類似 ChatGPT / Gemini / Claude 的介面），用來練習 agent 的完整建構。
後端 FastAPI、前端純 HTML/JS、模型 Gemini，agent loop 為手寫，沒有使用 agent 框架。

## 功能

- 串流聊天、歷史對話、檔案上傳、可切換模型與思考程度、每次回覆的 token 與成本
- 跨對話記憶
- 用對話建立**技能**（Markdown 指令，需要時才載入）與**外掛**（新工具：沙盒 Python 或 HTTPS GET API）
- 在一次性 Docker 沙盒執行 Python，圖表與檔案直接顯示
- 生成與修改圖片

## 啟動

需要 Docker 和 [Gemini API key](https://aistudio.google.com/apikey)。

```bash
cp .env.example .env      # 填入 GEMINI_API_KEY
docker compose up -d --build
open http://localhost:8000
```

開發模式（改 `app/`、`static/` 立即生效）：

```bash
docker compose -f compose.yaml -f compose.dev.yaml up --build
```

測試（`test_sandbox.py` 需要先 build 好沙盒 image）：

```bash
uv run pytest
```

生圖模型沒有免費額度，每張約 US$0.034，需要在 Google 帳號啟用付費。

## 架構

```
瀏覽器 ──SSE──> web (FastAPI, SQLite) ──> Gemini API
                  │ 內部網路
                  └──> runner ──docker.sock──> 一次性沙盒容器（每次執行一個）
```

| 檔案 | 內容 |
|---|---|
| `app/agent.py` | **從這裡開始讀**：agent loop、system prompt、歷史重建 |
| `app/tools.py` | 內建工具，新增工具只要在 `BUILTIN` 加一筆 |
| `app/extensions.py` | 技能與外掛的驗證、試跑、執行 |
| `app/llm.py` | 唯一呼叫 Gemini 的地方 |
| `app/sandbox.py`、`app/runner_service.py`、`sandbox/` | 程式碼沙盒 |
| `app/safe_http.py` | 外掛對外連線的 SSRF 防護與快取 |
| `app/db.py` | SQLite，改 schema 請在 `MIGRATIONS` 後面新增一筆 |
| `app/config.py` | 模型清單、價格、各種上限 |

## 快取

| 層 | 做法 |
|---|---|
| Gemini prompt cache | 工具、system prompt、歷史的前綴保持不變（時間放在使用者訊息裡，舊歷史一次丟一批）。前綴夠長才會命中，命中的輸入以一折計價；切換模型、思考程度或啟用外掛會讓快取失效 |
| HTTP 外掛 | 成功的回應保留 5 分鐘（記憶體） |
| Docker build | 相依套件獨立一層，加上 uv / pip cache mount |

## 安全設計

- **沙盒**：無網路、唯讀 rootfs、非 root、移除所有 capabilities、限制記憶體/CPU/行程/磁碟/時間，不掛載主機目錄。Docker 不可用時直接拒絕，不會改在主機執行。
- **docker.sock 只給 `runner`**：它等同主機 root 權限，所以與處理不可信內容的 `web` 分開，且只接受程式碼和檔案。
- **人工核准**：模型只能提出技能或外掛草稿，沒有任何工具可以自行核准。
- **HTTP 外掛**：只允許 HTTPS、固定網域、公開 IP，不跟隨重新導向，並鎖定已檢查的 IP。
- **網頁**：嚴格 CSP、DOMPurify、不載入外部圖片、CSRF 與 DNS rebinding 防護。

### 已知限制

- **沒有登入機制**，只綁定 `127.0.0.1`。加上驗證前不要對外開放。
- 容器與主機共用 kernel，若要執行陌生人的程式碼，請改用 gVisor 或 microVM。
- Prompt injection 無法完全避免。啟用的 HTTP 外掛可以把參數送到它的網域，核准前請看清楚網址。
- 超過 30 輪的舊訊息不會再送給模型，目前沒有摘要。
