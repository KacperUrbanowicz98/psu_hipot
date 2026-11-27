# main.py
"""
Reconext Hi-Pot Tester
Główny plik aplikacji
"""
import os
import sys
import threading
import tkinter as tk
import traceback
from datetime import datetime

from app_paths import data_path


def _log_crash(exc_type, exc_value, exc_tb):
    """
    Zapisuje nieobsłużony wyjątek do pliku obok aplikacji.
    W wersji EXE (--windowed) nie ma konsoli — bez tego każdy błąd kończył
    się cichym zniknięciem okna i operator nie miał czego zgłosić.
    """
    text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    print(text, file=sys.stderr)
    try:
        with open(data_path("hipot_errors.log"), "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text}")
    except Exception:
        pass
    try:
        from tkinter import messagebox
        messagebox.showerror(
            "Błąd aplikacji",
            f"Wystąpił nieoczekiwany błąd:\n\n{exc_value}\n\n"
            f"Szczegóły zapisano w pliku hipot_errors.log")
    except Exception:
        pass


class _DebugLog:
    """
    Zapis komunikatów diagnostycznych (print) do hipot_debug.log obok
    aplikacji. W wersji EXE (--windowed) nie ma konsoli — bez tego cała
    diagnostyka RS232 ([HIPOT], [TEST], ...) przepadała.
    Plik rotowany: po MAX_BYTES poprzedni zostaje jako hipot_debug.log.1.
    """
    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, path, original=None):
        self.path = path
        self.original = original
        self._lock = threading.Lock()
        self._line_start = True

    def write(self, text):
        if self.original is not None:
            try:
                self.original.write(text)
            except Exception:
                pass
        if not text:
            return 0
        with self._lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.MAX_BYTES:
                    os.replace(self.path, self.path + ".1")
                out = []
                for chunk in text.splitlines(keepends=True):
                    if self._line_start:
                        out.append(f"{datetime.now():%Y-%m-%d %H:%M:%S.%f}"[:-3] + " ")
                    out.append(chunk)
                    self._line_start = chunk.endswith("\n")
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write("".join(out))
            except Exception:
                pass
        return len(text)

    def flush(self):
        if self.original is not None:
            try:
                self.original.flush()
            except Exception:
                pass


def main():
    log = data_path("hipot_debug.log")
    sys.stdout = _DebugLog(log, sys.stdout)
    sys.stderr = _DebugLog(log, sys.stderr)
    print(f"===== Start aplikacji {datetime.now():%Y-%m-%d %H:%M:%S} =====")

    sys.excepthook = _log_crash

    root = tk.Tk()
    # Wyjątki w callbackach Tk też trafiają do logu.
    root.report_callback_exception = _log_crash

    from gui import HiPotTesterApp
    app = HiPotTesterApp(root)      # noqa: F841 — referencja trzyma obiekt
    root.mainloop()


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    main()
