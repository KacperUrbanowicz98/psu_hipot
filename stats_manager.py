# stats_manager.py
"""
Lokalny zapis wyników testów i statystyk — wszystko w folderze aplikacji.

    <folder aplikacji>\\Testy\\testy_0001.csv
        Wspólny plik wyników: data i godzina, numer seryjny, model, tryb,
        wynik, retest, kod błędu. Jeden wiersz na każdy test PASS/FAIL.
        Służy do sprawdzania, czy SN był już testowany (retest) i jest
        źródłem wszystkich statystyk.
        Format CSV (separator ";") — otwiera się bezpośrednio w Excelu.
        Po MAX_ROWS_PER_FILE wierszach zaczynany jest kolejny plik
        (testy_0002.csv, ...), żeby plik zawsze dał się otworzyć w Excelu
        (limit Excela: 1 048 576 wierszy) i szybko czytać.

    <folder aplikacji>\\Statystyki\\RRRR-MM-DD\\Zmiana_I.txt (II, III)
        Podsumowanie zmiany: PASS / FAIL / RETEST / Razem + rozbicie na
        modele. Przeliczane z pliku testów po każdym teście.
        Data folderu = dzień ROZPOCZĘCIA zmiany (zmiana III z 26.11 na 27.11
        jest w folderze 2026-11-26).

Na dysk sieciowy (LOG_DIR, folder IFS) trafiają wyłącznie raporty TXT
z testów — tworzy je logger.py, nie ten moduł. Stare pliki statystyk na
dysku sieciowym (stats_*.json, Shift Reports) są tylko odczytywane
i pokazywane w oknie statystyk jako "Poprzednia wersja".

Plik otwarty w Excelu: Excel blokuje zapis do otwartego pliku. Wynik trafia
wtedy do Testy\\zalegle.csv i jest przenoszony do pliku testów przy
pierwszym udanym zapisie. Sprawdzanie retestu uwzględnia oba pliki.

Zasady liczenia (wszędzie takie same):
  * PASS / FAIL  — pierwszy test danego SN (retest = puste),
  * RETEST       — każdy kolejny test SN potwierdzony przez operatora
                   w oknie retestu (wynik retestu nie zmienia PASS/FAIL),
  * Razem        — PASS + FAIL (liczba sztuk).
"""
import csv
import io
import json
import os
import re
import socket
import tempfile
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from app_paths import app_dir
from shift_stats import (SHIFTS, get_current_shift, hours_text,
                         merge_summaries, shift_bounds)

TESTS_DIR = "Testy"
STATS_DIR = "Statystyki"
TEST_FILE_PREFIX = "testy_"
PENDING_FILE = "zalegle.csv"
MAX_ROWS_PER_FILE = 100_000          # wiersze danych w jednym pliku testów

HEADERS = ["Data i godzina", "Numer seryjny", "Model", "Tryb",
           "Wynik", "Retest", "Kod błędu"]
LEGACY_STATS_SUBDIR = "Daily PSU Hi-Pot stats"   # stara wersja, tylko odczyt
LEGACY_GROUP = "Poprzednia wersja"
_TS_FMT = "%Y-%m-%d %H:%M:%S"
_TEST_FILE_RE = re.compile(r"^testy_(\d+)\.csv$", re.IGNORECASE)


def station_name() -> str:
    name = os.environ.get("COMPUTERNAME") or socket.gethostname() or "STATION"
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40] or "STATION"


@dataclass(frozen=True)
class TestRecord:
    timestamp: datetime
    serial: str
    model: str
    mode: str
    result: str              # PASS / FAIL
    retest: bool = False
    error_code: str = ""

    def key(self):
        return (self.timestamp.strftime(_TS_FMT), self.serial)

    def to_row(self) -> list:
        return [self.timestamp.strftime(_TS_FMT), self.serial, self.model,
                self.mode, self.result, "TAK" if self.retest else "",
                self.error_code]

    @classmethod
    def from_row(cls, row: list) -> Optional["TestRecord"]:
        if len(row) < 5:
            return None
        try:
            ts = datetime.strptime(row[0].strip().lstrip("﻿"), _TS_FMT)
        except ValueError:
            return None                      # nagłówek albo wiersz uszkodzony
        serial = row[1].strip().upper()
        result = row[4].strip().upper()
        if not serial or result not in ("PASS", "FAIL"):
            return None
        retest = len(row) > 5 and row[5].strip().upper() in ("TAK", "1", "YES")
        return cls(timestamp=ts, serial=serial, model=row[2].strip(),
                   mode=row[3].strip() or "AC", result=result, retest=retest,
                   error_code=row[6].strip() if len(row) > 6 else "")


