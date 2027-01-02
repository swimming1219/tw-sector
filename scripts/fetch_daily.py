#!/usr/bin/env python3
"""每日收盤後抓上市（證交所）＋上櫃（櫃買中心）全部個股收盤資料，存成精簡 JSON。

輸出：
  data/YYYYMMDD.json  當日資料 {"date","generated","taiex":{...},"s":{code:[名稱,收盤,漲跌幅%,成交額(百萬),漲停1/跌停-1/0]}}
  data/index.json     {"dates":[新→舊], "updated": ISO 時間}
只保留最近 KEEP_DAYS 個交易日。
"""
import csv, gzip, io, json, os, re, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timezone, timedelta

TWSE_STOCKS = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_INDEX = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
TWSE_COMPANY = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"      # 上市公司基本資料（含產業別）
TPEX_COMPANY = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"  # 上櫃公司基本資料（含產業別）
TWSE_PE = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"     # 上市本益比、殖利率、淨值比
TPEX_PE = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
TWSE_REV = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"          # 上市每月營收
TPEX_REV = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TWSE_INST = "https://www.twse.com.tw/rwd/zh/fund/T86"                    # 上市三大法人買賣超
TPEX_INST = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
TDCC = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"                  # 集保戶股權分散表（只有最新一週）
TDCC_ARCHIVE = "https://github.com/wirelessr/tdcc-opendata-archive"      # 歷史週的公開備份（集保原始檔）
TWSE_WEB = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TWSE_WEB_OLD = "https://www.twse.com.tw/exchangeReport/MI_INDEX"
TPEX_STOCKS = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_BACKUP = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"  # 備用來源
TPEX_WEB = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"   # 上櫃指定日期收盤行情（回補歷史用）
KEEP_DAYS = 250  # 約一年
INST_DAYS = 130  # 三大法人保留的交易日數（約半年，內部大戶要用）
INST_PER_RUN = 15  # 平常每次執行最多補幾天法人資料（回補欄位填大於 5 的數字時不限）
REV_MONTHS = 6   # 月營收保留的月數
HOLD_WEEKS = 52  # 股權分散表保留的週數
HSUM_WEEKS = 13  # 族群大戶增減用的摘要週數
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
MOCK = os.environ.get("MOCK_DIR")  # 測試用：從本機檔案讀
CODE_RE = re.compile(r"^[1-9]\d{3}$")  # 一般個股（排除 ETF、權證等）
TW = timezone(timedelta(hours=8))
PAUSE = 4  # 回補時每次查詢的間隔秒數，避免被限流


def _download(url, timeout, text=False):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",  # 壓縮傳輸，櫃買資料可從約 5MB 降到幾百 KB
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
    raw = raw.decode("utf-8-sig")
    return raw if text else json.loads(raw)


def get(url, tries=4, timeout=90, wait=15, text=False):
    """下載 JSON；逾時或連線失敗會等一下再重試。"""
    if MOCK:
        with open(os.path.join(MOCK, url.rsplit("/", 1)[1] + ".json"), encoding="utf-8") as f:
            return json.load(f)
    last = None
    for i in range(tries):
        try:
            return _download(url, timeout, text) if text else _download(url, timeout)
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


def chg_num(s):
    """漲跌欄位；除權息日官方只寫「除息」「除權」而沒有數字，當作平盤，股票才不會整檔消失。"""
    t = re.sub(r"<[^>]*>|\s|\+", "", str(s))
    x = num(t)
    return 0.0 if x is None and "除" in t else x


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
        x = row(str(r.get("CompanyName", "")), num(r.get("Close")), chg_num(r.get("Change")), num(r.get("TransactionAmount")))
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
            chg = chg_num(r[ich])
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


