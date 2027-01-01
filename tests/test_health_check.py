# -*- coding: utf-8 -*-
"""健康检查与账本任务 · 离线测试（合成数据，不联网、不发消息）。"""
import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('health_check', os.path.join(ROOT, '.github', 'scripts', 'health_check.py'))
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)


def bj(s):
    return dt.datetime.strptime(s, '%Y-%m-%d %H:%M').replace(tzinfo=hc.BJ)


def days(a, b):
    return hc.open_days(dt.date.fromisoformat(a), dt.date.fromisoformat(b))


def missed(last, now):
    n = bj(now)
    return hc.missed_days(last, n, hc.open_days((n - dt.timedelta(days=45)).date(), n.date()))


# ---- 漏记
def test_one_missed_day_alerts_only_after_deadline():
    assert missed('20261214', '2026-12-16 19:59') == []            # 12-15 的账 12-16 20:00 才到期
    assert missed('20261214', '2026-12-16 21:23') == ['20261215']


@pytest.mark.parametrize('last, now', [
    ('20261231', '2027-01-02 21:23'), ('20261231', '2027-01-05 19:00'),   # 元旦
    ('20270204', '2027-02-13 21:23'), ('20270204', '2027-02-16 19:00'),   # 春节
    ('20270930', '2027-10-08 21:23'),                                     # 国庆
])
def test_long_holidays_do_not_alert(last, now):
    assert missed(last, now) == []


def test_first_day_after_holiday_is_checked():
    assert missed('20261231', '2027-01-05 21:23') == ['20270104']
    assert missed('20270204', '2027-02-16 21:23') == ['20270215']


def test_calendar_matches_actual_ledger_days():
    with open(os.path.join(ROOT, 'output', 'static6040_paper_state.json'), encoding='utf-8') as f:
        got = [h['date'] for h in json.load(f)['history'] if h['date'] <= '20261231']
    assert days('2026-08-18', '2026-12-31')[:len(got)] == got


# ---- 再平衡
def ledger(after=0.6, trade=True, units=60.0, cash=4000.0, extra=()):
    rec = {'date': '20270104', 'open': 100.0, 'close': 100.0, 'position': 0.6, 'equity': 10000}
    if trade:
        rec['trade'] = {'reason': 'rebalance', 'price': 100.0, 'to': 0.6, 'before': 0.557, 'after': after}
    return {'units': units, 'cash': cash,
            'history': [{'date': '20261231', 'open': 99.0, 'close': 100.0, 'position': 0.6, 'equity': 10000}, rec, *extra]}


def test_good_rebalance_gives_receipt():
    p, r = hc.check_rebalance('X', ledger())
    assert p == [] and '55.70% → 60.00%' in r


def test_skipped_rebalance_alerts():
    p, r = hc.check_rebalance('X', ledger(trade=False))
    assert len(p) == 1 and '没有成交记录' in p[0] and r is None


def test_wrong_recorded_share_alerts():
    assert hc.check_rebalance('X', ledger(after=0.612))[0]


def test_record_says_ok_but_holdings_disagree():
    p, _ = hc.check_rebalance('X', ledger(units=55.0, cash=4500.0))
    assert len(p) == 1 and '实际持仓' in p[0]


def test_receipt_only_on_rebalance_day_and_cash_ledger_ignored():
    later = {'date': '20270105', 'open': 100.0, 'close': 100.0, 'position': 0.6, 'equity': 1}
    assert hc.check_rebalance('X', ledger(extra=[later])) == ([], None)
    st = ledger(trade=False)
    for h in st['history']:
        h['position'] = 0.0
    assert hc.check_rebalance('X', st) == ([], None)


# ---- 飞书
class Resp:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


@pytest.fixture
def feishu(monkeypatch):
    import requests
    for k in ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID'):
        monkeypatch.setenv(k, 'x')
    replies = []
    monkeypatch.setattr(requests, 'post', lambda *a, **k: Resp(replies.pop(0)))
    return replies


