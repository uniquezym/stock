from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

import akshare as ak
import pandas as pd

from stock_app.exceptions import DataFetchError
from stock_app.utils.logging_utils import LOGGER
from stock_app.utils.runtime import configure_akshare_network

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

    def get_market_snapshot(self) -> pd.DataFrame:
        self.last_request_logs = []
        fetch_errors: list[str] = []

        sources: list[tuple[str, Callable[[], pd.DataFrame]]] = [
            ("东方财富 stock_zh_a_spot_em", ak.stock_zh_a_spot_em),
            ("新浪源 stock_zh_a_spot", ak.stock_zh_a_spot),
        ]
        frame: pd.DataFrame | None = None
        for source_name, fetcher in sources:
            try:
                self._log(f"开始请求全市场实时行情: {source_name}")
                frame = fetcher()
                self._log(f"全市场实时行情请求成功: {source_name}, 共 {len(frame)} 条")
                if not frame.empty:
                    break
            except Exception as exc:  # pragma: no cover - depends on network/api
                fetch_errors.append(f"{source_name} 失败: {exc}")
                self._log(f"全市场实时行情请求失败: {source_name}, 错误: {exc}")
                frame = None

        if frame is None or frame.empty:
            raise DataFetchError("获取全市场实时行情失败: " + " | ".join(fetch_errors))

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
        self._log(
            f"全市场实时行情清洗完成: 有效记录 {len(output.dropna(subset=['代码', '名称', '最新价', '涨跌幅']))} 条"
        )
        return output.dropna(subset=["代码", "名称", "最新价", "涨跌幅"])

    def get_realtime_metrics(self, symbol: str) -> dict[str, float | None]:
        self._log(f"开始获取实时指标: {symbol}")
        frame = self.get_stock_bid_ask(symbol)
        if not {"item", "value"}.issubset(frame.columns):
            raise DataFetchError(f"获取 {symbol} 实时指标失败: 盘口数据字段缺失")

        item_value_map = {
            str(item): value for item, value in zip(frame["item"].astype(str), frame["value"])
        }
        latest_price = self._to_float(item_value_map.get("最新"))
        if latest_price is None:
            latest_price = self._to_float(item_value_map.get("最新价"))
        change_percent = self._to_float(item_value_map.get("涨跌幅"))
        turnover_rate = self._to_float(item_value_map.get("换手率"))
        if turnover_rate is None:
            turnover_rate = self._to_float(item_value_map.get("换手"))
        volume_ratio = self._to_float(item_value_map.get("量比"))
        prev_close = self._to_float(item_value_map.get("昨收"))

        if change_percent is None and latest_price is not None and prev_close is not None and prev_close > 0:
            change_percent = (latest_price - prev_close) * 100 / prev_close

        if turnover_rate is None:
            turnover_rate = self.get_turnover_rate(symbol)

        if latest_price is None or change_percent is None:
            raise DataFetchError(
                f"获取 {symbol} 实时指标失败: 最新价 = {latest_price}, 涨跌幅 = {change_percent}"
            )

        self._log(
            f"实时指标获取完成: {symbol}, 最新价 = {latest_price}, 涨跌幅 = {change_percent}, 换手率 = {turnover_rate}, 量比 = {volume_ratio}"
        )
        return {
            "latest_price": latest_price,
            "change_percent": change_percent,
            "turnover_rate": turnover_rate,
            "volume_ratio": volume_ratio,
        }

    def get_turnover_rate(self, symbol: str) -> float | None:
        self._log(f"开始获取换手率: {symbol}")
        try:
            detail_frame = self.get_stock_detail(symbol)
        except DataFetchError:
            raise
        except Exception as exc:  # pragma: no cover - depends on network/api
            raise DataFetchError(f"获取 {symbol} 换手率失败: {exc}") from exc

        if not {"item", "value"}.issubset(detail_frame.columns):
            self._log(f"换手率字段缺失: {symbol}, 列 = {detail_frame.columns.tolist()}")
            return None

        matched = detail_frame.loc[
            detail_frame["item"].astype(str).isin({"换手率", "换手率%"})
            | detail_frame["item"].astype(str).str.contains("换手", na=False),
            "value",
        ]
        if matched.empty:
            self._log(f"换手率为空: {symbol}")
            return None

        raw_value = str(matched.iloc[0]).replace("%", "").strip()
        value = self._to_float(raw_value)
        self._log(f"换手率获取完成: {symbol}, 值 = {value}")
        return value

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


