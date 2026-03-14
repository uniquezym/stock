from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import pandas as pd

from stock_app.models import StockCandidate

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


