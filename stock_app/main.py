from __future__ import annotations

import traceback
from tkinter import messagebox

from stock_app.ui.main_window import StockScannerApp
from stock_app.utils.runtime import configure_akshare_network


def main() -> int:
    try:
        configure_akshare_network()
        app = StockScannerApp()
        app.run()
        return 0
    except Exception:
        traceback.print_exc()
        messagebox.showerror("??????", "?????????????????")
        return 1
