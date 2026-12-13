import argparse
import json
import sys
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 确保 Windows 终端输出中文不乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}

# 创建直连专用会话：忽略系统代理，配置轻量自动重连
SESSION = requests.Session()
SESSION.trust_env = False
_RETRY = Retry(total=2, connect=2, read=2, backoff_factor=0.15)
SESSION.mount("https://", HTTPAdapter(max_retries=_RETRY))
SESSION.mount("http://", HTTPAdapter(max_retries=_RETRY))


def get_market_and_symbol(code: str) -> tuple[int, str, str]:
    """返回 (东财market: 1沪/0深, 腾讯symbol前缀: sh/sz/bj, 纯6位代码)"""
    c = code.strip().lower()
    for prefix in ("sh", "sz", "bj", "1.", "0."):
        if c.startswith(prefix):
            c = c[len(prefix):]
    if c.startswith(("6", "5", "9")):
        return 1, f"sh{c}", c
    if c.startswith(("4", "8", "92")):
        return 0, f"bj{c}", c
    return 0, f"sz{c}", c


def fmt_time(t_int: int) -> str:
    """将 91500 转为 09:15:00"""
    s = f"{int(t_int):06d}"
    return f"{s[:2]}:{s[2:4]}:{s[4:6]}"


def fetch_tencent_quote(symbol: str) -> dict:
    """从腾讯接口获取实时盘口、昨收、今开、涨跌停价、流通市值、五档挂单"""
    try:
        r = SESSION.get(f"http://qt.gtimg.cn/q={symbol}", headers=HEADERS, timeout=4)
        text = r.content.decode("gbk", errors="ignore")
        parts = text.split("~")
        if len(parts) < 48:
            return {}
        sells = [(parts[19 + i * 2], parts[20 + i * 2]) for i in range(5)]
        buys = [(parts[9 + i * 2], parts[10 + i * 2]) for i in range(5)]
        return {
            "name": parts[1],
            "code": parts[2],
            "price": float(parts[3] or 0),
            "pre_close": float(parts[4] or 0),
            "open": float(parts[5] or 0),
            "high": float(parts[33] or 0),
            "low": float(parts[34] or 0),
            "pct": float(parts[32] or 0),
            "turnover_rate": float(parts[38] or 0),
            "circ_mv_yi": float(parts[44] or 0),
            "total_mv_yi": float(parts[45] or 0),
            "limit_up": float(parts[47] or 0),
            "limit_down": float(parts[48] or 0),
            "buys": buys,
            "sells": sells,
        }
    except Exception:
        return {}


def fetch_recent_kline(symbol: str, days: int = 5) -> list[dict]:
    """从腾讯复权日线接口获取近几日K线，用于判断前一日是否断板/炸板/大阴线及昨日成交量"""
    try:
        url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days},qfq"
        r = SESSION.get(url, headers=HEADERS, timeout=4)
        data = (r.json().get("data") or {}).get(symbol) or {}
        raw_days = data.get("qfqday") or data.get("day") or []
        res = []
        for d in raw_days:
            res.append({
                "date": d[0],
                "open": float(d[1]),
                "close": float(d[2]),
                "high": float(d[3]),
                "low": float(d[4]),
                "vol": float(d[5]),  # 单位：手
            })
        return res
    except Exception:
        return []


