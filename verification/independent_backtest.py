# -*- coding: utf-8 -*-
"""
独立回测实现（B2）：只用来核对 asset_allocation_backtest.py 和模拟账本有没有算错。

规则来自 docs/knowledge/09-IPS草案.md 与预注册文档，刻意不复用、不 import 项目里的任何代码：
  - 现有引擎记录"份额 + 现金余额"；这里只推"净值 + 各资产权重"，权重随涨跌漂移。
  - 行情取自中证指数官网，不经过 Tushare。
  - 只用标准库。
两边写法、数据都不同，仍能逐日对上，才说明结果可信。
"""
from datetime import date

DAYS = 252                    # 项目约定：年利率按 252 个交易日折成日利率
REBALANCE_MONTHS = (1, 7)


def daily_rate(annual):
    return (1.0 + annual) ** (1.0 / DAYS)


def ym(d):
    return d[:6]


def rebalance_days(days):
    """每年 1 月、7 月的首个交易日（第一天是建仓日，不算）。"""
    return {b for a, b in zip(days, days[1:], strict=False) if ym(a) != ym(b) and int(b[4:6]) in REBALANCE_MONTHS}


def below_average(closes, n):
    """每天收盘是否低于 n 日均线；数据不足 n 天记为否。用前缀和，不逐窗求和。"""
    prefix, out = [0.0], []
    for c in closes:
        prefix.append(prefix[-1] + c)
    for i, c in enumerate(closes):
        out.append(i + 1 >= n and c * n < prefix[i + 1] - prefix[i + 1 - n])
    return out


def shift_weights(w, target, cost):
    """把权重调到 target；成本按各风险资产换手计，从现金扣。返回 (调仓后净值系数, 新权重)。"""
    fee = cost * sum(abs(target.get(k, 0.0) - w[k]) for k in w)
    keep = 1.0 - fee
    return keep, {k: target.get(k, 0.0) / keep for k in w}


def backtest(days, closes, target, cash_growth, cost=0.0, trend=0, lag=0, start_value=100.0):
    """按收盘价成交的回测。

    days: 交易日；closes: {资产: [收盘价]}；target: {资产: 权重}，其余为现金。
    cash_growth(d): d 当日现金增长系数。trend/lag: 均线天数与信号滞后天数（看第一个资产）。
    返回每日净值。
    """
    names = list(closes)
    rebal = rebalance_days(days)
    off = below_average(closes[names[0]], trend) if trend else None
    zero = {k: 0.0 for k in names}
    # 首日：建仓；现金当天即计一天利息（与项目口径一致）
    invested = sum(target.values())
    g0 = invested + (1 - invested) * cash_growth(days[0])
    value, w = start_value * g0, {k: target[k] / g0 for k in names}
    holding = True
    if int(days[0][4:6]) in REBALANCE_MONTHS:
        k, w = shift_weights(w, target, cost)
        value *= k
    path = [value]
    for i in range(1, len(days)):
        cash = 1.0 - sum(w.values())
        grown = {k: w[k] * closes[k][i] / closes[k][i - 1] for k in names}
        g = sum(grown.values()) + cash * cash_growth(days[i])
        value *= g
        w = {k: grown[k] / g for k in names}
        want = not (off and i >= lag and off[i - lag])
        if want != holding or days[i] in rebal:
            k, w = shift_weights(w, target if want else zero, cost)
            value *= k
            holding = want
        path.append(value)
    return path


def ledger(days, opens, closes, rates, target=0.6, cost=0.001, start_value=100000.0, average=None):
    """模拟账本：收盘出信号，次日开盘成交；每天拆成"隔夜"和"日内"两段推进。

    average: 每天的 200 日均线；不传则为静态持有。返回 (每日净值, {调仓日: (调仓前占比, 调仓后占比)})。
    """
    rebal = rebalance_days(days)
    value, w, holding, signal = start_value, 0.0, False, None
    path, trades = [], {}
    for i, d in enumerate(days):
        if i:                                            # 隔夜：昨收 → 今开，现金计息
            up = w * opens[i] / closes[i - 1]
            g = up + (1 - w) * daily_rate(rates[i])
            value, w = value * g, up / g
        switch = signal is not None and signal != holding
        if switch or (holding and d in rebal):
            holding = signal
            goal = target if holding else 0.0
            keep = 1 - cost * abs(goal - w)
            before, w, value = w, goal / keep, value * keep
            trades[d] = (before, w)
        day = w * closes[i] / opens[i]                   # 日内：今开 → 今收
        g = day + (1 - w)
        value, w = value * g, day / g
        signal = average is None or closes[i] >= average[i]
        path.append(value)
    return path, trades


# ---------------------------------------------------------------- 统计
def max_drawdown(path):
    worst, top = 0.0, path[0]
    for v in path:
        top = max(top, v)
        worst = max(worst, 1 - v / top)
    return worst


def annual_return(days, path):
    """按日历年计，不用"252 天 = 1 年"（A 股一年约 243 个交易日）。"""
    a, b = (date(int(d[:4]), int(d[4:6]), int(d[6:])) for d in (days[0], days[-1]))
    return (path[-1] / path[0]) ** (365.25 / (b - a).days) - 1


def holding_periods(days, path, years):
    """任意一天买入、持有满 years 个日历年的收益列表。"""
    out, j = [], 0
    for i, d in enumerate(days):
        goal = f'{int(d[:4]) + years}{d[4:]}'
        while j < len(days) and days[j] < goal:
            j += 1
        if j == len(days):
            break
        out.append(path[j] / path[i] - 1)
    return out


def calendar_years(days, path):
    """各日历年收益（以上一年末净值为基数；首年以首日为基数）。"""
    last = {}
    for d, v in zip(days, path, strict=False):
        last[d[:4]] = v
    out, base = {}, path[0]
    for y, v in last.items():
        out[y], base = v / base - 1, v
    return out
