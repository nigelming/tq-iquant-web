from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine.event import BarEvent
from core.engine.live.signal_monitor import SignalMonitor
from core.models import (
    Base, Formula, FormulaSignal, LiveSession, LiveSignal, PortfolioStrategy,
    StockPool, StockPoolStock, Strategy,
)
from tq_iquant_shared.constants import SignalType


class FakeAlert:
    def __init__(self, ok=True):
        self.ok = ok
        self.items = []

    def send_warn(self, items):
        self.items.extend(items)
        if self.ok:
            return {"ok": True, "ErrorId": "0", "run_id": "7"}
        return {"ok": False, "ErrorId": "9", "Error": "boom", "run_id": ""}

    def send_message(self, msg):
        return {"ok": True}


def _factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine), engine


def _seed(Session):
    db = Session()
    db.add(LiveSession(id=1, name="s", mode="simulation", status="running",
                       engine="tdx", execution_mode="alert"))
    pool = StockPool(code="P", name="p")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ"))
    formula = Formula(id=10, name="momentum", content="C")
    db.add(formula)
    db.flush()
    db.add(FormulaSignal(formula_id=10, signal_name="buy",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=1, name="p", stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.flush()
    st = Strategy(id=1, portfolio_id=1, name="s1", formula_id=10,
                  period="1d", role="master", signal_frequency="1d")
    db.add(st)
    db.commit()
    db.close()


def _ctx():
    st = SimpleNamespace(
        strategy_id=1, period="1d", signal_frequency="1d",
        formula_name="momentum", formula_id=10,
        formula_signals=[{"signal_name": "buy", "signal_type": SignalType.OPEN,
                          "trigger_value": 1}],
        stock_pool={"000001.SZ"},
    )
    return SimpleNamespace(portfolio_id=1, strategies=[st])


def _bar():
    return BarEvent(
        stocks={"000001.SZ": {"close": Decimal("12.34")}},
        bar_time=datetime(2026, 10, 26, 14, 30), period="1d",
    )


def _bar_at(t):
    return BarEvent(
        stocks={"000001.SZ": {"close": Decimal("12.34")}},
        bar_time=t, period="1d",
    )


def test_monitor_persists_and_alerts(monkeypatch):
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    events = []
    mon = SignalMonitor(
        1, Session, alert, lambda t, p: events.append((t, p)),
        "alert", clock=lambda: datetime(2026, 10, 26, 14, 30),
    )
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    mon.evaluate(_ctx(), _bar(), cache,
                 strategies=_ctx().strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "alerted"
    assert row.alert_status == "sent"
    assert row.tdx_run_id == "7"
    assert alert.items[0].bs_flag == "0"
    assert "momentum-buy" == alert.items[0].reason
    assert events[0][0] == "signal"
    db.close()


def test_monitor_send_warn_disabled_keeps_new_status():
    """send_warn 关闭（live.alert_send_warn_enabled=False）：只落库+发 SSE，
    不调 send_warn；status=new、alert_status 空；水位保留（同电平不重触发）。"""
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    events = []
    mon = SignalMonitor(
        1, Session, alert, lambda t, p: events.append((t, p)),
        "alert", clock=lambda: datetime(2026, 10, 26, 14, 30),
        send_warn_enabled=False,
    )
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "new"
    assert row.alert_status is None
    assert row.alerted_at is None
    assert alert.items == []
    assert events and events[0][0] == "signal"
    db.close()
    # 返回 True → 水位保留：同电平第二轮不重复落库
    assert mon._last_value[(1, "000001.SZ", "buy")] == 1
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    assert db.query(LiveSignal).count() == 1
    db.close()


def test_monitor_level_edge_and_dedup():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert()
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    assert db.query(LiveSignal).count() == 1
    db.close()


def test_monitor_marks_failed_alert():
    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(1, Session, FakeAlert(ok=False), lambda t, p: None, "alert")
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert row.status == "failed"
    assert row.alert_status == "failed"
    assert "boom" in row.alert_error
    db.close()


def test_monitor_failed_alert_rolls_back_last_value():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert(ok=False)
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 14, 30)
    cache1 = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache1,
                 strategies=ctx.strategies, frequency="1d")
    key = (1, "000001.SZ", "buy")
    assert mon._last_value.get(key) is None
    t2 = datetime(2026, 10, 27, 14, 30)
    cache2 = {(1, "000001.SZ", t2): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t2), cache2,
                 strategies=ctx.strategies, frequency="1d")
    assert len(alert.items) == 2
    db = Session()
    assert db.query(LiveSignal).count() == 2
    db.close()


