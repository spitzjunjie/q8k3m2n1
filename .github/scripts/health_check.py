"""模拟盘健康检查：账本是否漏记、再平衡是否做对、告警是否真正送达

三个账本由 asset_allocation.yml 更新。本脚本有两种触发方式（见 health-check.yml）：
  1. 账本任务一结束就跑：任务失败立即告警；账本有更新则发一条日报（净值、回撤、再平衡回执）。
  2. 每个交易日次日晚上定时跑：覆盖"定时任务被 GitHub 跳过、根本没运行"的情况。

漏记判定：交易日 D 的账本应在 D+1 北京时间 20:00 前更新，过时仍没有就告警。
不能定得更早：GitHub 定时任务常延迟，2026-12-14 的账本到次日 18:08 才更新。

只依赖标准库 + requests（发飞书、查交易日历）。有任何问题时退出码为 1。
"""
import datetime as dt
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from core.trading_calendar import CN_MARKET_HOLIDAYS, is_trading_day  # noqa: E402

BJ = dt.timezone(dt.timedelta(hours=8))
DUE_HOUR = 20                 # D+1 北京时间几点前必须记完
SHARE_TOLERANCE = 0.001       # 再平衡后股票占比允许偏差：0.1 个百分点
REBALANCE_MONTHS = ('01', '07')
RECHECK_DAYS = 20             # 再平衡异常最多提醒多少个交易日
DRAWDOWN_LIMIT = 0.20         # 主线账本回撤上限（临时值，选定股票比例后按所选比例修改）
DRAWDOWN_WARN = 0.15          # 预警线

LEDGERS = {
    '静态 60/40': 'output/static6040_paper_state.json',
    'MA200': 'output/ma200_paper_state.json',
    '红利低波': 'output/satellite_paper.json',
}
POSITION_LEDGERS = ('静态 60/40', 'MA200')     # 记录了持仓与成交、可核对再平衡的账本
MAIN_LEDGER = '静态 60/40'                     # 只有主线账本适用回撤上限
# 日报里的净值曲线：(显示名, 账本, 净值字段, 起始净值)
CURVES = (
    ('静态 60/40（主线）', '静态 60/40', 'equity', 100000.0),
    ('MA200（对照）', 'MA200', 'equity', 100000.0),
    ('红利低波组合', '红利低波', 'S', 100.0),
    ('60/40 ETF（对照）', '红利低波', 'B', 100.0),
)


# ---------------------------------------------------------------- 交易日历
def fetch_open_days(start, end, token):
    """从 Tushare 取真实交易日；失败返回 None（调用方退回内置休市表）。"""
    if not token:
        return None
    try:
        import requests
        r = requests.post('https://api.tushare.pro', timeout=20, json={
            'api_name': 'trade_cal', 'token': token, 'fields': 'cal_date',
            'params': {'exchange': 'SSE', 'start_date': start, 'end_date': end, 'is_open': '1'}})
        items = (r.json().get('data') or {}).get('items') or []
        return sorted(str(i[0]) for i in items) or None
    except Exception as e:
        print(f'交易日历拉取失败，改用内置休市表：{type(e).__name__}')
        return None


def open_days(start, end, token=None):
    """[start, end] 的交易日列表（YYYYMMDD）。"""
    s, e = start.strftime('%Y%m%d'), end.strftime('%Y%m%d')
    days = fetch_open_days(s, e, token)
    if days is not None:
        return days
    if not any(h.startswith(str(end.year)) for h in CN_MARKET_HOLIDAYS):
        print(f'::warning::内置休市表没有 {end.year} 年数据，长假可能误报，请更新 core/trading_calendar.py')
    out, d = [], start
    while d <= end:
        if is_trading_day(d.strftime('%Y%m%d')):
            out.append(d.strftime('%Y%m%d'))
        d += dt.timedelta(days=1)
    return out


def missed_days(last, now, days):
    """最后记账日 last 之后、已过截止时间却没记账的交易日。"""
    def due(d):
        day = dt.datetime.strptime(d, '%Y%m%d').replace(tzinfo=BJ)
        return day + dt.timedelta(days=1, hours=DUE_HOUR)
    return [d for d in days if d > last and now >= due(d)]


# ---------------------------------------------------------------- 再平衡核对
def held_share(state, rec):
    """用账本当前真实持仓反算调仓后的股票占比；之后又有成交则无法反算，返回 None。"""
    after = [h for h in state['history'] if h['date'] > rec['date']]
    if len(after) > 5 or any('trade' in h for h in after):
        return None
    stock = state['units'] * rec['open']
    total = stock + state['cash']
    return stock / total if total > 0 else None


