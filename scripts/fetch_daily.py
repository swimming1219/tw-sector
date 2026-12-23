#!/usr/bin/env python3
"""每日收盤後抓上市（證交所）＋上櫃（櫃買中心）全部個股收盤資料，存成精簡 JSON。

輸出：
  data/YYYYMMDD.json  當日資料 {"date","generated","taiex":{...},"s":{code:[名稱,收盤,漲跌幅%,成交額(百萬),漲停1/跌停-1/0]}}
  data/index.json     {"dates":[新→舊], "updated": ISO 時間}
只保留最近 KEEP_DAYS 個交易日。
"""
import gzip, json, os, re, sys, time, urllib.request
from datetime import datetime, timezone, timedelta

TWSE_STOCKS = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_INDEX = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
TWSE_COMPANY = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"      # 上市公司基本資料（含產業別）
TPEX_COMPANY = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"  # 上櫃公司基本資料（含產業別）
TWSE_WEB = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TWSE_WEB_OLD = "https://www.twse.com.tw/exchangeReport/MI_INDEX"
TPEX_STOCKS = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_BACKUP = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"  # 備用來源
TPEX_WEB = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"   # 上櫃指定日期收盤行情（回補歷史用）
KEEP_DAYS = 250  # 約一年
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
MOCK = os.environ.get("MOCK_DIR")  # 測試用：從本機檔案讀
CODE_RE = re.compile(r"^[1-9]\d{3}$")  # 一般個股（排除 ETF、權證等）
TW = timezone(timedelta(hours=8))
PAUSE = 4  # 回補時每次查詢的間隔秒數，避免被限流


def _download(url, timeout):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",  # 壓縮傳輸，櫃買資料可從約 5MB 降到幾百 KB
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8-sig"))


def get(url, tries=4, timeout=90, wait=15):
    """下載 JSON；逾時或連線失敗會等一下再重試。"""
    if MOCK:
        with open(os.path.join(MOCK, url.rsplit("/", 1)[1] + ".json"), encoding="utf-8") as f:
            return json.load(f)
    last = None
    for i in range(tries):
        try:
            return _download(url, timeout)
        except Exception as e:
            last = e
            print(f"讀取失敗（第 {i + 1} 次）：{url} → {e}")
            if i < tries - 1:
                time.sleep(wait * (i + 1))
    raise last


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


def strip_html(x):
    return re.sub(r"<[^>]*>", "", str(x)).strip()


def twse_tables(j):
    """相容新舊兩種格式：tables:[{fields,data}] 或 fields1/data1…"""
    if isinstance(j.get("tables"), list):
        for t in j["tables"]:
            if isinstance(t, dict) and t.get("fields") and t.get("data"):
                yield t["fields"], t["data"]
    for k, v in j.items():
        m = re.match(r"^fields(\d+)$", k)
        if m and j.get("data" + m.group(1)):
            yield v, j["data" + m.group(1)]


def twse_from_website(ymd, strict=False):
    """證交所網站的『每日收盤行情』，收盤後約 14:30 就有，比 OpenAPI 早。
    strict=True 時，連不上會丟出錯誤（才不會誤當成休市日）。"""
    err = None
    for url in (f"{TWSE_WEB}?date={ymd}&type=ALLBUT0999&response=json",
                f"{TWSE_WEB_OLD}?response=json&date={ymd}&type=ALLBUT0999"):
        try:
            j = get(url, tries=2)
        except Exception as e:
            print("證交所網站讀取失敗：", e)
            err = e
            continue
        if str(j.get("stat", "")).upper() != "OK":
            print("證交所網站沒有這天的資料：", ymd, j.get("stat"))
            return None, None
        stocks, taiex = {}, None
        for fields, data in twse_tables(j):
            f = [strip_html(x) for x in fields]
            if "證券代號" in f and "收盤價" in f:
                ic, inm, icl, isg, idf = f.index("證券代號"), f.index("證券名稱"), f.index("收盤價"), f.index("漲跌(+/-)"), f.index("漲跌價差")
                iv = f.index("成交金額") if "成交金額" in f else None
                for r in data:
                    code = strip_html(r[ic])
                    if not CODE_RE.match(code):
                        continue
                    sign_txt = strip_html(r[isg])
                    diff = num(r[idf])
                    if diff is None:
                        continue
                    chg = -diff if "-" in sign_txt else diff if "+" in sign_txt else 0.0
                    x = row(strip_html(r[inm]), num(r[icl]), chg, num(r[iv]) if iv is not None else 0)
                    if x:
                        stocks[code] = x + ["t"]
            elif "指數" in f and "收盤指數" in f and taiex is None:
                for r in data:
                    if strip_html(r[f.index("指數")]) == "發行量加權股價指數":
                        c = num(r[f.index("收盤指數")])
                        sg = strip_html(r[f.index("漲跌(+/-)")]) if "漲跌(+/-)" in f else ""
                        sign = -1 if "-" in sg else 1
                        pts = num(r[f.index("漲跌點數")]) if "漲跌點數" in f else 0
                        pk = next((k for k in f if k.startswith("漲跌百分比")), None)
                        pct = num(r[f.index(pk)]) if pk else 0
                        if c:
                            taiex = {"c": c, "chg": sign * abs(pts or 0), "pct": sign * abs(pct or 0)}
        if stocks:
            return stocks, taiex
    if strict and err:
        raise err
    return None, None