def test_feishu_success_needs_explicit_ok(feishu):
    feishu += [{'code': 0, 'tenant_access_token': 't'}, {'code': 0}]
    assert hc.send_feishu('hi') is True


def test_feishu_rejection_is_not_reported_as_sent(feishu, capsys):
    feishu += [{'code': 0, 'tenant_access_token': 't'}, {'code': 230002, 'msg': 'bot not in chat'}]
    assert hc.send_feishu('hi') is False
    assert '拒收' in capsys.readouterr().out
    feishu += [{'code': 10014, 'msg': 'app secret invalid'}]
    assert hc.send_feishu('hi') is False


def test_feishu_unconfigured_is_failure(monkeypatch):
    monkeypatch.delenv('FEISHU_APP_ID', raising=False)
    assert hc.send_feishu('hi') is False


# ---- 主流程
@pytest.fixture
def quiet(monkeypatch):
    sent = []
    monkeypatch.setattr(hc, 'send_feishu', lambda t: sent.append(t) or True)
    monkeypatch.setattr(hc, 'inspect', lambda *a, **k: ([], []))
    for k in ('TEST_ALERT', 'LEDGER_RUN_CONCLUSION', 'LEDGER_RUN_STARTED'):
        monkeypatch.delenv(k, raising=False)
    return sent


@pytest.mark.parametrize('conclusion, code', [('success', 0), ('cancelled', 0), ('failure', 1), ('timed_out', 1)])
def test_failed_ledger_run_alerts(quiet, monkeypatch, conclusion, code):
    monkeypatch.setenv('LEDGER_RUN_CONCLUSION', conclusion)
    assert hc.main() == code and len(quiet) == code


def test_unreadable_ledger_is_a_problem(tmp_path):
    (tmp_path / 'output').mkdir()
    (tmp_path / 'output' / 'static6040_paper_state.json').write_text('{"history": [', encoding='utf-8')
    problems, _ = hc.inspect(bj('2026-12-30 21:23'), root=str(tmp_path))
    assert len(problems) == 3                                      # 一个损坏、两个缺失


# ---- 回撤
def test_warn_then_pause_each_notified_once():
    path, seen = [100, 90, 86, 84, 84.5, 86, 84, 79, 78, 81, 79], []
    for i in range(1, len(path)):
        a = hc.drawdown_alert(path[:i], path[:i + 1])
        seen.append(a and a[0])
    assert [x for x in seen if x] == ['⚠', '🛑']                   # 来回波动不重复
    assert seen[2] and seen[6]


def test_exact_threshold_counts_and_new_high_resets():
    assert hc.drawdown_level([100, 85]) == 1 and hc.drawdown_level([100, 80]) == 2
    assert hc.drawdown_level([100, 85.01]) == 0
    assert hc.drawdown_level([100, 79, 101]) == 0
    assert hc.drawdown_alert([100, 79, 101], [100, 79, 101, 85]).startswith('⚠️')


def test_crossing_during_catch_up_is_not_missed():
    # 一次补记多天，中途跌破又回升，仍要通知
    assert hc.drawdown_alert([100, 95], [100, 95, 83, 90]).startswith('⚠️')
    assert hc.drawdown_alert([100, 95], [100, 78]).startswith('🛑')     # 直接跨两档只发高的


def test_pause_message_says_do_not_sell():
    assert '暂停不等于卖出' in hc.drawdown_alert([100], [100, 78])