def load_json(name, default):
    path = os.path.join(DATA, name)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(name, obj):
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def update_fundamentals():
    """本益比／殖利率／淨值比、每月營收 → data/fund.json。每個市場各自更新，一邊失敗不影響另一邊。"""
    fund = load_json("fund.json", {})
    pe, rev = fund.setdefault("pe", {}), fund.setdefault("rev", {})
    pe_date, checked = fund.setdefault("pe_date", {}), fund.setdefault("rev_checked", {})
    latest, today = list_days()[0], datetime.now(TW).strftime("%Y%m%d")

    for mk, url, kc, k1, k2, k3 in (
        ("t", TWSE_PE, "Code", "PEratio", "DividendYield", "PBratio"),
        ("o", TPEX_PE, "SecuritiesCompanyCode", "PriceEarningRatio", "YieldRatio", "PriceBookRatio")):
        if pe_date.get(mk, "") >= latest:
            continue
        try:
            n, d = 0, ""
            for r in get(url, tries=4, wait=5):
                code = str(r.get(kc, "")).strip()
                if CODE_RE.match(code):
                    pe[code] = [num(r.get(k1)), num(r.get(k2)), num(r.get(k3))]
                    d = max(d, roc_to_ymd(r.get("Date", "")))
                    n += 1
            pe_date[mk] = d
            print(f"本益比（{'上市' if mk == 't' else '上櫃'}）：{n} 檔，資料日期 {d}")
        except Exception as e:
            print("本益比讀取失敗（不影響收盤資料）：", e)

    def pick(r, *words):
        return next((v for k, v in r.items() if all(w in k for w in words)), None)

    for mk, url in (("t", TWSE_REV), ("o", TPEX_REV)):
        if checked.get(mk) == today:
            continue
        try:
            n = 0
            for r in get(url, tries=4, wait=5):
                code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                ym = str(r.get("資料年月") or "").strip()
                cur = num(r.get("營業收入-當月營收"))
                if not CODE_RE.match(code) or not re.match(r"^\d{5}$", ym) or cur is None:
                    continue
                rd = lambda v: None if num(v) is None else round(num(v), 1)
                # [年月, 當月營收(百萬), 月增%, 年增%, 累計年增%]；官方單位為千元
                item = [f"{int(ym[:3]) + 1911}{ym[3:]}", round(cur / 1000, 1), rd(pick(r, "上月比較增減")),
                        rd(pick(r, "去年同月增減")), rd(pick(r, "累計", "前期比較增減"))]
                hist = [x for x in rev.get(code, []) if x[0] != item[0]] + [item]
                rev[code] = sorted(hist, reverse=True)[:REV_MONTHS]
                n += 1
            if n:
                checked[mk] = today
            print(f"月營收（{'上市' if mk == 't' else '上櫃'}）：{n} 檔")
        except Exception as e:
            print("月營收讀取失敗（不影響收盤資料）：", e)
    save_json("fund.json", fund)


def inst_twse(ymd):
    j = get(f"{TWSE_INST}?date={ymd}&selectType=ALLBUT0999&response=json", tries=3, wait=5)
    if str(j.get("stat", "")).upper() != "OK" or str(j.get("date", ymd)) != ymd:
        return None
    f = [strip_html(x) for x in j.get("fields") or []]
    ix = lambda n: f.index(n)
    cols = (ix("外陸資買賣超股數(不含外資自營商)"), ix("外資自營商買賣超股數"), ix("投信買賣超股數"), ix("自營商買賣超股數"), ix("三大法人買賣超股數"))
    rows = []
    for r in j.get("data") or []:
        a, b, c, d, t = (num(r[i]) or 0 for i in cols)
        rows.append((strip_html(r[ix("證券代號")]), a + b, c, d, t))
    return rows


def inst_tpex(ymd):
    j = get(f"{TPEX_INST}?type=Daily&sect=EW&date={ymd[:4]}/{ymd[4:6]}/{ymd[6:]}&response=json", tries=8, wait=3)
    if j.get("date") and roc_to_ymd(j["date"]) not in ("", ymd):
        return None
    for t in j.get("tables") or []:
        data = t.get("data") or []
        if data and len(data[0]) >= 24:
            # 欄名重複，只能依位置：外資合計 10、投信 13、自營合計 22、三大法人合計 23
            return [(strip_html(r[0]), num(r[10]) or 0, num(r[13]) or 0, num(r[22]) or 0, num(r[23]) or 0) for r in data]
    return None


def update_inst():
    """三大法人買賣超（張）→ data/inst/<日期>.json，data/inst.json 記錄哪些日期已有。缺的自動補。"""
    inst = load_json("inst.json", {"have": {}})
    os.makedirs(os.path.join(DATA, "inst"), exist_ok=True)
    for d, v in inst.pop("d", {}).items():  # 舊版是全部放在一個檔案，轉成一天一檔
        save_json(f"inst/{d}.json", v)
    days = list_days()[:INST_DAYS]
    have = {k: v for k, v in inst["have"].items() if k in days and os.path.exists(os.path.join(DATA, "inst", f"{k}.json"))}
    for fn in os.listdir(os.path.join(DATA, "inst")):
        if fn[:8] not in have:
            os.remove(os.path.join(DATA, "inst", fn))
    n = os.environ.get("BACKFILL_DAYS", "").strip()
    cap = INST_DAYS if n.isdigit() and int(n) > 5 else INST_PER_RUN
    for mk, fn, label in (("t", inst_twse, "上市"), ("o", inst_tpex, "上櫃")):
        fails = 0
        for ymd in [d for d in days if mk not in have.get(d, "")][:cap]:
            time.sleep(PAUSE)
            try:
                rows = fn(ymd)
            except Exception as e:
                print(f"三大法人 {label} {ymd} 失敗：{e}")
                fails += 1
                if fails >= 3:
                    break
                continue
            if not rows:
                print(f"三大法人 {label} {ymd} 尚未公布")
                continue
            # 核對三者相加等於官方合計，避免欄位改版時存進錯的數字
            good = sum(1 for r in rows if abs(r[1] + r[2] + r[3] - r[4]) < 1)
            if good < len(rows) * 0.95:
                print(f"三大法人 {label} {ymd} 欄位對不上（{good}/{len(rows)}），不寫入")
                break
            day = load_json(f"inst/{ymd}.json", {}) if ymd in have else {}
            for code, a, b, c, _ in rows:
                v = [round(x / 1000) for x in (a, b, c)]
                if CODE_RE.match(code) and any(v):
                    day[code] = v
            save_json(f"inst/{ymd}.json", day)
            have[ymd] = have.get(ymd, "") + mk
            print(f"三大法人 {label} {ymd}：{len(rows)} 筆")
    save_json("inst.json", {"have": have})
    full = sum(1 for v in have.values() if len(v) == 2)
    print(f"三大法人：目前共 {full} 個交易日（目標 {len(days)}）")


