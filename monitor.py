import ctypes
import datetime
import json
import os
import sys
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if os.name == "nt":
    from ctypes import wintypes

# 确保 Windows 终端中文输入输出不乱码，并开启彩色文字支持
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if os.name == "nt":
    os.system("")  # 激活 Windows 控制台 ANSI 颜色渲染

# ==================== 默认联动风向标 & 基础设置 ====================
DEFAULT_MAIN_CODE = "002384"   # 默认主盯持仓：东山精密
DEFAULT_COST = 88.20           # 东山精密默认成本价
DEFAULT_SHARES = 100           # 默认股数（1手 = 100股）
PEER_CODES = ["002463", "300308", "300502", "002913", "589800"]
REFRESH_SECONDS = 5            # 刷新频率（秒）
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
# =================================================================

# 创建直连专用的请求会话：关闭系统代理读取，并配置轻量自动重连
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


def get_secid(code: str) -> str:
    """判断交易所前缀：沪市/科创板/沪ETF(6,5开头)用 1.，深市/创业板/北交所用 0."""
    code = code.strip()
    if code.startswith(("6", "5")):
        return f"1.{code}"
    return f"0.{code}"


def get_limit_ratio(code: str) -> float:
    """判断日常涨跌幅限制：创业板(300/301)、科创板(688) 20%，北交所 30%，主板 10%"""
    if code.startswith(("300", "301", "688")):
        return 0.20
    if code.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


def safe_num(val, default: float = 0.0) -> float:
    """防止未开盘接口返回 '-' 字符串导致转数字崩溃"""
    return float(val) if isinstance(val, (int, float)) else default


def fetch_json(url: str) -> dict:
    # 东财节点偶发掐断连接时，自动轮换备用域名并重试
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
            resp = SESSION.get(target_url, headers=HEADERS, timeout=6)
            resp.raise_for_status()
            return json.loads(resp.content.decode("utf-8"))
        except Exception as exc:
            last_exc = exc
            time.sleep(0.25 * (i // len(candidates) + 1))
    assert last_exc is not None
    raise last_exc


def set_window_title(title: str) -> None:
    """低调修改终端窗口标题，最小化到任务栏也能余光看到最新价"""
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(title)
        except Exception:
            pass


def silent_flash_alert() -> None:
    """完全静音提醒：仅让 Windows 底部任务栏图标静悄悄闪烁亮橙灯，绝不发声、不弹窗遮屏"""
    if os.name != "nt":
        return
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if not hwnd:
            return

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        # 0x02(仅闪任务栏) | 0x0C(窗口不在前台时持续橙灯闪烁直到点击)
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x0E, 3, 0)
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


def fetch_quotes(codes: list[str]) -> dict:
    """批量抓取最新价、涨跌幅、成交手数、成交额、换手率、昨收、主力净流入"""
    secids = ",".join(get_secid(c) for c in codes)
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
        f"&secids={secids}"
        "&fields=f12,f14,f2,f3,f5,f6,f8,f15,f16,f18,f62"
    )
    items = (fetch_json(url).get("data") or {}).get("diff") or []
    return {x["f12"]: x for x in items if "f12" in x}


def fetch_recent_levels(code: str, days: int = 15) -> dict:
    """拉取近 15 个交易日 K 线，算出支撑/压力参考价"""
    secid = get_secid(code)
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}"
        "&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f57,f59"
        f"&klt=101&fqt=1&end=20500101&lmt={days}"
    )
    klines = (fetch_json(url).get("data") or {}).get("klines") or []
    rows = [x.split(",") for x in klines]
    if not rows:
        return {}
    recent_5 = rows[-5:]
    recent_10 = rows[-10:]
    low_5d = min(float(r[4]) for r in recent_5)
    high_5d = max(float(r[3]) for r in recent_5)
    low_10d = min(float(r[4]) for r in recent_10)
    high_10d = max(float(r[3]) for r in recent_10)
    return {
        "low_5d": low_5d,
        "high_5d": high_5d,
        "low_10d": low_10d,
        "high_10d": high_10d,
    }


def fetch_order_book_top3(code: str) -> tuple[list, list]:
    """从腾讯接口抓取卖1~卖3、买1~买3，看涨停封单厚度或上方压单"""
    prefix = "sh" if code.startswith(("6", "5")) else "sz"
    resp = SESSION.get(f"https://qt.gtimg.cn/q={prefix}{code}", headers=HEADERS, timeout=5)
    parts = resp.text.split("~")
    if len(parts) < 30:
        return [], []
    sells = [(parts[19 + i * 2], parts[20 + i * 2]) for i in range(2, -1, -1)]
    buys = [(parts[9 + i * 2], parts[10 + i * 2]) for i in range(3)]
    return sells, buys


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def ask_float(prompt: str, default: float) -> float:
    while True:
        raw = input(prompt).strip()
        if not raw:
            return default
        try:
            val = float(raw)
            if val >= 0:
                return val
            print("  输入不能为负数，请重新输入（直接回车使用默认值）。")
        except ValueError:
            print("  格式不对哦，请输入数字（例如 91.50），或直接回车。")


