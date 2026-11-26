# stats_manager.py
"""
Dziennik wyników testów — jedno źródło prawdy dla:
  * statystyk dziennych (zakładka "Historia dzienna"),
  * statystyk zmianowych (licznik na ekranie testu, zakładka "Zmiany",
    pliki Shift Reports),
  * wykrywania retestu (czy SN był już testowany).

Dlaczego zmiana:
  * Poprzednio licznik dzienny i wykrywanie duplikatów czytały pliki TXT
    z LOG_DIR. To jest folder "In" systemu IFS — IFS zabiera z niego raporty,
    więc liczniki malały w ciągu dnia, a sztuka przetestowana wcześniej
    (już odebrana przez IFS) nie była rozpoznawana jako retest. Działało to
    tylko dla 5 ostatnich wyników trzymanych w pamięci ekranu.
  * Statystyki dzienne były trzymane w jednym pliku JSON na dysku sieciowym,
    modyfikowanym (odczyt → zmiana → zapis) przez kilka stanowisk naraz —
    równoczesne testy gubiły nawzajem swoje wpisy.
  * Trzy liczniki (TXT, JSON, plik zmiany) liczyły retesty na trzy różne
    sposoby i nie zgadzały się ze sobą.

Format: każde stanowisko dopisuje wiersze WYŁĄCZNIE do własnego pliku
    <LOG_DIR>\\Daily PSU Hi-Pot stats\\journal_RRRR-MM-DD_<STANOWISKO>.csv
Nikt inny do niego nie pisze, więc nie ma wyścigu między stanowiskami.
Gdy dysk sieciowy jest niedostępny, wiersz trafia do pliku
journal_pending.csv obok aplikacji i jest przenoszony na dysk przy
pierwszym udanym zapisie. Odczyty uwzględniają oba miejsca.

Zasady liczenia (wszędzie takie same):
  * PASS / FAIL  — pierwszy test danego SN (retest = 0),
  * RETEST       — każdy kolejny test SN potwierdzony przez operatora
                   jako retest (wynik retestu nie zmienia PASS/FAIL),
  * Razem        — PASS + FAIL (liczba sztuk).
"""
import csv
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from app_paths import data_path
from shift_stats import SHIFTS, hours_text, merge_summaries, shift_bounds

STATS_SUBDIR = "Daily PSU Hi-Pot stats"
JOURNAL_PREFIX = "journal_"
PENDING_FILE = "journal_pending.csv"

FIELDS = ["timestamp", "station", "operator", "model", "mode", "serial",
          "result", "retest", "error_code", "vtm_kv", "im_ma", "report"]
_TS_FMT = "%Y-%m-%d %H:%M:%S"


def station_name() -> str:
    name = os.environ.get("COMPUTERNAME") or socket.gethostname() or "STATION"
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40] or "STATION"


@dataclass(frozen=True)
class TestRecord:
    timestamp: datetime
    station: str
    operator: str
    model: str
    mode: str
    serial: str
    result: str              # PASS / FAIL
    retest: bool = False
    error_code: str = ""
    vtm_kv: float = 0.0
    im_ma: float = 0.0
    report: str = ""

    def key(self):
        return (self.timestamp.strftime(_TS_FMT), self.station, self.serial)

    def to_row(self) -> list:
        return [self.timestamp.strftime(_TS_FMT), self.station, self.operator,
                self.model, self.mode, self.serial, self.result,
                "1" if self.retest else "0", self.error_code,
                f"{self.vtm_kv:.3f}", f"{self.im_ma:.3f}", self.report]

    @classmethod
    def from_row(cls, row: list) -> Optional["TestRecord"]:
        if len(row) < 8 or row[0] == "timestamp":
            return None
        try:
            ts = datetime.strptime(row[0].strip(), _TS_FMT)
        except ValueError:
            return None
        result = row[6].strip().upper()
        if result not in ("PASS", "FAIL"):
            return None

        def fl(i):
            try:
                return float(row[i])
            except (IndexError, ValueError):
                return 0.0

        return cls(timestamp=ts, station=row[1].strip(), operator=row[2].strip(),
                   model=row[3].strip(), mode=row[4].strip() or "AC",
                   serial=row[5].strip().upper(), result=result,
                   retest=row[7].strip() == "1",
                   error_code=row[8].strip() if len(row) > 8 else "",
                   vtm_kv=fl(9), im_ma=fl(10),
                   report=row[11].strip() if len(row) > 11 else "")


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