def parse_tdcc(text):
    """集保 CSV → (日期, {代號: [15 級占比%, 15 級人數]}, {代號: [400 張以上張數, 1000 張以上張數, 集保總張數]})。
    人數加總對不上合計的股票不收。"""
    date, tmp = "", {}
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 6 or not CODE_RE.match(r[1].strip()):
            continue
        try:
            lv, people, shares, pct = int(r[2]), int(r[3]), int(r[4]), float(r[5])
        except ValueError:
            continue
        date = r[0].strip()
        tmp.setdefault(r[1].strip(), {})[lv] = (people, pct, shares)
    out, raw = {}, {}
    for code, L in tmp.items():
        if all(i in L for i in range(1, 16)) and 17 in L and sum(L[i][0] for i in range(1, 16)) == L[17][0]:
            out[code] = [L[i][1] for i in range(1, 16)] + [L[i][0] for i in range(1, 16)]
            raw[code] = [round(sum(L[i][2] for i in range(12, 16)) / 1000, 1), round(L[15][2] / 1000, 1), round(L[17][2] / 1000, 1)]
    if not re.match(r"^20\d{6}$", date) or len(out) < 1000:
        raise ValueError(f"集保資料不完整（日期 {date or '無'}，{len(out)} 檔）")
    return date, out, raw


def tdcc_archive(skip):
    """從公開備份取回過去各週的原始檔（只讀 CSV，不執行裡面的任何程式）。"""
    weeks = {}
    oldest = (datetime.now(TW) - timedelta(days=7 * HOLD_WEEKS)).strftime("%Y%m%d")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "clone", "-q", "--depth", "1", TDCC_ARCHIVE, tmp + "/a"], check=True, timeout=600)
        for root, _, files in os.walk(tmp + "/a/snapshots"):
            for fn in sorted(files):
                m = re.match(r"^(\d{4})-(\d{2})-(\d{2})\.csv$", fn)
                if not m or "".join(m.groups()) in skip or "".join(m.groups()) < oldest:
                    continue
                try:
                    with open(os.path.join(root, fn), encoding="utf-8-sig") as f:
                        d, out, raw = parse_tdcc(f.read())
                    weeks[d] = (out, raw)
                except Exception as e:
                    print(f"備份檔 {fn} 略過：{e}")
    return weeks


