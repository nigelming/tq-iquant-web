import pytest

from core.engine.live.alert_dispatcher import AlertDataDispatcher


class FakeQuote:
    def query_quote(self, code, period="1m", count=10):
        return [{"stime": "20261023150000", "close": 12.3}]

    def query_calendar(self):
        return ["20261023"]


def test_alert_dispatcher_delegates_quote_and_calendar(monkeypatch):
    monkeypatch.setattr(
        "core.engine.live.alert_dispatcher.TdxTqDispatcher",
        lambda **kw: FakeQuote(),
    )
    d = AlertDataDispatcher()
    assert d.channel == "alert"
    assert d.query_quote("000001.SZ", "1d", 5)[0]["close"] == 12.3
    assert d.query_calendar() == ["20261023"]


class FakeBatchQuote(FakeQuote):
    supports_batch_quote = True

    def __init__(self):
        self.batch_calls = []

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.batch_calls.append((list(codes), period, count))
        return {c: [{"stime": "20261023150000", "close": 12.3}] for c in codes}


def test_alert_dispatcher_supports_batch_quote(monkeypatch):
    fake = FakeBatchQuote()
    monkeypatch.setattr(
        "core.engine.live.alert_dispatcher.TdxTqDispatcher",
        lambda **kw: fake,
    )
    d = AlertDataDispatcher()
    assert d.supports_batch_quote is True
    out = d.query_quotes_batch(["000001.SZ", "600000.SH"], "1m", 10)
    assert fake.batch_calls == [(["000001.SZ", "600000.SH"], "1m", 10)]
    assert set(out) == {"000001.SZ", "600000.SH"}
    assert out["600000.SH"][0]["close"] == 12.3


def test_alert_dispatcher_never_places_order(monkeypatch):
    monkeypatch.setattr(
        "core.engine.live.alert_dispatcher.TdxTqDispatcher",
        lambda **kw: FakeQuote(),
    )
    d = AlertDataDispatcher()
    with pytest.raises(RuntimeError):
        d.place_order(None)
    assert d.get_positions() == []
    assert d.get_asset() == {}


# ---------------- heartbeat 失败自愈（reset_tq） ----------------

def _patch_heartbeat_data(monkeypatch, raw=None, exc=None):
    """替身 TQData：返回 raw 或抛 exc。heartbeat 内部 `from core.tq.data
    import TQData` 是每次调用时导入，patch 模块属性即可生效。"""
    import core.tq.data as tq_data

    class _FakeTQData:
        def get_history_raw(self, *a, **kw):
            if exc is not None:
                raise exc
            return raw

    monkeypatch.setattr(tq_data, "TQData", _FakeTQData)


def _patch_reset_spy(monkeypatch):
    import core.tq.utils as tq_utils
    resets = []
    monkeypatch.setattr(tq_utils, "reset_tq", lambda: resets.append(1))
    return resets


def test_alert_heartbeat_empty_data_resets_tq(monkeypatch):
    """SDK 静默死亡返回空数据 → reset_tq（2026-11-24/25 事故自愈路径）。"""
    import pandas as pd

    _patch_heartbeat_data(monkeypatch, raw={"1d": {"Close": pd.DataFrame()}})
    resets = _patch_reset_spy(monkeypatch)
    d = AlertDataDispatcher()
    assert d.heartbeat() is False
    assert resets == [1]
    assert "TQ 行情不可用" in d.last_error


def test_alert_heartbeat_exception_resets_tq(monkeypatch):
    _patch_heartbeat_data(monkeypatch, exc=RuntimeError("SDK boom"))
    resets = _patch_reset_spy(monkeypatch)
    d = AlertDataDispatcher()
    assert d.heartbeat() is False
    assert resets == [1]


def test_alert_heartbeat_success_no_reset(monkeypatch):
    import pandas as pd

    _patch_heartbeat_data(
        monkeypatch, raw={"1d": {"Close": pd.Series([1.0])}})
    resets = _patch_reset_spy(monkeypatch)
    d = AlertDataDispatcher()
    assert d.heartbeat() is True
    assert resets == []
    assert d.last_error == ""
