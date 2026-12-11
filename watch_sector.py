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
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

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

# 默认观察池：算力光模块/PCB主线 + 你的重点关注/对照标的
DEFAULT_WATCHLIST = [
    "002384",  # 东山精密
    "002913",  # 奥士康
    "002463",  # 沪电股份
    "300308",  # 中际旭创
    "300502",  # 新易盛
    "300394",  # 天孚通信
    "300476",  # 胜宏科技
    "601138",  # 工业富联
    "589800",  # 科创综指ETF易方达
    "603986",  # 兆易创新
    "002407",  # 多氟多
    "603215",  # 比依股份
]


def get_secid(code: str) -> str:
    code = code.strip()
    if code.startswith(("6", "5", "9")):
        return f"1.{code}"
    return f"0.{code}"


def get_tencent_code(code: str) -> str:
    code = code.strip()
    prefix = "sh" if code.startswith(("6", "5", "9")) else "sz"
    return f"{prefix}{code}"


def safe_num(val, default: float = 0.0) -> float:
    return float(val) if isinstance(val, (int, float)) else default


def fetch_json(url: str) -> dict:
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


def show_order_book(code: str) -> None:
    """获取单只焦点股票的实时五档买卖盘（看上方卖压 & 下方托单）"""
    t_code = get_tencent_code(code)
    resp = SESSION.get(f"https://qt.gtimg.cn/q={t_code}", headers=HEADERS, timeout=6)
    resp.raise_for_status()
    raw = resp.text
    if "~" not in raw:
        return
    parts = raw.split("~")
    if len(parts) < 35:
        return

    name = parts[1]
    price = parts[3]
    sells = list(zip(parts[19:29:2], parts[20:30:2]))
    buys = list(zip(parts[9:19:2], parts[10:20:2]))

    print(f"\n=== 焦点股实时五档盘口：{name} ({code}) | 现价 {price} ===")
    for idx in range(4, -1, -1):
        p, v = sells[idx]
        print(f"  卖{idx+1}: {p:>8}  | {v:>6} 手")
    print("  ------------------------------")
    for idx in range(5):
        p, v = buys[idx]
        print(f"  买{idx+1}: {p:>8}  | {v:>6} 手")


def watch(codes: list[str]) -> None:
    secids = [get_secid(c) for c in codes]
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
        f"&secids={','.join(secids)}"
        "&fields=f12,f14,f2,f3,f6,f8,f9,f10,f20,f34,f35,f62"
    )
    items = (fetch_json(url).get("data") or {}).get("diff") or []
    # 按传入顺序排列
    item_map = {x.get("f12"): x for x in items}

    print("=== 自选池 & 同板块算力链实时联动雷达 ===")
    print(
        f"{'代码':<7} {'名称':<11} {'现价':>7} {'涨跌幅':>8} {'成交(亿)':>8} "
        f"{'换手%':>6} {'量比':>5} {'PE动':>6} {'外盘买%':>7} {'主力净(亿)':>10}"
    )

    for c in codes:
        x = item_map.get(c)
        if not x:
            continue
        name = x.get("f14", c)[:10]
        price = safe_num(x.get("f2"))
        pct = safe_num(x.get("f3"))
        amt_yi = safe_num(x.get("f6")) / 1e8
        turn = safe_num(x.get("f8"))
        vol_r = safe_num(x.get("f10"))
        pe = safe_num(x.get("f9"))
        outer = safe_num(x.get("f34"))
        inner = safe_num(x.get("f35"))
        outer_pct = (outer / (outer + inner) * 100.0) if (outer + inner) > 0 else 0.0
        main_yi = safe_num(x.get("f62")) / 1e8

        dec = 3 if c.startswith(("5", "1")) and price < 10 else 2
        print(
            f"{c:<7} {name:<11} {price:>7.{dec}f} {pct:>+7.2f}% {amt_yi:>8.2f} "
            f"{turn:>6.2f} {vol_r:>5.2f} {pe:>6.1f} {outer_pct:>6.1f}% {main_yi:>+9.2f}"
        )

    if codes:
        show_order_book(codes[0])


if __name__ == "__main__":
    user_codes = sys.argv[1:] if len(sys.argv) > 1 else DEFAULT_WATCHLIST
    watch(user_codes)
