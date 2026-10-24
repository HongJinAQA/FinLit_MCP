# FinLit-MCP：System 1

給台灣大學生問理財問題的聊天助教。System 1 是快速原型：用 Cloudflare Workers AI 的免費額度回答問題，搭配知識庫檢索（naive RAG），每一輪問答都記錄在 SQLite，作為之後 System 2 的比較基準。

完整規格見 [docs/architecture_s1.md](docs/architecture_s1.md)，開發規則見 [CLAUDE.md](CLAUDE.md)。

## 需要準備

- Python 3.11 以上
- Git，以及這個私有儲存庫的存取權限
- Cloudflare 帳號的 **Account ID** 與 **API Token**（建立 Token 時權限勾選 Workers AI）

## 安裝步驟

以下指令都在專案根目錄執行。Windows 用 PowerShell，macOS / Linux 用終端機。

### 1. 下載專案

```
git clone https://github.com/HongJinAQA/FinLit_MCP.git
cd FinLit_MCP
```

### 2. 建立虛擬環境並安裝套件

Windows：

```
python -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

macOS / Linux（若 `python` 指令不存在，改用 `python3`）：

```
python -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

之後的指令都直接用 `.venv` 裡的直譯器執行，不需要先 activate。以下以 Windows 寫法為例，macOS / Linux 請把 `.venv\Scripts\python.exe` 換成 `.venv/bin/python`。

### 3. 填入 Cloudflare 金鑰

把 `.env.example` 複製成 `.env`：

```
copy .env.example .env      # Windows
cp .env.example .env        # macOS / Linux
```

打開 `.env`，填入自己的金鑰：

```
CF_ACCOUNT_ID=你的 Account ID
CF_API_TOKEN=你的 API Token
```

`.env` 已列在 `.gitignore`，不會被提交。**不要把金鑰貼到程式碼、對話或 commit 裡**；若金鑰外洩，要到 Cloudflare 撤銷並重新產生。

### 4. 建立知識庫向量庫

```
.venv\Scripts\python.exe scripts/ingest_docs.py
```

成功時會印出文件數與段落數，例如 `文件數：3，段落數：19`。重複執行不會重複寫入；`data/docs/` 的文件有變動時再執行一次即可。

### 5. 確認安裝成功

```
.venv\Scripts\python.exe -m pytest
```

全部通過即可。這些單元測試不會連線 Cloudflare。若要確認金鑰與連線正常，可以再跑連線測試（會用到少量免費額度）：

```
.venv\Scripts\python.exe -m pytest -m live -s
```

## 啟動聊天介面

```
.venv\Scripts\python.exe -m streamlit run app.py
```

瀏覽器會自動開啟 http://localhost:8501；若沒有自動開啟，手動貼上這個網址。

- **展示帳號**：側欄可切換 `demo-ya` 與 `demo-che`，紀錄會寫入對應的 user_id。
- **清除對話**：清空畫面並開始新的對話（新的 session_id）。
- **引用段落與耗時**：每則回答下方可展開，查看引用的段落標題與耗時。
- 每一輪問答都記錄在 `data/finlit.db` 的 `turns` 資料表。

## 免費額度

Cloudflare Workers AI 每天免費 10,000 Neurons，台灣時間早上 8 點重置；用完後請求會直接失敗，不會自動扣款。額度用完時，聊天介面會顯示「今日免費額度已用完」，隔天 8 點後即可繼續使用。

## 常見問題

- **出現「缺少金鑰：CF_ACCOUNT_ID、CF_API_TOKEN」**：還沒建立 `.env`，或金鑰沒有填。照步驟 3 處理。
- **回答都沒有引用段落**：向量庫還沒建立，執行步驟 4。
- **PowerShell 顯示系統已停用指令碼執行**：本專案的指令不需要 activate，照上面直接用 `.venv\Scripts\python.exe` 執行即可。

## 專案結構

```
├── app.py                  # Streamlit 介面（只負責畫面）
├── config.yaml             # 模型、生成參數、檢索與路徑設定
├── shared/                 # System 1 與 System 2 共用：設定、資料結構、LLM 連線、向量、資料庫
├── system1/                # 檢索、提示詞組裝、answer() 問答核心、系統提示詞
├── scripts/ingest_docs.py  # 知識庫文件 → 切段 → 向量庫
├── data/docs/              # 知識庫文件（Markdown）
├── tests/                  # 單元測試與連線測試
└── docs/                   # 系統架構書
```