def fetch_fenshi_ticks(code: str, mkt: int, pagesize: int = 350) -> tuple[dict, list[dict]]:
    """
    通过东财 push2ex 接口拉取从 09:15:00 开始的集合竞价逐秒快照与开盘前几分钟逐笔明细。
    返回 (meta_dict, rows_list)
    """
    urls = [
        (
            f"https://push2ex.eastmoney.com/getStockFenShi?pagesize={pagesize}"
            f"&ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wzfscj&pageindex=0"
            f"&sort=1&ft=1&code={code}&market={mkt}"
        ),
        (
            f"http://push2ex.eastmoney.com/getStockFenShi?pagesize={pagesize}"
            f"&ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wzfscj&pageindex=0"
            f"&sort=1&ft=1&code={code}&market={mkt}"
        ),
    ]
    for url in urls:
        for attempt in range(3):
            try:
                r = SESSION.get(url, headers=HEADERS, timeout=5)
                r.raise_for_status()
                payload = r.json().get("data") or {}
                raw_list = payload.get("data") or []
                cp_raw = float(payload.get("cp") or 0)
                scale = 1000.0
                rows = []
                for item in raw_list:
                    t_int = int(item.get("t", 0))
                    rows.append({
                        "t_int": t_int,
                        "time": fmt_time(t_int),
                        "price": float(item.get("p", 0)) / scale,
                        "vol": int(item.get("v", 0)),
                        "bs": int(item.get("bs", 4)),
                    })
                meta = {
                    "name": payload.get("n", code),
                    "pre_close": cp_raw / scale if cp_raw else 0.0,
                }
                return meta, rows
            except Exception:
                time.sleep(0.2 * (attempt + 1))
    return {}, []