def ask_float_list(prompt: str, default_list: list[float]) -> list[float]:
    while True:
        raw = input(prompt).strip()
        if not raw:
            return default_list
        cleaned = raw.replace("，", ",").replace(" ", ",")
        if cleaned == "0":
            return []
        try:
            vals = sorted({float(x) for x in cleaned.split(",") if x})
            if all(v > 0 for v in vals):
                return vals
            print("  目标价必须大于 0（若想关闭可输入 0）。")
        except ValueError:
            print("  格式不对哦，多个价格请用逗号隔开（如 95,96.9,100），或直接回车。")


def setup_config(cli_code: str | None = None) -> dict:
    """启动时先查一次行情，展示参考止跌/止盈标尺，再引导用户输入"""
    print("==================== 欢迎使用实时盯盘哨兵 ====================")
    raw_code = cli_code or input(f"1) 请输入盯盘股票代码（直接回车默认 {DEFAULT_MAIN_CODE} 东山精密）: ").strip()
    code = raw_code if raw_code else DEFAULT_MAIN_CODE

    print(f"\n正在获取 {code} 的最新行情和近期高低点标尺，请稍等...")
    quotes = fetch_quotes([code])
    q = quotes.get(code)
    if not q:
        raise ValueError(f"未找到代码 {code} 的实时行情，请检查代码是否输入正确。")

    levels = fetch_recent_levels(code)
    name = q.get("f14", code)
    price = safe_num(q.get("f2"))
    pct = safe_num(q.get("f3"))
    pre_close = safe_num(q.get("f18"))
    vol_hand = safe_num(q.get("f5"))
    amt_yuan = safe_num(q.get("f6"))
    avg_price = (amt_yuan / (vol_hand * 100.0)) if (vol_hand > 0 and price > 0) else price
    base_p = price if price > 0 else pre_close
    dec = 3 if code.startswith(("5", "1")) and base_p < 10 else 2

    ratio = get_limit_ratio(code)
    next_limit_up = round(base_p * (1 + ratio), dec)
    next_limit_down = round(base_p * (1 - ratio), dec)
    low_5d = levels.get("low_5d", round(base_p * 0.95, dec))
    high_10d = levels.get("high_10d", round(base_p * 1.05, dec))

    ref_pullback_2 = round(base_p * 0.98, dec)
    ref_pullback_3 = round(base_p * 0.97, dec)

    print(f"\n--- 【{name} ({code})】止跌 / 止盈参考标尺 ---")
    print(f"  当前价(或最近收盘): {base_p:.{dec}f} ({pct:+.2f}%) | 昨收: {pre_close:.{dec}f} | 分时黄线: {avg_price:.{dec}f}")
    print(f"  近5日最低支撑: {low_5d:.{dec}f} | 近10日最高压力: {high_10d:.{dec}f}")
    print(f"  下一交易日涨停上限: {next_limit_up:.{dec}f} | 跌停下限: {next_limit_down:.{dec}f}")
    print(f"  止跌防守参考: 弱回踩(-2%)={ref_pullback_2:.{dec}f} | 常规止跌(-3%)={ref_pullback_3:.{dec}f} | 黄线={avg_price:.{dec}f}")

    # 2) 成本与股数（如果选的是默认 002384，默认带出 88.20 和 100 股）
    def_cost = DEFAULT_COST if code == DEFAULT_MAIN_CODE else 0.0
    cost = ask_float(
        f"\n2) 买入成本价（不持仓只想盯盘请填 0，回车默认 {def_cost:.{dec}f}）: ",
        def_cost,
    )
    shares = 0
    if cost > 0:
        def_shares = float(DEFAULT_SHARES if code == DEFAULT_MAIN_CODE else 100)
        shares = int(ask_float(f"   持有股数（1手=100股，回车默认 {int(def_shares)}）: ", def_shares))

    # 3) 计算一个贴合当前股价的推荐默认止跌/防守价，方便直接回车
    if code == DEFAULT_MAIN_CODE and base_p >= 91.50:
        default_floor = 91.50
    elif cost > 0 and base_p > cost * 1.02:
        default_floor = round(max(cost, ref_pullback_3), dec)
    else:
        default_floor = ref_pullback_3

    floor_price = ask_float(
        f"3) 请输入【止跌/防守报警价】（跌破此价静音闪灯；回车默认 {default_floor:.{dec}f}，填 0 关闭）: ",
        default_floor,
    )

    # 4) 推荐默认止盈目标价
    if code == DEFAULT_MAIN_CODE and base_p < 95.0:
        default_targets = [95.00, 96.90, 100.00]
    else:
        t1 = round(base_p * 1.03, dec)
        t2 = round(high_10d, dec) if high_10d > base_p * 1.01 else round(base_p * 1.06, dec)
        default_targets = sorted({t1, t2})

    target_str = ",".join(f"{t:.{dec}f}" for t in default_targets)
    targets = ask_float_list(
        f"4) 请输入【止盈/突破报警价】（多个用逗号隔开；回车默认 {target_str}，填 0 关闭）: ",
        default_targets,
    )

    return {
        "code": code,
        "cost": cost,
        "shares": shares,
        "floor_price": floor_price,
        "targets": targets,
        "dec": dec,
    }


