"""。"""
import logging
from datetime import datetime
from typing import Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from core.models import LiveSignal
from core.tq.alert import WarnItem
from core.engine.live.timing import now_shanghai
from core.engine.bar_poller import parse_bar_time, to_ohlcv

logger = logging.getLogger(__name__)


class SignalMonitor:
    def __init__(
        self, session_id: int, db_session_factory: Callable[[], Session],
        alert, emit: Callable[[str, dict], None], execution_mode: str,
        clock: Callable[[], datetime] = now_shanghai,
        send_warn_enabled: bool = True,
    ):
        self.session_id = session_id
        self._db = db_session_factory
        self._alert = alert
        self._emit = emit
        self.execution_mode = execution_mode
        self.clock = clock
        # send_warn 开关（live.alert_send_warn_enabled，0017）：False=信号只落库
        # +发 SSE，不推通达信预警。组件默认 True 保留历史行为，装配层注入配置值。
        self.send_warn_enabled = send_warn_enabled
        self._last_value: Dict[tuple, int] = {}
        self._load_last_states()

    def _load_last_states(self) -> None:
        db = self._db()
        try:
            rows = (
                db.query(LiveSignal)
                .filter(LiveSignal.live_session_id == self.session_id)
                .order_by(LiveSignal.id)
                .all()
            )
            for row in rows:
                self._last_value[
                    (row.strategy_id, row.stock_code, row.signal_name)
                ] = row.trigger_value
        finally:
            db.close()

    def evaluate(
        self, portfolio, bar, signal_cache: dict, strategies: list,
        frequency: Optional[str] = None,
    ) -> None:
        effective = frequency or bar.period or "1m"
        candidates = []
        prev_values: Dict[tuple, Optional[int]] = {}
        for st in strategies:
            if (st.signal_frequency or st.period) != effective:
                continue
            for code in bar.stocks:
                if st.stock_pool is not None and code not in st.stock_pool:
                    continue
                outputs = signal_cache.get(
                    (st.strategy_id, code, bar.bar_time), []
                )
                values = {o["name"]: o["value"] for o in outputs}
                for cfg in st.formula_signals:
                    name = cfg["signal_name"]
                    current = values.get(name)
                    key = (st.strategy_id, code, name)
                    previous = self._last_value.get(key)
                    if (current is not None
                            and current == cfg["trigger_value"]
                            and previous != current):
                        stype = (cfg["signal_type"].value
                                 if hasattr(cfg["signal_type"], "value")
                                 else str(cfg["signal_type"]))
                        candidates.append({
                            "portfolio_id": portfolio.portfolio_id,
                            "strategy_id": st.strategy_id,
                            "formula_id": getattr(st, "formula_id", None),
                            "formula_name": getattr(st, "formula_name", "") or "",
                            "stock_code": code,
                            "period": st.period,
                            "bar_time": bar.bar_time,
                            "signal_name": name,
                            "signal_type": stype,
                            "trigger_value": cfg["trigger_value"],
                            "price": bar.stocks[code].get("close"),
                            # 0020 hermes：买入价基准 = 信号 bar 价（1d 即 14:20 价）
                            "entry_price": (
                                bar.stocks[code].get("close")
                                if stype in ("OPEN", "ADD")
                                else None
                            ),
                        })
                        # 记录推送前的水位：send_warn 失败时回滚，下轮重试
                        prev_values[key] = previous
                    self._last_value[key] = current
        if candidates:
            if not self._persist_and_alert(candidates):
                # 推送失败（alert_status=failed）：恢复推送前水位，让同电平
                # 信号下一轮重新进入候选重试（DB 层按 bar_time 幂等去重不变，
                # 脉冲信号天然重触发不受影响）。
                for key, prev in prev_values.items():
                    self._last_value[key] = prev

    def _persist_and_alert(self, candidates: list) -> bool:
        db = self._db()
        rows = []
        try:
            for c in candidates:
                exists = db.query(LiveSignal).filter_by(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=c["portfolio_id"],
                    strategy_id=c["strategy_id"],
                    stock_code=c["stock_code"],
                    signal_name=c["signal_name"],
                    bar_time=c["bar_time"],
                ).first()
                if exists is not None:
                    continue
                row = LiveSignal(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=c["portfolio_id"],
                    strategy_id=c["strategy_id"],
                    formula_id=c.get("formula_id"),
                    stock_code=c["stock_code"],
                    period=c["period"],
                    bar_time=c["bar_time"],
                    formula_name=c.get("formula_name", ""),
                    signal_name=c["signal_name"],
                    signal_type=c["signal_type"],
                    trigger_value=c["trigger_value"],
                    price=c.get("price"),
                    entry_price=c.get("entry_price"),
                    execution_mode=self.execution_mode,
                    status="new",
                )
                db.add(row)
                db.flush()
                rows.append(row)
            db.commit()
            if not rows:
                return True
            # 执行审计（每天 grep [signal-schedule] 核对 14:20 是否落库）。
            logger.info(
                "[signal-schedule] persist session=%s n=%d codes=%s mode=%s",
                self.session_id, len(rows),
                ",".join(r.stock_code for r in rows), self.execution_mode,
            )
            if not self.send_warn_enabled:
                # send_warn 关闭（0017 hermes 信号模式）：信号只落库 + 发 SSE，
                # status 停留 new、alert_status 空。必须返回 True——返回 False
                # 会恢复推送前水位，导致同电平信号每轮重复进入候选（虽有 DB
                # 幂等兜底，但徒增无效循环）。
                for r in rows:
                    self._emit_signal(r)
                return True
            items = [
                WarnItem(
                    stock_code=r.stock_code,
                    time=r.bar_time.strftime("%Y%m%d%H%M%S"),
                    price=str(r.price if r.price is not None else 0),
                    close=str(r.price if r.price is not None else 0),
                    bs_flag="0" if r.signal_type in ("OPEN", "ADD")
                    else "1" if r.signal_type in ("REDUCE", "CLOSE") else "2",
                    reason=(r.formula_name + "-" + r.signal_name)[:25],
                )
                for r in rows
            ]
            try:
                result = self._alert.send_warn(items)
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "ErrorId": "", "Error": str(exc)}
            for r in rows:
                r.alerted_at = self.clock()
                if result.get("ok"):
                    r.status = "alerted"
                    r.alert_status = "sent"
                    r.tdx_run_id = str(result.get("run_id") or "")[:30]
                else:
                    r.status = "failed"
                    r.alert_status = "failed"
                    r.alert_error = str(
                        result.get("Error") or result.get("ErrorId") or "send_warn failed"
                    )[:500]
            db.commit()
            for r in rows:
                self._emit_signal(r)
            return bool(result.get("ok"))
        except Exception:
            db.rollback()
            logger.exception("persist live signals failed")
            return False
        finally:
            db.close()

    def _emit_signal(self, r) -> None:
        self._emit("signal", {
            "signal_id": r.id,
            "session_id": self.session_id,
            "portfolio_id": r.portfolio_strategy_id,
            "strategy_id": r.strategy_id,
            "stock_code": r.stock_code,
            "signal_name": r.signal_name,
            "signal_type": r.signal_type,
            "bar_time": r.bar_time.isoformat(),
            "price": str(r.price) if r.price is not None else None,
            "entry_price": str(r.entry_price) if r.entry_price is not None else None,
            "execution_mode": r.execution_mode,
            "alert_status": r.alert_status,
            "alert_error": r.alert_error,
            "tdx_run_id": r.tdx_run_id,
        })

    # ---------------- hermes 纸面持仓风控（0020，卖出信号） ----------------

    def evaluate_risk(self, portfolio, strategies, bar_time, quote) -> None:
        """hermes 纸面持仓风控：从信号流水回放持仓，按止损 > 止盈 > 回落
        优先级判定，触发即落 CLOSE 卖出信号（人工照单执行，core 不下单）。

        - 持仓回放：OPEN/ADD=持有（entry_price 记买入价）、CLOSE=清仓、
          REDUCE=持有不变；卖出信号落库即记账，卖过不重复建议。
        - 价格：quote(code, period, count) 取 1d bars，期间最高价做回落
          跟踪基准，末根 close 为现价（1d 形成中 bar 的 close ≈ 14:20 现价）。
        - 仅 execution_mode=hermes 运行；同 bar_time 幂等（DB 唯一键兜底）。
        - quote 由调度层注入（SignalScheduler._quote，背后是 dispatcher）。
        """
        if self.execution_mode != "hermes":
            return
        db = self._db()
        try:
            rows = (
                db.query(LiveSignal)
                .filter(
                    LiveSignal.live_session_id == self.session_id,
                    LiveSignal.portfolio_strategy_id == portfolio.portfolio_id,
                )
                .order_by(LiveSignal.bar_time, LiveSignal.id)
                .all()
            )
            holdings: dict = {}
            for r in rows:
                key = (r.strategy_id, r.stock_code)
                if r.signal_type in ("OPEN", "ADD"):
                    holdings[key] = r
                elif r.signal_type == "CLOSE":
                    holdings.pop(key, None)
            st_by_id = {s.strategy_id: s for s in strategies}
            new_rows = []
            for (sid, code), open_row in sorted(holdings.items()):
                st = st_by_id.get(sid)
                if st is None or open_row.price is None or open_row.price <= 0:
                    continue
                current, highest = self._risk_prices(
                    quote, code, st.period, open_row.bar_time
                )
                if current is None or highest is None or highest <= 0:
                    continue
                gate = self._risk_gate(st, open_row.price, current, highest)
                if gate is None:
                    continue
                exists = db.query(LiveSignal).filter_by(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=portfolio.portfolio_id,
                    strategy_id=sid, stock_code=code,
                    signal_name=gate["name"], bar_time=bar_time,
                ).first()
                if exists is not None:
                    continue
                row = LiveSignal(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=portfolio.portfolio_id,
                    strategy_id=sid,
                    formula_id=getattr(st, "formula_id", None),
                    stock_code=code,
                    period=st.period,
                    bar_time=bar_time,
                    formula_name="risk",
                    signal_name=gate["name"],
                    signal_type="CLOSE",
                    trigger_value=gate["trigger_value"],
                    price=current,
                    entry_price=open_row.price,
                    execution_mode=self.execution_mode,
                    status="new",
                )
                db.add(row)
                db.flush()
                logger.info(
                    "[hermes-risk] sell signal session=%s gate=%s code=%s "
                    "entry=%s current=%s highest=%s",
                    self.session_id, gate["name"], code, open_row.price,
                    current, highest,
                )
                new_rows.append(row)
            db.commit()
            for r in new_rows:
                self._emit_signal(r)
        except Exception:
            db.rollback()
            logger.exception("hermes risk evaluation failed")
        finally:
            db.close()

    def _risk_prices(self, quote, code, period, entry_bar_time):
        """期间最高价（建仓日起）与现价（末根 bar close）。"""
        days_back = max(
            10, (self.clock().date() - entry_bar_time.date()).days + 5
        )
        count = min(int(days_back * 1.5) + 5, 600)
        try:
            bars = quote(code, period=period, count=count) or []
        except Exception:  # noqa: BLE001
            logger.exception("hermes risk quote failed code=%s", code)
            return None, None
        series = []
        for b in bars:
            bt = parse_bar_time(b)
            ohlcv = to_ohlcv(b)
            if ohlcv.get("close") is None or ohlcv["close"] <= 0:
                continue
            series.append((bt, ohlcv))
        if not series:
            # 2026-12-31 事故：空报价静默跳过 → 全池 CLOSE 无痕丢失。必须留痕。
            logger.warning(
                "hermes risk: no usable bars code=%s period=%s bars_in=%d",
                code, period, len(bars))
            return None, None
        current = series[-1][1]["close"]
        entry_date = entry_bar_time.date()
        highs = [
            o["high"] if o.get("high") and o["high"] > 0 else o["close"]
            for bt, o in series
            if bt is None or bt.date() >= entry_date
        ]
        highest = max(highs) if highs else None
        return current, highest

    def _risk_gate(self, st, entry, current, highest):
        """止损 > 止盈 > 回落，返回首个触发的闸门；未触发返回 None。
        trigger_value 存阈值百分数整数（8/15/3），与列表展示口径一致。
        风控参数兼容两种形状：StrategyContext.strategy_risk（生产装配）与
        扁平属性（测试/ORM）。2026-12-31 事故：只读扁平 → 生产三闸门全哑。"""
        sl = self._risk_ratio(st, "stop_loss_ratio")
        tp = self._risk_ratio(st, "take_profit_ratio")
        tr = self._risk_ratio(st, "trailing_stop_ratio")
        if entry and entry > 0:
            loss = (entry - current) / entry
            if sl and loss >= sl:
                return {"name": "stop_loss", "trigger_value": int(sl * 100)}
            profit = (current - entry) / entry
            if tp and profit >= tp:
                return {"name": "take_profit", "trigger_value": int(tp * 100)}
        if tr and highest and highest > 0 and current <= highest:
            drawdown = (highest - current) / highest
            if drawdown >= tr:
                return {"name": "trailing_stop", "trigger_value": int(tr * 100)}
        return None

    @staticmethod
    def _ratio(v):
        if v is None:
            return None
        try:
            from decimal import Decimal
            r = Decimal(str(v))
        except Exception:  # noqa: BLE001
            return None
        return r if r > 0 else None

    @classmethod
    def _risk_ratio(cls, st, name):
        """风控参数解析：优先 StrategyContext.strategy_risk（生产装配），
        回退扁平属性（测试/ORM 形状）。"""
        sr = getattr(st, "strategy_risk", None)
        v = getattr(sr, name, None)
        if v is None:
            v = getattr(st, name, None)
        return cls._ratio(v)

    def report_runtime_error(self, portfolio, strategy, formula_name: str,
                             message: str) -> None:
        self._emit("decision", {
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": strategy.strategy_id,
            "stock_code": None,
            "gate": "signal",
            "layer": "formula",
            "action": "error",
            "param_name": formula_name,
            "param_value": None,
            "actual_value": None,
            "requested_qty": None,
            "final_qty": None,
            "message": message[:200],
            "bar_time": None,
        })
