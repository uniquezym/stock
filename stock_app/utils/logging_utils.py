from __future__ import annotations

import logging
import os

from .runtime import get_runtime_dir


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
