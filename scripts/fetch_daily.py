#!/usr/bin/env python3
"""每日收盤後抓上市（證交所）＋上櫃（櫃買中心）全部個股收盤資料，存成精簡 JSON。

輸出：
  data/YYYYMMDD.json  當日資料 {"date","generated","taiex":{...},"s":{code:[名稱,收盤,漲跌幅%,成交額(百萬),漲停1/跌停-1/0]}}
  data/index.json     {"dates":[新→舊], "updated": ISO 時間}
只保留最近 KEEP_DAYS 個交易日。
"""
import json, os, re, sys, urllib.request
from datetime import datetime, timezone, timedelta

TWSE_STOCKS = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_INDEX = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
TPEX_STOCKS = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
KEEP_DAYS = 30
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
MOCK = os.environ.get("MOCK_DIR")  # 測試用：從本機檔案讀
CODE_RE = re.compile(r"^[1-9]\d{3}$")  # 一般個股（排除 ETF、權證等）
TW = timezone(timedelta(hours=8))


def get(url):
    if MOCK:
        with open(os.path.join(MOCK, url.rsplit("/", 1)[1] + ".json"), encoding="utf-8") as f:
            return json.load(f)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 tw-sector-tracker", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8-sig"))


def num(s):
    try:
        x = float(str(s).replace(",", "").strip())
        return x
    except (ValueError, TypeError):
        return None


def roc_to_ymd(s):
    s = str(s).strip().replace("/", "")
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911}{s[3:]}"
    if len(s) == 8 and s.isdigit():
        return s
    return ""


def tick(p):
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def limit_flag(close, prev):
    """以昨收推算漲跌停價（±10%，依升降單位取整）。"""
    if not prev or prev <= 0:
        return 0
    up_raw = prev * 1.1
    t = tick(up_raw)
    up = int(up_raw / t + 1e-9) * t
    dn_raw = prev * 0.9
    t2 = tick(dn_raw)
    dn = -int(-dn_raw / t2 + 1e-9) * t2
    if close >= up - t / 2:
        return 1
    if close <= dn + t2 / 2:
        return -1
    return 0


def row(name, close, change, value):
    if close is None or close <= 0 or change is None:
        return None
    prev = close - change
    pct = round(change / prev * 100, 2) if prev > 0 else 0.0
    return [name.strip(), close, pct, round((value or 0) / 1e6), limit_flag(close, prev)]


def main():
    stocks, dates = {}, set()

    for r in get(TWSE_STOCKS):
        code = str(r.get("Code", "")).strip()
        if not CODE_RE.match(code):
            continue
        x = row(str(r.get("Name", "")), num(r.get("ClosingPrice")), num(r.get("Change")), num(r.get("TradeValue")))
        if x:
            stocks[code] = x + ["t"]
            dates.add(("twse", roc_to_ymd(r.get("Date", ""))))

    for r in get(TPEX_STOCKS):
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        if not CODE_RE.match(code):
            continue
        x = row(str(r.get("CompanyName", "")), num(r.get("Close")), num(r.get("Change")), num(r.get("TransactionAmount")))
        if x:
            stocks[code] = x + ["o"]
            dates.add(("tpex", roc_to_ymd(r.get("Date", ""))))

    twse_d = sorted({d for m, d in dates if m == "twse" and d})
    tpex_d = sorted({d for m, d in dates if m == "tpex" and d})
    if not twse_d or not tpex_d:
        sys.exit("抓不到上市或上櫃資料")
    if twse_d[-1] != tpex_d[-1]:
        # 兩邊還沒同步到同一天（通常是櫃買較晚更新），等下一次排程
        print(f"日期不一致：上市 {twse_d[-1]}、上櫃 {tpex_d[-1]}，本次不寫入")
        return
    date = twse_d[-1]

    taiex = None
    try:
        for r in get(TWSE_INDEX):
            if str(r.get("指數", "")).strip() == "發行量加權股價指數":
                c, pts, pct = num(r.get("收盤指數")), num(r.get("漲跌點數")), num(r.get("漲跌百分比"))
                sign = -1 if str(r.get("漲跌", "")).strip() == "-" else 1
                if c:
                    taiex = {"c": c, "chg": sign * abs(pts or 0), "pct": sign * abs(pct or 0)}
                break
    except Exception as e:  # 指數抓不到不影響主流程
        print("加權指數讀取失敗：", e)

    os.makedirs(DATA, exist_ok=True)
    out = {"date": date, "generated": datetime.now(TW).strftime("%Y-%m-%d %H:%M"), "taiex": taiex, "s": stocks}
    with open(os.path.join(DATA, f"{date}.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))

    days = sorted([f[:8] for f in os.listdir(DATA) if re.match(r"^\d{8}\.json$", f)], reverse=True)
    for old in days[KEEP_DAYS:]:
        os.remove(os.path.join(DATA, f"{old}.json"))
    with open(os.path.join(DATA, "index.json"), "w", encoding="utf-8") as f:
        json.dump({"dates": days[:KEEP_DAYS], "updated": out["generated"]}, f, ensure_ascii=False)
    print(f"已寫入 {date}：{len(stocks)} 檔")


if __name__ == "__main__":
    main()
