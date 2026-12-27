# General AI Agent

[![CI](https://github.com/happywecan/general-ai-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/happywecan/general-ai-agent/actions/workflows/ci.yml)

從零打造的 AI agent 平台（類似 ChatGPT / Gemini / Claude 的介面），用來練習 agent 的完整建構。
後端 FastAPI、前端純 HTML/JS、模型 Gemini，agent loop 為手寫，沒有使用 agent 框架。

## 功能

- 串流聊天、歷史對話、檔案上傳、可切換模型與思考程度、每次回覆的 token 與成本
- **連接器**：透過 [MCP](https://modelcontextprotocol.io) 連接 GitHub、Google Drive、Notion、Linear 或任何 MCP server，每個工具可設為允許、詢問或封鎖
- **網路搜尋與讀取網頁**，附來源
- **知識庫（RAG）**：上傳 PDF、Word、Excel、文字檔，回答時附出處
- **執行紀錄**：每次回覆都能點開看每一步的耗時、token 與錯誤
- **深入研究**：並行查多個問題、讀網頁、補缺口，再寫成有引用的報告
- **預覽面板**：報告、網頁、小工具直接在旁邊開啟，可以自己改
- **專案**：把對話、指示、文件放在一起，互不混用
- **排程**：每天、每週自動執行，由你核准
- **編輯訊息、重新產生、分享、匯出 Markdown**
- **Google / Microsoft 登入**，每個人的資料完全分開
- **自訂 agent**：各有自己的指示、模型、工具、連接器和文件
- **訊息版本**：編輯或重新產生後，可以切回舊版本
- **不怕中斷**：重新整理或重啟服務，回覆和等待中的核准都會接續
- **評測**：改 prompt 或換模型前後，用同一組題目比較
- 跨對話記憶與自訂指示，長對話自動整理成摘要
- 用對話建立**技能**（Markdown 指令，需要時才載入）與**外掛**（新工具：沙盒 Python 或 HTTPS GET API）
- 在一次性 Docker 沙盒執行 Python，圖表與檔案直接顯示
- 生成與修改圖片

## 啟動

需要 Docker 和 [Gemini API key](https://aistudio.google.com/apikey)。

```bash
cp .env.example .env      # 填入 GEMINI_API_KEY、SECRET_KEY、POSTGRES_PASSWORD
python3 -c "import secrets; print(secrets.token_hex(32))"   # 執行兩次，產生後兩者
docker compose up -d --build
open http://localhost:8000
```

開發模式（改 `app/`、`static/` 立即生效）：

```bash
docker compose -f compose.yaml -f compose.dev.yaml up --build
```

測試（`test_sandbox.py` 需要先 build 好沙盒 image）：

```bash
docker compose -f compose.test.yaml up -d --wait
uv run ruff check && uv run pytest
```

備份資料庫：

```bash
docker compose exec -T db pg_dump -U agent -Fc agent > backup.dump
```

全部服務約需 1.5 GB 記憶體，其中 Grafana 那組約 1.1 GB。記憶體不夠時可以不啟動它：`docker compose up -d --build web`。

生圖模型沒有免費額度，每張約 US$0.034，需要在 Google 帳號啟用付費。

## 登入（SSO）

不設定時是單人模式，不用登入，只能在本機使用。設定任一家後就必須登入：

| | Google | Microsoft |
|---|---|---|
| 在哪裡申請 | [Google Cloud Console](https://console.cloud.google.com/auth/clients) → 建立 OAuth client，類型選 Web application | [Entra 系統管理中心](https://entra.microsoft.com) → App registrations → New registration，選 Single tenant，平台選 Web |
| Redirect URI | `http://localhost:8000/auth/google/callback` | `http://localhost:8000/auth/microsoft/callback` |
| 填入 `.env` | `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET` | `MICROSOFT_CLIENT_ID`、`MICROSOFT_CLIENT_SECRET`、`MICROSOFT_TENANT_ID` |
| 誰可以進來 | `GOOGLE_ALLOWED_DOMAINS` 或 `GOOGLE_ALLOWED_EMAILS`（必填其一） | 該 tenant 的成員 |

再執行 `docker compose up -d`。正式網域請設定 `PUBLIC_URL`，並把 redirect URI 的開頭換成它。

- **第一個登入的帳號會接手單人模式的所有資料**，所以請自己先登入。
- 兩家帳號不會因為 email 相同就自動合併；登入後到「個人化」連結第二個帳號。
- 登入只確認身分，不會取得信件或雲端硬碟的權限，那是連接器的事。
- 登入有效 7 天，之後要重新向 Google 或 Microsoft 確認。

## 連接器

側欄 → 連接器 → 連接。

### 一鍵連接：管理者設定一次

Notion、Linear 不用設定。GitHub 和 Google Drive 需要管理者先登記一次，之後每個人按「連接」就會直接跳到同意頁，授權的是各自的帳號。

- **GitHub**：建立 [OAuth App](https://github.com/settings/applications/new)，Homepage 填 `http://localhost:8000`，callback 填
  `http://localhost:8000/oauth/be900b6daa968c602cb4ce29596b7d0d/callback`，再把 ID 和 secret 填入 `GITHUB_CLIENT_ID`、`GITHUB_CLIENT_SECRET`。
- **Google Drive**：沿用登入的 OAuth client。在同一個專案啟用 Drive API 與 Drive MCP API（[官方說明](https://developers.google.com/workspace/drive/api/guides/configure-mcp-server)），在 client 多加一個 redirect URI
  `http://localhost:8000/oauth/89a8000a68d759c68bfaeab5056d6734/callback`，再設定 `GOOGLE_DRIVE=true`。

正式網域請把開頭換成 `PUBLIC_URL`，後面不變。GitHub OAuth 沒有唯讀的 repo 權限：平台只開放唯讀工具，但憑證本身可以寫入。想限制到特定 repo，請按「選項」改用 token。

### 沒有設定時，每個人自己準備

| 服務 | 登入方式 | 事前準備 |
|---|---|---|
| GitHub | Fine-grained token（建議）或 OAuth App | 建立 token，只選要開放的 repo，權限用 Read-only |
| Google Drive | OAuth | 在 Google Cloud 啟用 Drive API 與 Drive MCP API，建立 OAuth client（[官方說明](https://developers.google.com/workspace/drive/api/guides/configure-mcp-server)） |
| Notion、Linear | OAuth（自動註冊） | 無 |
| DeepWiki、Microsoft Learn | 不需登入 | 無 |
| 自訂 MCP server | OAuth、token 或不需登入 | HTTPS 網址 |
| 本機的 MCP server | token 或不需登入 | 管理者把完整網址加入 `LOCAL_MCP_URLS` |

### 連接本機的 MCP server

連接器預設只能連公開的 HTTPS 網址。要連同一台電腦上的服務，在 `.env` 寫出完整網址再重啟，例如 [mini-smart-factory](https://github.com/happywecan/mini-smart-factory) 的唯讀查詢：

```
LOCAL_MCP_URLS=http://host.docker.internal:8100/mcp
```

然後到「連接器 → 自訂」填入同一個網址，登入方式選「不需登入」。網址必須完全相同，換 port 或路徑都會被擋；外掛與讀取網頁不受這個設定影響。
所有登入的使用者都能連到列出的服務，所以只列你願意讓每個人使用的。`host.docker.internal` 適用於 Docker Desktop。

模型仍然用 function calling 選工具；MCP 負責讓平台找到並呼叫外部服務的工具。
協定與 OAuth 使用官方 Python SDK（`mcp` 2.x，規格 2026-07-28，相容舊版 server）。
更換 `SECRET_KEY` 後，已儲存的憑證無法解密，需要重新連接。

## 架構

```
瀏覽器 ──SSE──> web (FastAPI) ──> Gemini API（對話、搜尋、embedding）
                  ├──> db（PostgreSQL + pgvector）
                  ├──OpenTelemetry──> observability（Grafana、Tempo、Loki、Prometheus）
                  ├──MCP + OAuth──> GitHub、Google Drive、Notion…
                  │ 內部網路
                  └──> runner ──docker.sock──> 一次性沙盒容器（每次執行一個）
```

| 檔案 | 內容 |
|---|---|
| `app/agent.py` | **從這裡開始讀**：agent loop、system prompt、歷史重建 |
| `app/tools.py` | 內建工具，新增工具只要在 `BUILTIN` 加一筆 |
| `app/extensions.py` | 技能與外掛的驗證、試跑、執行 |
| `app/connectors.py` | MCP client：目錄、OAuth、憑證加密、工具權限 |
| `app/approvals.py` | 暫停 agent，等使用者決定；問題存在資料庫，重啟後還在 |
| `app/auth.py` | 登入、session、誰可以進來 |
| `app/custom_agents.py` | 自訂 agent |
| `evals/` | 評測題目、檢查方式與基準分數 |
| `app/llm.py` | 唯一呼叫 Gemini 的地方 |
| `app/sandbox.py`、`app/runner_service.py`、`sandbox/` | 程式碼沙盒 |
| `app/safe_http.py` | 外掛對外連線的 SSRF 防護（外掛、MCP、OAuth 共用）與快取 |
| `app/db.py` | PostgreSQL 連線池；改 schema 請在 `app/migrations/` 新增檔案 |
| `app/knowledge.py` | 知識庫：切段、向量化、混合搜尋、背景處理 |
| `app/parsing.py` | 在沙盒裡解析 PDF、Word、Excel、網頁 |
| `app/web.py` | 網路搜尋與讀取網頁 |
| `app/turns.py` | 一次回覆的開始、停止、中途加入、重啟後接續 |
| `app/research.py` | 深入研究：並行搜尋、讀網頁、檢查缺口 |
| `app/schedules.py`、`app/scheduler.py` | 排程的時間計算、領取與執行 |
| `app/shares.py` | 分享用的唯讀副本與匯出 |
| `app/telemetry.py` | log、trace、指標的設定與遮蔽 |
| `app/config.py` | 模型清單、價格、各種上限 |

## 知識庫怎麼運作

1. 檔案在沙盒中轉成文字，切成約 900 字、前後重疊 150 字的段落。
2. 每段用 `gemini-embedding-2` 轉成 768 維向量，存進 pgvector（HNSW 索引）。
3. 搜尋時同時比對**語意**（向量）與**字詞**（全文檢索，中文以兩字一組切分），再用 RRF 合併排名。語意擅長換句話說，字詞擅長型號與代號。
4. 模型只能引用實際搜尋到的段落，點引用可以看原文。

## Log 與執行紀錄

開啟 http://localhost:3000 看儀表板，或點每次回覆下方的「執行紀錄」。

- Log 是每行一個 JSON，都帶有 `trace_id`，可以從一筆錯誤直接找到整個過程：`docker compose logs web -f`
- 使用 OpenTelemetry 標準。正式環境把 `OTEL_EXPORTER_OTLP_ENDPOINT` 指向公司的平台即可，程式不用改；內附的 Grafana 組合只適合開發。
- 預設**不記錄**對話內容與工具資料。除錯需要時設定 `TRACE_CONTENT=true`。

## 長對話怎麼處理

超過 30 輪或約 15 萬字時，舊訊息會由便宜的模型整理成摘要，最近 10 輪保留原文。畫面上仍看得到全部訊息。
編輯被摘要過的訊息時，摘要會作廢重做。

## 訊息版本與中斷接續

- 訊息是一棵樹（`messages.parent_id`），對話記住目前看的是哪一端（`leaf_id`）。編輯會多一個分支，模型只看得到目前這條路徑。
- 每次回覆是獨立的工作，關掉網頁不會停。網頁重新連上時，先補上錯過的事件，再接著即時顯示。
- 執行工具前後會把進度寫進 `runs`。重啟後：
  - 還沒決定的核准會用同一個問題再問一次。
  - 唯讀或重做也無妨的工具會重跑。
  - 其他工具**不會重跑**，而是告訴模型「結果未知」，避免重複寄信或重複開 issue。
- 目前限制為一個 `web` 行程。要多個行程，需要把事件改放到共用的地方，例如 Redis Streams。

## 評測

```bash
docker compose -f compose.test.yaml up -d --wait
uv run python -m evals.run                               # 每題 3 次，約 1 分鐘、US$0.1
uv run python -m evals.run --model gemini-3.8-flash      # 比較另一個模型
uv run python -m evals.run --save                        # 接受這次結果，成為新的基準
```

模型、prompt、工具、知識庫是真的；時間、搜尋結果和網頁是固定的，所以分數變化來自 agent 而不是外界。
題目在 `evals/cases.py`，大多來自實際犯過的錯。能用程式判斷的就用程式，其餘才交給另一個模型評分。安全題必須每次都過。
也可以在 GitHub Actions 手動執行 Evals，需要先加入 repository secret `GEMINI_API_KEY`。

## CI/CD

每次 push 與 PR 會執行：程式檢查、金鑰外洩掃描、測試（真的 PostgreSQL）、沙盒逃脫測試、整套服務啟動測試。
全部通過後，`main` 會發布以 commit SHA 標記的 image 到 GHCR。部署或退回到某個版本：

```bash
export TAG=<commit sha> SANDBOX_IMAGE=ghcr.io/happywecan/general-ai-agent-sandbox:$TAG
docker compose -f compose.yaml -f compose.release.yaml up -d
```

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
- **連接器憑證**：加密保存，不會傳給模型或瀏覽器；可行時採最小權限，預設唯讀。
- **工具權限**：只有目錄內服務標示為唯讀的工具會自動執行，其他都先詢問；自訂 server 的標示不採信，一律詢問。
- **開啟網址**：只有你提供、搜尋到或網頁中出現過的網址會自動開啟，AI 自己組的網址要先核准，避免資料夾帶在網址裡外洩。
- **預覽 AI 寫的網頁**：視為不可信程式，放在獨立來源的 iframe，讀不到本站資料，也禁止連網和跳轉。WebRTC 目前沒有瀏覽器規則可以封鎖，含機密資料的對話請先看原始碼再預覽。
- **分享**：只複製對話文字與網頁來源。連結的密鑰放在 `#` 後面，不會進入 log。知道連結的人都能看，可隨時取消。
- **排程**：AI 提議的排程要你核准。執行時若需要核准寫入動作而沒有人回應，12 小時後視為拒絕。
- **檔案解析**：上傳的文件和網頁只在沙盒裡解析。
- **工具定義固定**：server 改了工具內容，該工具的權限會重設，避免核准後被偷換。
- **防止資料外流**：對話讀過連接器或知識庫的資料後，HTTP 外掛每次連外都要核准。
- **HTTP 外掛**：只允許 HTTPS、固定網域、公開 IP，不跟隨重新導向，並鎖定已檢查的 IP。
- **網頁**：嚴格 CSP、DOMPurify、不載入外部圖片、CSRF 與 DNS rebinding 防護。

### 已知限制

- 對外開放前，需要設定登入，並在前面放一個提供 HTTPS 的反向代理（服務只綁定 `127.0.0.1`）。
- 還沒有角色權限、用量上限、管理後台，agent 也還不能分享給同事。
- Grafana 沒有接上登入，看得到所有人的執行紀錄，只給管理者使用。
- 從這一版退回登入功能之前的版本時，舊版寫入的訊息在再次升級後不會顯示。
- 容器與主機共用 kernel，若要執行陌生人的程式碼，請改用 gVisor 或 microVM。
- Prompt injection 無法完全避免。檔案、issue、文件裡都可能藏有指令，核准寫入動作前請看清楚內容；把寫入工具設成「一律允許」會失去這層保護。
- 連接器、知識庫的內容會送給 Gemini API 處理。Google 的免費方案會用這些內容改進產品，付費方案不會。
- 若公開營運，Google 搜尋的使用條款要求顯示指定的搜尋建議元件，目前只以連結呈現查詢字詞。
- 掃描成圖片的 PDF 沒有文字，無法加入知識庫。
