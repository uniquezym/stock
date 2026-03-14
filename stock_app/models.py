from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class StockCandidate:
    symbol: str
    name: str
    latest_price: float
    change_percent: float
    streak_days: int
    turnover_rate: float | None
    volume_ratio: float | None
    sector_name: str | None
    board_name: str
    pattern_label: str
    turnover_rate_90d: float | None = None
    holding_types: str | None = None
    commission_ratio: float | None = None
    purchase_coefficient: float | None = None
    auction_change_percent: float | None = None
    auction_volume: float | None = None
    limit_up_buy_orders: float | None = None
