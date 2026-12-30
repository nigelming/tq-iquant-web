"""hermes 对外信号服务（0017）：跨 session 按日查询 live_signals。

另一台电脑的 hermes 程序经 GET /api/hermes/signals 拉取当日信号 JSON，
由用户在 hermes 侧终端手动执行买卖——本系统不下单、不接收回传。

0018：默认只返回 hermes 模式 session 的信号（execution_mode="hermes"，
session 级标记「经 hermes 人工执行」）；include_all=1 时返回全部 session
（含 alert/auto）——auto 会话的信号混入会让 hermes 端误下单，故默认过滤。
"""
from datetime import date as date_cls, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from core.engine.live.timing import now_shanghai
from core.models import LiveSession, LiveSignal, Strategy
from core.services.live_service import serialize_signal, _iso_cst

import logging

logger = logging.getLogger(__name__)


def daily_signals(
    db: Session, day: Optional[date_cls] = None,
    portfolio_id: Optional[int] = None, strategy_id: Optional[int] = None,
    signal_type: Optional[str] = None, status: Optional[str] = None,
    limit: int = 500, offset: int = 0, include_all: bool = False,
) -> dict:
    day = day or now_shanghai().date()
    start = datetime(day.year, day.month, day.day)
    end = start + timedelta(days=1)
    q = (db.query(LiveSignal, LiveSession)
         .join(LiveSession, LiveSignal.live_session_id == LiveSession.id)
         .filter(LiveSignal.bar_time >= start, LiveSignal.bar_time < end))
    if not include_all:
        q = q.filter(LiveSession.execution_mode == "hermes")
    if portfolio_id is not None:
        q = q.filter(LiveSignal.portfolio_strategy_id == portfolio_id)
    if strategy_id is not None:
        q = q.filter(LiveSignal.strategy_id == strategy_id)
    if signal_type:
        q = q.filter(LiveSignal.signal_type == signal_type)
    if status:
        q = q.filter(LiveSignal.status == status)
    total = q.count()
    rows = (q.order_by(LiveSignal.bar_time.desc(), LiveSignal.id.desc())
            .offset(offset).limit(min(max(limit, 1), 500)).all())
    items = []
    for s, sess in rows:
        item = serialize_signal(s)
        item["session_id"] = s.live_session_id
        item["session_name"] = sess.name
        item["session_mode"] = sess.mode
        item["session_status"] = sess.status
        items.append(item)
    return {"date": day.isoformat(), "items": items, "total": total}


# ---------------- 0020：纸面持仓（hermes） ----------------

def _num_ok(v) -> bool:
    """pandas 值有效：非 None/NaN/非正数。"""
    if v is None:
        return False
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return f == f and f > 0


def _fetch_daily_prices(codes: list, count: int = 250) -> dict:
    """TQ 拉 1d 行情（通达信直连，get_tdx_lock 串行化）：{code: (时间戳, close, high)}。

    与回测共用一条 TQ 连接；缺数据/停牌的股票不在返回里。
    """
    from core.tq.data import TQData
    raw = TQData().get_history_raw(codes, ["1d"], count=count)
    per = (raw or {}).get("1d") or {}
    close_df = per.get("Close")
    if close_df is None:
        return {}
    high_df = per.get("High")
    out = {}
    for code in codes:
        if code not in getattr(close_df, "columns", []):
            continue
        out[code] = (
            list(close_df.index),
            list(close_df[code]),
            list(high_df[code])
            if high_df is not None and code in getattr(high_df, "columns", [])
            else None,
        )
    return out


def paper_positions(db: Session, portfolio_id: Optional[int] = None) -> dict:
    """hermes 纸面持仓（0020）：回放 hermes session 信号流水推算当前持仓，
    拉 1d 行情算现价/期间最高价/浮盈/回撤。人工执行的纸面账本——
    OPEN/ADD=持有、CLOSE=清仓、REDUCE=持有不变。

    行情拉取失败不报错：持仓仍返回，价格相关字段置空（entry_price 恒有）。
    """
    q = (
        db.query(LiveSignal)
        .join(LiveSession, LiveSignal.live_session_id == LiveSession.id)
        .filter(LiveSession.execution_mode == "hermes")
    )
    if portfolio_id is not None:
        q = q.filter(LiveSignal.portfolio_strategy_id == portfolio_id)
    rows = q.order_by(LiveSignal.bar_time, LiveSignal.id).all()

    holdings: dict = {}
    for r in rows:
        key = (r.portfolio_strategy_id, r.strategy_id, r.stock_code)
        if r.signal_type in ("OPEN", "ADD"):
            holdings[key] = r
        elif r.signal_type == "CLOSE":
            holdings.pop(key, None)
    if not holdings:
        return {"items": [], "total": 0}

    strat_ids = {k[1] for k in holdings}
    strats = {
        s.id: s for s in db.query(Strategy).filter(Strategy.id.in_(strat_ids))
    }
    codes = sorted({k[2] for k in holdings})
    try:
        price_table = _fetch_daily_prices(codes)
    except Exception:  # noqa: BLE001
        logger.warning("纸面持仓行情拉取失败，价格字段置空", exc_info=True)
        price_table = {}

    def _ratio(st, field):
        v = getattr(st, field, None) if st is not None else None
        return float(v) if v is not None else None

    items = []
    for (pid, sid, code), open_row in sorted(holdings.items()):
        st = strats.get(sid)
        raw_entry = open_row.entry_price
        if raw_entry is None:
            raw_entry = open_row.price
        entry = Decimal(str(raw_entry)) if raw_entry is not None else None

        price = highest = None
        profit = drawdown = None
        tbl = price_table.get(code)
        if tbl and entry is not None and entry > 0:
            ts_list, closes, highs = tbl
            entry_date = open_row.bar_time.date()
            since = [
                (c, highs[i] if highs is not None and i < len(highs) else None)
                for i, (ts, c) in enumerate(zip(ts_list, closes))
                if ts is not None and getattr(ts, "date", None) is not None
                and ts.date() >= entry_date and _num_ok(c)
            ]
            if since:
                price = Decimal(str(since[-1][0]))
                hs = [h for _, h in since if _num_ok(h)]
                if hs:
                    highest = Decimal(str(max(hs)))
                profit = float((price - entry) / entry)
                if highest is not None and highest > 0:
                    drawdown = float((highest - price) / highest)

        items.append({
            "portfolio_id": pid,
            "strategy_id": sid,
            "stock_code": code,
            "period": st.period if st is not None else "1d",
            "entry_price": str(entry) if entry is not None else None,
            "entry_time": _iso_cst(open_row.bar_time),
            "entry_source": open_row.signal_name,
            "price": str(price) if price is not None else None,
            "highest_price": str(highest) if highest is not None else None,
            "profit_ratio": profit,
            "drawdown_ratio": drawdown,
            "stop_loss_ratio": _ratio(st, "stop_loss_ratio"),
            "take_profit_ratio": _ratio(st, "take_profit_ratio"),
            "trailing_stop_ratio": _ratio(st, "trailing_stop_ratio"),
            "entry_signal_id": open_row.id,
        })
    return {"items": items, "total": len(items)}