def twse_from_openapi():
    stocks, d = {}, set()
    for r in get(TWSE_STOCKS):
        code = str(r.get("Code", "")).strip()
        if not CODE_RE.match(code):
            continue
        x = row(str(r.get("Name", "")), num(r.get("ClosingPrice")), num(r.get("Change")), num(r.get("TradeValue")))
        if x:
            stocks[code] = x + ["t"]
            d.add(roc_to_ymd(r.get("Date", "")))
    date = max(d) if d else ""
    taiex = None
    try:
        for r in get(TWSE_INDEX):
            if str(r.get("指數", "")).strip() == "發行量加權股價指數" and roc_to_ymd(r.get("日期", "")) in ("", date):
                c, pts, pct = num(r.get("收盤指數")), num(r.get("漲跌點數")), num(r.get("漲跌百分比"))
                sign = -1 if str(r.get("漲跌", "")).strip() == "-" else 1
                if c:
                    taiex = {"c": c, "chg": sign * abs(pts or 0), "pct": sign * abs(pct or 0)}
                break
    except Exception as e:
        print("加權指數讀取失敗：", e)
    return stocks, taiex, date


def tpex_latest():
    rows = []
    for src in (TPEX_STOCKS, TPEX_BACKUP):
        try:
            rows = get(src)
            if rows:
                break
        except Exception as e:
            print(f"上櫃資料來源失敗：{src} → {e}")
    stocks, d = {}, set()
    for r in rows:
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        if not CODE_RE.match(code):
            continue
        x = row(str(r.get("CompanyName", "")), num(r.get("Close")), num(r.get("Change")), num(r.get("TransactionAmount")))
        if x:
            stocks[code] = x + ["o"]
            d.add(roc_to_ymd(r.get("Date", "")))
    return stocks, (max(d) if d else "")


INDUSTRY = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維", "05": "電機機械", "06": "電器電纜",
    "08": "玻璃陶瓷", "09": "造紙工業", "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造業",
    "15": "航運業", "16": "觀光餐旅", "17": "金融保險業", "18": "貿易百貨業", "20": "其他業", "21": "化學工業",
    "22": "生技醫療業", "23": "油電燃氣業", "24": "半導體業", "25": "電腦及週邊設備業", "26": "光電業",
    "27": "通信網路業", "28": "電子零組件業", "29": "電子通路業", "30": "資訊服務業", "31": "其他電子業",
    "32": "文化創意業", "33": "農業科技業", "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
}


def update_industry(codes):
    """有新上市櫃股票時，更新官方產業分類。一天最多查一次；失敗不影響收盤資料。"""
    path = os.path.join(DATA, "industry.json")
    old = {"checked": "", "map": {}}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
    today = datetime.now(TW).strftime("%Y%m%d")
    if old["checked"] == today or not set(codes) - set(old["map"]):
        return
    new, ok = dict(old["map"]), True
    for url, ck, ik in ((TWSE_COMPANY, "公司代號", "產業別"), (TPEX_COMPANY, "SecuritiesCompanyCode", "SecuritiesIndustryCode")):
        try:
            for r in get(url, tries=2):
                name = INDUSTRY.get(str(r.get(ik, "")).strip().zfill(2))
                code = str(r.get(ck, "")).strip()
                if name and CODE_RE.match(code):
                    new[code] = name
        except Exception as e:
            ok = False
            print("產業分類讀取失敗（不影響收盤資料）：", e)
    if new:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"checked": today if ok else "", "map": new}, f, ensure_ascii=False, separators=(",", ":"))
        print(f"產業分類已更新：{len(new)} 檔")


def tpex_from_website(ymd):
    """櫃買中心網站指定日期的收盤行情。"""
    j = get(f"{TPEX_WEB}?date={ymd[:4]}/{ymd[4:6]}/{ymd[6:]}&type=EW&response=json", tries=8, wait=3)  # 常傳到一半斷線，多試幾次
    if j.get("date") and roc_to_ymd(j["date"]) not in ("", ymd):
        print(f"上櫃回傳的日期不符：要 {ymd}，拿到 {j['date']}")
        return None
    for t in j.get("tables") or []:
        f = [re.sub(r"\s", "", strip_html(x)) for x in t.get("fields") or []]
        col = lambda *names: next((i for n in names for i, x in enumerate(f) if x.startswith(n)), None)
        ic, inm, icl, ich, iv = col("代號"), col("名稱"), col("收盤"), col("漲跌"), col("成交金額")
        if None in (ic, inm, icl, ich):
            continue
        stocks = {}
        for r in t.get("data") or []:
            code = strip_html(r[ic])
            if not CODE_RE.match(code):
                continue
            chg = num(strip_html(r[ich]).replace("+", "").replace(" ", ""))
            x = row(strip_html(r[inm]), num(r[icl]), chg, num(r[iv]) if iv is not None else 0)
            if x:
                stocks[code] = x + ["o"]
        if stocks:
            return stocks
    return None