def run_monitor(cfg: dict, once: bool = False) -> None:
    code = cfg["code"]
    cost = cfg["cost"]
    shares = cfg["shares"]
    floor_price = cfg["floor_price"]
    targets = cfg["targets"]
    dec = cfg["dec"]

    triggered_flags: set[str] = set()  # 防止同一个条件每 5 秒重复鸣叫
    recent_alerts: list[str] = []       # 屏幕上保留最近 5 条警报记录
    all_codes = [code] + [c for c in PEER_CODES if c != code]

    while True:
        now_dt = datetime.datetime.now()
        now_str = now_dt.strftime("%H:%M:%S")
        hhmm = now_dt.strftime("%H:%M")

        try:
            data_map = fetch_quotes(all_codes)
            sells, buys = fetch_order_book_top3(code)
            main = data_map.get(code)

            if not once:
                clear_screen()

            print(f"========== 实时盯盘哨兵 | 刷新时间: {now_str} (按 Ctrl+C 退出) ==========")
            if not main:
                print(f"暂未获取到 {code} 的实时数据，等待下次刷新...")
            else:
                name = main.get("f14", code)
                price = safe_num(main.get("f2"))
                pct = safe_num(main.get("f3"))
                vol_hand = safe_num(main.get("f5"))
                amt_yuan = safe_num(main.get("f6"))
                turn = safe_num(main.get("f8"))
                high_p = safe_num(main.get("f15"))
                low_p = safe_num(main.get("f16"))
                pre_close = safe_num(main.get("f18"))
                main_yi = safe_num(main.get("f62")) / 1e8

                avg_price = (amt_yuan / (vol_hand * 100.0)) if (vol_hand > 0 and price > 0) else price
                vwap_status = "在均价黄线上(强)" if price >= avg_price else "跌破均价黄线(弱!)"

                print(f"\n【主盯股票】{name} ({code})")
                print(
                    f"  最新价: {price:.{dec}f} ({pct:+.2f}%) | 最高/最低: {high_p:.{dec}f}/{low_p:.{dec}f} | "
                    f"分时黄线: {avg_price:.{dec}f} [{vwap_status}]"
                )
                if cost > 0 and shares > 0 and price > 0:
                    profit_rmb = (price - cost) * shares
                    profit_pct = (price / cost - 1) * 100.0
                    print(
                        f"  持仓账本: 成本 {cost:.{dec}f} × {shares}股 | "
                        f"当前浮盈: {profit_rmb:+.1f} 元 ({profit_pct:+.2f}%)"
                    )
                print(
                    f"  资金换手: 成交 {amt_yuan/1e8:.2f} 亿 | 换手 {turn:.2f}% | "
                    f"主力净流 {main_yi:+.2f} 亿 | 昨收 {pre_close:.{dec}f}"
                )

                # 显示你当前设定的报警线及距离百分比
                watch_parts = []
                if floor_price > 0 and price > 0:
                    dist_floor = (floor_price / price - 1) * 100.0
                    watch_parts.append(f"止跌报警={floor_price:.{dec}f}({dist_floor:+.2f}%)")
                if targets and price > 0:
                    t_desc = ", ".join(f"{t:.{dec}f}({(t/price-1)*100:+.2f}%)" for t in targets)
                    watch_parts.append(f"止盈报警=[{t_desc}]")
                if watch_parts:
                    print("  监控防线: " + " | ".join(watch_parts))

                # 展示盘口前三档，以及买一封单金额（估算封板强度）
                if sells and buys:
                    s_txt = "  ".join(f"卖{3-i}:{p}({v}手)" for i, (p, v) in enumerate(sells))
                    b_txt = "  ".join(f"买{i+1}:{p}({v}手)" for i, (p, v) in enumerate(buys))
                    b1_p, b1_v = float(buys[0][0] or 0), float(buys[0][1] or 0)
                    seal_yi = (b1_p * b1_v * 100.0) / 1e8
                    seal_note = f" (买1约{seal_yi:.2f}亿)" if seal_yi >= 0.05 else ""
                    print(f"  盘口前3档: {s_txt}  |  {b_txt}{seal_note}")

                # 悄悄把最新价和涨跌幅更新到窗口标题栏（最小化在任务栏也能瞟到）
                profit_short = f" | {(price - cost) * shares:+.0f}" if (cost > 0 and shares > 0 and price > 0) else ""
                alert_prefix = "[!] " if recent_alerts else ""
                set_window_title(f"{alert_prefix}{price:.{dec}f} ({pct:+.2f}%){profit_short} - PyTask")

                # -------- 核心静音报警判断（仅在 09:30~15:00 触发，绝不出声，只高亮+任务栏橙灯闪烁） --------
                if price > 0 and "09:30" <= hhmm <= "15:00":
                    profit_tip = f" (浮盈 {(price - cost) * shares:+.0f}元)" if (cost > 0 and shares > 0) else ""
                    new_triggered = False

                    # 1) 跌破止跌防线
                    if floor_price > 0 and price <= floor_price and "FLOOR" not in triggered_flags:
                        triggered_flags.add("FLOOR")
                        recent_alerts.append(
                            f"\033[91m[{now_str}] 触及止跌防线! 现价 {price:.{dec}f} <= {floor_price:.{dec}f}{profit_tip}\033[0m"
                        )
                        new_triggered = True

                    # 2) 跌破分时黄线（站回去会自动重置，方便二次破位再提醒）
                    if vol_hand > 0 and price < avg_price:
                        if "VWAP_DOWN" not in triggered_flags:
                            triggered_flags.add("VWAP_DOWN")
                            recent_alerts.append(
                                f"\033[93m[{now_str}] 白线({price:.{dec}f})跌破黄线({avg_price:.{dec}f})，注意转弱!\033[0m"
                            )
                            new_triggered = True
                    elif "VWAP_DOWN" in triggered_flags:
                        triggered_flags.remove("VWAP_DOWN")

                    # 3) 达到各个止盈目标位
                    for idx, t in enumerate(targets, 1):
                        key = f"TP_{idx}"
                        if price >= t and key not in triggered_flags:
                            triggered_flags.add(key)
                            recent_alerts.append(
                                f"\033[92m[{now_str}] 到达止盈目标 {t:.{dec}f}! 现价 {price:.{dec}f}{profit_tip}\033[0m"
                            )
                            new_triggered = True

                    if new_triggered:
                        silent_flash_alert()

            # -------- 同屏板块风向标 --------
            print("\n【板块联动风向标】")
            print(f"  {'代码':<7} {'名称':<10} {'现价':>7} {'涨跌幅':>8} {'成交(亿)':>8} {'主力净(亿)':>10}")
            for c in PEER_CODES:
                x = data_map.get(c)
                if not x:
                    continue
                p_val = safe_num(x.get("f2"))
                p_dec = 3 if c.startswith(("5", "1")) and p_val < 10 else 2
                print(
                    f"  {c:<7} {x.get('f14', c):<10} {p_val:>7.{p_dec}f} "
                    f"{safe_num(x.get('f3')):>+7.2f}% {safe_num(x.get('f6'))/1e8:>8.2f} "
                    f"{safe_num(x.get('f62'))/1e8:>+9.2f}"
                )

            if recent_alerts:
                print("\n【已触发警报记录】")
                for line in recent_alerts[-5:]:
                    print(f"  >> {line}")
            elif not ("09:30" <= hhmm <= "15:00"):
                print("\n【警报状态】当前非盘中连续交易时段（09:30~15:00 自动开启静音闪灯预警）。")
            else:
                print("\n【警报状态】全程静音监控中，暂未触发高低防线...")

        except Exception as exc:
            print(f"\n[{now_str}] 抓取行情暂时波动（自动重试）: {exc}")

        if once:
            break
        time.sleep(REFRESH_SECONDS)


if __name__ == "__main__":
    try:
        once_flag = "--once" in sys.argv
        args = [a for a in sys.argv[1:] if a != "--once"]
        cli_code = args[0] if args else None
        config = setup_config(cli_code)
        run_monitor(config, once=once_flag)
    except KeyboardInterrupt:
        print("\n已停止盯盘，祝明天顺利吃肉！")
    except Exception as e:
        print(f"\n启动失败: {e}")
