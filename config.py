# config.py
"""Konfiguracja aplikacji"""
import os

from app_paths import app_dir
from settings_manager import SettingsManager


class Config:
    # Kolory
    COLOR_PRIMARY = "#375ea9"
    COLOR_ACCENT = "#4CAF50"
    COLOR_BG = "#f5f5f5"
    COLOR_WHITE = "#FFFFFF"
    COLOR_ERROR = "#f44336"

    # Okno
    WINDOW_WIDTH = 1000
    WINDOW_HEIGHT = 750
    WINDOW_TITLE = "Reconext Hi-Pot Tester"

    # RS232 — Chroma Hi-Pot
    DEFAULT_COM_PORT     = "COM6"
    DEFAULT_BAUDRATE     = 9600
    DEFAULT_PARITY       = "NONE"
    DEFAULT_FLOW_CONTROL = "NONE"

    # Interlock — Arduino
    INTERLOCK_PORT     = "COM5"
    INTERLOCK_BAUDRATE = 9600
    INTERLOCK_ENABLED  = True

    # Inne
    AUTO_SAVE_RESULTS = True
    TEST_TIMEOUT      = 300      # [s] twardy limit czasu jednego testu
    LOG_DIR           = "logs"
    # Ile dni wstecz szukać SN w dzienniku wyników, żeby zapytać o retest.
    DUPLICATE_LOOKBACK_DAYS = 7

    def __init__(self):
        SettingsManager().load_config(self)

        # Ścieżka względna ("logs") musi być liczona od katalogu aplikacji,
        # a nie od katalogu roboczego procesu.
        self.LOG_DIR = self.resolve_log_dir()

    def resolve_log_dir(self) -> str:
        path = (self.LOG_DIR or "logs").strip()
        if not os.path.isabs(path) and not path.startswith("\\\\"):
            path = os.path.join(app_dir(), path)
        return path