def diagnose_auction(
    pre_close: float,
    limit_up: float,
    limit_down: float,
    yest_info: str,
    yest_vol: float,
    p1_rows: list[dict],
    p2_rows: list[dict],
    final_row: dict,
) -> list[str]:
    """对 09:15~09:25 集合竞价走势进行量化诊断，输出核心结论标签"""
    notes = []
    if not final_row or pre_close <= 0:
        return ["尚未产生有效集合竞价数据"]

    open_p = final_row["price"]
    open_pct = (open_p / pre_close - 1) * 100.0
    open_vol = final_row["vol"]
    open_amt_wan = (open_p * open_vol * 100.0) / 1e4

    # 1. 第一阶段 (09:15~09:19) 是否出现过跌停核按钮或涨停试盘
    p1_min = min((r["price"] for r in p1_rows), default=open_p)
    p1_max = max((r["price"] for r in p1_rows), default=open_p)
    p1_min_pct = (p1_min / pre_close - 1) * 100.0
    p1_max_pct = (p1_max / pre_close - 1) * 100.0
    hit_limit_down_p1 = (limit_down > 0 and p1_min <= limit_down + 0.01) or p1_min_pct <= -9.5
    hit_limit_up_p1 = (limit_up > 0 and p1_max >= limit_up - 0.01) or p1_max_pct >= 9.5

    # 2. 第二阶段 (09:20:00 ~ 09:25:00 不可撤单期) 价格斜率与量能倍数
    start_920 = p2_rows[0] if p2_rows else final_row
    p_920 = start_920["price"]
    pct_920 = (p_920 / pre_close - 1) * 100.0
    v_920 = max(start_920["vol"], 1)

    rows_92430 = [r for r in p2_rows if r["t_int"] >= 92430]
    base_92430 = [r for r in p2_rows if r["t_int"] <= 92430]
    p_92430 = base_92430[-1]["price"] if base_92430 else p_920
    v_92430 = base_92430[-1]["vol"] if base_92430 else v_920

    price_diff_920_925 = open_pct - pct_920
    vol_mult_920_925 = open_vol / v_920
    last_30s_vol_add = open_vol - v_92430
    last_30s_pct_add = (open_p - p_92430) / pre_close * 100.0
    last_30s_amt_wan = (open_p * max(last_30s_vol_add, 0) * 100.0) / 1e4

    # 3. 竞价量占昨日全天成交量比例（超短游资核心指标：5%~15% 为极佳爆量抢筹）
    vol_ratio_yest = (open_vol / yest_vol * 100.0) if yest_vol > 0 else 0.0

    # 生成量化判词
    if hit_limit_down_p1 and open_pct >= -0.5:
        notes.append(
            f"★【深水核按钮大逆转·极强弱转强】09:15~09:19 曾被按在跌停/深水({p1_min:.2f}元, {p1_min_pct:+.2f}%)，"
            f"09:25 竟逆转至 {open_p:.2f}元({open_pct:+.2f}%) 开出！恐慌割肉盘被主力在竞价一网打尽。"
        )
    elif price_diff_920_925 >= 0.5 and vol_mult_920_925 >= 2.0 and open_pct > 0:
        notes.append(
            f"★【标准竞价弱转强·9:20后量价齐升】09:20 不可撤单期从 {p_920:.2f}元({pct_920:+.2f}%) "
            f"一路向上抢至 {open_p:.2f}元({open_pct:+.2f}%)，匹配量翻了 {vol_mult_920_925:.1f} 倍！"
        )
    elif open_pct > 1.0 and pct_920 > 0.5 and price_diff_920_925 >= -0.8 and vol_mult_920_925 >= 3.0:
        notes.append(
            f"★【红盘爆量承接转强】09:20 后全程死守红盘({open_pct:+.2f}%)，不可撤单匹配量暴增 {vol_mult_920_925:.1f} 倍，"
            f"涌出的获利抛压被大买单全额吞没。"
        )
    elif price_diff_920_925 <= -1.5 or (p1_max_pct >= 2.0 and open_pct <= -1.5):
        notes.append(
            f"▼【竞价强转弱 / 诱多下砸 (高危!)】竞价高点 {p1_max:.2f}元({p1_max_pct:+.2f}%) -> "
            f"09:20 为 {p_920:.2f}元({pct_920:+.2f}%) -> 09:25 砸至 {open_p:.2f}元({open_pct:+.2f}%)，买盘撤单或被核按钮砸穿。"
        )
    else:
        notes.append(
            f"●【常规竞价】09:20({p_920:.2f}元/{pct_920:+.2f}%) -> 09:25({open_p:.2f}元/{open_pct:+.2f}%)，"
            f"9:20后量能放大 {vol_mult_920_925:.1f} 倍。"
        )

    if last_30s_vol_add > 0 and (last_30s_vol_add / max(open_vol, 1) >= 0.30):
        direction = "向上抢筹" if last_30s_pct_add >= 0 else "向下砸盘"
        notes.append(
            f"⚡【最后30秒异动 (09:24:30~09:25:00)】突增 {last_30s_vol_add} 手 (约 {last_30s_amt_wan:.0f} 万元，占竞价总量 "
            f"{last_30s_vol_add/open_vol*100:.0f}%)，价格变动 {last_30s_pct_add:+.2f}% [{direction}]。"
        )

    if yest_vol > 0:
        level = "极高(主力重兵抢筹/巨量分歧)" if vol_ratio_yest >= 8.0 else ("达标(活跃弱转强)" if vol_ratio_yest >= 3.5 else "偏低(动能一般)")
        notes.append(
            f"📊【竞价量能占比】09:25 撮合 {open_vol} 手 ({open_amt_wan:.0f} 万元)，占昨日全天成交量的 {vol_ratio_yest:.2f}% -> {level}。"
        )

    return notes