def summarize(records) -> dict:
    """PASS/FAIL tylko z pierwszych testów, retesty osobno."""
    out = {"total": 0, "passed": 0, "failed": 0, "retests": 0, "models": {}}
    for r in records:
        row = out["models"].setdefault(r.model, {"pass": 0, "fail": 0, "retest": 0})
        if r.retest:
            out["retests"] += 1
            row["retest"] += 1
        elif r.result == "PASS":
            out["passed"] += 1
            row["pass"] += 1
        else:
            out["failed"] += 1
            row["fail"] += 1
    out["total"] = out["passed"] + out["failed"]
    return out


def _parse_lines(text: str) -> List[TestRecord]:
    out = []
    for row in csv.reader(io.StringIO(text), delimiter=";"):
        rec = TestRecord.from_row(row)
        if rec is not None:
            out.append(rec)
    return out


def _atomic_write_text(path: str, text: str):
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


class StatsManager:

    def __init__(self, log_dir: str, station: Optional[str] = None,
                 base_dir: Optional[str] = None):
        # log_dir służy wyłącznie do ODCZYTU statystyk starej wersji.
        self.log_dir = log_dir
        base = base_dir or app_dir()
        self.tests_dir = os.path.join(base, TESTS_DIR)
        self.stats_dir = os.path.join(base, STATS_DIR)
        self.pending_path = os.path.join(self.tests_dir, PENDING_FILE)
        self.station = station or station_name()
        self.last_error: Optional[str] = None

        self._write_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        # path → (przeczytane_bajty, rozmiar, mtime, [rekordy])
        self._cache: Dict[str, Tuple[int, int, float, List[TestRecord]]] = {}
        self._active: Optional[Tuple[str, int]] = None   # (ścieżka, liczba wierszy)

    def set_log_dir(self, log_dir: str):
        """Zmiana ścieżki logów w panelu admina (dotyczy tylko starych danych)."""
        self.log_dir = log_dir

    # ------------------------------------------------------------------ #
    # PLIKI TESTÓW                                                        #
    # ------------------------------------------------------------------ #
    def test_files(self) -> List[str]:
        """Pliki testy_NNNN.csv rosnąco wg numeru."""
        try:
            names = os.listdir(self.tests_dir)
        except FileNotFoundError:
            return []
        numbered = []
        for n in names:
            m = _TEST_FILE_RE.match(n)
            if m:
                numbered.append((int(m.group(1)), os.path.join(self.tests_dir, n)))
        return [p for _, p in sorted(numbered)]

    @staticmethod
    def _count_rows(path: str) -> int:
        try:
            with open(path, "rb") as f:
                return max(0, sum(1 for line in f if line.strip()) - 1)   # bez nagłówka
        except FileNotFoundError:
            return 0

    def _active_file(self) -> Tuple[str, int]:
        """Bieżący plik do zapisu; nowy po przekroczeniu MAX_ROWS_PER_FILE."""
        if self._active is None:
            files = self.test_files()
            if files:
                self._active = (files[-1], self._count_rows(files[-1]))
            else:
                self._active = (os.path.join(self.tests_dir, f"{TEST_FILE_PREFIX}0001.csv"), 0)
        path, rows = self._active
        if rows >= MAX_ROWS_PER_FILE:
            m = _TEST_FILE_RE.match(os.path.basename(path))
            nr = int(m.group(1)) + 1 if m else 1
            path = os.path.join(self.tests_dir, f"{TEST_FILE_PREFIX}{nr:04d}.csv")
            self._active = (path, 0)
            print(f"[TESTY] Plik osiągnął {MAX_ROWS_PER_FILE} wierszy — nowy plik {path}")
        return self._active

    # ------------------------------------------------------------------ #
    # ZAPIS                                                               #
    # ------------------------------------------------------------------ #
    def record(self, rec: TestRecord) -> str:
        """
        Dopisuje wynik do pliku testów i przelicza plik zmiany.
        Zwraca "ok", "pending" (plik testów zablokowany — np. otwarty
        w Excelu; wynik w zalegle.csv) albo "" (zapis nieudany).
        """
        with self._write_lock:
            self._flush_pending_locked()
            try:
                path, rows = self._active_file()
                self._append(path, [rec])
                self._active = (path, rows + 1)
                status = "ok"
                self.last_error = None
            except Exception as e:
                self.last_error = str(e)
                print(f"[TESTY] Nie można dopisać do pliku testów: {e}")
                try:
                    self._append(self.pending_path, [rec])
                    status = "pending"
                except Exception as e2:
                    self.last_error = f"{e} / {e2}"
                    print(f"[TESTY] Zapis do zalegle.csv również nieudany: {e2}")
                    return ""
        try:
            self.write_shift_file(rec.timestamp)
        except Exception as e:
            print(f"[STATS] Nie udało się zapisać pliku zmiany: {e}")
        return status

    def _append(self, path: str, records: List[TestRecord]):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new_file = not os.path.exists(path) or os.path.getsize(path) == 0
        prefix = ""
        if not new_file:
            # Wiersz ucięty np. przy zaniku zasilania nie może skleić się z nowym.
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) not in (b"\n", b"\r"):
                    prefix = "\r\n"
        with open(path, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter=";")
            if new_file:
                f.write("﻿")            # BOM — polskie znaki poprawnie w Excelu
                w.writerow(HEADERS)
            elif prefix:
                f.write(prefix)
            for r in records:
                w.writerow(r.to_row())
            f.flush()
            os.fsync(f.fileno())

    def _flush_pending_locked(self):
        if not os.path.exists(self.pending_path):
            return
        try:
            with open(self.pending_path, "r", encoding="utf-8-sig", errors="ignore") as f:
                pending = _parse_lines(f.read())
        except Exception:
            return
        if pending:
            try:
                path, rows = self._active_file()
                done = {r.key() for r in self._read_file(path)}
                todo = [r for r in pending if r.key() not in done]
                if todo:
                    self._append(path, todo)
                    self._active = (path, rows + len(todo))
                print(f"[TESTY] Przeniesiono {len(todo)} wyników z zalegle.csv")
            except Exception:
                return                       # plik wciąż zablokowany — spróbujemy później
        try:
            os.remove(self.pending_path)
        except Exception as e:
            print(f"[TESTY] Nie udało się usunąć zalegle.csv: {e}")
        with self._cache_lock:
            self._cache.pop(self.pending_path, None)

    def pending_count(self) -> int:
        return len(self._read_file(self.pending_path))

    # ------------------------------------------------------------------ #
    # ODCZYT                                                              #
    # ------------------------------------------------------------------ #
    def _read_file(self, path: str) -> List[TestRecord]:
        """
        Odczyt z pamięcią podręczną. Plik testów tylko rośnie, więc przy
        kolejnym odczycie parsowane są wyłącznie nowe wiersze.
        """
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return []
        except Exception:
            with self._cache_lock:
                c = self._cache.get(path)
            return list(c[3]) if c else []
        with self._cache_lock:
            c = self._cache.get(path)
        if c and c[1] == st.st_size and c[2] == st.st_mtime:
            return list(c[3])
        start, recs = 0, []
        if c and st.st_size > c[1]:
            start, recs = c[0], list(c[3])
        try:
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read()
        except Exception:
            return list(c[3]) if c else []
        end = data.rfind(b"\n") + 1          # tylko pełne wiersze
        if end <= 0:
            return recs
        text = data[:end].decode("utf-8", errors="ignore")
        recs += _parse_lines(text)
        with self._cache_lock:
            self._cache[path] = (start + end, st.st_size, st.st_mtime, recs)
        return list(recs)

    def records_between(self, start: datetime, end: datetime) -> List[TestRecord]:
        """Wszystkie wyniki z przedziału [start, end)."""
        since_ts = start.timestamp() - 60
        found: Dict[tuple, TestRecord] = {}
        for path in self.test_files() + [self.pending_path]:
            try:
                if os.path.getmtime(path) < since_ts:
                    continue                  # plik zamknięty przed początkiem okresu
            except OSError:
                continue
            for r in self._read_file(path):
                if start <= r.timestamp < end:
                    found.setdefault(r.key(), r)
        return sorted(found.values(), key=lambda r: r.timestamp)

    def find_serial(self, serial: str, since: datetime) -> List[TestRecord]:
        serial = (serial or "").strip().upper()
        end = datetime.now() + timedelta(minutes=5)
        return [r for r in self.records_between(since, end) if r.serial == serial]

    # ------------------------------------------------------------------ #
    # ZMIANY                                                              #
    # ------------------------------------------------------------------ #
    def shift_records(self, start: datetime, end: datetime) -> List[TestRecord]:
        return self.records_between(start, end)

    def shift_summary(self, start: datetime, end: datetime) -> dict:
        return summarize(self.shift_records(start, end))

    def shift_file_path(self, name: str, start: datetime) -> str:
        return os.path.join(self.stats_dir, f"{start:%Y-%m-%d}", f"Zmiana_{name}.txt")

    def write_shift_file(self, when: Optional[datetime] = None) -> str:
        """Przelicza i zapisuje Statystyki\\<data>\\Zmiana_X.txt dla zmiany z `when`."""
        num, name, start, end = get_current_shift(when)
        s = self.shift_summary(start, end)
        lines = [
            f"Stanowisko: {self.station}",
            f"Zmiana:     {name}  ({hours_text(start, end)})",
            f"Data:       {start:%Y-%m-%d}",
            "",
            f"Razem:      {s['total']}",
            f"PASS:       {s['passed']}",
            f"FAIL:       {s['failed']}",
            f"RETEST:     {s['retests']}",
            "",
            "[MODELE]",
            f"{'Model':<25} | {'PASS':>5} | {'FAIL':>5} | {'RETEST':>6} | {'Razem':>5}",
            f"{'-' * 25}-+-{'-' * 5}-+-{'-' * 5}-+-{'-' * 6}-+-{'-' * 5}",
        ]
        for mk, c in sorted(s["models"].items()):
            lines.append(f"{mk:<25} | {c['pass']:>5} | {c['fail']:>5} | "
                         f"{c['retest']:>6} | {c['pass'] + c['fail']:>5}")
        lines += ["---", "", f"Ostatnia aktualizacja: {datetime.now():%Y-%m-%d %H:%M:%S}"]
        path = self.shift_file_path(name, start)
        _atomic_write_text(path, "\r\n".join(lines) + "\r\n")
        return path

    def shifts_for_day(self, day: date) -> Dict[str, dict]:
        """{nazwa_zmiany: podsumowanie} dla zmian rozpoczętych w `day`."""
        out: Dict[str, dict] = {}
        for num, _n, _s, _e in SHIFTS:
            _, name, start, end = shift_bounds(num, day)
            recs = self.records_between(start, end)
            if recs:
                s = summarize(recs)
                s["shift_name"] = name
                s["hours"] = hours_text(start, end)
                out[name] = s
        return out

    # ------------------------------------------------------------------ #
    # RAPORTY DO OKNA STATYSTYK                                           #
    # ------------------------------------------------------------------ #
    def daily_rows(self, day: date) -> list:
        """[{model, mode, pass, fail, retest}] dla dnia kalendarzowego."""
        start = datetime(day.year, day.month, day.day)
        rows: Dict[tuple, dict] = {}
        for r in self.records_between(start, start + timedelta(days=1)):
            e = rows.setdefault((r.model, r.mode), {"model": r.model, "mode": r.mode,
                                                    "pass": 0, "fail": 0, "retest": 0})
            if r.retest:
                e["retest"] += 1
            elif r.result == "PASS":
                e["pass"] += 1
            else:
                e["fail"] += 1
        return list(rows.values())

    def legacy_daily(self, day: date) -> list:
        """Plik stats_RRRR-MM-DD.json starej wersji (dysk sieciowy, tylko odczyt)."""
        path = os.path.join(self.log_dir, LEGACY_STATS_SUBDIR, f"stats_{day:%Y-%m-%d}.json")
        try:
            if not os.path.exists(path):
                return []
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            print(f"[STATS] Błąd odczytu {path}: {e}")
            return []
        rows = []
        if isinstance(raw, dict):
            for entries in raw.values():
                if isinstance(entries, dict):
                    rows += [{"model": e.get("model", "?"), "mode": e.get("mode", "AC"),
                              "pass": int(e.get("pass", 0)), "fail": int(e.get("fail", 0)),
                              "retest": int(e.get("retest", 0))}
                             for e in entries.values() if isinstance(e, dict)]
        return rows

    def daily_report(self, day: date) -> Dict[str, list]:
        """{grupa: [wiersze]} — to stanowisko + ewentualne dane starej wersji."""
        out = {}
        for grp, rows in ((self.station, self.daily_rows(day)),
                          (LEGACY_GROUP, self.legacy_daily(day))):
            if not rows:
                continue
            merged: Dict[tuple, dict] = {}
            for r in rows:
                e = merged.setdefault((r["model"], r["mode"]),
                                      {"model": r["model"], "mode": r["mode"],
                                       "pass": 0, "fail": 0, "retest": 0})
                for f in ("pass", "fail", "retest"):
                    e[f] += int(r.get(f, 0))
            lst = sorted(merged.values(), key=lambda x: (x["model"], x["mode"]))
            for r in lst:
                r["total"] = r["pass"] + r["fail"]
            out[grp] = lst
        return out

    def shift_report_for_day(self, day: date) -> list:
        """[(grupa, [dane_zmiany, ...])] — to stanowisko + pliki starej wersji."""
        from shift_stats import legacy_shift_reports_for_day
        groups = {}
        own = self.shifts_for_day(day)
        if own:
            groups[self.station] = own
        legacy = legacy_shift_reports_for_day(self.log_dir, day)
        if legacy:
            groups[LEGACY_GROUP] = legacy
        order = {name: i for i, (_n, name, _s, _e) in enumerate(SHIFTS)}
        out = []
        for grp, shifts in groups.items():
            rows = []
            for name in sorted(shifts, key=lambda n: order.get(n, 99)):
                m = merge_summaries(shifts[name])
                m["shift_name"] = name
                m["hours"] = shifts[name].get("hours", "")
                rows.append(m)
            out.append((grp, rows))
        return out
