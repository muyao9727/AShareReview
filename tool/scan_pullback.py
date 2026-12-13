import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import sys
import time
from typing import Dict, List, Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 确保 Windows 终端输出中文不乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn",
}

# 创建直连专用的请求会话：忽略系统代理，并配置轻量重连
SESSION = requests.Session()
SESSION.trust_env = False
_RETRY = Retry(total=2, connect=2, read=2, backoff_factor=0.1)
SESSION.mount("https://", HTTPAdapter(max_retries=_RETRY))
SESSION.mount("http://", HTTPAdapter(max_retries=_RETRY))

# 默认基础核心观察池（用户重点标的 + 海立股份 + 近期主线高人气龙头）
BASE_WATCHLIST = [
    "600619",  # 海立股份
    "002384",  # 东山精密
    "002913",  # 奥士康
    "002463",  # 沪电股份
    "300308",  # 中际旭创
    "300502",  # 新易盛
    "300394",  # 天孚通信
    "300476",  # 胜宏科技
    "601138",  # 工业富联
    "603986",  # 兆易创新
    "002407",  # 多氟多
    "603215",  # 比依股份
    "002456",  # 欧菲光
    "600839",  # 四川长虹
    "000066",  # 中国长城
    "601727",  # 上海电气
    "300085",  # 银之杰
    "601127",  # 赛力斯
    "002693",  # 双成药业
    "001696",  # 宗申动力
    "002261",  # 拓维信息
    "000716",  # 黑芝麻
    "002765",  # 蓝黛科技
    "600705",  # 中航产融
]


def get_symbol(code: str) -> str:
    """转换为新浪/腾讯标准代码（沪市sh，深市sz，北交所bj）"""
    code = code.strip()
    if code.startswith(("6", "5", "9")):
        return f"sh{code}"
    elif code.startswith(("0", "3")):
        return f"sz{code}"
    elif code.startswith(("4", "8", "92")):
        return f"bj{code}"
    return f"sz{code}"


def get_market_active_pool(top_n: int = 100) -> List[Dict[str, str]]:
    """获取全市场成交额前 top_n 的核心活跃股列表，并合并自选观察池"""
    url = (
        f"https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"Market_Center.getHQNodeData?page=1&num={top_n}&sort=amount&asc=0&node=hs_a"
    )
    pool_dict = {}
    try:
        resp = SESSION.get(url, headers=HEADERS, timeout=6)
        if resp.status_code == 200:
            for item in resp.json():
                c = item.get("code")
                n = item.get("name")
                if c and n:
                    pool_dict[c] = n
    except Exception:
        pass

    # 补充基础观察池标的
    missing_codes = [c for c in BASE_WATCHLIST if c not in pool_dict]
    if missing_codes:
        symbols_str = ",".join(get_symbol(c) for c in missing_codes)
        try:
            r = SESSION.get(f"https://qt.gtimg.cn/q={symbols_str}", headers=HEADERS, timeout=6)
            text = r.content.decode("gbk", errors="ignore")
            for line in text.strip().split(";"):
                if "~" in line:
                    parts = line.split("~")
                    if len(parts) > 2:
                        code = parts[2]
                        name = parts[1]
                        pool_dict[code] = name
        except Exception:
            for c in missing_codes:
                pool_dict[c] = c

    return [{"code": c, "name": n} for c, n in pool_dict.items()]


def fetch_klines(symbol: str, period: str, limit: int = 35) -> List[Dict]:
    """
    拉取指定周期的K线数据
    scale: 240=日K, 1200=周K, 7200=月K
    """
    scale_map = {
        "daily": 240,
        "weekly": 1200,
        "monthly": 7200,
    }
    scale = scale_map.get(period, 240)
    url = (
        f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={symbol}&scale={scale}&ma=no&datalen={limit}"
    )
    try:
        resp = SESSION.get(url, headers=HEADERS, timeout=5)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return []


