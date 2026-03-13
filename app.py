from __future__ import annotations

import math
import os
import queue
import sys
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
import logging

import akshare as ak
import akshare.utils.request as ak_request
import pandas as pd
import requests
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


class DataFetchError(RuntimeError):
    """Raised when upstream market data cannot be fetched reliably."""


def get_runtime_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


LOG_FILE_PATH = os.path.join(get_runtime_dir(), "stock_scanner.log")


def configure_logging() -> logging.Logger:
    logger = logging.getLogger("stock_scanner")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(LOG_FILE_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    return logger


LOGGER = configure_logging()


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


class NoProxySession(requests.Session):
    """Force AkShare requests to bypass environment and system proxy settings."""

    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False
        self.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.0.0 Safari/537.36"
                ),
                "Connection": "close",
            }
        )


_ORIGINAL_REQUEST = requests.sessions.Session.request


def _request_without_proxy(
    self: requests.Session,
    method: str,
    url: str,
    **kwargs: Any,
) -> requests.Response:
    self.trust_env = False
    self.proxies = {}
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault(
        "User-Agent",
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
    )
    headers.setdefault("Connection", "close")
    kwargs["headers"] = headers
    return _ORIGINAL_REQUEST(self, method, url, **kwargs)


def configure_akshare_network() -> None:
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(key, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    requests.sessions.Session.request = _request_without_proxy
    ak_request.requests.Session = NoProxySession


class StockDataService:
    """Encapsulates all AkShare interactions and dataframe normalization."""

    def __init__(self) -> None:
        configure_akshare_network()
        self._history_cache: dict[str, pd.DataFrame] = {}
        self._detail_cache: dict[str, pd.DataFrame] = {}
        self._bid_ask_cache: dict[str, pd.DataFrame] = {}
        self._intraday_cache: dict[str, pd.DataFrame] = {}
        self._holding_type_cache: dict[str, str | None] = {}
        self._concept_cache: dict[str, str | None] = {}
        self._universe_cache: pd.DataFrame | None = None
        self.last_request_logs: list[str] = []

    def _log(self, message: str) -> None:
        self.last_request_logs.append(message)
        self.last_request_logs = self.last_request_logs[-100:]
        LOGGER.info(message)

    @staticmethod
    def _pick_column(frame: pd.DataFrame, *candidates: str) -> str:
        for column in candidates:
            if column in frame.columns:
                return column
        raise DataFetchError(f"缺少必要字段: {', '.join(candidates)}")

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None or value == "" or pd.isna(value):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def normalize_symbol(value: Any) -> str:
        text = str(value).strip().lower()
        for prefix in ("sh", "sz", "bj"):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        return text.zfill(6)

    @staticmethod
    def to_market_symbol(value: Any) -> str:
        symbol = StockDataService.normalize_symbol(value)
        if symbol.startswith(("6", "688", "689")):
            return f"sh{symbol}"
        if symbol.startswith(("8", "4", "92")):
            return f"bj{symbol}"
        return f"sz{symbol}"

    def get_realtime_snapshot(self) -> pd.DataFrame:
        self.last_request_logs = []
        fetch_errors: list[str] = []
        trade_date = datetime.now().strftime("%Y%m%d")

        try:
            self._log(f"开始请求涨停池: stock_zt_pool_em, 日期 {trade_date}")
            frame = ak.stock_zt_pool_em(date=trade_date)
            self._log(f"涨停池请求成功: stock_zt_pool_em, 共 {len(frame)} 条")
        except Exception as exc:  # pragma: no cover - depends on network/api
            fetch_errors.append(f"涨停池失败: {exc}")
            self._log(f"涨停池请求失败: stock_zt_pool_em, 错误: {exc}")
            try:
                self._log("开始请求实时行情备用源: 新浪源 stock_zh_a_spot")
                frame = ak.stock_zh_a_spot()
                self._log(f"实时行情请求成功: 新浪源 stock_zh_a_spot, 共 {len(frame)} 条")
            except Exception as fallback_exc:  # pragma: no cover - depends on network/api
                fetch_errors.append(f"新浪源失败: {fallback_exc}")
                self._log(f"实时行情请求失败: 新浪源 stock_zh_a_spot, 错误: {fallback_exc}")
                raise DataFetchError("获取实时行情失败: " + " | ".join(fetch_errors)) from fallback_exc

        if frame.empty:
            self._log("实时行情返回空数据。")
            raise DataFetchError("实时行情为空，可能是接口限流或网络异常。")

        code_col = self._pick_column(frame, "代码")
        name_col = self._pick_column(frame, "名称")
        price_col = self._pick_column(frame, "最新价")
        change_col = self._pick_column(frame, "涨跌幅")

        output = frame.copy()
        output = output[
            [code_col, name_col, price_col, change_col]
            + [c for c in frame.columns if c not in {code_col, name_col, price_col, change_col}]
        ]
        output.rename(
            columns={
                code_col: "代码",
                name_col: "名称",
                price_col: "最新价",
                change_col: "涨跌幅",
            },
            inplace=True,
        )
        output["代码"] = output["代码"].apply(self.normalize_symbol)
        output["最新价"] = pd.to_numeric(output["最新价"], errors="coerce")
        output["涨跌幅"] = pd.to_numeric(output["涨跌幅"], errors="coerce")
        self._log(f"实时行情清洗完成: 有效记录 {len(output.dropna(subset=['代码', '名称', '最新价', '涨跌幅']))} 条")
        return output.dropna(subset=["代码", "名称", "最新价", "涨跌幅"])

    def get_stock_history(self, symbol: str, days: int = 20) -> pd.DataFrame:
        cache_key = f"{symbol}:{days}"
        if cache_key in self._history_cache:
            return self._history_cache[cache_key].copy()

        end_date = datetime.now().strftime("%Y%m%d")
        start_date = "20240101"

        try:
            self._log(f"开始请求历史行情: {symbol}")
            frame = ak.stock_zh_a_hist(
                symbol=symbol,
                period="daily",
                start_date=start_date,
                end_date=end_date,
                adjust="",
            )
        except Exception as exc:  # pragma: no cover - depends on network/api
            self._log(f"历史行情请求失败: {symbol}, 错误: {exc}")
            raise DataFetchError(f"获取 {symbol} 历史行情失败: {exc}") from exc

        if frame.empty:
            self._log(f"历史行情返回空数据: {symbol}")
            raise DataFetchError(f"{symbol} 历史行情为空。")

        output = frame.copy().tail(days).reset_index(drop=True)
        output["涨跌幅"] = pd.to_numeric(output["涨跌幅"], errors="coerce")
        if "收盘" in output.columns:
            output["收盘"] = pd.to_numeric(output["收盘"], errors="coerce")
        self._history_cache[cache_key] = output.copy()
        self._log(f"历史行情请求成功: {symbol}, 返回 {len(output)} 条")
        return output

    def get_stock_universe(self) -> pd.DataFrame:
        if self._universe_cache is not None:
            return self._universe_cache.copy()

        try:
            self._log("开始请求股票代码清单: stock_info_a_code_name")
            frame = ak.stock_info_a_code_name()
        except Exception as exc:  # pragma: no cover
            self._log(f"股票代码清单请求失败: {exc}")
            raise DataFetchError(f"获取股票代码清单失败: {exc}") from exc

        if frame.empty:
            self._log("股票代码清单返回空数据。")
            raise DataFetchError("股票代码清单为空。")

        output = frame.copy()
        output.rename(columns={"code": "代码", "name": "名称"}, inplace=True)
        output["代码"] = output["代码"].apply(self.normalize_symbol)
        output["名称"] = output["名称"].astype(str).str.strip()
        self._universe_cache = output[["代码", "名称"]].copy()
        self._log(f"股票代码清单请求成功: 共 {len(self._universe_cache)} 条")
        return self._universe_cache.copy()

    def get_previous_limit_up_pool(self) -> pd.DataFrame:
        self.last_request_logs = []
        for offset in range(0, 8):
            trade_date = (datetime.now() - pd.Timedelta(days=offset)).strftime("%Y%m%d")
            try:
                self._log(f"开始请求昨日涨停池: stock_zt_pool_previous_em, 日期 {trade_date}")
                frame = ak.stock_zt_pool_previous_em(date=trade_date)
            except Exception as exc:  # pragma: no cover
                self._log(f"昨日涨停池请求失败: 日期 {trade_date}, 错误: {exc}")
                continue

            if frame.empty:
                self._log(f"昨日涨停池为空: 日期 {trade_date}")
                continue

            output = frame.copy()
            output["代码"] = output["代码"].apply(self.normalize_symbol)
            output["最新价"] = pd.to_numeric(output["最新价"], errors="coerce")
            output["涨跌幅"] = pd.to_numeric(output["涨跌幅"], errors="coerce")
            output["昨日连板数"] = pd.to_numeric(output["昨日连板数"], errors="coerce")
            self._log(f"昨日涨停池请求成功: 日期 {trade_date}, 共 {len(output)} 条")
            return output

        raise DataFetchError("获取昨日涨停池失败，最近 7 天均无可用数据。")

    def get_stock_detail(self, symbol: str) -> pd.DataFrame:
        if symbol in self._detail_cache:
            return self._detail_cache[symbol].copy()

        try:
            self._log(f"开始请求个股详情: {symbol}")
            frame = ak.stock_individual_info_em(symbol=symbol)
        except Exception as exc:  # pragma: no cover - depends on network/api
            self._log(f"个股详情请求失败: {symbol}, 错误: {exc}")
            raise DataFetchError(f"获取 {symbol} 个股详情失败: {exc}") from exc

        if frame.empty:
            self._log(f"个股详情返回空数据: {symbol}")
            raise DataFetchError(f"{symbol} 个股详情为空。")

        self._detail_cache[symbol] = frame.copy()
        self._log(f"个股详情请求成功: {symbol}, 返回 {len(frame)} 条")
        return frame

    def get_stock_bid_ask(self, symbol: str) -> pd.DataFrame:
        if symbol in self._bid_ask_cache:
            return self._bid_ask_cache[symbol].copy()

        try:
            self._log(f"开始请求盘口数据: {symbol}")
            frame = ak.stock_bid_ask_em(symbol=symbol)
        except Exception as exc:  # pragma: no cover
            self._log(f"盘口数据请求失败: {symbol}, 错误: {exc}")
            raise DataFetchError(f"获取 {symbol} 盘口数据失败: {exc}") from exc

        if frame.empty:
            self._log(f"盘口数据返回空数据: {symbol}")
            raise DataFetchError(f"{symbol} 盘口数据为空。")

        self._bid_ask_cache[symbol] = frame.copy()
        self._log(f"盘口数据请求成功: {symbol}, 返回 {len(frame)} 条")
        return frame

    def get_stock_intraday(self, symbol: str) -> pd.DataFrame:
        if symbol in self._intraday_cache:
            return self._intraday_cache[symbol].copy()

        try:
            self._log(f"开始请求分时数据: {symbol}")
            frame = ak.stock_intraday_em(symbol=symbol)
        except Exception as exc:  # pragma: no cover
            self._log(f"分时数据请求失败: {symbol}, 错误: {exc}")
            raise DataFetchError(f"获取 {symbol} 分时数据失败: {exc}") from exc

        if frame.empty:
            self._log(f"分时数据返回空数据: {symbol}")
            raise DataFetchError(f"{symbol} 分时数据为空。")

        self._intraday_cache[symbol] = frame.copy()
        self._log(f"分时数据请求成功: {symbol}, 返回 {len(frame)} 条")
        return frame

    def get_volume_ratio(self, symbol: str) -> float | None:
        self._log(f"开始获取量比: {symbol}")
        frame = self.get_stock_bid_ask(symbol)
        if not {"item", "value"}.issubset(frame.columns):
            self._log(f"量比字段缺失: {symbol}")
            return None
        matched = frame.loc[frame["item"].astype(str) == "量比", "value"]
        if matched.empty:
            self._log(f"量比为空: {symbol}")
            return None
        value = self._to_float(matched.iloc[0])
        self._log(f"量比获取完成: {symbol}, 值 = {value}")
        return value

    def get_commission_ratio(self, symbol: str) -> float | None:
        self._log(f"开始获取委比: {symbol}")
        frame = self.get_stock_bid_ask(symbol)
        if not {"item", "value"}.issubset(frame.columns):
            self._log(f"委比字段缺失: {symbol}")
            return None
        matched = frame.loc[frame["item"].astype(str) == "委比", "value"]
        if not matched.empty:
            value = self._to_float(matched.iloc[0])
            self._log(f"委比获取完成: {symbol}, 值 = {value}")
            return value

        item_value_map = {
            str(item): value for item, value in zip(frame["item"].astype(str), frame["value"])
        }
        buy_volume = sum(
            self._to_float(item_value_map.get(f"buy_{level}_vol")) or 0.0 for level in range(1, 6)
        )
        sell_volume = sum(
            self._to_float(item_value_map.get(f"sell_{level}_vol")) or 0.0 for level in range(1, 6)
        )
        total_volume = buy_volume + sell_volume
        if total_volume <= 0:
            self._log(f"委比计算缺少五档盘口量: {symbol}")
            return None

        value = (buy_volume - sell_volume) * 100 / total_volume
        self._log(
            f"委比计算完成: {symbol}, 委买 = {buy_volume}, 委卖 = {sell_volume}, 值 = {value}"
        )
        return value

    def get_auction_change_percent(self, symbol: str) -> float | None:
        self._log(f"开始获取竞买涨跌幅: {symbol}")
        frame = self.get_stock_bid_ask(symbol)
        if not {"item", "value"}.issubset(frame.columns):
            self._log(f"竞买涨跌幅字段缺失: {symbol}")
            return None

        item_value_map = {
            str(item): value for item, value in zip(frame["item"].astype(str), frame["value"])
        }
        open_price = self._to_float(item_value_map.get("今开"))
        if open_price is None:
            open_price = self._to_float(item_value_map.get("开盘"))
        prev_close = self._to_float(item_value_map.get("昨收"))
        if open_price is None or prev_close is None or prev_close <= 0:
            self._log(f"竞买涨跌幅缺少今开/昨收: {symbol}, 今开 = {open_price}, 昨收 = {prev_close}")
            return None

        value = (open_price - prev_close) * 100 / prev_close
        self._log(f"竞买涨跌幅获取完成: {symbol}, 今开 = {open_price}, 昨收 = {prev_close}, 值 = {value}")
        return value

    def get_auction_volume(self, symbol: str) -> float | None:
        self._log(f"开始获取竞买数量: {symbol}")
        frame = self.get_stock_intraday(symbol)
        if not {"时间", "手数"}.issubset(frame.columns):
            self._log(f"竞买数量字段缺失: {symbol}")
            return None

        time_series = frame["时间"].astype(str)
        auction_frame = frame.loc[time_series.str.startswith("09:25:")]
        if auction_frame.empty:
            self._log(f"竞买数量未找到09:25记录: {symbol}")
            return None

        auction_frame = auction_frame.sort_values(by="时间", kind="stable")
        auction_time = str(auction_frame.iloc[0]["时间"])
        value = self._to_float(auction_frame.iloc[0]["手数"])
        self._log(f"竞买数量获取完成: {symbol}, 时间 = {auction_time}, 值 = {value}")
        return value

    def get_limit_up_buy_orders(self, symbol: str) -> float | None:
        self._log(f"开始获取涨停买单数: {symbol}")
        frame = self.get_stock_bid_ask(symbol)
        if not {"item", "value"}.issubset(frame.columns):
            self._log(f"涨停买单数字段缺失: {symbol}")
            return None

        item_value_map = {
            str(item): value for item, value in zip(frame["item"].astype(str), frame["value"])
        }
        latest_price = self._to_float(item_value_map.get("最新"))
        limit_price = self._to_float(item_value_map.get("涨停"))
        buy_1_price = self._to_float(item_value_map.get("buy_1"))
        buy_1_volume = self._to_float(item_value_map.get("buy_1_vol"))
        if (
            latest_price is None
            or limit_price is None
            or buy_1_price is None
            or buy_1_volume is None
        ):
            self._log(
                f"涨停买单数缺少最新/涨停/买一: {symbol}, 最新 = {latest_price}, 涨停 = {limit_price}, 买一 = {buy_1_price}, 买一量 = {buy_1_volume}"
            )
            return None

        if abs(latest_price - limit_price) > 1e-6 or abs(buy_1_price - limit_price) > 1e-6:
            self._log(
                f"涨停买单数当前未封板: {symbol}, 最新 = {latest_price}, 涨停 = {limit_price}, 买一 = {buy_1_price}"
            )
            return None

        value = buy_1_volume / 100
        self._log(f"涨停买单数获取完成: {symbol}, 买一量 = {buy_1_volume}, 手数 = {value}")
        return value

    def get_turnover_rate_90d(self, symbol: str) -> float | None:
        self._log(f"开始计算90天换手率: {symbol}")
        frame = self.get_stock_history(symbol, days=90)
        if frame.empty:
            self._log(f"90天换手率历史为空: {symbol}")
            return None

        turnover_column = next((column for column in ("换手率", "鎹㈡墜鐜?") if column in frame.columns), None)
        if turnover_column is None:
            self._log(f"90天换手率字段缺失: {symbol}, 列 = {frame.columns.tolist()}")
            return None

        turnover_series = pd.to_numeric(frame[turnover_column], errors="coerce").dropna()
        if turnover_series.empty:
            self._log(f"90天换手率无有效值: {symbol}")
            return None
        value = float(turnover_series.sum())
        self._log(f"90天换手率计算完成: {symbol}, 值 = {value:.2f}")
        return value

    @staticmethod
    def _recent_report_dates(limit: int = 8) -> list[str]:
        quarter_dates = ("0331", "0630", "0930", "1231")
        today = datetime.now()
        dates: list[str] = []
        for year in range(today.year, today.year - 3, -1):
            for quarter_date in reversed(quarter_dates):
                candidate = f"{year}{quarter_date}"
                if candidate <= today.strftime("%Y%m%d"):
                    dates.append(candidate)
        return dates[:limit]

    @staticmethod
    def _normalize_holder_text(frame: pd.DataFrame) -> str:
        if frame.empty:
            return ""
        relevant_columns = [column for column in ("股东名称", "股东性质", "股东类型", "股份类型") if column in frame.columns]
        if relevant_columns:
            return frame[relevant_columns].fillna("").astype(str).to_string(index=False)
        return frame.fillna("").astype(str).to_string(index=False)

    def get_holding_types(self, symbol: str) -> str | None:
        normalized_symbol = self.normalize_symbol(symbol)
        if normalized_symbol in self._holding_type_cache:
            self._log(f"持仓类型命中缓存: {normalized_symbol}, 值 = {self._holding_type_cache[normalized_symbol]}")
            return self._holding_type_cache[normalized_symbol]

        self._log(f"开始获取持仓类型: {normalized_symbol}")
        market_symbol = self.to_market_symbol(normalized_symbol)
        holder_text = ""
        last_error: Exception | None = None

        for report_date in self._recent_report_dates():
            try:
                top_10 = ak.stock_gdfx_top_10_em(symbol=market_symbol, date=report_date)
                free_top_10 = ak.stock_gdfx_free_top_10_em(symbol=market_symbol, date=report_date)
            except Exception as exc:  # pragma: no cover - depends on network/api
                last_error = exc
                self._log(f"持仓类型请求失败: {normalized_symbol}, 报告期 = {report_date}, 错误 = {exc}")
                continue

            frames = [frame for frame in (top_10, free_top_10) if not frame.empty]
            if not frames:
                self._log(f"持仓类型无股东数据: {normalized_symbol}, 报告期 = {report_date}")
                continue

            holder_text = "\n".join(self._normalize_holder_text(frame) for frame in frames if not frame.empty)
            if holder_text.strip():
                self._log(f"持仓类型命中报告期: {normalized_symbol}, 报告期 = {report_date}")
                break

        if not holder_text.strip():
            if last_error is not None:
                raise DataFetchError(f"获取 {normalized_symbol} 持仓类型失败: {last_error}") from last_error
            self._holding_type_cache[normalized_symbol] = None
            self._log(f"持仓类型为空: {normalized_symbol}")
            return None

        matched_tags: list[str] = []
        tag_keywords = (
            ("北上", ("香港中央结算", "陆股通", "深股通", "沪股通", "北向", "北上")),
            ("QFII", ("QFII", "合格境外机构投资者")),
            ("社保", ("全国社保", "社保基金", "社保")),
            ("养老金", ("养老金", "基本养老保险")),
            ("险资", ("保险", "险资")),
            ("基金", ("基金",)),
            ("券商", ("券商", "证券公司")),
            ("信托", ("信托",)),
            ("私募", ("私募",)),
            ("证金", ("证金",)),
            ("汇金", ("汇金",)),
        )
        upper_text = holder_text.upper()

        for tag, keywords in tag_keywords:
            for keyword in keywords:
                haystack = upper_text if keyword.isascii() else holder_text
                needle = keyword.upper() if keyword.isascii() else keyword
                if needle in haystack:
                    matched_tags.append(tag)
                    break

        holding_types = "、".join(matched_tags) if matched_tags else None
        self._holding_type_cache[normalized_symbol] = holding_types
        self._log(f"持仓类型识别完成: {normalized_symbol}, 值 = {holding_types}")
        return holding_types

    def get_stock_concepts(self, symbols: list[str]) -> dict[str, str | None]:
        normalized_symbols = [self.normalize_symbol(symbol) for symbol in symbols]
        missing_symbols = [symbol for symbol in normalized_symbols if symbol not in self._concept_cache]
        if not missing_symbols:
            self._log(f"概念命中缓存: {', '.join(normalized_symbols)}")
            return {symbol: self._concept_cache.get(symbol) for symbol in normalized_symbols}

        self._log(f"开始获取概念: {', '.join(missing_symbols)}")
        concept_map: dict[str, list[str]] = {symbol: [] for symbol in missing_symbols}
        last_error: Exception | None = None

        try:
            concept_names_df = ak.stock_board_concept_name_em()
        except Exception as exc:  # pragma: no cover - depends on network/api
            self._log(f"概念板块列表请求失败: {exc}")
            raise DataFetchError(f"获取概念板块列表失败: {exc}") from exc

        board_name_column = next(
            (column for column in ("板块名称", "概念名称", "名称") if column in concept_names_df.columns),
            None,
        )
        if board_name_column is None:
            self._log(f"概念板块列表字段异常: {concept_names_df.columns.tolist()}")
            raise DataFetchError("概念板块列表缺少板块名称字段")

        board_names = concept_names_df[board_name_column].dropna().astype(str).tolist()
        self._log(f"概念板块列表获取成功: 共 {len(board_names)} 个板块")
        for board_name in board_names:
            try:
                constituents_df = ak.stock_board_concept_cons_em(symbol=board_name)
            except Exception as exc:  # pragma: no cover - depends on network/api
                last_error = exc
                self._log(f"概念成分请求失败: 板块 = {board_name}, 错误 = {exc}")
                continue
            if constituents_df.empty:
                continue

            code_column = next(
                (column for column in ("代码", "股票代码", "证券代码") if column in constituents_df.columns),
                None,
            )
            if code_column is None:
                continue

            codes = constituents_df[code_column].dropna().astype(str).map(self.normalize_symbol)
            matched_symbols = set(codes).intersection(concept_map.keys())
            for matched_symbol in matched_symbols:
                concept_map[matched_symbol].append(board_name)
                self._log(f"概念命中: {matched_symbol} <- {board_name}")

            if all(concept_map[symbol] for symbol in concept_map):
                break

        if last_error is not None and all(not values for values in concept_map.values()):
            raise DataFetchError(f"获取概念板块成分失败: {last_error}") from last_error

        for symbol, concepts in concept_map.items():
            self._concept_cache[symbol] = "、".join(dict.fromkeys(concepts)) if concepts else None

        for symbol in normalized_symbols:
            self._log(f"概念汇总完成: {symbol}, 值 = {self._concept_cache.get(symbol)}")
        return {symbol: self._concept_cache.get(symbol) for symbol in normalized_symbols}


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


class DetailWindow(tk.Toplevel):
    def __init__(self, master: tk.Misc, stock: StockCandidate, details: pd.DataFrame) -> None:
        super().__init__(master=master)
        self.title(f"{stock.name}({stock.symbol}) 详情")
        self.geometry("560x480")

        title_label = ttk.Label(
            self,
            text=f"{stock.name} ({stock.symbol})",
            font=("Microsoft YaHei UI", 14, "bold"),
        )
        title_label.pack(anchor="w", padx=16, pady=(16, 8))

        columns = ("指标", "数值")
        container = ttk.Frame(self)
        container.pack(fill="both", expand=True, padx=16, pady=(0, 16))

        tree = ttk.Treeview(container, columns=columns, show="headings", height=18)
        tree.heading("指标", text="指标")
        tree.heading("数值", text="数值")
        tree.column("指标", width=180, anchor="center")
        tree.column("数值", width=320, anchor="w")

        scrollbar = ttk.Scrollbar(container, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        normalized = details.copy()
        if {"item", "value"}.issubset(set(normalized.columns)):
            normalized = normalized[["item", "value"]].rename(columns={"item": "指标", "value": "数值"})
        elif normalized.shape[1] >= 2:
            normalized = normalized.iloc[:, :2].copy()
            normalized.columns = ["指标", "数值"]
        else:
            normalized = pd.DataFrame(
                [["原始数据", normalized.to_string(index=False)]],
                columns=["指标", "数值"],
            )

        for _, row in normalized.iterrows():
            tree.insert("", "end", values=(str(row["指标"]), str(row["数值"])))


class StockScannerApp:
    def __init__(self) -> None:
        self.data_service = StockDataService()
        self.analyzer = LimitUpAnalyzer(self.data_service)
        self.current_results: list[StockCandidate] = []
        self.detail_windows: list[DetailWindow] = []
        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.scan_in_progress = False
        self.cancel_requested = threading.Event()
        self.sort_column: str | None = None
        self.sort_descending = False
        self._build_ui()

    def _build_ui(self) -> None:
        self.root = tk.Tk()
        self.root.title("招财进宝")
        self.root.geometry("1180x720")
        self.root.minsize(980, 600)

        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("Status.TLabel", foreground="#475569")

        toolbar = ttk.Frame(self.root, padding=(16, 16, 16, 8))
        toolbar.pack(fill="x")

        ttk.Label(toolbar, text="查询模式", style="Header.TLabel").pack(side="left")

        self.mode_var = tk.StringVar(value="连板")
        self.mode_combo = ttk.Combobox(
            toolbar,
            textvariable=self.mode_var,
            values=["连板", "未封板"],
            width=8,
            state="readonly",
        )
        self.mode_combo.pack(side="left", padx=(12, 16))

        ttk.Label(toolbar, text="连续涨停天数", style="Header.TLabel").pack(side="left")

        self.days_var = tk.StringVar(value="2")
        self.days_combo = ttk.Combobox(
            toolbar,
            textvariable=self.days_var,
            values=[str(day) for day in range(1, 8)],
            width=8,
            state="readonly",
        )
        self.days_combo.pack(side="left", padx=(12, 12))

        self.scan_button = ttk.Button(toolbar, text="刷新", command=self.start_scan)
        self.scan_button.pack(side="left")

        self.cancel_button = ttk.Button(toolbar, text="停止刷新", command=self.cancel_scan, state="disabled")
        self.cancel_button.pack(side="left", padx=(8, 0))

        self.purchase_button = ttk.Button(toolbar, text="购买系数", command=self.refresh_purchase_coefficient)
        self.purchase_button.pack(side="left", padx=(8, 0))

        self.export_button = ttk.Button(toolbar, text="导出Excel", command=self.export_results)
        self.export_button.pack(side="left", padx=(8, 0))

        self.import_button = ttk.Button(toolbar, text="导入Excel", command=self.import_results)
        self.import_button.pack(side="left", padx=(8, 0))

        self.progress_var = tk.IntVar(value=0)
        self.progress_bar = ttk.Progressbar(
            toolbar,
            orient="horizontal",
            length=220,
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
        )
        self.progress_bar.pack(side="left", padx=(12, 0))

        self.status_var = tk.StringVar(value="选择连板天数后开始筛选。")
        status_label = ttk.Label(toolbar, textvariable=self.status_var, style="Status.TLabel")
        status_label.pack(side="left", padx=(16, 0))

        table_frame = ttk.Frame(self.root, padding=(16, 8, 16, 16))
        table_frame.pack(fill="both", expand=True)

        columns = ("序号", "代码", "名称", "形态", "购买系数", "竞买涨跌幅(%)", "竞买数量(手)", "涨停买单数(手)", "现价", "涨幅(%)", "连板天数", "换手率(%)", "90天换手率(%)", "委比(%)", "持仓类型", "量比")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings")
        for column in columns:
            self.tree.heading(column, text=column, command=lambda current=column: self.sort_table(current))
            anchor = "center"
            width = 70 if column == "序号" else 120
            if column == "名称":
                width = 180
            elif column == "购买系数":
                width = 100
            elif column == "竞买涨跌幅(%)":
                width = 120
            elif column == "竞买数量(手)":
                width = 120
            elif column == "涨停买单数(手)":
                width = 130
            elif column == "持仓类型":
                width = 220
            self.tree.column(column, width=width, anchor=anchor)

        y_scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        x_scrollbar = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scrollbar.set, xscrollcommand=x_scrollbar.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scrollbar.grid(row=0, column=1, sticky="ns")
        x_scrollbar.grid(row=1, column=0, sticky="ew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)

        self.tree.bind("<<TreeviewSelect>>", self.on_row_selected)
        self.tree.bind("<Double-1>", self.open_selected_stock_detail)

        log_frame = ttk.LabelFrame(self.root, text="请求日志", padding=(12, 8))
        log_frame.pack(fill="both", expand=False, padx=16, pady=(0, 16))
        self.log_text = tk.Text(log_frame, height=10, wrap="word", state="disabled")
        log_scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scrollbar.pack(side="right", fill="y")
        self.root.after(100, self.process_ui_queue)

    def start_scan(self) -> None:
        if self.scan_in_progress:
            return
        min_streak_days = int(self.days_var.get())
        mode = self.get_query_mode()
        self.cancel_requested.clear()
        self.scan_in_progress = True
        self.scan_button.config(state="disabled")
        self.purchase_button.config(state="disabled")
        self.export_button.config(state="disabled")
        self.import_button.config(state="disabled")
        self.cancel_button.config(state="normal")
        self.progress_var.set(0)
        self.status_var.set(f"正在筛选 {self.mode_var.get()} {min_streak_days} 天，请稍候...")
        self.clear_table()
        self.clear_logs()
        self.sort_column = None
        self.sort_descending = False
        self.append_log(f"开始筛选: 模式 = {self.mode_var.get()}, 天数 = {min_streak_days}")

        worker = threading.Thread(
            target=self._scan_in_background,
            args=(min_streak_days, mode),
            daemon=True,
        )
        worker.start()

    def cancel_scan(self) -> None:
        if not self.scan_in_progress:
            return
        self.cancel_requested.set()
        self.cancel_button.config(state="disabled")
        self.status_var.set("正在中断刷新，请稍候...")
        self.append_log("已请求中断刷新")

    def refresh_purchase_coefficient(self) -> None:
        if self.scan_in_progress:
            return
        if not self.current_results:
            messagebox.showinfo("购买系数", "当前没有可计算购买系数的股票列表。")
            return

        self.cancel_requested.clear()
        self.scan_in_progress = True
        self.scan_button.config(state="disabled")
        self.purchase_button.config(state="disabled")
        self.export_button.config(state="disabled")
        self.import_button.config(state="disabled")
        self.cancel_button.config(state="normal")
        self.progress_var.set(0)
        self.status_var.set("正在更新竞买数据并计算购买系数，请稍候...")
        self.append_log(f"开始计算购买系数，共 {len(self.current_results)} 只股票")

        worker = threading.Thread(
            target=self._purchase_metrics_in_background,
            daemon=True,
        )
        worker.start()

    def import_results(self) -> None:
        if self.scan_in_progress:
            return

        file_path = filedialog.askopenfilename(
            title="导入股票列表",
            filetypes=[("Excel 文件", "*.xlsx *.xls")],
        )
        if not file_path:
            return

        try:
            frame = pd.read_excel(file_path)
        except Exception as exc:
            self.append_log(f"导入Excel失败: {exc}")
            messagebox.showerror("导入Excel失败", str(exc))
            return

        if frame.empty:
            messagebox.showinfo("导入Excel", "所选 Excel 文件没有可导入的数据。")
            return

        def optional_float(row: pd.Series, column: str) -> float | None:
            return self.data_service._to_float(row[column]) if column in row.index else None

        def optional_text(row: pd.Series, column: str, default: str = "") -> str:
            if column not in row.index or pd.isna(row[column]):
                return default
            return str(row[column]).strip()

        imported_results: list[StockCandidate] = []
        try:
            for _, row in frame.iterrows():
                symbol = self.data_service.normalize_symbol(row["代码"])
                name = optional_text(row, "名称")
                pattern_label = optional_text(row, "形态", "--")
                latest_price = optional_float(row, "现价")
                change_percent = optional_float(row, "涨幅(%)")
                streak_days_value = optional_float(row, "连板天数")
                imported_results.append(
                    StockCandidate(
                        symbol=symbol,
                        name=name,
                        latest_price=0.0 if latest_price is None else latest_price,
                        change_percent=0.0 if change_percent is None else change_percent,
                        streak_days=0 if streak_days_value is None else int(streak_days_value),
                        turnover_rate=optional_float(row, "换手率(%)"),
                        volume_ratio=optional_float(row, "量比"),
                        sector_name=None,
                        board_name=optional_text(row, "板块", ""),
                        pattern_label=pattern_label,
                        turnover_rate_90d=optional_float(row, "90天换手率(%)"),
                        holding_types=optional_text(row, "持仓类型", "--"),
                        commission_ratio=optional_float(row, "委比(%)"),
                        purchase_coefficient=optional_float(row, "购买系数"),
                        auction_change_percent=optional_float(row, "竞买涨跌幅(%)"),
                        auction_volume=optional_float(row, "竞买数量(手)"),
                        limit_up_buy_orders=optional_float(row, "涨停买单数(手)"),
                    )
                )
        except KeyError as exc:
            messagebox.showerror("导入Excel失败", f"缺少必要列: {exc}")
            return

        self.clear_table()
        self.current_results = imported_results
        self.sort_column = None
        self.sort_descending = False
        self._render_table()
        self.clear_logs()
        self.append_log(f"导入Excel成功: {file_path}")
        self.status_var.set(f"已导入 {len(imported_results)} 条股票记录")

    def export_results(self) -> None:
        if not self.current_results:
            messagebox.showinfo("导出Excel", "当前没有可导出的股票列表。")
            return

        default_name = f"stock_list_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        file_path = filedialog.asksaveasfilename(
            title="导出股票列表",
            defaultextension=".xlsx",
            initialfile=default_name,
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not file_path:
            return

        frame = pd.DataFrame(
            [
                {
                    "代码": stock.symbol,
                    "名称": stock.name,
                    "形态": stock.pattern_label,
                    "购买系数": stock.purchase_coefficient,
                    "现价": stock.latest_price,
                    "涨幅(%)": stock.change_percent,
                    "连板天数": stock.streak_days,
                    "换手率(%)": stock.turnover_rate,
                    "竞买涨跌幅(%)": stock.auction_change_percent,
                    "竞买数量(手)": stock.auction_volume,
                    "90天换手率(%)": stock.turnover_rate_90d,
                    "涨停买单数(手)": stock.limit_up_buy_orders,
                    "委比(%)": stock.commission_ratio,
                    "持仓类型": stock.holding_types or "--",
                    "量比": stock.volume_ratio,
                    "板块": stock.board_name,
                }
                for stock in self.current_results
            ]
        )

        try:
            frame.to_excel(file_path, index=False)
        except Exception as exc:
            self.append_log(f"导出Excel失败: {exc}")
            messagebox.showerror("导出Excel失败", str(exc))
            return

        self.append_log(f"导出Excel成功: {file_path}")
        self.status_var.set(f"已导出到 {os.path.basename(file_path)}")

    def _scan_in_background(self, min_streak_days: int, mode: str) -> None:
        try:
            results = self.analyzer.scan_candidates(
                min_streak_days,
                mode,
                self._emit_progress,
                self.cancel_requested.is_set,
            )
        except Exception as exc:
            self.ui_queue.put(("scan_error", str(exc)))
            return
        if self.cancel_requested.is_set():
            self.ui_queue.put(("scan_cancelled", None))
            return
        self.ui_queue.put(("scan_success", results))
        self.enrich_results_with_metrics(results)
        if self.cancel_requested.is_set():
            self.ui_queue.put(("scan_cancelled", None))
            return
        self.ui_queue.put(("metrics_complete", None))

    def _purchase_metrics_in_background(self) -> None:
        try:
            self.enrich_results_with_purchase_metrics(self.current_results)
        except Exception as exc:
            self.ui_queue.put(("scan_error", str(exc)))
            return
        if self.cancel_requested.is_set():
            self.ui_queue.put(("scan_cancelled", None))
            return
        self.ui_queue.put(("purchase_complete", None))

    def enrich_results_with_metrics(self, results: list[StockCandidate]) -> None:
        total = len(results)
        self.data_service._log(f"开始补全扩展指标: 股票数 = {total}")

        for index, stock in enumerate(results, start=1):
            if self.cancel_requested.is_set():
                self.data_service._log("扩展指标补全已中断")
                break
            try:
                volume_ratio = self.data_service.get_volume_ratio(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"量比补全失败: {stock.symbol}, 错误 = {exc}")
                volume_ratio = stock.volume_ratio

            try:
                turnover_rate_90d = self.data_service.get_turnover_rate_90d(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"90天换手率补全失败: {stock.symbol}, 错误 = {exc}")
                turnover_rate_90d = stock.turnover_rate_90d

            auction_change_percent = stock.auction_change_percent
            auction_volume = stock.auction_volume

            try:
                limit_up_buy_orders = self.data_service.get_limit_up_buy_orders(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"涨停买单数补全失败: {stock.symbol}, 错误 = {exc}")
                limit_up_buy_orders = stock.limit_up_buy_orders

            try:
                commission_ratio = self.data_service.get_commission_ratio(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"委比补全失败: {stock.symbol}, 错误 = {exc}")
                commission_ratio = stock.commission_ratio

            try:
                holding_types = self.data_service.get_holding_types(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"持仓类型补全失败: {stock.symbol}, 错误 = {exc}")
                holding_types = stock.holding_types

            updated_stock = StockCandidate(
                symbol=stock.symbol,
                name=stock.name,
                latest_price=stock.latest_price,
                change_percent=stock.change_percent,
                streak_days=stock.streak_days,
                turnover_rate=stock.turnover_rate,
                turnover_rate_90d=turnover_rate_90d,
                auction_change_percent=auction_change_percent,
                auction_volume=auction_volume,
                limit_up_buy_orders=limit_up_buy_orders,
                commission_ratio=commission_ratio,
                purchase_coefficient=stock.purchase_coefficient,
                holding_types=holding_types,
                volume_ratio=volume_ratio,
                sector_name=stock.sector_name,
                board_name=stock.board_name,
                pattern_label=stock.pattern_label,
            )
            self.ui_queue.put(("metrics_update", (index - 1, updated_stock)))
            self.ui_queue.put(("progress", (index, max(total, 1), stock.symbol, f"补充指标 {stock.name}")))

        self.data_service._log("扩展指标补全结束")

    def enrich_results_with_purchase_metrics(self, results: list[StockCandidate]) -> None:
        total = len(results)
        self.data_service._log(f"开始补全购买系数指标: 股票数 = {total}")

        for index, stock in enumerate(results, start=1):
            if self.cancel_requested.is_set():
                self.data_service._log("购买系数补全已中断")
                break

            try:
                auction_change_percent = self.data_service.get_auction_change_percent(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"竞买涨跌幅补全失败: {stock.symbol}, 错误 = {exc}")
                auction_change_percent = stock.auction_change_percent

            try:
                auction_volume = self.data_service.get_auction_volume(stock.symbol)
            except DataFetchError as exc:
                self.analyzer.last_scan_warnings.append(str(exc))
                self.data_service._log(f"竞买数量补全失败: {stock.symbol}, 错误 = {exc}")
                auction_volume = stock.auction_volume

            limit_up_buy_orders = stock.limit_up_buy_orders

            purchase_coefficient = None
            if (
                auction_volume is not None
                and limit_up_buy_orders is not None
                and limit_up_buy_orders > 0
            ):
                purchase_coefficient = auction_volume / limit_up_buy_orders

            updated_stock = StockCandidate(
                symbol=stock.symbol,
                name=stock.name,
                latest_price=stock.latest_price,
                change_percent=stock.change_percent,
                streak_days=stock.streak_days,
                turnover_rate=stock.turnover_rate,
                turnover_rate_90d=stock.turnover_rate_90d,
                holding_types=stock.holding_types,
                commission_ratio=stock.commission_ratio,
                purchase_coefficient=purchase_coefficient,
                auction_change_percent=auction_change_percent,
                auction_volume=auction_volume,
                limit_up_buy_orders=limit_up_buy_orders,
                volume_ratio=stock.volume_ratio,
                sector_name=stock.sector_name,
                board_name=stock.board_name,
                pattern_label=stock.pattern_label,
            )
            self.ui_queue.put(("metrics_update", (index - 1, updated_stock)))
            self.ui_queue.put(("progress", (index, max(total, 1), stock.symbol, f"计算购买系数 {stock.name}")))

        self.data_service._log("购买系数补全结束")

    def _emit_progress(self, current: int, total: int, symbol: str, name: str) -> None:
        self.ui_queue.put(("progress", (current, total, symbol, name)))

    def _stock_values(self, index: int, stock: StockCandidate) -> tuple[str, ...]:
        return (
            str(index + 1),
            stock.symbol,
            stock.name,
            stock.pattern_label,
            "--" if stock.purchase_coefficient is None else f"{stock.purchase_coefficient:.2f}",
            "--" if stock.auction_change_percent is None else f"{stock.auction_change_percent:.2f}",
            "--" if stock.auction_volume is None else f"{stock.auction_volume:.0f}",
            "--" if stock.limit_up_buy_orders is None else f"{stock.limit_up_buy_orders:.0f}",
            f"{stock.latest_price:.2f}",
            f"{stock.change_percent:.2f}",
            str(stock.streak_days),
            "--" if stock.turnover_rate is None else f"{stock.turnover_rate:.2f}",
            "--" if stock.turnover_rate_90d is None else f"{stock.turnover_rate_90d:.2f}",
            "--" if stock.commission_ratio is None else f"{stock.commission_ratio:.2f}",
            stock.holding_types or "--",
            "--" if stock.volume_ratio is None else f"{stock.volume_ratio:.2f}",
        )

    def _render_table(self) -> None:
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        for index, stock in enumerate(self.current_results):
            self.tree.insert("", "end", iid=str(index), values=self._stock_values(index, stock))

    def _sort_key(self, column: str, stock: StockCandidate) -> tuple[int, Any]:
        text_fields = {
            "代码": stock.symbol,
            "名称": stock.name,
            "形态": stock.pattern_label,
            "持仓类型": stock.holding_types or "",
        }
        numeric_fields = {
            "购买系数": stock.purchase_coefficient,
            "竞买涨跌幅(%)": stock.auction_change_percent,
            "竞买数量(手)": stock.auction_volume,
            "涨停买单数(手)": stock.limit_up_buy_orders,
            "现价": stock.latest_price,
            "涨幅(%)": stock.change_percent,
            "连板天数": float(stock.streak_days),
            "换手率(%)": stock.turnover_rate,
            "90天换手率(%)": stock.turnover_rate_90d,
            "委比(%)": stock.commission_ratio,
            "量比": stock.volume_ratio,
        }
        if column in text_fields:
            value = text_fields[column]
            return (1, "") if value is None else (0, str(value))
        if column in numeric_fields:
            value = numeric_fields[column]
            return (1, 0.0) if value is None else (0, float(value))
        return (0, stock.symbol)

    def _apply_sort(self) -> None:
        if not self.current_results or self.sort_column is None:
            return
        if self.sort_column == "序号":
            if self.sort_descending:
                self.current_results.reverse()
            return
        self.current_results.sort(
            key=lambda stock: self._sort_key(self.sort_column, stock),
            reverse=self.sort_descending,
        )

    def sort_table(self, column: str) -> None:
        if not self.current_results:
            return
        if self.sort_column == column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = True
        self._apply_sort()
        self._render_table()

    def update_progress(self, current: int, total: int, symbol: str, name: str) -> None:
        if total <= 0:
            self.progress_var.set(0)
            return
        progress = int(current * 100 / total)
        self.progress_var.set(progress)
        self.status_var.set(f"正在扫描 {current}/{total}: {name}({symbol})")

    def on_scan_success(self, results: list[StockCandidate]) -> None:
        self.current_results = results
        self.sort_column = None
        self.sort_descending = False
        self._render_table()

        self.append_service_logs()
        self.append_log(f"筛选结果: 命中 {len(results)} 只股票")
        warning_count = len(self.analyzer.last_scan_warnings)
        if warning_count:
            for warning in self.analyzer.last_scan_warnings[:20]:
                self.append_log(f"已跳过: {warning}")
            self.status_var.set(
                f"筛选完成，共找到 {len(results)} 只股票，已跳过 {warning_count} 只请求失败的股票。双击行可查看详情。"
            )
        else:
            self.status_var.set(f"筛选完成，共找到 {len(results)} 只股票。双击行可查看详情。")

    def on_worker_error(self, message: str) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        self.progress_var.set(0)
        self.status_var.set("执行失败，请检查网络或稍后重试。")
        self.append_service_logs()
        self.append_log(f"执行失败: {message}")
        messagebox.showerror("执行失败", message)

    def on_scan_cancelled(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        self.append_service_logs()
        self.append_log("刷新已中断")
        self.status_var.set("刷新已中断")

    def on_metrics_complete(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if not self.cancel_requested.is_set():
            self.progress_var.set(100)
        self.append_service_logs()

    def on_purchase_complete(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if not self.cancel_requested.is_set():
            self.progress_var.set(100)
        self.append_service_logs()
        self.append_log("购买系数计算完成")
        self.status_var.set("购买系数计算完成。")

    def clear_table(self) -> None:
        self.current_results = []
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)

    def on_row_selected(self, _: Any) -> None:
        selected_index = self.get_selected_index()
        if selected_index is None:
            return

        stock = self.current_results[selected_index]
        self.status_var.set(
            f"已选择 {stock.name}({stock.symbol})，双击查看成交量、换手率、市盈率等详情。"
        )

    def open_selected_stock_detail(self, _: Any) -> None:
        if self.scan_in_progress:
            return
        selected_index = self.get_selected_index()
        if selected_index is None:
            return

        stock = self.current_results[selected_index]
        self.status_var.set(f"正在获取 {stock.name}({stock.symbol}) 详情...")
        self.append_log(f"开始获取详情: {stock.name}({stock.symbol})")
        worker = threading.Thread(
            target=self._detail_in_background,
            args=(stock,),
            daemon=True,
        )
        worker.start()

    def _detail_in_background(self, stock: StockCandidate) -> None:
        try:
            details = self.data_service.get_stock_detail(stock.symbol)
        except Exception as exc:
            self.ui_queue.put(("detail_error", str(exc)))
            return
        self.ui_queue.put(("detail_success", (stock, details)))

    def show_detail_window(self, stock: StockCandidate, details: pd.DataFrame) -> None:
        window = DetailWindow(self.root, stock, details)
        self.detail_windows.append(window)
        self.append_service_logs()
        self.append_log(f"详情打开成功: {stock.name}({stock.symbol})")
        self.status_var.set(f"{stock.name}({stock.symbol}) 详情已打开。")

    def get_selected_index(self) -> int | None:
        selected = self.tree.selection()
        if not selected:
            return None
        return int(selected[0])

    def _find_stock_index(self, symbol: str) -> int | None:
        for index, stock in enumerate(self.current_results):
            if stock.symbol == symbol:
                return index
        return None

    def get_query_mode(self) -> str:
        return "open_board" if self.mode_var.get() == "未封板" else "limit_up"

    def run(self) -> None:
        self.root.mainloop()

    def process_ui_queue(self) -> None:
        try:
            while True:
                event_type, payload = self.ui_queue.get_nowait()
                if event_type == "progress":
                    current, total, symbol, name = payload
                    self.update_progress(current, total, symbol, name)
                elif event_type == "scan_success":
                    self.on_scan_success(payload)
                elif event_type == "scan_error":
                    self.on_worker_error(payload)
                elif event_type == "detail_success":
                    stock, details = payload
                    self.show_detail_window(stock, details)
                elif event_type == "detail_error":
                    self.on_worker_error(payload)
                elif event_type == "metrics_update":
                    row_index, stock = payload
                    self.apply_metrics_update(row_index, stock)
                elif event_type == "metrics_complete":
                    self.on_metrics_complete()
                elif event_type == "purchase_complete":
                    self.on_purchase_complete()
                elif event_type == "scan_cancelled":
                    self.on_scan_cancelled()
        except queue.Empty:
            pass
        self.root.after(100, self.process_ui_queue)

    def append_log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def append_service_logs(self) -> None:
        for message in self.data_service.last_request_logs:
            self.append_log(message)
        self.data_service.last_request_logs = []

    def clear_logs(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def apply_metrics_update(self, row_index: int, stock: StockCandidate) -> None:
        current_index = self._find_stock_index(stock.symbol)
        if current_index is None:
            return
        self.current_results[current_index] = stock
        if self.sort_column is not None:
            self._apply_sort()
            self._render_table()
            return
        item_id = str(current_index)
        if item_id in self.tree.get_children():
            self.tree.set(item_id, "购买系数", "--" if stock.purchase_coefficient is None else f"{stock.purchase_coefficient:.2f}")
            self.tree.set(item_id, "竞买涨跌幅(%)", "--" if stock.auction_change_percent is None else f"{stock.auction_change_percent:.2f}")
            self.tree.set(item_id, "竞买数量(手)", "--" if stock.auction_volume is None else f"{stock.auction_volume:.0f}")
            self.tree.set(item_id, "90天换手率(%)", "--" if stock.turnover_rate_90d is None else f"{stock.turnover_rate_90d:.2f}")
            self.tree.set(item_id, "涨停买单数(手)", "--" if stock.limit_up_buy_orders is None else f"{stock.limit_up_buy_orders:.0f}")
            self.tree.set(item_id, "委比(%)", "--" if stock.commission_ratio is None else f"{stock.commission_ratio:.2f}")
            self.tree.set(item_id, "持仓类型", stock.holding_types or "--")
            self.tree.set(item_id, "量比", "--" if stock.volume_ratio is None else f"{stock.volume_ratio:.2f}")


def main() -> int:
    try:
        configure_akshare_network()
        app = StockScannerApp()
        app.run()
        return 0
    except Exception:
        traceback.print_exc()
        messagebox.showerror("程序启动失败", "程序初始化失败，请检查环境与依赖。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
