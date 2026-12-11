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


def safe_num(val, default: float = 0.0) -> float:
    return float(val) if isinstance(val, (int, float)) else default


def main() -> None:
    # 1. 七大核心指数实时数据（含沪深两市涨跌平家数 f104/f105/f106 与两市成交额）
    indices = [
        "1.000001",  # 上证指数
        "0.399001",  # 深证成指
        "0.399006",  # 创业板指
        "1.000688",  # 科创50
        "1.000680",  # 科创综指
        "1.000300",  # 沪深300
        "0.899050",  # 北证50
    ]
    idx_url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
        f"&secids={','.join(indices)}"
        "&fields=f12,f14,f2,f3,f4,f6,f15,f16,f17,f18,f104,f105,f106,f62"
    )
    idx_list = (fetch_json(idx_url).get("data") or {}).get("diff") or []

    print("=== 一、 A股大盘核心指数实时全景 ===")
    print(f"{'指数名称':<10} {'最新点位':>10} {'涨跌幅':>8} {'最高/最低':>18} {'成交额(亿)':>10} {'主力净(亿)':>10}")
    sh_amt, sz_amt = 0.0, 0.0
    sh_up = sh_dn = sh_flat = 0
    sz_up = sz_dn = sz_flat = 0
    sh_main = sz_main = 0.0

    for x in idx_list:
        code = x.get("f12", "")
        name = x.get("f14", code)
        price = safe_num(x.get("f2"))
        pct = safe_num(x.get("f3"))
        amt_yi = safe_num(x.get("f6")) / 1e8
        high = safe_num(x.get("f15"))
        low = safe_num(x.get("f16"))
        main_yi = safe_num(x.get("f62")) / 1e8

        if code == "000001":
            sh_amt, sh_main = amt_yi, main_yi
            sh_up, sh_dn, sh_flat = int(safe_num(x.get("f104"))), int(safe_num(x.get("f105"))), int(safe_num(x.get("f106")))
        elif code == "399001":
            sz_amt, sz_main = amt_yi, main_yi
            sz_up, sz_dn, sz_flat = int(safe_num(x.get("f104"))), int(safe_num(x.get("f105"))), int(safe_num(x.get("f106")))

        hl_str = f"{high:.1f}/{low:.1f}"
        print(f"{name:<10} {price:>10.2f} {pct:>+7.2f}% {hl_str:>18} {amt_yi:>9.1f} {main_yi:>+9.1f}")

    total_amt = sh_amt + sz_amt
    total_up = sh_up + sz_up
    total_dn = sh_dn + sz_dn
    total_flat = sh_flat + sz_flat
    total_main = sh_main + sz_main

    print("\n=== 二、 两市总温度（钱多不多、赚不赚钱） ===")
    print(f"沪深两市总成交额: {total_amt:.1f} 亿元 (沪市 {sh_amt:.1f}亿 + 深市 {sz_amt:.1f}亿)")
    print(f"沪深涨跌家数对比: 上涨 {total_up} 家 | 下跌 {total_dn} 家 | 平盘 {total_flat} 家")
    print(f"两市总体主力净流: {total_main:+.2f} 亿元")

    # 2. 行业板块：按主力净流入排序（前6 & 后5）
    ind_in_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=6&po=1&np=1"
        "&fltt=2&invt=2&fid=f62&fs=m:90+t:2+f:!50&fields=f14,f3,f62"
    )
    ind_out_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=5&po=0&np=1"
        "&fltt=2&invt=2&fid=f62&fs=m:90+t:2+f:!50&fields=f14,f3,f62"
    )
    ind_in = (fetch_json(ind_in_url).get("data") or {}).get("diff") or []
    ind_out = (fetch_json(ind_out_url).get("data") or {}).get("diff") or []

    print("\n=== 三、 行业板块主力资金流向（大资金今天在抢谁、卖谁） ===")
    print("【主力净流入前 6 行业】")
    for b in ind_in:
        print(f"  + {b['f14']:<14} 涨幅: {safe_num(b.get('f3')):>+6.2f}% | 主力净流: {safe_num(b.get('f62'))/1e8:>+7.2f} 亿元")
    print("【主力净流出前 5 行业】")
    for b in ind_out:
        print(f"  - {b['f14']:<14} 涨幅: {safe_num(b.get('f3')):>+6.2f}% | 主力净流: {safe_num(b.get('f62'))/1e8:>+7.2f} 亿元")

    # 3. 热门概念：按涨幅前 6 & 主力净流入前 6
    con_up_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=6&po=1&np=1"
        "&fltt=2&invt=2&fid=f3&fs=m:90+t:3+f:!50&fields=f14,f3,f62"
    )
    con_in_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=6&po=1&np=1"
        "&fltt=2&invt=2&fid=f62&fs=m:90+t:3+f:!50&fields=f14,f3,f62"
    )
    con_up = (fetch_json(con_up_url).get("data") or {}).get("diff") or []
    con_in = (fetch_json(con_in_url).get("data") or {}).get("diff") or []

    print("\n=== 四、 热门概念主线（情绪热点 + 资金真金白银方向） ===")
    print("【涨幅前 6 概念】")
    for c in con_up:
        print(f"  ↑ {c['f14']:<14} 涨幅: {safe_num(c.get('f3')):>+6.2f}% | 主力净流: {safe_num(c.get('f62'))/1e8:>+7.2f} 亿元")
    print("【主力净流入前 6 概念】")
    for c in con_in:
        print(f"  ★ {c['f14']:<14} 涨幅: {safe_num(c.get('f3')):>+6.2f}% | 主力净流: {safe_num(c.get('f62'))/1e8:>+7.2f} 亿元")

    # 4. 市场情绪极端值：涨幅 >=9.8% 逼近涨停数量 vs 跌幅 <=-9.0% 数量（按全市场排名前100抽样）
    top_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=100&po=1&np=1"
        "&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12,f14,f3"
    )
    bot_url = (
        "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=50&po=0&np=1"
        "&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12,f14,f3"
    )
    top_stocks = (fetch_json(top_url).get("data") or {}).get("diff") or []
    bot_stocks = (fetch_json(bot_url).get("data") or {}).get("diff") or []
    limit_up_like = [s for s in top_stocks if safe_num(s.get("f3")) >= 9.8]
    big_drop_like = [s for s in bot_stocks if safe_num(s.get("f3")) <= -9.0]

    print("\n=== 五、 市场短线情绪温度计（沪深A股，不含北交所） ===")
    up_hint = "不少于 100 家" if len(limit_up_like) == 100 else f"{len(limit_up_like)} 家"
    dn_hint = "不少于 50 家" if len(big_drop_like) == 50 else f"{len(big_drop_like)} 家"
    print(f"逼近或封死涨停(>=9.8%): {up_hint} | 大跌/跌停(<=-9.0%): {dn_hint}")


if __name__ == "__main__":
    main()
