# -*- coding: utf-8 -*-
"""独立回测与现有引擎、账本逐日互核 · 离线测试（随机行情，不联网）。"""
import os
import random
import sys
from datetime import date, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'verification')]
pytest.importorskip('tushare')

import independent_backtest as ib                     # noqa: E402
import ma200_paper_trade as pt                        # noqa: E402
from asset_allocation_backtest import run_portfolio   # noqa: E402


def market(seed, n=900, start=date(2019, 3, 11)):
    rng, days, d = random.Random(seed), [], start
    while len(days) < n:
        if d.weekday() < 5 and rng.random() > 0.03:
            days.append(d.strftime('%Y%m%d'))
        d += timedelta(days=1)

    def walk():
        p, out = 100.0, []
        for _ in days:
            p *= 1 + rng.gauss(0.0002, 0.02)
            out.append(p)
        return out
    return days, walk(), walk(), {x: 1 + rng.random() * 2e-4 for x in days}


@pytest.mark.parametrize('seed', range(5))
@pytest.mark.parametrize('target, opts', [
    ({'A': 0.2}, {}), ({'A': 0.6}, {'cost': 0.001}), ({'A': 0.4, 'B': 0.2}, {'cost': 0.001}),
    ({'A': 0.6}, {'trend': 50}), ({'A': 0.6}, {'trend': 50, 'lag': 1, 'cost': 0.001}),
])
def test_engine_matches_independent(seed, target, opts):
    days, a, b, cash = market(seed)
    legs = {k: v for k, v in (('A', a), ('B', b)) if k in target}
    mine = ib.backtest(days, legs, target, cash.get, **opts)
    theirs, _ = run_portfolio({k: dict(zip(days, v, strict=False)) for k, v in legs.items()},
                              {**target, 'bond': 1 - sum(target.values())}, 0.0, dd_control=False,
                              bond_factors=cash, cost_rate=opts.get('cost', 0.0),
                              trend_ma=opts.get('trend', 0), signal_lag=opts.get('lag', 0))
    assert mine == pytest.approx(theirs, rel=1e-10)


@pytest.mark.parametrize('mode', ['static', 'ma200'])
@pytest.mark.parametrize('seed', range(5))
def test_ledger_matches_independent(seed, mode):
    days, close, other, _ = market(seed, 400)
    rng = random.Random(seed)
    op = [c * (1 + rng.gauss(0, 0.005)) for c in close]
    avg = [sum(close[max(0, i - 30):i + 1]) / len(close[max(0, i - 30):i + 1]) for i in range(len(days))]
    rates = [0.01 + rng.random() * 0.02 for _ in days]
    st = pt.new_state(days[0], mode=mode)
    for d, o, c, m, r in zip(days, op, close, avg, rates, strict=False):
        pt.process_day(st, {'date': d, 'open': o, 'close': c, 'ma': m}, r)
    path, trades = ib.ledger(days, op, close, rates, average=avg if mode == 'ma200' else None)
    assert path == pytest.approx([h['equity'] for h in st['history']], abs=0.006)
    booked = {h['date']: h['trade'] for h in st['history'] if 'trade' in h}
    assert sorted(booked) == sorted(trades) and len(trades) >= 3
    for d, (before, after) in trades.items():
        assert (booked[d]['before'], booked[d]['after']) == pytest.approx((before, after), abs=1e-6)


def test_by_hand():
    # 50/50，股票涨 10%，现金不动：105；7 月首日再平衡，再涨 10%：105 + 52.5 * 10% = 110.25
    days = ['20240628', '20240701', '20240702']
    got = ib.backtest(days, {'A': [10, 11, 12.1]}, {'A': 0.5}, lambda d: 1.0)
    assert got == pytest.approx([100, 105, 110.25])


def test_statistics_by_hand():
    assert ib.max_drawdown([100, 120, 90, 130, 117]) == pytest.approx(0.25)
    assert ib.annual_return(['20200101', '20220101'], [100, 121]) == pytest.approx(0.10, abs=1e-3)
    days = ['20200102', '20210104', '20220104', '20230103']
    # 最后一段到 20230103 还差一天才满一年，不计入
    assert ib.holding_periods(days, [100, 90, 99, 108], 1) == pytest.approx([-0.1, 0.1])
    assert ib.calendar_years(days, [100, 90, 99, 108])['2022'] == pytest.approx(0.1)
