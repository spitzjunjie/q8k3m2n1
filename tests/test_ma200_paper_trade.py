# -*- coding: utf-8 -*-
"""MA200 模拟盘 v2 · 单元测试（离线，合成数据）。"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

pytest.importorskip('tushare')  # ma200_common 顶层 import tushare

import ma200_paper_trade as pt


def bar(d, op, cl, ma):
    return {'date': d, 'open': op, 'close': cl, 'ma': ma}


def test_signal_executes_next_open_not_same_close():
    st = pt.new_state('20260818')
    pt.process_day(st, bar('20260818', 100, 105, 100), 0.0)
    # 当天只挂单，不成交
    assert st['units'] == 0.0 and st['cash'] == pt.INITIAL
    assert st['pending'] == pt.STOCK_PCT
    pt.process_day(st, bar('20260819', 110, 110, 100), 0.0)
    # 次日按开盘价 110 成交 60%，扣单边成本
    expect_cost = pt.INITIAL * pt.STOCK_PCT * pt.COST_RATE
    assert st['units'] == pytest.approx(pt.INITIAL * pt.STOCK_PCT / 110)
    assert st['cash'] == pytest.approx(pt.INITIAL * (1 - pt.STOCK_PCT) - expect_cost)
    assert st['pending'] is None and st['target'] == pt.STOCK_PCT
    assert st['history'][-1]['trade']['price'] == 110


def test_cash_accrues_interest_daily():
    st = pt.new_state('20260818')
    pt.process_day(st, bar('20260818', 100, 95, 100), 0.02)  # 首日不计息，信号空仓
    assert st['pending'] == 0.0
    pt.process_day(st, bar('20260819', 95, 95, 100), 0.02)
    # 空仓挂单 0→0 成交无成本，现金计息一天
    assert st['cash'] == pytest.approx(pt.INITIAL * 1.02 ** (1 / 252))


def test_semiannual_rebalance_on_first_trading_day_of_july():
    st = pt.new_state('20260629')
    pt.process_day(st, bar('20260629', 100, 100, 90), 0.0)
    pt.process_day(st, bar('20260630', 100, 150, 90), 0.0)   # 开盘买入，收盘大涨，股票占比漂移
    assert st['history'][-1].get('trade', {}).get('reason') == 'signal'
    rec = pt.process_day(st, bar('20260701', 150, 150, 90), 0.0)
    assert rec['trade']['reason'] == 'rebalance'
    stock = st['units'] * 150
    assert stock / (stock + st['cash']) == pytest.approx(pt.STOCK_PCT, rel=1e-3)  # 成本从现金扣，略偏


def test_replay_fills_missing_days_and_is_idempotent():
    st = pt.new_state('20260818')
    bars = [bar('20260817', 99, 99, 100), bar('20260818', 100, 101, 100),
            bar('20260819', 101, 102, 100), bar('20260820', 102, 103, 100)]
    assert pt.replay(st, bars, {}) == 3          # start 之前的 0817 不记
    assert [h['date'] for h in st['history']] == ['20260818', '20260819', '20260820']
    assert pt.replay(st, bars, {}) == 0          # 重复运行不重复记账
    bars.append(bar('20260821', 103, 104, 100))
    assert pt.replay(st, bars, {}) == 1


def test_rate_lookup_uses_latest_published_and_fallback():
    rates = {'20260901': 0.015, '20260905': 0.013}
    assert pt.rate_on(rates, '20260904', 0.02) == 0.015
    assert pt.rate_on(rates, '20260910', 0.02) == 0.013
    assert pt.rate_on(rates, '20260801', 0.02) == 0.02


def test_missing_ma_raises():
    st = pt.new_state('20260818')
    with pytest.raises(ValueError):
        pt.process_day(st, bar('20260818', 100, 100, None), 0.0)


def test_static_mode_ignores_ma_and_holds_60():
    st = pt.new_state('20260818', mode='static')
    pt.process_day(st, bar('20260818', 100, 90, 100), 0.0)   # 收盘低于均线：MA200 会空仓
    assert st['pending'] == pt.STOCK_PCT
    pt.process_day(st, bar('20260819', 90, 80, 100), 0.0)
    assert st['target'] == pt.STOCK_PCT and st['pending'] is None
    pt.process_day(st, bar('20260820', 80, 70, 100), 0.0)
    assert st['pending'] is None                             # 不因跌破均线挂单
    assert [h.get('trade', {}).get('reason') for h in st['history']] == [None, 'signal', None]


def test_static_state_starts_at_fixed_date(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, 'STATIC_STATE_FILE', str(tmp_path / 'none.json'))
    st = pt.load_static_state()
    assert st['mode'] == 'static' and st['start'] == pt.STATIC_START


# ---- 账本损坏 / 丢失：必须停下报错，不能悄悄新开账本
@pytest.fixture
def paths(tmp_path, monkeypatch):
    for k in ('STATE_FILE', 'STATE_FILE_V1', 'STATIC_STATE_FILE'):
        monkeypatch.setattr(pt, k, str(tmp_path / f'{k}.json'))
    return tmp_path


@pytest.mark.parametrize('content', ['', '{"version": 2, "history": [', '[]', '{"version": 2}',
                                     '{"version": 2, "history": []}'])
def test_corrupt_ledger_stops_and_is_untouched(paths, content):
    for f, load in ((pt.STATE_FILE, pt.load_state), (pt.STATIC_STATE_FILE, pt.load_static_state)):
        with open(f, 'w', encoding='utf-8') as fh:
            fh.write(content)
        with pytest.raises(pt.LedgerError):
            load()
        assert open(f, encoding='utf-8').read() == content


def test_missing_ledger_after_v1_archive_is_error_but_first_run_is_ok(paths):
    assert pt.load_state()['history'] == []
    open(pt.STATE_FILE_V1, 'w').write('{}')
    with pytest.raises(pt.LedgerError):
        pt.load_state()


def test_v1_ledger_still_migrates_once(paths):
    pt.write_ledger(pt.STATE_FILE, {'start': '20260818', 'history': [{'date': '20260818'}]})
    assert pt.load_state()['start'] == '20260818'
    import os as _os
    assert _os.path.exists(pt.STATE_FILE_V1)


def test_failed_write_keeps_old_ledger(paths):
    pt.write_ledger(pt.STATE_FILE, {'a': 1})
    with pytest.raises(TypeError):
        pt.write_ledger(pt.STATE_FILE, {'a': object()})
    assert open(pt.STATE_FILE, encoding='utf-8').read() == '{\n  "a": 1\n}'


def test_rebalance_records_share_before_and_after():
    st = pt.new_state('20260629')
    pt.process_day(st, bar('20260629', 100, 100, 90), 0.0)
    pt.process_day(st, bar('20260630', 100, 150, 90), 0.0)
    t = pt.process_day(st, bar('20260701', 150, 150, 90), 0.0)['trade']
    assert t['before'] == pytest.approx(0.6923, abs=1e-3)
    assert t['after'] == pytest.approx(pt.STOCK_PCT, abs=1e-3)