def test_monitor_success_keeps_last_value():
    Session, _ = _factory()
    _seed(Session)
    alert = FakeAlert(ok=True)
    mon = SignalMonitor(1, Session, alert, lambda t, p: None, "alert")
    ctx = _ctx()
    t1 = datetime(2026, 10, 26, 14, 30)
    cache = {(1, "000001.SZ", t1): [{"name": "buy", "value": 1}]}
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    key = (1, "000001.SZ", "buy")
    assert mon._last_value[key] == 1
    mon.evaluate(ctx, _bar_at(t1), cache,
                 strategies=ctx.strategies, frequency="1d")
    assert len(alert.items) == 1
    db = Session()
    assert db.query(LiveSignal).count() == 1
    db.close()


def test_persist_logs_signal_schedule(caplog):
    """落库成功时落 [signal-schedule] persist INFO（14:20 信号是否写库的核对项）。"""
    import logging

    Session, _ = _factory()
    _seed(Session)
    mon = SignalMonitor(
        1, Session, FakeAlert(), lambda t, p: None, "hermes",
        send_warn_enabled=False,
        clock=lambda: datetime(2026, 10, 26, 14, 30),
    )
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    with caplog.at_level(logging.INFO,
                         logger="core.engine.live.signal_monitor"):
        mon.evaluate(_ctx(), _bar(), cache,
                     strategies=_ctx().strategies, frequency="1d")
    rec = [r for r in caplog.records
           if "[signal-schedule] persist" in r.getMessage()]
    assert rec, "信号落库应有 [signal-schedule] persist 日志"
    msg = rec[0].getMessage()
    assert "session=1" in msg
    assert "n=1" in msg
    assert "000001.SZ" in msg
    assert "mode=hermes" in msg


# ---------------- hermes 纸面持仓风控（卖出信号） ----------------

def _seed_open_signal(Session, entry="10.000", code="000001.SZ",
                      bar_time=datetime(2026, 10, 23, 14, 20)):
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code=code, period="1d", bar_time=bar_time,
        formula_name="momentum", signal_name="buy", signal_type="OPEN",
        trigger_value=1, price=Decimal(entry), entry_price=Decimal(entry),
        execution_mode="hermes", status="new",
    ))
    db.commit()
    db.close()


def _hermes_monitor(Session, events=None, mode="hermes"):
    return SignalMonitor(
        1, Session, FakeAlert(),
        (lambda t, p: events.append((t, p))) if events is not None else (lambda t, p: None),
        mode, send_warn_enabled=False,
        clock=lambda: datetime(2026, 10, 26, 14, 20),
    )


def _risk_ctx(**ratios):
    base = dict(stop_loss_ratio=Decimal("0.08"),
                take_profit_ratio=Decimal("0.15"),
                trailing_stop_ratio=Decimal("0.03"))
    base.update(ratios)
    st = SimpleNamespace(strategy_id=1, period="1d", formula_id=10,
                         formula_name="momentum", **base)
    return SimpleNamespace(portfolio_id=1, strategies=[st])


def _quote_of(closes):
    """closes: [(stime8, close, high)] → quote(code, period, count) 可调用。"""
    bars = [{"stime": d, "open": c, "high": h, "low": c, "close": c,
             "volume": 100} for d, c, h in closes]

    def quote(code, period="1d", count=10):
        return bars
    return quote


_BATCH_T = datetime(2026, 10, 26, 14, 20)


def test_persist_records_entry_price_on_buy_signals():
    """OPEN 落库时 entry_price=14:20 信号价（人工买入价基准）。"""
    Session, _ = _factory()
    _seed(Session)
    mon = _hermes_monitor(Session)
    cache = {(1, "000001.SZ", datetime(2026, 10, 26, 14, 30)): [
        {"name": "buy", "value": 1},
    ]}
    ctx = _ctx()
    mon.evaluate(ctx, _bar(), cache, strategies=ctx.strategies, frequency="1d")
    db = Session()
    row = db.query(LiveSignal).one()
    assert float(row.entry_price) == 12.34
    db.close()


def test_hermes_risk_stop_loss_signal():
    """纸面持仓亏损 ≥ stop_loss → 落 stop_loss CLOSE 卖出信号。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session, events := [])
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    r = rows[0]
    assert r.signal_name == "stop_loss"
    assert r.status == "new"
    assert r.execution_mode == "hermes"
    assert float(r.price) == 9.1
    assert float(r.entry_price) == 10.0
    assert r.trigger_value == 8
    assert r.bar_time == _BATCH_T
    db.close()
    assert events and events[0][0] == "signal"


def test_hermes_risk_trailing_stop_signal():
    """期间最高价回落 ≥ trailing_stop → trailing_stop CLOSE。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.2), ("20261024", 11.5, 11.5),
                          ("20261026", 11.0, 11.2)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    assert rows[0].signal_name == "trailing_stop"
    assert rows[0].trigger_value == 3
    db.close()