def check_rebalance(name, state):
    """核对最近一次 1/7 月首个交易日的再平衡。返回 (问题列表, 当日回执或 None)。"""
    hist = state['history']
    firsts = [i for i in range(1, len(hist))
              if hist[i]['date'][4:6] in REBALANCE_MONTHS and hist[i]['date'][:6] != hist[i - 1]['date'][:6]]
    if not firsts:
        return [], None
    i = firsts[-1]
    rec, prev = hist[i], hist[i - 1]
    if len(hist) - i > RECHECK_DAYS:
        return [], None
    trade = rec.get('trade')
    if not prev.get('position'):
        return [], None                          # 之前空仓，没有可再平衡的持仓
    if not trade:
        return [f'{name}：{rec["date"]} 应再平衡，但没有成交记录'], None
    target, after = trade['to'], trade.get('after')
    if after is None:
        return [f'{name}：{rec["date"]} 的再平衡没有记录调仓后占比，无法核对'], None
    problems = []
    for label, share in (('记录', after), ('实际持仓', held_share(state, rec))):
        if share is not None and abs(share - target) > SHARE_TOLERANCE:
            problems.append(f'{name}：{rec["date"]} 再平衡后{label}占比 {share:.2%}，目标 {target:.0%}')
    receipt = None
    if not problems and i == len(hist) - 1 and trade.get('reason') == 'rebalance':
        receipt = (f'{name}：{rec["date"]} 股票占比 {trade["before"]:.2%} → {after:.2%}'
                   f'（目标 {target:.0%}），核对通过')
    return problems, receipt


# ---------------------------------------------------------------- 回撤与日报
def drawdown(values):
    """当前回撤：距历史最高净值的跌幅。"""
    return 1 - values[-1] / max(values)


def drawdown_level(values):
    """本轮下跌（自最近一次历史新高以来）到过的最高档位：0 正常，1 预警，2 超限。

    用"本轮最深"而不是"当天"：在 15% 附近来回波动时不会反复通知；净值创新高后自动清零。
    """
    peak, worst = values[0], 0.0
    for v in values:
        if v >= peak:
            peak, worst = v, 0.0
        else:
            worst = max(worst, 1 - v / peak)
    worst = round(worst, 9)
    return 2 if worst >= DRAWDOWN_LIMIT else 1 if worst >= DRAWDOWN_WARN else 0


def drawdown_alert(before, after):
    """档位比上次更高时返回通知文字，否则 None。before 为上次更新时的净值序列。"""
    level = drawdown_level(after)
    if level <= (drawdown_level(before) if before else 0):
        return None
    dd = drawdown(after)
    if level == 2:
        return (f'🛑 {MAIN_LEDGER} 回撤超过 {DRAWDOWN_LIMIT:.0%} 上限（当前 {dd:.1%}）\n'
                '请暂停投入新钱并复盘。暂停不等于卖出，已有持仓按规则不动。')
    return f'⚠️ {MAIN_LEDGER} 回撤超过 {DRAWDOWN_WARN:.0%} 预警线（当前 {dd:.1%}，上限 {DRAWDOWN_LIMIT:.0%}）'


def summary(states):
    """三个账本合成一段日报。读不出来的账本跳过（问题列表里会单独报）。"""
    lines = []
    for label, name, key, start in CURVES:
        try:
            hist = states[name]['history']
            values = [h[key] for h in hist]
            line = (f'- {label}：净值 {values[-1]:,.2f}，累计 {values[-1] / start - 1:+.2%}，'
                    f'回撤 {drawdown(values):.1%}，记到 {hist[-1]["date"]}')
            if name == MAIN_LEDGER:
                line += ('', '（本轮已过预警线）', '（本轮已超上限，暂停投入新钱）')[drawdown_level(values)]
            lines.append(line)
        except (KeyError, IndexError, TypeError):
            print(f'::warning::{label} 无法生成日报')
    return '📊 模拟盘日报\n' + '\n'.join(lines)


