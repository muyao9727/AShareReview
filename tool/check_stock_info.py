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


def get_secid(code: str) -> str:
    code = code.strip()
    if code.startswith(("6", "5", "9")):
        return f"1.{code}"
    return f"0.{code}"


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


def check_stock(code: str = "002384") -> None:
    secid = get_secid(code)

    # 1. 近 10 个交易日 K 线（精准还原支撑/压力台阶与真实成交额）
    k_url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}"
        "&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
        "&klt=101&fqt=1&end=20500101&lmt=10"
    )
    k_data = fetch_json(k_url).get("data") or {}
    name = k_data.get("name", code)
    klines = k_data.get("klines") or []

    print(f"=== 一、 {name} ({code}) 近10个交易日 K 线台阶 ===")
    print(f"{'日期':<12} {'开盘':>7} {'收盘':>7} {'最高':>7} {'最低':>7} {'涨跌幅':>8} {'成交额(亿)':>10} {'换手%':>7}")
    highs, lows = [], []
    for row in klines:
        # 日期,开,收,高,低,量,额,振幅,涨跌幅,涨跌额,换手
        p = row.split(",")
        highs.append(float(p[3]))
        lows.append(float(p[4]))
        amt_yi = float(p[6]) / 1e8
        print(
            f"{p[0]:<12} {float(p[1]):>7.2f} {float(p[2]):>7.2f} {float(p[3]):>7.2f} "
            f"{float(p[4]):>7.2f} {float(p[8]):>+7.2f}% {amt_yi:>9.2f} {float(p[10]):>6.2f}%"
        )
    if highs and lows:
        print(f"  >> 近10日区间最高: {max(highs):.2f} 元 | 区间最低: {min(lows):.2f} 元")

    # 2. 最近一次龙虎榜买卖前五席位（看透机构、深股通、知名游资谁在博弈）
    print(f"\n=== 二、 {name} ({code}) 最近一次龙虎榜席位底牌 ===")
    lhb_url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?sortColumns=TRADE_DATE&sortTypes=-1&pageSize=1&pageNumber=1"
        "&reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
        f'&filter=(SECURITY_CODE="{code}")'
    )
    lhb_rows = ((fetch_json(lhb_url).get("result") or {}).get("data")) or []
    if not lhb_rows:
        print("  近期暂无龙虎榜记录。")
    else:
        latest = lhb_rows[0]
        t_date = (latest.get("TRADE_DATE") or "")[:10]
        reason = latest.get("EXPLANATION", "")
        net_wan = (latest.get("BILLBOARD_NET_AMT") or 0) / 1e4
        print(f"  最近上榜日期: {t_date} | 上榜原因: {reason} | 龙虎榜净额: {net_wan:+.1f} 万")

        for label, rep, sort_col in [
            ("买入前 5 席位", "RPT_BILLBOARD_DAILYDETAILSBUY", "BUY"),
            ("卖出前 5 席位", "RPT_BILLBOARD_DAILYDETAILSSELL", "SELL"),
        ]:
            s_url = (
                "https://datacenter-web.eastmoney.com/api/data/v1/get"
                f"?sortColumns={sort_col}&sortTypes=-1&pageSize=5&pageNumber=1"
                f"&reportName={rep}&columns=ALL"
                f"&filter=(SECURITY_CODE=\"{code}\")(TRADE_DATE='{t_date}')"
            )
            s_rows = ((fetch_json(s_url).get("result") or {}).get("data")) or []
            print(f"  【{label}】")
            for idx, r in enumerate(s_rows, 1):
                dept = r.get("OPERATEDEPT_NAME", "未知席位")
                b_wan = (r.get("BUY") or 0) / 1e4
                s_wan = (r.get("SELL") or 0) / 1e4
                print(f"    {idx}. {dept:<32} 买: {b_wan:>8.1f}万 | 卖: {s_wan:>8.1f}万 | 净: {b_wan-s_wan:>+8.1f}万")

    # 3. 最新 8 条公司公告（第一时间防减持/解禁/问询函/回购进展雷）
    print(f"\n=== 三、 {name} ({code}) 最新 8 条官方公告 ===")
    ann_url = (
        "https://np-anotice-stock.eastmoney.com/api/security/ann"
        f"?sr=-1&page_size=8&page_index=1&ann_type=A&stock_list={code}"
    )
    anns = ((fetch_json(ann_url).get("data") or {}).get("list")) or []
    if not anns:
        print("  暂未拉取到公告数据（若为 ETF 属正常现象）。")
    else:
        for a in anns:
            dt = (a.get("notice_date") or "")[:10]
            title = a.get("title", "")
            print(f"  [{dt}] {title}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "002384"
    check_stock(target)
