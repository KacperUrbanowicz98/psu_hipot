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

Statystyki są grupowane wg STANOWISKA (nazwa komputera) — logowanie
operatorów (HRID) zostało usunięte.

Zasady liczenia (wszędzie takie same):
  * PASS / FAIL  — pierwszy test danego SN (retest = 0),
  * RETEST       — każdy kolejny test SN potwierdzony przez operatora w oknie retestu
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

FIELDS = ["timestamp", "station", "model", "mode", "serial",
          "result", "retest", "error_code", "vtm_kv", "im_ma", "report"]
LEGACY_GROUP = "Poprzednia wersja"
_TS_FMT = "%Y-%m-%d %H:%M:%S"


def station_name() -> str:
    name = os.environ.get("COMPUTERNAME") or socket.gethostname() or "STATION"
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40] or "STATION"


@dataclass(frozen=True)
class TestRecord:
    timestamp: datetime
    station: str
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
        return [self.timestamp.strftime(_TS_FMT), self.station,
                self.model, self.mode, self.serial, self.result,
                "1" if self.retest else "0", self.error_code,
                f"{self.vtm_kv:.3f}", f"{self.im_ma:.3f}", self.report]

    @classmethod
    def from_fields(cls, f: Dict[str, str]) -> Optional["TestRecord"]:
        """Wiersz jako słownik {kolumna: wartość} — wg nagłówka pliku."""
        try:
            ts = datetime.strptime((f.get("timestamp") or "").strip(), _TS_FMT)
        except ValueError:
            return None
        result = (f.get("result") or "").strip().upper()
        if result not in ("PASS", "FAIL") or not (f.get("serial") or "").strip():
            return None

        def fl(key):
            try:
                return float(f.get(key) or 0)
            except ValueError:
                return 0.0

        return cls(timestamp=ts, station=(f.get("station") or "").strip(),
                   model=(f.get("model") or "").strip(),
                   mode=(f.get("mode") or "").strip() or "AC",
                   serial=f["serial"].strip().upper(), result=result,
                   retest=(f.get("retest") or "").strip() == "1",
                   error_code=(f.get("error_code") or "").strip(),
                   vtm_kv=fl("vtm_kv"), im_ma=fl("im_ma"),
                   report=(f.get("report") or "").strip())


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
        """Wywoływane przy zamknięciu aplikacji — próba wysłania zaległych wpisów."""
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
        """
        Kolumny czytane wg nagłówka pliku — pliki zapisane przez wcześniejszą
        wersję (z kolumną "operator") czytają się bez zmian.
        """
        out = []
        header = FIELDS
        with open(path, "r", encoding="utf-8", errors="ignore", newline="") as f:
            for row in csv.reader(f, delimiter=";"):
                if not row:
                    continue
                if row[0].strip() == "timestamp":
                    header = [c.strip() for c in row]
                    continue
                if len(row) < len(header) - 3:      # wiersz ucięty
                    continue
                rec = TestRecord.from_fields(dict(zip(header, row)))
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
    def station_records(self, station: str, start: datetime,
                        end: datetime) -> List[TestRecord]:
        st = str(station or "").strip().upper()
        return [r for r in self.records_between(start, end)
                if r.station.upper() == st]

    def shift_summary(self, station: str, start: datetime, end: datetime) -> dict:
        return summarize(self.station_records(station, start, end))

    def shifts_for_day(self, day: date) -> Dict[str, Dict[str, dict]]:
        """{stanowisko: {nazwa_zmiany: podsumowanie}} dla zmian rozpoczętych w `day`."""
        out: Dict[str, Dict[str, dict]] = {}
        for num, _n, _s, _e in SHIFTS:
            _, name, start, end = shift_bounds(num, day)
            by_st: Dict[str, list] = {}
            for r in self.records_between(start, end):
                by_st.setdefault(r.station, []).append(r)
            for st, recs in by_st.items():
                s = summarize(recs)
                s["shift_name"] = name
                s["hours"] = hours_text(start, end)
                out.setdefault(st, {})[name] = s
        return out

    def daily_by_station(self, day: date) -> Dict[str, list]:
        """{stanowisko: [{model, mode, pass, fail, retest}]} — dziennik."""
        start = datetime(day.year, day.month, day.day)
        rows: Dict[str, Dict[tuple, dict]] = {}
        for r in self.records_between(start, start + timedelta(days=1)):
            e = rows.setdefault(r.station, {}).setdefault(
                (r.model, r.mode), {"model": r.model, "mode": r.mode,
                                    "pass": 0, "fail": 0, "retest": 0})
            if r.retest:
                e["retest"] += 1
            elif r.result == "PASS":
                e["pass"] += 1
            else:
                e["fail"] += 1
        return {st: list(v.values()) for st, v in rows.items()}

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
        rows = []
        if not isinstance(raw, dict):
            return {}
        # Stara wersja grupowała wg HRID — HRID nie jest już używany,
        # więc całość trafia do jednej grupy "Poprzednia wersja".
        for entries in raw.values():
            if not isinstance(entries, dict):
                continue
            rows += [{"model": e.get("model", "?"), "mode": e.get("mode", "AC"),
                      "pass": int(e.get("pass", 0)), "fail": int(e.get("fail", 0)),
                      "retest": int(e.get("retest", 0))}
                     for e in entries.values() if isinstance(e, dict)]
        return {LEGACY_GROUP: rows} if rows else {}

    def daily_report(self, day: date) -> Dict[str, list]:
        """
        Dziennik + plik JSON starej wersji. Stara wersja pisała tylko JSON,
        nowa tylko dziennik — każdy test jest w dokładnie jednym miejscu,
        więc suma nie liczy niczego podwójnie (dzień wdrożenia).
        """
        merged: Dict[str, Dict[tuple, dict]] = {}
        for src in (self.legacy_daily(day), self.daily_by_station(day)):
            for grp, rows in src.items():
                for r in rows:
                    e = merged.setdefault(grp, {}).setdefault(
                        (r["model"], r["mode"]),
                        {"model": r["model"], "mode": r["mode"],
                         "pass": 0, "fail": 0, "retest": 0})
                    for f in ("pass", "fail", "retest"):
                        e[f] += int(r.get(f, 0))
        out = {}
        for grp in sorted(merged, key=lambda g: (g == LEGACY_GROUP, g.upper())):
            rows = sorted(merged[grp].values(), key=lambda x: (x["model"], x["mode"]))
            for r in rows:
                r["total"] = r["pass"] + r["fail"]
            out[grp] = rows
        return out

    def shift_report_for_day(self, day: date) -> list:
        """[(stanowisko, [dane_zmiany, ...])] — dziennik + pliki starej wersji."""
        from shift_stats import legacy_shift_reports_for_day
        groups = dict(self.shifts_for_day(day))
        legacy = legacy_shift_reports_for_day(self.log_dir, day)
        if legacy:
            groups[LEGACY_GROUP] = legacy
        order = {name: i for i, (_n, name, _s, _e) in enumerate(SHIFTS)}
        out = []
        for grp in sorted(groups, key=lambda g: (g == LEGACY_GROUP, g.upper())):
            rows = []
            for name in sorted(groups[grp], key=lambda n: order.get(n, 99)):
                m = merge_summaries(groups[grp][name])
                m["shift_name"] = name
                m["hours"] = groups[grp][name].get("hours", "")
                rows.append(m)
            out.append((grp, rows))
        return out