def update_holders():
    """每週股權分散表 → data/h/<代號前三碼>.json（個股頁用）、data/hsum.json（族群大戶增減用）、
    data/hraw.json（大戶張數，算內部大戶用）。"""
    idx = load_json("holders.json", {"dates": [], "imported": False})
    hraw = load_json("hraw.json", {})
    today = datetime.now(TW)
    gap = (today - datetime.strptime(idx["dates"][0], "%Y%m%d").replace(tzinfo=TW)).days if idx["dates"] else 999
    lack = set(idx["dates"]) - set(hraw)  # 舊版沒有存張數，要補
    if idx["imported"] and gap < 6 and not lack:
        return
    got = {}
    try:
        d, out, raw = parse_tdcc(get(TDCC, tries=4, wait=5, text=True))
        if d not in hraw or d not in idx["dates"]:
            got[d] = (out, raw)
    except Exception as e:
        print("集保最新一週讀取失敗：", e)
    if not idx["imported"] or gap > 13 or lack - set(got):  # 第一次匯入歷史、漏了一週以上、或缺張數
        try:
            got.update(tdcc_archive((set(idx["dates"]) & set(hraw)) | set(got)))
            idx["imported"] = True
        except Exception as e:
            print("集保歷史備份讀取失敗，下次再試：", e)
    if not got:
        return
    new = {d: v[0] for d, v in got.items()}
    dates = sorted(set(idx["dates"]) | set(new), reverse=True)[:HOLD_WEEKS]
    hdir = os.path.join(DATA, "h")
    os.makedirs(hdir, exist_ok=True)
    shards = {fn[:3]: load_json(f"h/{fn}", {}) for fn in os.listdir(hdir) if re.match(r"^\d{3}\.json$", fn)}
    # 只留上市櫃股票（集保檔案也含興櫃、未上市），看最近幾天有收盤價的代號
    listed = set()
    for d in list_days()[:10]:
        listed |= set(load_json(f"{d}.json", {}).get("s", {}))
    for d, out in new.items():
        for code, v in out.items():
            if code not in listed:
                continue
            shards.setdefault(code[:3], {}).setdefault(code, {})[d] = v
        hraw[d] = {c: v for c, v in got[d][1].items() if c in listed}
    summary = {}
    for k, shard in shards.items():
        for code in list(shard):
            shard[code] = {d: shard[code][d] for d in dates if d in shard[code]}
            if not shard[code]:
                del shard[code]
                continue
            # 400 張以上＝第 12～15 級
            summary[code] = [round(sum(shard[code][d][11:15]), 2) if d in shard[code] else None for d in dates[:HSUM_WEEKS]]
        save_json(f"h/{k}.json", shard)
    save_json("hsum.json", {"dates": dates[:HSUM_WEEKS], "m": summary})
    idx["dates"] = dates
    save_json("holders.json", idx)
    save_json("hraw.json", {d: hraw[d] for d in dates if d in hraw})
    print(f"股權分散表：新增 {len(new)} 週，目前共 {len(dates)} 週（{dates[-1]}～{dates[0]}），{len(summary)} 檔")


def update_insider():
    """內部大戶（非法人大戶）每週買賣超 → data/ins.json。
    內部大戶增減 = 大戶張數增減 - Z% × 三大法人同期買賣超；Z = 75 + 股本/10億 - 3 × 股價/50（0～100，取整數）。
    集保資料只含結算日前一天為止的交易，所以法人期間是「上次結算日 ～ 本次結算日前一天」。"""
    hraw = load_json("hraw.json", {})
    have = load_json("inst.json", {}).get("have", {})
    weeks, days = sorted(hraw), sorted(list_days())
    cache, res, used = {}, {}, []
    for prev, cur in zip(weeks, weeks[1:]):
        win = [d for d in days if prev <= d < cur]
        if not win or days[0] > prev or any(len(have.get(d, "")) < 2 for d in win):
            continue
        px_day = max(d for d in days if d <= cur)
        px = load_json(f"{px_day}.json", {}).get("s", {})
        net = {}
        for d in win:
            if d not in cache:
                cache[d] = load_json(f"inst/{d}.json", {})
            for code, v in cache[d].items():
                net[code] = net.get(code, 0) + sum(v)
        used.append(cur)
        for code, (b4, b10, tot) in hraw[cur].items():
            p0 = hraw[prev].get(code)
            # 集保總張數大變動（增減資、分割）時，張數增減沒有意義，不計算
            if not p0 or not tot or not p0[2] or abs(tot / p0[2] - 1) > 0.03 or code not in px:
                continue
            z = min(100, max(0, round(75 + tot * 1e4 / 1e9 - 3 * px[code][1] / 50))) / 100
            n = net.get(code, 0)
            res.setdefault(code, {})[cur] = [round(b4 - p0[0] - z * n), round(b10 - p0[1] - z * n), n]
    if not used:
        print("內部大戶：法人或集保資料還不夠，先不計算")
        return
    used = used[::-1]
    vol = {}  # 最近一週成交量（張），用來排除量太小的股票
    for d in [d for d in days if d <= used[0]][-5:]:
        for code, v in load_json(f"{d}.json", {}).get("s", {}).items():
            vol[code] = vol.get(code, 0) + v[3] * 1e3 / v[1]
    m = {}
    for code, w in res.items():
        col = lambda k: [w[d][k] if d in w else None for d in used]
        m[code] = [round(hraw[used[0]].get(code, [0, 0, 0])[2]), round(vol.get(code, 0)), col(0), col(1), col(2)]
    save_json("ins.json", {"dates": used, "m": m})
    print(f"內部大戶：{len(used)} 週（{used[-1]}～{used[0]}），{len(m)} 檔")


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
    for job in (update_fundamentals, update_inst, update_holders, update_insider):
        try:
            job()
        except Exception as e:
            print(f"{job.__name__} 失敗（不影響收盤資料）：", e)