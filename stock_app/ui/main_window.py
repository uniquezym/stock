from __future__ import annotations

import queue
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime
from time import perf_counter
from typing import Any

import pandas as pd
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from stock_app.exceptions import DataFetchError
from stock_app.models import StockCandidate
from stock_app.services.data_service import StockDataService
from stock_app.services.scanner_service import LimitUpAnalyzer
from stock_app.ui.detail_window import DetailWindow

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
        self.current_operation_name: str | None = None
        self.current_operation_started_at: float | None = None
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

        self.scan_button = ttk.Button(toolbar, text="查询", command=self.start_scan)
        self.scan_button.pack(side="left")

        self.refresh_button = ttk.Button(toolbar, text="刷新", command=self.refresh_current_results)
        self.refresh_button.pack(side="left", padx=(8, 0))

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
        self.current_operation_name = "查询"
        self.current_operation_started_at = perf_counter()
        self.cancel_requested.clear()
        self.scan_in_progress = True
        self.scan_button.config(state="disabled")
        self.refresh_button.config(state="disabled")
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

        self.current_operation_name = "购买系数计算"
        self.current_operation_started_at = perf_counter()
        self.cancel_requested.clear()
        self.scan_in_progress = True
        self.scan_button.config(state="disabled")
        self.refresh_button.config(state="disabled")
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

    def refresh_current_results(self) -> None:
        if self.scan_in_progress:
            return
        if not self.current_results:
            messagebox.showinfo("刷新", "当前没有可刷新的股票列表。")
            return

        self.current_operation_name = "当前列表刷新"
        self.current_operation_started_at = perf_counter()
        self.cancel_requested.clear()
        self.scan_in_progress = True
        self.scan_button.config(state="disabled")
        self.refresh_button.config(state="disabled")
        self.purchase_button.config(state="disabled")
        self.export_button.config(state="disabled")
        self.import_button.config(state="disabled")
        self.cancel_button.config(state="normal")
        self.progress_var.set(0)
        self.status_var.set("正在刷新当前列表数据，请稍候...")
        self.append_log(f"开始刷新当前列表，共 {len(self.current_results)} 只股票")

        worker = threading.Thread(
            target=self._refresh_current_results_in_background,
            daemon=True,
        )
        worker.start()

    def import_results(self) -> None:
        if self.scan_in_progress:
            return

        operation_started_at = perf_counter()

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
        self._report_elapsed("导入Excel", operation_started_at)

    def export_results(self) -> None:
        if not self.current_results:
            messagebox.showinfo("导出Excel", "当前没有可导出的股票列表。")
            return

        operation_started_at = perf_counter()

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
        self._report_elapsed("导出Excel", operation_started_at)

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

    def _refresh_current_results_in_background(self) -> None:
        try:
            self.refresh_existing_results(self.current_results)
        except Exception as exc:
            self.ui_queue.put(("scan_error", str(exc)))
            return
        if self.cancel_requested.is_set():
            self.ui_queue.put(("scan_cancelled", None))
            return
        self.ui_queue.put(("refresh_complete", None))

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

    def refresh_existing_results(self, results: list[StockCandidate]) -> None:
        total = len(results)
        self.data_service._log(f"开始刷新当前列表: 股票数 = {total}")
        mode = self.get_query_mode()

        max_workers = min(8, max(1, total))
        completed = 0
        future_to_payload: dict[Any, tuple[int, StockCandidate]] = {}

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="refresh") as executor:
            for index, stock in enumerate(results):
                if self.cancel_requested.is_set():
                    self.data_service._log("当前列表刷新已中断")
                    break
                future = executor.submit(self._build_refreshed_stock, stock, mode)
                future_to_payload[future] = (index, stock)

            for future in as_completed(future_to_payload):
                index, stock = future_to_payload[future]
                if self.cancel_requested.is_set():
                    self.data_service._log("当前列表刷新已中断")
                    for pending_future in future_to_payload:
                        pending_future.cancel()
                    break

                try:
                    updated_stock = future.result()
                except DataFetchError as exc:
                    self.analyzer.last_scan_warnings.append(str(exc))
                    self.data_service._log(f"当前列表刷新失败: {stock.symbol}, 错误 = {exc}")
                    updated_stock = stock
                except Exception as exc:
                    self.analyzer.last_scan_warnings.append(f"处理 {stock.symbol} 时发生异常: {exc}")
                    self.data_service._log(f"当前列表刷新异常: {stock.symbol}, 错误 = {exc}")
                    updated_stock = stock

                completed += 1
                self.ui_queue.put(("metrics_update", (index, updated_stock)))
                self.ui_queue.put(("progress", (completed, max(total, 1), stock.symbol, f"刷新列表 {stock.name}")))

        self.data_service._log("当前列表刷新结束")

    def _build_refreshed_stock(self, stock: StockCandidate, mode: str) -> StockCandidate:
        realtime_metrics = self.data_service.get_realtime_metrics(stock.symbol)
        latest_price = float(realtime_metrics["latest_price"])
        change_percent = float(realtime_metrics["change_percent"])
        turnover_rate = realtime_metrics["turnover_rate"]
        volume_ratio = realtime_metrics["volume_ratio"]
        pattern_label = stock.pattern_label

        if mode == "open_board":
            streak_days = stock.streak_days
            if streak_days > 0:
                pattern_label = f"{streak_days}连板未封板"
        else:
            snapshot_row = pd.Series(
                {
                    "代码": stock.symbol,
                    "名称": stock.name,
                    "最新价": latest_price,
                    "涨跌幅": change_percent,
                    "换手率": turnover_rate,
                    "量比": volume_ratio,
                }
            )
            refreshed_candidate = self.analyzer.calculate_streak(snapshot_row, 1)
            streak_days = stock.streak_days if refreshed_candidate is None else refreshed_candidate.streak_days
            if refreshed_candidate is not None:
                pattern_label = refreshed_candidate.pattern_label

        try:
            turnover_rate_90d = self.data_service.get_turnover_rate_90d(stock.symbol)
        except DataFetchError as exc:
            self.analyzer.last_scan_warnings.append(str(exc))
            self.data_service._log(f"90天换手率刷新失败: {stock.symbol}, 错误 = {exc}")
            turnover_rate_90d = stock.turnover_rate_90d

        try:
            limit_up_buy_orders = self.data_service.get_limit_up_buy_orders(stock.symbol)
        except DataFetchError as exc:
            self.analyzer.last_scan_warnings.append(str(exc))
            self.data_service._log(f"涨停买单数刷新失败: {stock.symbol}, 错误 = {exc}")
            limit_up_buy_orders = stock.limit_up_buy_orders

        try:
            commission_ratio = self.data_service.get_commission_ratio(stock.symbol)
        except DataFetchError as exc:
            self.analyzer.last_scan_warnings.append(str(exc))
            self.data_service._log(f"委比刷新失败: {stock.symbol}, 错误 = {exc}")
            commission_ratio = stock.commission_ratio

        try:
            holding_types = self.data_service.get_holding_types(stock.symbol)
        except DataFetchError as exc:
            self.analyzer.last_scan_warnings.append(str(exc))
            self.data_service._log(f"持仓类型刷新失败: {stock.symbol}, 错误 = {exc}")
            holding_types = stock.holding_types

        return replace(
            stock,
            latest_price=latest_price,
            change_percent=change_percent,
            streak_days=streak_days,
            turnover_rate=turnover_rate,
            volume_ratio=volume_ratio,
            turnover_rate_90d=turnover_rate_90d,
            holding_types=holding_types,
            commission_ratio=commission_ratio,
            limit_up_buy_orders=limit_up_buy_orders,
            pattern_label=pattern_label,
        )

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

    @staticmethod
    def _format_elapsed(elapsed_seconds: float) -> str:
        return f"{elapsed_seconds:.2f} 秒"

    def _report_elapsed(self, operation_name: str, started_at: float | None, suffix: str = "执行完成") -> None:
        if started_at is None:
            return
        elapsed_seconds = perf_counter() - started_at
        message = f"{operation_name}{suffix}，总耗时: {self._format_elapsed(elapsed_seconds)}"
        print(message)
        self.append_log(message)

    def _finish_current_operation(self, suffix: str = "执行完成") -> None:
        if self.current_operation_name is None or self.current_operation_started_at is None:
            return
        self._report_elapsed(self.current_operation_name, self.current_operation_started_at, suffix)
        self.current_operation_name = None
        self.current_operation_started_at = None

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
        self.refresh_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        self.progress_var.set(0)
        self.status_var.set("执行失败，请检查网络或稍后重试。")
        self.append_service_logs()
        self.append_log(f"执行失败: {message}")
        self._finish_current_operation("执行失败")
        messagebox.showerror("执行失败", message)

    def on_scan_cancelled(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.refresh_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        self.append_service_logs()
        self.append_log("刷新已中断")
        self.status_var.set("刷新已中断")
        self._finish_current_operation("已中断")

    def on_metrics_complete(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.refresh_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if not self.cancel_requested.is_set():
            self.progress_var.set(100)
        self.append_service_logs()
        self._finish_current_operation()

    def on_purchase_complete(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.refresh_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if not self.cancel_requested.is_set():
            self.progress_var.set(100)
        self.append_service_logs()
        self.append_log("购买系数计算完成")
        self.status_var.set("购买系数计算完成。")
        self._finish_current_operation()

    def on_refresh_complete(self) -> None:
        self.scan_in_progress = False
        self.scan_button.config(state="normal")
        self.refresh_button.config(state="normal")
        self.purchase_button.config(state="normal")
        self.export_button.config(state="normal")
        self.import_button.config(state="normal")
        self.cancel_button.config(state="disabled")
        if not self.cancel_requested.is_set():
            self.progress_var.set(100)
        self.append_service_logs()
        self.append_log("当前列表刷新完成")
        self.status_var.set("当前列表刷新完成。")
        self._finish_current_operation()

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
                elif event_type == "refresh_complete":
                    self.on_refresh_complete()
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
            self.tree.set(item_id, "现价", f"{stock.latest_price:.2f}")
            self.tree.set(item_id, "涨幅(%)", f"{stock.change_percent:.2f}")
            self.tree.set(item_id, "连板天数", str(stock.streak_days))
            self.tree.set(item_id, "换手率(%)", "--" if stock.turnover_rate is None else f"{stock.turnover_rate:.2f}")
            self.tree.set(item_id, "90天换手率(%)", "--" if stock.turnover_rate_90d is None else f"{stock.turnover_rate_90d:.2f}")
            self.tree.set(item_id, "涨停买单数(手)", "--" if stock.limit_up_buy_orders is None else f"{stock.limit_up_buy_orders:.0f}")
            self.tree.set(item_id, "委比(%)", "--" if stock.commission_ratio is None else f"{stock.commission_ratio:.2f}")
            self.tree.set(item_id, "持仓类型", stock.holding_types or "--")
            self.tree.set(item_id, "量比", "--" if stock.volume_ratio is None else f"{stock.volume_ratio:.2f}")


