"""reset_tq 单测：通达信客户端重启后进程内 TQ 单例的重建路径。

背景（2026-11-24/11-25 两次线上事故）：客户端重启 → tqcenter DLL 连接静默死亡
（SDK 不抛异常只返回空数据）→ get_tq() 快路径永远命中死单例 → alert 心跳失败
→ 14:20 调度被跳过且零日志。唯一自愈路径是 reset_tq()：清单例 + 从 sys.modules
摘除 tqcenter（否则 `from tqcenter import tq` 拿到的还是绑死旧 DLL 的同一模块对象）。
"""
import sys

import core.tq.utils as tq_utils


class _FakeTq:
    def __init__(self):
        self.initialize_calls = []
        self.closed = False

    def initialize(self, path):
        self.initialize_calls.append(path)

    def close(self):
        self.closed = True


def _patch_import(monkeypatch):
    fake = _FakeTq()
    monkeypatch.setattr(tq_utils, "_import_tq", lambda: fake)
    return fake


def test_reset_tq_clears_singleton_and_flag(monkeypatch):
    monkeypatch.setattr(tq_utils, "_tq", object())
    monkeypatch.setattr(tq_utils, "_tq_initialized", True)
    tq_utils.reset_tq()
    assert tq_utils._tq is None
    assert tq_utils._tq_initialized is False


def test_reset_tq_purges_tqcenter_from_sys_modules(monkeypatch):
    sentinel = object()
    monkeypatch.setitem(sys.modules, "tqcenter", sentinel)
    monkeypatch.setitem(sys.modules, "tqcenter.sub", sentinel)
    tq_utils.reset_tq()
    assert "tqcenter" not in sys.modules
    assert "tqcenter.sub" not in sys.modules


def test_get_tq_reinitializes_after_reset(monkeypatch):
    fresh = _patch_import(monkeypatch)
    # 模拟「已初始化的死单例」：旧实例 + 标志位为真
    monkeypatch.setattr(tq_utils, "_tq", _FakeTq())
    monkeypatch.setattr(tq_utils, "_tq_initialized", True)

    tq_utils.reset_tq()
    assert tq_utils.get_tq() is fresh
    assert fresh.initialize_calls  # 重新走了 initialize
    assert tq_utils._tq_initialized is True


def test_reset_tq_does_not_call_close(monkeypatch):
    """死连接上 close() 可能挂起/打印——重建路径刻意不调用它。"""
    old = _FakeTq()
    monkeypatch.setattr(tq_utils, "_tq", old)
    monkeypatch.setattr(tq_utils, "_tq_initialized", True)
    tq_utils.reset_tq()
    assert old.closed is False
