from collections import defaultdict
import json
import sys
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 确保 Windows 终端输出中文不乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def get_secid(code: str) -> str:
    """根据 A 股 / 场内 ETF 代码自动判断交易所前缀：沪市用 1.，深市用 0."""
    code = code.strip()
    if code.startswith(("6", "5", "9")):
        return f"1.{code}"
    return f"0.{code}"


def fmt_yi(yuan: float) -> str:
    return f"{yuan / 1e8:.2f} 亿元"


def fmt_net_yi(yuan: float) -> str:
    return f"{yuan / 1e8:+.2f} 亿元"


# 创建直连专用的请求会话：忽略系统代理，并配置轻量重连
SESSION = requests.Session()
SESSION.trust_env = False
_RETRY = Retry(total=1, connect=1, read=1, backoff_factor=0.1)
SESSION.mount("https://", HTTPAdapter(max_retries=_RETRY))
SESSION.mount("http://", HTTPAdapter(max_retries=_RETRY))

EASTMONEY_HOSTS = (
    "push2.eastmoney.com",
    "push2delay.eastmoney.com",
    "push2his.eastmoney.com",
)


def fetch_json(url: str) -> dict:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    candidates = [url]
    for host in EASTMONEY_HOSTS:
        if f"//{host}/" in url:
            others = [h for h in EASTMONEY_HOSTS if h != host]
            candidates = [url] + [url.replace(f"//{host}/", f"//{h}/", 1) for h in others]
            break

    last_exc: Exception | None = None
    attempts = 9 if len(candidates) > 1 else 4
    for i in range(attempts):
        target_url = candidates[i % len(candidates)]
        try:
            resp = SESSION.get(target_url, headers=headers, timeout=6)
            resp.raise_for_status()
            return json.loads(resp.content.decode("utf-8"))
        except Exception as exc:
            last_exc = exc
            time.sleep(0.25 * (i // len(candidates) + 1))
    assert last_exc is not None
    raise last_exc


def analyze_stock(code: str = "002384") -> None:
    secid = get_secid(code)

    # 1. 获取实时盘口与按挂单大小拆分的今日总资金（外盘/内盘 + 超大/大/中/小单）
    quote_url = (
        f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}"
        "&fields=f43,f44,f45,f46,f47,f48,f49,f50,f57,f58,f60,"
        "f135,f136,f137,f138,f139,f140,f141,f142,f143,"
        "f144,f145,f146,f147,f148,f149,f161,f168,f169,f170"
    )
    q = fetch_json(quote_url).get("data") or {}
    if not q:
        print(f"未获取到代码 {code} 的实时盘口数据，请检查代码是否正确。")
        return

    name = q.get("f58", code)
    pre_close_raw = q.get("f60", 0)

    # 2. 获取逐分钟分时线（白线收盘价、黄线均价、每分钟成交金额）
    trends_url = (
        f"https://push2his.eastmoney.com/api/qt/stock/trends2/get?secid={secid}"
        "&fields1=f1,f2,f3,f5,f6,f8,f10,f12,f13"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58&iscr=0&ndays=1"
    )
    t_data = fetch_json(trends_url).get("data") or {}
    pre_close = float(t_data.get("preClose", pre_close_raw / 100.0))
    scale = float(round(pre_close_raw / pre_close)) if (pre_close > 0 and pre_close_raw > 0) else 100.0
    if scale not in (100.0, 1000.0):
        scale = 100.0
    dec = 3 if scale == 1000.0 else 2

    def num(key: str) -> float:
        v = q.get(key, 0)
        return float(v) if isinstance(v, (int, float)) else 0.0

    price = num("f43") / scale
    high = num("f44") / scale
    low = num("f45") / scale
    open_p = num("f46") / scale
    total_vol = num("f47")
    total_amt = num("f48")
    outer_vol = num("f49")   # 外盘：主动性买入（按卖一价往上扫）
    inner_vol = num("f161")  # 内盘：主动性卖出（按买一价往下砸）
    pct = num("f170") / 100.0
    turnover_rate = num("f168") / 100.0
    vol_ratio = num("f50") / 100.0

    trends = t_data.get("trends", [])
    latest_avg = float(trends[-1].split(",")[7]) if trends else 0.0

    # 3. 获取逐笔成交明细，并按“分钟”聚合出每分钟真正的外盘主动买 vs 内盘主动卖
    details_url = (
        f"https://push2.eastmoney.com/api/qt/stock/details/get?secid={secid}"
        "&fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55&pos=-20000"
    )
    det = (fetch_json(details_url).get("data") or {}).get("details", [])
    min_buy_amt = defaultdict(float)
    min_sell_amt = defaultdict(float)
    for row in det:
        t_str, p_str, v_str, _, bs_str = row.split(",")
        # 剔除 09:25 之前的虚拟集合竞价试盘数据，只统计真实成交
        if t_str < "09:25:00":
            continue
        # 对齐东财 trends2 分钟柱的时间标签：
        # 09:25 集合竞价归到 09:30；连续竞价 HH:MM:xx 归到 HH:(MM+1)
        if t_str < "09:30:00":
            hhmm = "09:30"
        else:
            hh, mm = int(t_str[:2]), int(t_str[3:5])
            mm += 1
            if mm == 60:
                hh += 1
                mm = 0
            hhmm = f"{hh:02d}:{mm:02d}"
        amt = float(p_str) * int(v_str) * 100.0
        if bs_str == "2":      # 2 = 外盘主动买
            min_buy_amt[hhmm] += amt
        elif bs_str == "1":    # 1 = 内盘主动卖
            min_sell_amt[hhmm] += amt

    # 4. 获取逐分钟累计资金流，并计算出“单分钟增量”（当分钟主力/超大单/散户净变化）
    fflow_url = (
        f"https://push2.eastmoney.com/api/qt/stock/fflow/kline/get?lmt=0&klt=1&secid={secid}"
        "&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56"
    )
    klines = (fetch_json(fflow_url).get("data") or {}).get("klines", [])
    cum_flow = {}
    for row in klines:
        parts = row.split(",")
        # [时间, 主力净, 小单净, 中单净, 大单净, 超大单净]
        cum_flow[parts[0]] = (
            float(parts[1]),
            float(parts[5]),
            float(parts[4]),
            float(parts[3]),
            float(parts[2]),
        )

    delta_flow = {}
    prev = (0.0, 0.0, 0.0, 0.0, 0.0)
    for item in trends:
        ts = item.split(",")[0]
        cur = cum_flow.get(ts, prev)
        delta_flow[ts] = tuple(cur[i] - prev[i] for i in range(5))
        prev = cur

    outer_pct = (outer_vol / total_vol * 100.0) if total_vol > 0 else 0.0
    inner_pct = (inner_vol / total_vol * 100.0) if total_vol > 0 else 0.0

    print(f"=== {name} ({code}) 实时分时主动买卖 + 资金流分析 ===")
    print(
        f"最新价: {price:.{dec}f} ({pct:+.2f}%) | 昨收: {pre_close:.{dec}f} | "
        f"今开: {open_p:.{dec}f} | 最高: {high:.{dec}f} | 最低: {low:.{dec}f}"
    )
    print(
        f"分时均价(黄线): {latest_avg:.{dec}f} ({'白线在黄线上' if price >= latest_avg else '白线跌破黄线'}) | "
        f"成交额: {fmt_yi(total_amt)} | 换手率: {turnover_rate:.2f}% | 量比: {vol_ratio:.2f}"
    )
    print(
        f"全天主动盘口: 外盘(主动买) {outer_vol/1e4:.2f}万手({outer_pct:.1f}%) vs "
        f"内盘(主动卖) {inner_vol/1e4:.2f}万手({inner_pct:.1f}%)"
    )

    print("\n--- 按单笔挂单大小拆解今日资金（单位：亿元） ---")
    print(f"主力合计(超大单+大单): 流入 {fmt_yi(num('f135'))} | 流出 {fmt_yi(num('f136'))} | 净额 {fmt_net_yi(num('f137'))}")
    print(f"  ├─ 超大单(>=100万)   : 流入 {fmt_yi(num('f138'))} | 流出 {fmt_yi(num('f139'))} | 净额 {fmt_net_yi(num('f140'))}")
    print(f"  └─ 大单(20万~100万)  : 流入 {fmt_yi(num('f141'))} | 流出 {fmt_yi(num('f142'))} | 净额 {fmt_net_yi(num('f143'))}")
    print(f"中单(4万~20万)         : 流入 {fmt_yi(num('f144'))} | 流出 {fmt_yi(num('f145'))} | 净额 {fmt_net_yi(num('f146'))}")
    print(f"小单(<4万)             : 流入 {fmt_yi(num('f147'))} | 流出 {fmt_yi(num('f148'))} | 净额 {fmt_net_yi(num('f149'))}")

    print("\n--- 分时逐分钟明细（单分钟外盘买/内盘卖 + 单分钟主力净增量，单位：万元） ---")
    print(
        f"{'时间':<6} {'价格':>6} {'均线':>6} {'主动买':>8} {'主动卖':>8} "
        f"{'分时净买卖':>9} {'当分主力净':>9} {'当分超大单':>9} {'当分小单净':>9}"
    )

    # 抽样前段关键时间 + 展示最近 20 分钟逐分钟完整明细
    selected = []
    if len(trends) > 20:
        for i in (0, 1, 5, 10, 15, 20, 25):
            if i < len(trends) - 20:
                selected.append(trends[i])
        selected.append("...")
        selected.extend(trends[-20:])
    else:
        selected = trends

    for item in selected:
        if item == "...":
            print("  ...")
            continue
        p = item.split(",")
        ts = p[0]
        hhmm = ts[11:16]
        c_p = float(p[2])
        avg_p = float(p[7])
        b_wan = min_buy_amt[hhmm] / 1e4
        s_wan = min_sell_amt[hhmm] / 1e4
        bs_net = b_wan - s_wan
        d_main, d_super, _, _, d_small = delta_flow.get(ts, (0.0, 0.0, 0.0, 0.0, 0.0))
        print(
            f"{hhmm:<6} {c_p:>6.{dec}f} {avg_p:>6.{dec}f} {b_wan:>7.0f}万 {s_wan:>7.0f}万 "
            f"{bs_net:>+8.0f}万 {d_main/1e4:>+8.0f}万 {d_super/1e4:>+8.0f}万 {d_small/1e4:>+8.0f}万"
        )


if __name__ == "__main__":
    target_code = sys.argv[1] if len(sys.argv) > 1 else "002384"
    analyze_stock(target_code)
