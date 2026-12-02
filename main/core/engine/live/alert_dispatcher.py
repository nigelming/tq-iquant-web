"""alert 模式专用行情 dispatcher：TQ 行情 + 禁止下单。"""
import logging

from ..tdx_tq_dispatcher import TdxTqDispatcher

logger = logging.getLogger(__name__)


class AlertDataDispatcher:
    channel = "alert"
    supports_remark = False
    supports_batch_quote = True

    def __init__(self, **kwargs):
        self.last_error = ""
        self._quote = TdxTqDispatcher(account="", **kwargs)

    def query_quote(self, code, period="1m", count=10):
        return self._quote.query_quote(code, period=period, count=count)

    def query_quotes_batch(self, codes, period="1m", count=10):
        return self._quote.query_quotes_batch(codes, period=period, count=count)

    def query_calendar(self):
        return self._quote.query_calendar()

    def heartbeat(self) -> bool:
        try:
            from core.tq.data import TQData
            raw = TQData().get_history_raw(["000001.SH"], ["1d"], count=2)
            close = (raw.get("1d") or {}).get("Close")
            if close is None or getattr(close, "empty", True):
                self.last_error = "TQ 行情不可用：未取到 000001.SH 日线"
                self._reset_tq_singleton()
                return False
            self.last_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = "TQ 行情不可用：%s" % exc
            self._reset_tq_singleton()
            return False

    def _reset_tq_singleton(self):
        """TQ 连接已死（客户端重启后 SDK 静默返回空数据）→ 重置进程内单例。

        不在此处重建连接（心跳每 5s 一拍，重建交给下一次心跳自然完成）；
        配合 watchdog 对 alert 通道的探针（Bug B 修复），离线状态会即时告警。
        """
        try:
            from core.tq.utils import reset_tq
            reset_tq()
            logger.warning("TQ 行情异常，已重置进程内单例待下次心跳重建：%s",
                           self.last_error)
        except Exception:  # noqa: BLE001 — 重置失败不应掩盖原始错误
            logger.debug("重置 TQ 单例失败（忽略）", exc_info=True)

    def place_order(self, *args, **kwargs):
        raise RuntimeError("alert 模式禁止下单")

    def get_positions(self):
        return []

    def get_asset(self):
        return {}

    def query_orders(self):
        return []

    def query_deals(self):
        return []

    def close(self):
        self._quote.close()