# ---------------------------------------------------------------- 飞书
def send_feishu(text):
    """发送飞书消息；只有飞书明确返回成功才算送达。"""
    aid, sec, rid = (os.environ.get(k) for k in ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID'))
    if not all([aid, sec, rid]):
        print('::error::飞书未配置，消息没有发出')
        return False
    try:
        import requests
        r = requests.post('https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal',
                          json={'app_id': aid, 'app_secret': sec}, timeout=15).json()
        token = r.get('tenant_access_token')
        if r.get('code') != 0 or not token:
            print(f'::error::飞书登录失败：code={r.get("code")} {r.get("msg")}')
            return False
        r = requests.post('https://open.feishu.cn/open-apis/im/v1/messages',
                          params={'receive_id_type': 'chat_id'},
                          headers={'Authorization': f'Bearer {token}'}, timeout=15,
                          json={'receive_id': rid, 'msg_type': 'text',
                                'content': json.dumps({'text': text}, ensure_ascii=False)}).json()
        if r.get('code') != 0:
            print(f'::error::飞书拒收消息：code={r.get("code")} {r.get("msg")}')
            return False
    except Exception as e:
        print(f'::error::飞书发送失败：{type(e).__name__}')     # 不打印详情，避免带出凭证
        return False
    print('飞书已确认送达')
    return True


# ---------------------------------------------------------------- 主流程
def inspect(now, token=None, root=ROOT):
    """检查全部账本，返回 (问题列表, 回执列表)。"""
    problems, receipts = [], []
    days = open_days((now - dt.timedelta(days=45)).date(), now.date(), token)
    for name, rel in LEDGERS.items():
        try:
            with open(os.path.join(root, rel), encoding='utf-8') as f:
                state = json.load(f)
            last = state['history'][-1]['date']
        except Exception as e:
            problems.append(f'{name}：账本读不出来（{type(e).__name__}）')
            continue
        missed = missed_days(last, now, days)
        if missed:
            problems.append(f'{name}：漏记 {len(missed)} 个交易日（{missed[0]} 起），最后记账 {last}')
        else:
            print(f'正常 {name}：最后记账 {last}')
        if name in POSITION_LEDGERS:
            try:
                p, r = check_rebalance(name, state)
            except Exception as e:
                p, r = [f'{name}：再平衡核对出错（{type(e).__name__}）'], None
            problems += p
            receipts += [r] if r else []
    return problems, receipts


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, check=True, capture_output=True,
                          text=True, encoding='utf-8').stdout


def ledger_commit_of_this_run():
    """刚结束的账本任务产生的提交；没有更新账本（如补跑时已记过账）返回 None，不重复发日报。"""
    started = os.environ.get('LEDGER_RUN_STARTED')
    if not started:
        return None
    try:
        out = git('log', '-1', '--grep=模拟盘更新', '--format=%H %cI').split()
        if out and dt.datetime.fromisoformat(out[1]) >= dt.datetime.fromisoformat(started.replace('Z', '+00:00')):
            return out[0]
    except Exception as e:
        print(f'::warning::无法判断提交来源：{type(e).__name__}')
    return None


def main_values(text):
    return [h['equity'] for h in json.loads(text)['history']]


def daily_report(commit, receipts):
    """账本更新后的消息：回撤档位变化 + 再平衡回执 + 日报。"""
    states = {}
    for name, rel in LEDGERS.items():
        try:
            with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
                states[name] = json.load(f)
        except Exception:
            pass                                 # inspect() 已把它列为问题
    parts, rel = [], LEDGERS[MAIN_LEDGER]
    if MAIN_LEDGER in states:
        try:
            before = main_values(git('show', f'{commit}~1:{rel}'))
        except Exception as e:                   # 取不到旧账本时宁可多提醒一次
            print(f'::warning::取不到更新前的账本：{type(e).__name__}')
            before = []
        alert = drawdown_alert(before, [h['equity'] for h in states[MAIN_LEDGER]['history']])
        parts += [alert] if alert else []
    if receipts:
        parts.append('✅ 再平衡回执\n' + '\n'.join(f'- {r}' for r in receipts))
    parts.append(summary(states))
    return '\n\n'.join(parts)


def main():
    now = dt.datetime.now(BJ)
    if os.environ.get('TEST_ALERT') == 'true':
        return 0 if send_feishu('【测试】模拟盘告警通道正常，无需处理') else 1

    problems, receipts = inspect(now, os.environ.get('TUSHARE_TOKEN'))
    conclusion = os.environ.get('LEDGER_RUN_CONCLUSION')
    # cancelled / skipped：补跑排队时被新任务顶替属正常；真漏记会由上面的截止时间检查发现
    if conclusion and conclusion not in ('success', 'cancelled', 'skipped'):
        problems.insert(0, f'账本任务没有成功（{conclusion}）：{os.environ.get("LEDGER_RUN_URL", "")}')

    parts = []
    if problems:
        print('\n'.join(f'::error::{p}' for p in problems))
        parts.append('⚠️ 模拟盘异常\n' + '\n'.join(f'- {p}' for p in problems)
                     + '\n漏记可在 GitHub Actions 手动重跑「资产配置回测」，会自动补记。')
    commit = ledger_commit_of_this_run()
    if commit:
        try:
            parts.append(daily_report(commit, receipts))
        except Exception as e:                   # 日报出错不能挡住上面的告警
            problems.append('日报生成失败')
            parts.append(f'⚠️ 日报生成失败（{type(e).__name__}）')
    if not parts:
        return 0
    text = '\n\n'.join(parts)
    print(text)
    return 0 if send_feishu(text) and not problems else 1


if __name__ == '__main__':
    sys.exit(main())