class StatsManager:

    LISTDIR_TTL = 2.0     # [s] jak długo ufać liście plików katalogu dziennika

    def __init__(self, log_dir: str, station: Optional[str] = None,
                 pending_path: Optional[str] = None):
        self.log_dir = log_dir
        self.station = station or station_name()
        self.pending_path = pending_path or data_path(PENDING_FILE)
        self.last_error: Optional[str] = None
        self.last_read_error: Optional[str] = None

        self._cache_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._file_cache: Dict[str, tuple] = {}      # path → (mtime, size, records)
        self._list_cache = (0.0, None, [])            # (czas, katalog, nazwy)

    # ------------------------------------------------------------------ #
    @property
    def journal_dir(self) -> str:
        return os.path.join(self.log_dir, STATS_SUBDIR)

    def set_log_dir(self, log_dir: str):
        """Przełącza katalog logów w locie (po zmianie w panelu admina)."""
        if log_dir == self.log_dir:
            return
        self.log_dir = log_dir
        with self._cache_lock:
            self._file_cache.clear()
            self._list_cache = (0.0, None, [])

    def journal_path(self, day: date) -> str:
        return os.path.join(self.journal_dir,
                            f"{JOURNAL_PREFIX}{day:%Y-%m-%d}_{self.station}.csv")

    def flush(self):
        """Wywoływane przy zamknięciu/wylogowaniu — próba wysłania zaległych wpisów."""
        with self._write_lock:
            self._flush_pending_locked()

    # ------------------------------------------------------------------ #
    # ZAPIS                                                               #
    # ------------------------------------------------------------------ #
    def record(self, rec: TestRecord) -> str:
        """
        Dopisuje wynik do dziennika.
        Zwraca "share" (zapisano na dysku sieciowym), "local" (dysk
        niedostępny — zapis w journal_pending.csv obok aplikacji) albo ""
        (nie udało się zapisać nigdzie).
        """
        with self._write_lock:
            self._flush_pending_locked()
            try:
                self._append(self.journal_path(rec.timestamp.date()), [rec])
                self.last_error = None
                return "share"
            except Exception as e:
                self.last_error = str(e)
                print(f"[JOURNAL] Brak zapisu na dysku sieciowym: {e}")
            try:
                self._append(self.pending_path, [rec])
                return "local"
            except Exception as e:
                self.last_error = f"{self.last_error} / lokalnie: {e}"
                print(f"[JOURNAL] Zapis lokalny również nieudany: {e}")
                return ""

    def _append(self, path: str, records: List[TestRecord]):
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        new_file = not os.path.exists(path) or os.path.getsize(path) == 0
        prefix = ""
        if not new_file:
            # Wiersz ucięty przy zerwaniu sieci nie może skleić się z nowym.
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) not in (b"\n", b"\r"):
                    prefix = "\r\n"
        with open(path, "a", encoding="utf-8", newline="") as f:
            if prefix:
                f.write(prefix)
            w = csv.writer(f, delimiter=";")
            if new_file:
                w.writerow(FIELDS)
            for r in records:
                w.writerow(r.to_row())
            f.flush()
            os.fsync(f.fileno())
        with self._cache_lock:
            self._file_cache.pop(path, None)
            self._list_cache = (0.0, None, [])

    def _flush_pending_locked(self):
        if not os.path.exists(self.pending_path):
            return
        pending = self._parse_file(self.pending_path)
        if not pending:
            try:
                os.remove(self.pending_path)
            except Exception:
                pass
            return
        remaining = []
        by_day: Dict[date, List[TestRecord]] = {}
        for r in pending:
            by_day.setdefault(r.timestamp.date(), []).append(r)
        for day, recs in sorted(by_day.items()):
            path = self.journal_path(day)
            try:
                existing = {r.key() for r in self._read_file(path)} \
                    if os.path.exists(path) else set()
                todo = [r for r in recs if r.key() not in existing]
                if todo:
                    self._append(path, todo)
                print(f"[JOURNAL] Przeniesiono {len(todo)} zaległych wpisów na dysk")
            except Exception:
                remaining.extend(recs)
        try:
            if remaining:
                tmp = self.pending_path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="") as f:
                    w = csv.writer(f, delimiter=";")
                    w.writerow(FIELDS)
                    for r in remaining:
                        w.writerow(r.to_row())
                os.replace(tmp, self.pending_path)
            else:
                os.remove(self.pending_path)
        except Exception as e:
            print(f"[JOURNAL] Nie udało się uporządkować pliku zaległości: {e}")
        with self._cache_lock:
            self._file_cache.pop(self.pending_path, None)

    def pending_count(self) -> int:
        return len(self._read_file(self.pending_path)) \
            if os.path.exists(self.pending_path) else 0

    # ------------------------------------------------------------------ #
    # ODCZYT                                                              #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _parse_file(path: str) -> List[TestRecord]:
        out = []
        with open(path, "r", encoding="utf-8", errors="ignore", newline="") as f:
            for row in csv.reader(f, delimiter=";"):
                rec = TestRecord.from_row(row)
                if rec is not None:
                    out.append(rec)
        return out

    def _read_file(self, path: str) -> List[TestRecord]:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return []
        except Exception as e:
            self.last_read_error = str(e)
            with self._cache_lock:
                cached = self._file_cache.get(path)
            return cached[2] if cached else []
        with self._cache_lock:
            cached = self._file_cache.get(path)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
        try:
            recs = self._parse_file(path)
        except Exception as e:
            self.last_read_error = str(e)
            return cached[2] if cached else []
        with self._cache_lock:
            self._file_cache[path] = (st.st_mtime, st.st_size, recs)
        return recs

    def _list_names(self) -> List[str]:
        jd = self.journal_dir
        now = time.time()
        with self._cache_lock:
            t, d, names = self._list_cache
            if d == jd and (now - t) < self.LISTDIR_TTL:
                return names
        try:
            names = os.listdir(jd)
            self.last_read_error = None
        except FileNotFoundError:
            names = []
        except Exception as e:
            self.last_read_error = str(e)
            print(f"[JOURNAL] Brak dostępu do {jd}: {e}")
            with self._cache_lock:
                return list(self._list_cache[2]) if self._list_cache[1] == jd else []
        with self._cache_lock:
            self._list_cache = (now, jd, names)
        return names

    def _files_for_day(self, day: date) -> List[str]:
        prefix = f"{JOURNAL_PREFIX}{day:%Y-%m-%d}_"
        return [os.path.join(self.journal_dir, n) for n in self._list_names()
                if n.startswith(prefix) and n.lower().endswith(".csv")]

    def has_journal_for_day(self, day: date) -> bool:
        return bool(self._files_for_day(day))

    def records_between(self, start: datetime, end: datetime) -> List[TestRecord]:
        """Wszystkie wpisy (wszystkie stanowiska) z przedziału [start, end)."""
        found: Dict[tuple, TestRecord] = {}
        day = start.date()
        last_day = (end - timedelta(microseconds=1)).date()
        while day <= last_day:
            for path in self._files_for_day(day):
                for r in self._read_file(path):
                    if start <= r.timestamp < end:
                        found[r.key()] = r
            day += timedelta(days=1)
        for r in self._read_file(self.pending_path):
            if start <= r.timestamp < end:
                found.setdefault(r.key(), r)
        return sorted(found.values(), key=lambda r: (r.timestamp, r.station))

    def find_serial(self, serial: str, since: datetime) -> List[TestRecord]:
        serial = (serial or "").strip().upper()
        end = datetime.now() + timedelta(minutes=5)
        return [r for r in self.records_between(since, end) if r.serial == serial]

    # ------------------------------------------------------------------ #
    # PODSUMOWANIA                                                        #
    # ------------------------------------------------------------------ #
    def shift_records(self, operator: str, start: datetime,
                      end: datetime) -> List[TestRecord]:
        op = str(operator or "").strip().upper()
        return [r for r in self.records_between(start, end)
                if r.operator.upper() == op]

    def shift_summary(self, operator: str, start: datetime, end: datetime) -> dict:
        return summarize(self.shift_records(operator, start, end))

    def shifts_for_day(self, day: date) -> Dict[str, Dict[str, dict]]:
        """{HRID: {nazwa_zmiany: podsumowanie}} dla zmian rozpoczętych w `day`."""
        out: Dict[str, Dict[str, dict]] = {}
        for num, _n, _s, _e in SHIFTS:
            _, name, start, end = shift_bounds(num, day)
            by_op: Dict[str, list] = {}
            for r in self.records_between(start, end):
                by_op.setdefault(r.operator, []).append(r)
            for op, recs in by_op.items():
                s = summarize(recs)
                s["shift_name"] = name
                s["hours"] = hours_text(start, end)
                out.setdefault(op, {})[name] = s
        return out

    def daily_by_operator(self, day: date) -> Dict[str, list]:
        """{operator: [{model, mode, pass, fail, retest, total}]} — dziennik."""
        start = datetime(day.year, day.month, day.day)
        rows: Dict[str, Dict[tuple, dict]] = {}
        for r in self.records_between(start, start + timedelta(days=1)):
            e = rows.setdefault(r.operator, {}).setdefault(
                (r.model, r.mode), {"model": r.model, "mode": r.mode,
                                    "pass": 0, "fail": 0, "retest": 0})
            if r.retest:
                e["retest"] += 1
            elif r.result == "PASS":
                e["pass"] += 1
            else:
                e["fail"] += 1
        return {op: list(v.values()) for op, v in rows.items()}

    def legacy_daily(self, day: date) -> Dict[str, list]:
        """Plik stats_RRRR-MM-DD.json zapisywany przez poprzednią wersję."""
        path = os.path.join(self.journal_dir, f"stats_{day:%Y-%m-%d}.json")
        try:
            if not os.path.exists(path):
                return {}
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:
            print(f"[STATS] Błąd odczytu {path}: {e}")
            return {}
        out = {}
        if not isinstance(raw, dict):
            return out
        for op, entries in raw.items():
            if not isinstance(entries, dict):
                continue
            out[op] = [{"model": e.get("model", "?"), "mode": e.get("mode", "AC"),
                        "pass": int(e.get("pass", 0)), "fail": int(e.get("fail", 0)),
                        "retest": int(e.get("retest", 0))}
                       for e in entries.values() if isinstance(e, dict)]
        return out

    def daily_report(self, day: date) -> Dict[str, list]:
        """
        Dziennik + plik JSON starej wersji. Stara wersja pisała tylko JSON,
        nowa tylko dziennik — każdy test jest w dokładnie jednym miejscu,
        więc suma nie liczy niczego podwójnie (dzień wdrożenia).
        """
        merged: Dict[str, Dict[tuple, dict]] = {}
        for src in (self.legacy_daily(day), self.daily_by_operator(day)):
            for op, rows in src.items():
                for r in rows:
                    e = merged.setdefault(op, {}).setdefault(
                        (r["model"], r["mode"]),
                        {"model": r["model"], "mode": r["mode"],
                         "pass": 0, "fail": 0, "retest": 0})
                    for f in ("pass", "fail", "retest"):
                        e[f] += int(r.get(f, 0))
        out = {}
        for op in sorted(merged):
            rows = sorted(merged[op].values(), key=lambda x: (x["model"], x["mode"]))
            for r in rows:
                r["total"] = r["pass"] + r["fail"]
            out[op] = rows
        return out

    def shift_report_for_day(self, day: date) -> list:
        """[(HRID, [dane_zmiany, ...])] — dziennik + pliki starej wersji."""
        from shift_stats import legacy_shift_reports_for_day
        journal = self.shifts_for_day(day)
        legacy = legacy_shift_reports_for_day(self.log_dir, day)
        order = {name: i for i, (_n, name, _s, _e) in enumerate(SHIFTS)}
        out = []
        for hrid in sorted(set(journal) | set(legacy), key=str.upper):
            names = set(journal.get(hrid, {})) | set(legacy.get(hrid, {}))
            rows = []
            for name in sorted(names, key=lambda n: order.get(n, 99)):
                j = journal.get(hrid, {}).get(name)
                lg = legacy.get(hrid, {}).get(name)
                m = merge_summaries(j, lg)
                m["shift_name"] = name
                m["hours"] = (j or lg or {}).get("hours", "")
                rows.append(m)
            out.append((hrid, rows))
        return out