def analyze_pullback(klines: List[Dict], code: str, period: str) -> Optional[Dict]:
    """
    形态筛选算法：
    1. 首板/首次大阳线定位（排除连板后续板）
    2. 冲高动作确认
    3. 期间最低价未击穿突破最高点（允许极小毛刺容差）
    4. 现价处于合理防守吸筹区（区分临界试错点与支撑确认反弹）
    """
    if len(klines) < 8:
        return None

    # 各周期参数体系
    if period == "daily":
        threshold = 19.5 if code.startswith(("300", "688")) else 9.9
        min_bars, max_bars = 2, 15
        premium_limit = 1.10   # 现价距防守点溢价不超过 10%
        tolerance = 0.992      # 允许 0.8% 日内毛刺
    elif period == "weekly":
        threshold = 15.0 if code.startswith(("300", "688")) else 10.0
        min_bars, max_bars = 2, 10
        premium_limit = 1.15   # 现价距防守点溢价不超过 15%
        tolerance = 0.990      # 允许 1.0% 毛刺
    else:  # monthly
        threshold = 20.0
        min_bars, max_bars = 2, 8
        premium_limit = 1.20   # 现价距防守点溢价不超过 20%
        tolerance = 0.985

    # 预处理价格序列
    parsed = []
    for k in klines:
        parsed.append({
            "day": k["day"],
            "open": float(k["open"]),
            "high": float(k["high"]),
            "low": float(k["low"]),
            "close": float(k["close"]),
        })

    total_len = len(parsed)
    current = parsed[-1]

    # 从倒数第 min_bars 根倒推至 max_bars，寻找突破K线
    for bars_ago in range(min_bars, min(max_bars + 1, total_len)):
        target_idx = total_len - 1 - bars_ago
        if target_idx <= 0:
            break

        prev_bar = parsed[target_idx - 1]
        target_bar = parsed[target_idx]

        pct_chg = (target_bar["close"] - prev_bar["close"]) / prev_bar["close"] * 100.0

        if pct_chg >= threshold:
            # 排除非首阳（前一根K线也是同级别突破）
            if target_idx >= 2:
                prev_prev = parsed[target_idx - 2]
                prev_pct = (prev_bar["close"] - prev_prev["close"]) / prev_prev["close"] * 100.0
                if prev_pct >= threshold:
                    continue

            bt_high = target_bar["high"]
            bt_day = target_bar["day"]

            after_bars = parsed[target_idx + 1 :]

            # 1. 突破后必须有冲高动作（最高价高于突破最高点至少 2.5%）
            highest_after = max(b["high"] for b in after_bars)
            if highest_after < bt_high * 1.025:
                continue

            # 2. 期间所有K线的最低价均未有效跌破基准防守点
            lowest_after = min(b["low"] for b in after_bars)
            if lowest_after < bt_high * tolerance:
                continue

            # 3. 当前价格仍在防守位之上或有效溢价区间内
            curr_c = current["close"]
            curr_l = current["low"]
            if bt_high * tolerance <= curr_c <= bt_high * premium_limit:
                premium_pct = (curr_c - bt_high) / bt_high * 100.0
                
                # 状态细分
                if premium_pct <= 3.5:
                    status_desc = "【临界试错点】"
                else:
                    status_desc = "【支撑确认反弹】"

                return {
                    "bt_day": bt_day,
                    "bars_ago": bars_ago,
                    "bt_high": bt_high,
                    "highest_after": highest_after,
                    "lowest_after": lowest_after,
                    "current_close": curr_c,
                    "current_low": curr_l,
                    "premium_pct": premium_pct,
                    "status_desc": status_desc,
                }
    return None


def run_scanner(period: str, stock_pool: List[Dict[str, str]]) -> List[Dict]:
    """多线程并发执行筛选"""
    results = []

    def _worker(item: Dict[str, str]):
        code = item["code"]
        name = item["name"]
        symbol = get_symbol(code)
        klines = fetch_klines(symbol, period)
        if not klines:
            return None
        res = analyze_pullback(klines, code, period)
        if res:
            res["code"] = code
            res["name"] = name
            return res
        return None

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(_worker, item) for item in stock_pool]
        for f in as_completed(futures):
            res = f.result()
            if res:
                results.append(res)

    results.sort(key=lambda x: abs(x["premium_pct"]))
    return results


def print_period_report(period: str, results: List[Dict]) -> None:
    period_title = {
        "daily": "日K (首板回踩不破)",
        "weekly": "周K (周线突破大阳回踩)",
        "monthly": "月K (月线启动大阳回踩)",
    }
    unit = {"daily": "日", "weekly": "周", "monthly": "月"}[period]

    print(f"\n{'='*30} 【{period_title[period]} 筛选结果】 {'='*30}")
    if not results:
        print(f"当前监控池在 {period.upper()} 周期下暂无符合“突破冲高且回踩顶沿不破”的标的。\n")
        return

    print(
        f"{'代码':<8} {'名称':<9} {'突破时间':<12} {'距今':<6} "
        f"{'防守基准位':>10} {'回踩最低':>10} {'现价':>9} {'溢价率':>8} {'状态形态':<14} {'纪律说明':<16}"
    )
    print("-" * 105)
    for r in results:
        premium_str = f"{r['premium_pct']:+.2f}%"
        note = f"破 {r['bt_high']:.2f} 刚性离场"
        print(
            f"{r['code']:<8} {r['name']:<9} {r['bt_day']:<12} {r['bars_ago']}{unit:<4} "
            f"{r['bt_high']:>10.2f} {r['lowest_after']:>10.2f} {r['current_close']:>9.2f} "
            f"{premium_str:>8} {r['status_desc']:<14} {note:<16}"
        )
    print(f"共筛选出 {len(results)} 只符合条件的标的。\n")


def main():
    parser = argparse.ArgumentParser(description="多周期涨停/突破回踩顶沿量化筛选器")
    parser.add_argument(
        "--period",
        type=str,
        choices=["daily", "weekly", "monthly", "all"],
        default="all",
        help="筛选周期: daily(日K), weekly(周K), monthly(月K), all(全部轮询)",
    )
    parser.add_argument("--code", type=str, default="", help="指定单只股票代码，如 600619")
    parser.add_argument("--top", type=int, default=100, help="扫描全市场成交额前N只活跃股(默认100)")
    args = parser.parse_args()

    # 确定股票池
    if args.code:
        sym = get_symbol(args.code)
        name = args.code
        try:
            r = SESSION.get(f"https://qt.gtimg.cn/q={sym}", headers=HEADERS, timeout=5)
            text = r.content.decode("gbk", errors="ignore")
            if "~" in text:
                name = text.split("~")[1]
        except Exception:
            pass
        stock_pool = [{"code": args.code, "name": name}]
        print(f"已锁定单只股票分析: {name} ({args.code})")
    else:
        print(f"正在拉取核心活跃池（基础观察池 + 全市场成交前 {args.top} 名龙头）...")
        stock_pool = get_market_active_pool(args.top)
        print(f"监控池总计: {len(stock_pool)} 只核心活跃标的。")

    # 执行筛选
    periods = ["daily", "weekly", "monthly"] if args.period == "all" else [args.period]
    for p in periods:
        res = run_scanner(p, stock_pool)
        print_period_report(p, res)


if __name__ == "__main__":
    main()
