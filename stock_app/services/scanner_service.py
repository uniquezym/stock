from __future__ import annotations

import math
from datetime import datetime
from typing import Callable

import pandas as pd

from stock_app.exceptions import DataFetchError
from stock_app.models import StockCandidate
from stock_app.services.data_service import StockDataService

class LimitUpAnalyzer:
    def __init__(self, data_service: StockDataService) -> None:
        self.data_service = data_service
        self.last_scan_warnings: list[str] = []

    @staticmethod
    def get_limit_percent(symbol: str, name: str) -> float:
        normalized_name = name.upper()
        if normalized_name.startswith("ST") or "*ST" in normalized_name:
            return 5.0
        if symbol.startswith(("300", "301", "688", "689")):
            return 20.0
        if symbol.startswith(("8", "4", "92")):
            return 30.0
        return 10.0

    @staticmethod
    def get_board_name(symbol: str) -> str:
        if symbol.startswith(("300", "301")):
            return "创业板"
        if symbol.startswith(("688", "689")):
            return "科创板"
        if symbol.startswith(("8", "4", "92")):
            return "北交所"
        return "主板"

    @staticmethod
    def get_sector_name(row: pd.Series, symbol: str) -> str | None:
        for column in ("所属行业", "行业", "行业名称", "板块名称", "所属板块"):
            value = row.get(column)
            if value is None or pd.isna(value):
                continue
            text = str(value).strip()
            if text:
                return text
        return LimitUpAnalyzer.get_board_name(symbol)

    @staticmethod
    def is_limit_up(change_percent: float | None, limit_percent: float) -> bool:
        if change_percent is None or math.isnan(change_percent):
            return False
        tolerance = 0.25 if limit_percent >= 20 else 0.15
        return change_percent >= limit_percent - tolerance

    def calculate_streak(
        self,
        snapshot_row: pd.Series,
        min_streak_days: int,
    ) -> StockCandidate | None:
        symbol = self.data_service.normalize_symbol(snapshot_row["代码"])
        name = str(snapshot_row["名称"])
        latest_price = float(snapshot_row["最新价"])
        change_percent = float(snapshot_row["涨跌幅"])
        limit_percent = self.get_limit_percent(symbol, name)

        if not self.is_limit_up(change_percent, limit_percent):
            return None

        history = self.data_service.get_stock_history(symbol=symbol, days=20)
        if history.empty:
            return None

        streak_days = 1
        latest_hist_date = pd.to_datetime(history.iloc[-1]["日期"], errors="coerce")
        include_latest_hist = not (
            pd.notna(latest_hist_date) and latest_hist_date.date() == datetime.now().date()
        )
        history_slice = history.iloc[:-1] if not include_latest_hist else history

        for _, hist_row in history_slice.iloc[::-1].iterrows():
            hist_change = self.data_service._to_float(hist_row.get("涨跌幅"))
            if self.is_limit_up(hist_change, limit_percent):
                streak_days += 1
                continue
            break

        if streak_days < min_streak_days:
            return None

        turnover_rate = self.data_service._to_float(snapshot_row.get("换手率"))
        volume_ratio = self.data_service._to_float(snapshot_row.get("量比"))
        return StockCandidate(
            symbol=symbol,
            name=name,
            latest_price=latest_price,
            change_percent=change_percent,
            streak_days=streak_days,
            turnover_rate=turnover_rate,
            commission_ratio=None,
            auction_change_percent=None,
            auction_volume=None,
            volume_ratio=volume_ratio,
            sector_name=self.get_sector_name(snapshot_row, symbol),
            board_name=self.get_board_name(symbol),
            pattern_label=f"{streak_days}连板",
        )

    def calculate_open_board_from_previous_pool(self, row: pd.Series, min_streak_days: int) -> StockCandidate | None:
        symbol = self.data_service.normalize_symbol(row["代码"])
        name = str(row["名称"])
        previous_streak = self.data_service._to_float(row.get("昨日连板数"))
        if previous_streak is None or int(previous_streak) != min_streak_days:
            return None

        current_change = self.data_service._to_float(row.get("涨跌幅"))
        latest_price = self.data_service._to_float(row.get("最新价"))
        if current_change is None or latest_price is None:
            return None

        limit_percent = self.get_limit_percent(symbol, name)
        if self.is_limit_up(current_change, limit_percent):
            return None

        return StockCandidate(
            symbol=symbol,
            name=name,
            latest_price=float(latest_price),
            change_percent=float(current_change),
            streak_days=min_streak_days,
            turnover_rate=self.data_service._to_float(row.get("换手率")),
            commission_ratio=None,
            auction_change_percent=None,
            auction_volume=None,
            volume_ratio=None,
            sector_name=self.get_sector_name(row, symbol),
            board_name=self.get_board_name(symbol),
            pattern_label=f"{min_streak_days}连板未封板",
        )

    def scan_candidates(
        self,
        min_streak_days: int,
        mode: str = "limit_up",
        progress_callback: Callable[[int, int, str, str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> list[StockCandidate]:
        self.last_scan_warnings = []
        candidates: list[StockCandidate] = []

        if mode == "open_board":
            previous_pool = self.data_service.get_previous_limit_up_pool()
            total_rows = len(previous_pool)
            for index, (_, row) in enumerate(previous_pool.iterrows(), start=1):
                if cancel_callback is not None and cancel_callback():
                    break
                symbol = self.data_service.normalize_symbol(row["代码"])
                name = str(row["名称"])
                try:
                    candidate = self.calculate_open_board_from_previous_pool(row, min_streak_days)
                except DataFetchError as exc:
                    self.last_scan_warnings.append(str(exc))
                    if progress_callback is not None:
                        progress_callback(index, total_rows, symbol, name)
                    continue
                except Exception as exc:
                    self.last_scan_warnings.append(f"处理 {symbol} 时发生异常: {exc}")
                    if progress_callback is not None:
                        progress_callback(index, total_rows, symbol, name)
                    continue
                if candidate is not None:
                    candidates.append(candidate)
                if progress_callback is not None:
                    progress_callback(index, total_rows, symbol, name)

            candidates.sort(key=lambda item: (item.change_percent, item.symbol))
            return candidates

        snapshot = self.data_service.get_realtime_snapshot()
        total_rows = len(snapshot)

        for index, (_, row) in enumerate(snapshot.iterrows(), start=1):
            if cancel_callback is not None and cancel_callback():
                break
            symbol = self.data_service.normalize_symbol(row["代码"])
            name = str(row["名称"])
            limit_percent = self.get_limit_percent(symbol, name)
            pool_streak = self.data_service._to_float(row.get("连板数"))
            if pool_streak is not None:
                streak_days = int(pool_streak)
                if streak_days >= min_streak_days:
                    candidates.append(
                        StockCandidate(
                            symbol=symbol,
                            name=name,
                            latest_price=float(row["最新价"]),
                            change_percent=float(row["涨跌幅"]),
                            streak_days=streak_days,
                            turnover_rate=self.data_service._to_float(row.get("换手率")),
                            volume_ratio=self.data_service._to_float(row.get("量比")),
                            auction_volume=None,
                            sector_name=self.get_sector_name(row, symbol),
                            board_name=self.get_board_name(symbol),
                            pattern_label=f"{streak_days}连板",
                        )
                    )
                if progress_callback is not None:
                    progress_callback(index, total_rows, symbol, name)
                continue

            if not self.is_limit_up(self.data_service._to_float(row["涨跌幅"]), limit_percent):
                if progress_callback is not None:
                    progress_callback(index, total_rows, symbol, name)
                continue

            try:
                candidate = self.calculate_streak(row, min_streak_days)
            except DataFetchError as exc:
                self.last_scan_warnings.append(str(exc))
                if progress_callback is not None:
                    progress_callback(index, total_rows, symbol, name)
                continue
            except Exception as exc:
                self.last_scan_warnings.append(f"处理 {symbol} 时发生异常: {exc}")
                if progress_callback is not None:
                    progress_callback(index, total_rows, symbol, name)
                continue
            if candidate is not None:
                candidates.append(candidate)
            if progress_callback is not None:
                progress_callback(index, total_rows, symbol, name)

        candidates.sort(key=lambda item: (-item.streak_days, -item.change_percent, item.symbol))
        return candidates


