# -*- coding: utf-8 -*-
"""
B2 核对：独立实现 vs 现有引擎 / 模拟账本 / 已发表的研究结果。

用法：python verification/compare.py [--cache 目录]
行情从中证指数官网下载；只读项目文件，不改任何账本。有差异超限时退出码为 1。
"""
import argparse
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, ROOT]
sys.stdout.reconfigure(encoding='utf-8')

import independent_backtest as ib                       # noqa: E402
from asset_allocation_backtest import run_portfolio     # noqa: E402  被核对对象

LIMIT = 1e-4                                            # 验收标准：每日净值相差不超过 0.01%
URL = ('https://www.csindex.com.cn/csindex-home/perf/index-perf'
       '?indexCode={}&startDate=20050101&endDate={}')
FAILS = []


def load_index(code, end, cache):
    path = os.path.join(cache, f'csindex_{code}_{end}.json')
    if not os.path.exists(path):
        req = urllib.request.Request(URL.format(code, end), headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = r.read()
        json.loads(body)
        os.makedirs(cache, exist_ok=True)
        with open(path, 'wb') as f:
            f.write(body)
    with open(path, encoding='utf-8') as f:
        rows = json.load(f)['data']
    return {r['tradeDate']: r for r in rows if r['close']}


def check(label, worst, limit=LIMIT):
    ok = worst <= limit
    print(f"  {'通过' if ok else '不符'}  {label}：最大相差 {worst:.2e}")
    if not ok:
        FAILS.append(label)


def gap(a, b):
    if len(a) != len(b):
        return float('inf')
    return max(abs(x / y - 1) for x, y in zip(a, b, strict=False))


def compare_engine(tr, dv):
    print('\n[1] 回测引擎：逐日净值')
    days = sorted(d for d in tr if d >= '20060101')
    both = [d for d in days if d in dv]

    def wavy(d):                                        # 随时间变化的利率，检验逐日利率是否用对
        return ib.daily_rate(0.01 + 0.03 * ((int(d[:4]) * 7 + int(d[4:6])) % 11) / 10)

    def case(label, use, legs, target, **k):
        px = {c: {d: s[d]['close'] for d in use} for c, s in legs.items()}
        eng = {'cost_rate': k.get('cost', 0.0), 'trend_ma': k.get('trend', 0), 'signal_lag': k.get('lag', 0)}
        theirs, _ = run_portfolio(px, {**target, 'bond': 1 - sum(target.values())}, 0.0, dd_control=False,
                                  bond_factors={d: wavy(d) for d in use}, **eng)
        mine = ib.backtest(use, {c: [px[c][d] for d in use] for c in legs}, target, wavy, **k)
        check(f'{label}（{use[0]}–{use[-1]}，{len(use)} 天）', gap(mine, theirs))

    for w in (0.1, 0.2, 0.3, 0.4, 0.6, 1.0):
        case(f'{w:.0%} 股票 半年再平衡 成本10bp', days, {'A': tr}, {'A': w}, cost=0.001)
    for start in ('20070315', '20081008', '20150612'):   # 非 1 月起步：曾出过 71% 仓位的错
        case('60/40 中途起步', [d for d in days if d >= start], {'A': tr}, {'A': 0.6}, cost=0.001)
    case('60/40 + MA200 同日成交', days, {'A': tr}, {'A': 0.6}, trend=200)
    case('60/40 + MA200 次日成交 成本10bp', days, {'A': tr}, {'A': 0.6}, trend=200, lag=1, cost=0.001)
    case('40/20/40 红利低波', both, {'A': tr, 'B': dv}, {'A': 0.4, 'B': 0.2}, cost=0.001)


def compare_ledgers(px):
    print('\n[2] 模拟账本：用官网行情重算')
    for name, f, trend in (('静态 60/40', 'static6040_paper_state.json', False),
                           ('MA200', 'ma200_paper_state.json', True)):
        with open(os.path.join(ROOT, 'output', f), encoding='utf-8') as fh:
            hist = json.load(fh)['history']
        days = [h['date'] for h in hist]
        want = [d for d in sorted(px) if days[0] <= d <= days[-1]]
        if want != days:
            FAILS.append(f'{name} 交易日')
            print(f'  不符  {name} 交易日与官网不一致：{sorted(set(want) ^ set(days))}')
            continue
        op, cl = [px[d]['open'] for d in days], [px[d]['close'] for d in days]
        avg = None
        if trend:
            every = sorted(px)
            at = {d: i for i, d in enumerate(every)}
            avg = [sum(px[x]['close'] for x in every[at[d] - 199:at[d] + 1]) / 200 for d in days]
            check(f'{name} 200 日均线', gap(avg, [h['ma'] for h in hist]))
        check(f'{name} 行情（开盘、收盘）', max(gap(op, [h['open'] for h in hist]), gap(cl, [h['close'] for h in hist])))
        path, trades = ib.ledger(days, op, cl, [h['cash_rate'] for h in hist], average=avg)
        check(f'{name} 每日净值（{len(days)} 天，末日 {path[-1]:,.2f} / 账本 {hist[-1]["equity"]:,.2f}）',
              gap(path, [h['equity'] for h in hist]))
        theirs = [h['date'] for h in hist if 'trade' in h]
        print(f"  {'通过' if sorted(trades) == theirs else '不符'}  {name} 调仓日：{theirs}")
        if sorted(trades) != theirs:
            FAILS.append(f'{name} 调仓日')


def compare_published(tr):
    print('\n[3] 已发表的研究结果：纯持有沪深300 全收益（不涉及利率，可完全复算）')
    for a, b, ret, dd in (('20060101', '20161231', 3.205, 0.720), ('20170101', '20241231', 0.412, 0.416),
                          ('20250101', '20260930', 0.195, 0.133)):
        p = [tr[d]['close'] for d in sorted(tr) if a <= d <= b]
        check(f'{a}–{b} 累计 {p[-1] / p[0] - 1:.1%}（发表 {ret:.1%}）', abs(p[-1] / p[0] - 1 - ret), 0.00051)
        check(f'{a}–{b} 最大回撤 {ib.max_drawdown(p):.1%}（发表 {dd:.1%}）', abs(ib.max_drawdown(p) - dd), 0.00051)


def ratio_table(tr, rate):
    print(f'\n[4] 各股票比例的历史结果（现金固定年化 {rate:.1%}，成本 10bp，2006 年起）')
    days = sorted(d for d in tr if d >= '20060101')
    late = [d for d in days if d >= '20100101']
    print('  比例   最大回撤  满5年仍亏  最差5年   满3年仍亏  亏损年份  年化06起  年化10起')
    for w in (0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 1.0):
        def run(ds, w=w):
            return ib.backtest(ds, {'A': [tr[d]['close'] for d in ds]}, {'A': w},
                               lambda d: ib.daily_rate(rate), cost=0.001)
        p, q = run(days), run(late)
        five, three = ib.holding_periods(days, p, 5), ib.holding_periods(days, p, 3)
        yrs = ib.calendar_years(days, p)
        print(f'  {w:4.0%} {ib.max_drawdown(p):9.1%} {sum(x < 0 for x in five) / len(five):9.1%} {min(five):9.1%}'
              f' {sum(x < 0 for x in three) / len(three):9.1%} {sum(v < 0 for v in yrs.values()):5d}/{len(yrs)}'
              f' {ib.annual_return(days, p):9.1%} {ib.annual_return(late, q):9.1%}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache', default=os.path.join(ROOT, 'data', 'cache'))
    ap.add_argument('--end', default='20261231')
    ap.add_argument('--cash', type=float, default=0.014)
    a = ap.parse_args()
    tr, px, dv = (load_index(c, a.end, a.cache) for c in ('H00300', '000300', 'H20269'))
    # 全收益指数在休市日也会给一行（点位不变），且 2009-10 前没有成交量，不能按成交量剔除；
    # 统一用价格指数 000300 的交易日对齐
    px = {d: r for d, r in px.items() if r['open'] and r['tradingVol']}
    tr, dv = ({d: r for d, r in s.items() if d in px} for s in (tr, dv))
    print(f'中证指数官网：H00300 {len(tr)} 天，000300 {len(px)} 天，H20269 {len(dv)} 天')
    compare_engine(tr, dv)
    compare_ledgers(px)
    compare_published(tr)
    ratio_table(tr, a.cash)
    print(f"\n结论：{'全部通过' if not FAILS else '有差异：' + '；'.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