def analyze_single_stock(raw_code: str, show_all_ticks: bool = False) -> None:
    mkt, symbol, code = get_market_and_symbol(raw_code)
    qt = fetch_tencent_quote(symbol)
    klines = fetch_recent_kline(symbol, days=5)
    meta, rows = fetch_fenshi_ticks(code, mkt, pagesize=350)

    if not rows and not qt:
        print(f"未获取到 {raw_code} 的集合竞价与盘口数据，请检查代码是否正确。")
        return

    name = qt.get("name") or meta.get("name") or code
    pre_close = meta.get("pre_close") or qt.get("pre_close") or 0.0
    limit_up = qt.get("limit_up") or round(pre_close * 1.10, 2)
    limit_down = qt.get("limit_down") or round(pre_close * 0.90, 2)
    circ_mv = qt.get("circ_mv_yi", 0.0)

    # 分析昨日K线背景（是否断板大阴线/冲高回落长上影）
    yest_desc = "无昨日K线数据"
    yest_vol = 0.0
    if len(klines) >= 2:
        # 如果最后一根K线日期是今天，则倒数第二根是昨天
        y_bar = klines[-2]
        prev_bar = klines[-3] if len(klines) >= 3 else y_bar
        yest_vol = y_bar["vol"]
        y_pct = (y_bar["close"] / prev_bar["close"] - 1) * 100.0 if prev_bar["close"] > 0 else 0.0
        upper_shadow = (y_bar["high"] - max(y_bar["open"], y_bar["close"])) / prev_bar["close"] * 100.0
        intraday_drop = (y_bar["close"] - y_bar["high"]) / y_bar["high"] * 100.0 if y_bar["high"] > 0 else 0.0
        yest_desc = (
            f"日期 {y_bar['date']} | 开:{y_bar['open']:.2f} 高:{y_bar['high']:.2f} "
            f"低:{y_bar['low']:.2f} 收:{y_bar['close']:.2f} ({y_pct:+.2f}%) | "
            f"最高回撤:{intraday_drop:.2f}% | 昨量:{yest_vol/1e4:.2f}万手"
        )

    auction_rows = [r for r in rows if r["t_int"] <= 92505]
    p1_rows = [r for r in auction_rows if r["t_int"] < 92000]
    p2_rows = [r for r in auction_rows if r["t_int"] >= 92000]
    final_row = auction_rows[-1] if auction_rows else {}
    open_3m_rows = [r for r in rows if 93000 <= r["t_int"] <= 93300]

    print("=" * 86)
    print(f"=== 【{name} ({code})】 09:15 ~ 09:25 集合竞价逐秒拆解与弱转强验真 ===")
    print("=" * 86)
    print(
        f"基础盘口 : 流通市值 {circ_mv:.1f} 亿 | 昨收 {pre_close:.2f} | "
        f"涨停价 {limit_up:.2f} | 跌停价 {limit_down:.2f}"
    )
    print(f"昨日背景 : {yest_desc}")

    if final_row:
        op = final_row["price"]
        op_pct = (op / pre_close - 1) * 100.0 if pre_close > 0 else 0.0
        op_vol = final_row["vol"]
        op_amt_wan = (op * op_vol * 100.0) / 1e4
        print(
            f"竞价定格 : 09:25 开盘价 {op:.2f} 元 ({op_pct:+.2f}%) | "
            f"竞价成交 {op_vol} 手 ({op_amt_wan:.0f} 万元)"
        )

    # 输出诊断结论
    print("\n--- 一、 竞价弱转强 / 强转弱 量化诊断 ---")
    diag_notes = diagnose_auction(
        pre_close, limit_up, limit_down, yest_desc, yest_vol, p1_rows, p2_rows, final_row
    )
    for note in diag_notes:
        print(f"  {note}")

    # 输出逐秒轨迹
    print("\n--- 二、 09:15 ~ 09:25 集合竞价关键逐秒轨迹 ---")
    print("  [阶段说明] 09:15~09:19 可撤单(多空试盘/诱空) | 09:20~09:25 不可撤单(真金白银底牌)")
    print(f"  {'时间':<10} {'匹配价':>8} {'涨跌幅':>9} {'匹配/压单量':>12} {'较上一节点量变':>14}   {'阶段备注'}")
    last_p = None
    last_v = 0
    for idx, r in enumerate(auction_rows):
        t_int = r["t_int"]
        p = r["price"]
        v = r["vol"]
        pct = (p / pre_close - 1) * 100.0 if pre_close > 0 else 0.0

        # 决定是否打印该行：
        # 1) show_all_ticks=True 打印全部；
        # 2) 默认打印：首尾行、价格变化点、09:20:00 分界点、09:20后每30秒节点、以及 09:24:00~09:25:00 全部冲刺快照
        is_key_time = (
            idx == 0
            or idx == len(auction_rows) - 1
            or (91950 <= t_int <= 92010)
            or (t_int >= 92400)
            or (t_int >= 92000 and (t_int % 100 < 10 or (t_int % 100 >= 30 and t_int % 100 < 40)))
        )
        if not show_all_ticks and p == last_p and not is_key_time:
            continue

        v_diff = v - last_v if idx > 0 else v
        tag = ""
        if idx == 0:
            tag = "09:15 竞价开启"
        elif t_int < 92000 and ((limit_down > 0 and p <= limit_down + 0.01) or pct <= -9.5):
            tag = "试盘按跌停(可撤单)"
        elif t_int < 92000 and ((limit_up > 0 and p >= limit_up - 0.01) or pct >= 9.5):
            tag = "试盘顶涨停(可撤单)"
        elif 91950 <= t_int < 92000:
            tag = "09:20前最后撤单窗口"
        elif 92000 <= t_int <= 92009 and (idx == 0 or auction_rows[idx - 1]["t_int"] < 92000):
            tag = "★09:20 不可撤单锁单起点"
        elif t_int >= 92430 and idx < len(auction_rows) - 1:
            tag = "⚡最后30秒抢筹/砸盘冲刺"
        elif idx == len(auction_rows) - 1:
            tag = "★09:25 最终撮合定格"

        print(
            f"  {r['time']:<10} {p:>8.2f} {pct:>+8.2f}% {v:>10}手 {v_diff:>+12}手   {tag}"
        )
        last_p = p
        last_v = v

    # 输出开盘前3分钟 (09:30~09:33) 承接验真
    if open_3m_rows and final_row:
        op = final_row["price"]
        high_3m = max(r["price"] for r in open_3m_rows)
        low_3m = min(r["price"] for r in open_3m_rows)
        close_3m = open_3m_rows[-1]["price"]
        buy_amt = sum(r["price"] * r["vol"] * 100.0 for r in open_3m_rows if r["bs"] == 2)
        sell_amt = sum(r["price"] * r["vol"] * 100.0 for r in open_3m_rows if r["bs"] == 1)
        net_amt_wan = (buy_amt - sell_amt) / 1e4
        hold_open = "未破开盘价(极强)" if low_3m >= op else f"下探 {low_3m:.2f} 元(破开盘价 {(low_3m/op-1)*100:+.2f}%)"

        print("\n--- 三、 开盘前 3 分钟 (09:30 ~ 09:33) 盘口承接验真 ---")
        print(
            f"  前3分钟区间 : 开盘 {op:.2f} -> 最高 {high_3m:.2f} / 最低 {low_3m:.2f} -> 09:33报 {close_3m:.2f} [{hold_open}]"
        )
        print(
            f"  主动买卖对比: 外盘主动买 {buy_amt/1e4:.0f} 万元 vs 内盘主动卖 {sell_amt/1e4:.0f} 万元 | "
            f"净主动买 {net_amt_wan:+.0f} 万元"
        )
        if qt:
            print(
                f"  当前最新状态: 现价 {qt['price']:.2f} 元 ({qt['pct']:+.2f}%) | "
                f"全天最高 {qt['high']:.2f} / 最低 {qt['low']:.2f} | 换手率 {qt['turnover_rate']:.2f}%"
            )
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="A股 09:15~09:25 集合竞价逐秒拆解与弱转强/强转弱诊断工具"
    )
    parser.add_argument(
        "codes",
        nargs="*",
        default=["002384"],
        help="股票代码（支持同时传多个，如: python get_jingjia.py 002642 600467 002771 002384）",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="打印 09:15~09:25 每一条逐秒快照（默认智能折叠重复价格节点）",
    )
    args = parser.parse_args()
    for code in args.codes:
        analyze_single_stock(code, show_all_ticks=args.all)


if __name__ == "__main__":
    main()