def test_hermes_risk_take_profit_signal():
    """浮盈 ≥ take_profit → take_profit CLOSE。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.0), ("20261026", 11.6, 11.6)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    assert rows[0].signal_name == "take_profit"
    assert rows[0].trigger_value == 15
    db.close()


def test_hermes_risk_no_breach_no_signal():
    """未触及任何阈值 → 不落任何卖出信号。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.3), ("20261026", 10.4, 10.6)]))
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 0
    db.close()


def test_hermes_risk_priority_stop_loss_first():
    """止损 > 回落：同 bar 同时满足只落 stop_loss 一条。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.0), ("20261024", 11.5, 11.5),
                          ("20261026", 9.0, 11.5)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    assert rows[0].signal_name == "stop_loss"
    db.close()


def test_hermes_risk_closed_position_not_repeated():
    """卖出信号落库即记账（CLOSE 回放清仓）：次日不再重复建议。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    quote = _quote_of([("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)])
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=quote)
    next_t = datetime(2026, 10, 27, 14, 20)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=next_t, quote=quote)
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 1
    db.close()


def test_hermes_risk_idempotent_same_bar_time():
    """同 bar_time 幂等：重复评估不重复落库。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    quote = _quote_of([("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)])
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=quote)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=quote)
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 1
    db.close()


def test_hermes_risk_skipped_for_alert_mode():
    """alert 模式不跑纸面风控（行为保持不变）。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session, mode="alert")
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)]))
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 0
    db.close()


def test_hermes_risk_missing_price_tolerated():
    """历史信号无价格（entry 未知）→ 跳过不误报。"""
    Session, _ = _factory()
    _seed(Session)
    db = Session()
    db.add(LiveSignal(
        live_session_id=1, portfolio_strategy_id=1, strategy_id=1,
        stock_code="000001.SZ", period="1d",
        bar_time=datetime(2026, 10, 23, 14, 20),
        formula_name="momentum", signal_name="buy", signal_type="OPEN",
        trigger_value=1, price=None, execution_mode="hermes", status="new",
    ))
    db.commit()
    db.close()
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx(), _risk_ctx().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)]))
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 0
    db.close()


def _risk_ctx_nested():
    """生产装配形状：风控参数挂 StrategyContext.strategy_risk 子对象（非扁平）。"""
    st = SimpleNamespace(
        strategy_id=1, period="1d", formula_id=10, formula_name="momentum",
        strategy_risk=SimpleNamespace(
            stop_loss_ratio=Decimal("0.08"),
            take_profit_ratio=Decimal("0.15"),
            trailing_stop_ratio=Decimal("0.03"),
        ),
    )
    return SimpleNamespace(portfolio_id=1, strategies=[st])


def test_hermes_risk_reads_ratios_from_strategy_risk():
    """真实装配（assemble_portfolio）风控参数在 strategy_risk 子对象上——
    2026-12-31 事故：_risk_gate 只读扁平 getattr → 生产三闸门全哑静默漏报。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx_nested(), _risk_ctx_nested().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.2), ("20261024", 11.5, 11.5),
                          ("20261026", 11.0, 11.2)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    assert rows[0].signal_name == "trailing_stop"
    assert rows[0].trigger_value == 3
    db.close()


def test_hermes_risk_nested_stop_loss_priority():
    """strategy_risk 形状下止损优先于回落。"""
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    mon.evaluate_risk(_risk_ctx_nested(), _risk_ctx_nested().strategies,
                      bar_time=_BATCH_T, quote=_quote_of([
                          ("20261023", 10.0, 10.1), ("20261026", 9.1, 9.1)]))
    db = Session()
    rows = db.query(LiveSignal).filter(LiveSignal.signal_type == "CLOSE").all()
    assert len(rows) == 1
    assert rows[0].signal_name == "stop_loss"
    db.close()


def test_hermes_risk_empty_quote_logs_warning(caplog):
    """取价返回空（2026-12-31 假设场景）→ WARNING 留痕，不再静默跳过。"""
    import logging
    Session, _ = _factory()
    _seed(Session)
    _seed_open_signal(Session)
    mon = _hermes_monitor(Session)
    with caplog.at_level(logging.WARNING,
                         logger="core.engine.live.signal_monitor"):
        mon.evaluate_risk(_risk_ctx_nested(), _risk_ctx_nested().strategies,
                          bar_time=_BATCH_T,
                          quote=lambda code, period="1d", count=10: [])
    recs = [r for r in caplog.records
            if "no usable bars" in r.getMessage()]
    assert recs, "空报价应有 no usable bars WARNING"
    assert "000001.SZ" in recs[0].getMessage()
    db = Session()
    assert db.query(LiveSignal).filter(
        LiveSignal.signal_type == "CLOSE").count() == 0
    db.close()