def list_days():
    return sorted([f[:8] for f in os.listdir(DATA) if re.match(r"^\d{8}\.json$", f)], reverse=True)


def write_index(updated=None):
    days = list_days()
    path = os.path.join(DATA, "index.json")
    if updated is None:  # 回補時沿用最新一天的更新時間
        with open(os.path.join(DATA, f"{days[0]}.json"), encoding="utf-8") as f:
            updated = json.load(f)["generated"]
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"dates": days[:KEEP_DAYS], "updated": updated}, f, ensure_ascii=False)


def backfill(want):
    """往回補歷史資料，直到總共有 want 個交易日。已有的日期會跳過，中斷了可以再跑一次接著補。"""
    want = min(want, KEEP_DAYS)
    have = set(list_days())
    if not have:
        sys.exit("請先執行一次一般更新，再回補歷史")
    latest = max(have)
    day = datetime.strptime(latest, "%Y%m%d")
    count, fails, added = 1, 0, 0
    limit = want * 2 + 30  # 最多往回看的日曆天數，避免無限迴圈
    while count < want and limit > 0:
        limit -= 1
        day -= timedelta(days=1)
        ymd = day.strftime("%Y%m%d")
        if day.weekday() >= 5:
            continue
        if ymd in have:
            count += 1
            continue
        time.sleep(PAUSE)
        try:
            tw, taiex = twse_from_website(ymd, strict=True)
            if not tw:
                continue  # 休市日
            time.sleep(PAUSE)
            tp = tpex_from_website(ymd)
        except Exception as e:
            print(f"{ymd} 失敗：{e}")
            tp = None
        if not tp:
            fails += 1
            print(f"{ymd} 資料不完整，跳過")
            if fails >= 5:
                print("連續失敗 5 天，先停止；已補好的會保留")
                break
            continue
        fails = 0
        out = {"date": ymd, "generated": datetime.now(TW).strftime("%Y-%m-%d %H:%M"), "taiex": taiex, "partial": "", "s": {**tw, **tp}}
        with open(os.path.join(DATA, f"{ymd}.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        count += 1
        added += 1
        print(f"已回補 {ymd}：上市 {len(tw)} 檔、上櫃 {len(tp)} 檔")
    write_index()
    print(f"回補完成：新增 {added} 天，目前共 {len(list_days())} 個交易日")


def main():
    today = datetime.now(TW).strftime("%Y%m%d")

    # 上市：先抓證交所網站當天的收盤行情，沒有再用 OpenAPI（OpenAPI 常常晚上才更新）
    tw_stocks, taiex, tw_date = None, None, ""
    if not MOCK:
        tw_stocks, taiex = twse_from_website(today)
        if tw_stocks:
            tw_date = today
    if not tw_stocks:
        tw_stocks, taiex, tw_date = twse_from_openapi()

    tp_stocks, tp_date = tpex_latest()
    print(f"上市資料日期 {tw_date or '無'}（{len(tw_stocks)} 檔）；上櫃資料日期 {tp_date or '無'}（{len(tp_stocks)} 檔）")

    date = max(tw_date, tp_date)
    if not date:
        sys.exit("上市、上櫃都抓不到資料")
    stocks = {}
    if tw_date == date:
        stocks.update(tw_stocks)
    else:
        taiex = None
    if tp_date == date:
        stocks.update(tp_stocks)
    partial = "" if (tw_date == date and tp_date == date) else ("缺上市" if tw_date != date else "缺上櫃")

    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, f"{date}.json")
    if partial and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            if not json.load(f).get("partial"):
                print("這天已有完整資料，不覆蓋")
                return

    out = {"date": date, "generated": datetime.now(TW).strftime("%Y-%m-%d %H:%M"), "taiex": taiex, "partial": partial, "s": stocks}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))

    days = list_days()
    # 比最新日更早、又不完整的資料已無法補齊，刪掉以免影響名次比較
    for d in days[1:]:
        with open(os.path.join(DATA, f"{d}.json"), encoding="utf-8") as f:
            if json.load(f).get("partial"):
                os.remove(os.path.join(DATA, f"{d}.json"))
                print("移除不完整的舊資料：", d)
    for old in list_days()[KEEP_DAYS:]:
        os.remove(os.path.join(DATA, f"{old}.json"))
    write_index(out["generated"])
    print(f"已寫入 {date}：{len(stocks)} 檔" + (f"（{partial}）" if partial else ""))
    try:
        update_industry(stocks)
    except Exception as e:
        print("產業分類更新失敗（不影響收盤資料）：", e)


if __name__ == "__main__":
    main()
    n = os.environ.get("BACKFILL_DAYS", "").strip()
    if n.isdigit() and int(n) > 1:
        backfill(int(n))