# ---- 日报：在临时 git 仓库里完整走一遍
@pytest.fixture
def repo(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(hc, 'ROOT', str(tmp_path))
    monkeypatch.setattr(hc, 'inspect', lambda *a, **k: ([], []))
    monkeypatch.setattr(hc, 'send_feishu', lambda t: sent.append(t) or True)
    for k in ('TEST_ALERT', 'LEDGER_RUN_CONCLUSION'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('LEDGER_RUN_STARTED', '2020-01-01T00:00:00Z')
    (tmp_path / 'output').mkdir()
    hc.git('init', '-q')

    def commit(equities, msg='chore: MA200模拟盘更新 x'):
        pos = {'history': [{'date': f'202701{i + 1:02d}', 'equity': e} for i, e in enumerate(equities)]}
        sat = {'history': [{'date': '20270101', 'S': 100.0, 'B': 98.0}]}
        for name, rel in hc.LEDGERS.items():
            (tmp_path / rel).write_text(json.dumps(sat if name == '红利低波' else pos), encoding='utf-8')
        hc.git('add', '-A')
        hc.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', msg, '--allow-empty')
    return commit, sent


def test_daily_report_contents(repo):
    commit, sent = repo
    commit([100000, 95000])
    commit([100000, 95000, 91000])
    assert hc.main() == 0
    assert len(sent) == 1 and '回撤 9.0%' in sent[0] and '累计 -9.00%' in sent[0] and '20270103' in sent[0]
    assert sent[0].count('\n- ') == 4 and '⚠️' not in sent[0]


def test_drawdown_alert_leads_report_then_stays_as_note(repo):
    commit, sent = repo
    commit([100000, 90000])
    commit([100000, 90000, 84000])
    hc.main()
    commit([100000, 90000, 84000, 84500])
    hc.main()
    assert sent[0].startswith('⚠️') and sent[1].startswith('📊') and '已过预警线' in sent[1]


def test_rerun_without_new_record_sends_nothing(repo, monkeypatch):
    commit, sent = repo
    commit([100000])
    monkeypatch.setenv('LEDGER_RUN_STARTED', '2099-01-01T00:00:00Z')
    assert hc.main() == 0 and sent == []


def test_later_human_commit_does_not_hide_report(repo):
    commit, sent = repo
    commit([100000, 90000])
    commit([100000, 90000, 84000])
    hc.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'docs', '--allow-empty')
    hc.main()
    assert sent[0].startswith('⚠️')


def test_problem_and_report_share_one_message(repo, monkeypatch):
    commit, sent = repo
    commit([100000, 99000])
    monkeypatch.setenv('LEDGER_RUN_CONCLUSION', 'failure')
    assert hc.main() == 1 and len(sent) == 1
    assert sent[0].startswith('⚠️ 模拟盘异常') and '📊' in sent[0]


def test_undelivered_report_fails_the_job(repo, monkeypatch):
    commit, _ = repo
    commit([100000])
    monkeypatch.setattr(hc, 'send_feishu', lambda t: False)
    assert hc.main() == 1


# ---- 账本任务：直接执行工作流里的脚本
@pytest.mark.skipif(shutil.which('bash') is None or os.name == 'nt', reason='需要 Linux bash')
@pytest.mark.parametrize('broken, expect', [('', ''), ('ma200', 'ma200'), ('satellite', 'satellite')])
def test_workflow_isolates_and_reports_failures(tmp_path, broken, expect):
    yaml = pytest.importorskip('yaml')
    with open(os.path.join(ROOT, '.github', 'workflows', 'asset_allocation.yml'), encoding='utf-8') as f:
        steps = yaml.safe_load(f)['jobs']['asset-allocation']['steps']
    names = [s.get('name', '') for s in steps]
    step = next(s for s in steps if s.get('id') == 'ledgers')
    assert names.index(step['name']) < names.index('提交模拟盘状态') < names.index('运行资产配置回测')
    fake = tmp_path / 'python'
    fake.write_text('#!/bin/bash\nn=ma200; [[ "$*" == *--static* ]] && n=static6040; [[ "$1" == satellite* ]] && n=satellite\n'
                    f'echo "$n" >> ran.txt; [[ "$n" != "{broken}" ]]\n')
    fake.chmod(0o755)
    env = {**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'GITHUB_OUTPUT': str(tmp_path / 'out')}
    r = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', step['run']], cwd=tmp_path, env=env)
    assert r.returncode == 0                                       # 本步不中断，好让成功的账本先提交
    assert (tmp_path / 'ran.txt').read_text().split() == ['ma200', 'static6040', 'satellite']
    assert (tmp_path / 'out').read_text().strip() == f'failed={expect}'
