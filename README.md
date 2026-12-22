# 台股主流族群（收盤版）

每個交易日收盤後，GitHub 會自動抓證交所＋櫃買中心的收盤資料存到 `data/`，
網頁（GitHub Pages）讀這些資料，計算各族群的漲幅排名。

- `index.html`：App 網頁（族群排名、族群明細、自選股、編輯族群）
- `scripts/fetch_daily.py`：抓收盤資料的程式
- `.github/workflows/daily.yml`：自動排程（台灣時間週一至週五 15:50、17:50、20:50）
- `data/`：每日資料（自動產生，保留近 30 個交易日）

手動更新：GitHub → Actions → 「每日收盤資料」→ Run workflow
