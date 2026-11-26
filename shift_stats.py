# shift_stats.py
"""
Zmiany produkcyjne i pliki raportów zmianowych.

Zmiana wyznaczana z godziny:
    I   → 06:00 – 13:59
    II  → 14:00 – 21:59
    III → 22:00 – 05:59 (przez noc)

Pliki raportów zmianowych:
    <LOG_DIR>\\Shift Reports\\<HRID>\\shift_<nr>_<RRRR-MM-DD>.txt
    (data = dzień ROZPOCZĘCIA zmiany)

Zmiana względem poprzedniej wersji:
    Licznik zmiany nie jest już utrzymywany w pamięci i "dopisywany" do pliku
    (base + delta). Poprzednio chwilowy brak dostępu do dysku sieciowego przy
    wczytywaniu dawał base = 0, a pierwszy kolejny zapis NADPISYWAŁ plik
    zmiany samą bieżącą sesją — dorobek zmiany znikał. Teraz źródłem prawdy
    jest dziennik wyników (stats_manager.py), a plik zmiany jest tylko
    eksportem przeliczanym od zera po każdym teście.

    Pliki zapisane przez nową wersję mają znacznik JOURNAL_MARKER. Pliki bez
    znacznika pochodzą ze starej wersji (np. zmiana, w trakcie której
    wdrożono aktualizację) — ich liczby są doliczane jako "baza", żeby nic
    nie zginęło przy przejściu.
"""
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

SHIFTS = [
    (1, "I",   6,  14),   # (numer, nazwa, start_h, end_h)
    (2, "II",  14, 22),
    (3, "III", 22, 6),    # nocna — end_h < start_h
]

SHIFT_REPORTS_SUBDIR = "Shift Reports"
JOURNAL_MARKER = "Źródło: dziennik wyników"
LEGACY_SUFFIX = "_legacy"

_SHIFT_HDR_RE = re.compile(r'(\S+)\s*\(([^)]+)\)')
_SHIFT_FILE_RE = re.compile(
    r'^shift_(\d)_(\d{4}-\d{2}-\d{2})(?:_legacy(?:_\d+)?)?\.txt$', re.IGNORECASE)


# ---------------------------------------------------------------------- #
# GRANICE ZMIAN                                                           #
# ---------------------------------------------------------------------- #
def shift_bounds(num: int, day: date) -> Tuple[int, str, datetime, datetime]:
    """Granice zmiany `num`, która ROZPOCZYNA się w dniu `day`."""
    for n, name, s, e in SHIFTS:
        if n != num:
            continue
        start = datetime(day.year, day.month, day.day, s)
        end_day = day + timedelta(days=1) if e <= s else day
        end = datetime(end_day.year, end_day.month, end_day.day, e)
        return n, name, start, end
    raise ValueError(f"Nieznana zmiana: {num}")


def get_current_shift(now: Optional[datetime] = None):
    """Zwraca (numer, nazwa, start: datetime, koniec: datetime)."""
    if now is None:
        now = datetime.now()
    today = now.date()
    for num, _name, s, e in SHIFTS:
        if s < e:
            if s <= now.hour < e:
                return shift_bounds(num, today)
        else:
            if now.hour >= s:
                return shift_bounds(num, today)
            if now.hour < e:
                return shift_bounds(num, today - timedelta(days=1))
    start = datetime(today.year, today.month, today.day)
    return 0, "?", start, start + timedelta(hours=8)


def hours_text(start: datetime, end: datetime) -> str:
    return f"{start:%H:%M}–{end:%H:%M}"


# ---------------------------------------------------------------------- #
# STRUKTURA PODSUMOWANIA                                                  #
# ---------------------------------------------------------------------- #
def empty_summary() -> dict:
    return {"total": 0, "passed": 0, "failed": 0, "retests": 0, "models": {}}


def merge_summaries(*parts: dict) -> dict:
    out = empty_summary()
    for p in parts:
        if not p:
            continue
        out["passed"] += int(p.get("passed", 0))
        out["failed"] += int(p.get("failed", 0))
        out["retests"] += int(p.get("retests", 0))
        for mk, cnt in (p.get("models") or {}).items():
            row = out["models"].setdefault(mk, {"pass": 0, "fail": 0, "retest": 0})
            for f in ("pass", "fail", "retest"):
                row[f] += int(cnt.get(f, 0))
    out["total"] = out["passed"] + out["failed"]
    return out


# ---------------------------------------------------------------------- #
# PARSOWANIE PLIKÓW                                                       #
# ---------------------------------------------------------------------- #
def parse_result_from_file(filepath: str) -> Optional[str]:
    """Zwraca 'PASS'/'FAIL' czytając linię 'Total result:' z raportu TXT."""
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip().lower().startswith("total result:"):
                    val = line.split(":", 1)[-1].strip().upper()
                    return "PASS" if val == "PASS" else "FAIL"
    except Exception:
        pass
    return None


def _safe_int(line: str) -> int:
    try:
        return int(line.split(":", 1)[1].strip())
    except (ValueError, IndexError):
        return 0


def parse_shift_file(filepath: str) -> dict:
    """Parsuje plik shift_N_RRRR-MM-DD.txt → słownik z danymi zmiany."""
    data = {"shift_name": "?", "hours": "", "passed": 0, "failed": 0,
            "retests": 0, "models": {}, "journal": False}
    try:
        in_models = False
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.rstrip()
                if line.startswith(JOURNAL_MARKER):
                    data["journal"] = True
                elif line.startswith("Zmiana:"):
                    m = _SHIFT_HDR_RE.match(line.split(":", 1)[1].strip())
                    if m:
                        data["shift_name"] = m.group(1)
                        data["hours"] = m.group(2)
                elif line.startswith("PASS:"):
                    data["passed"] = _safe_int(line)
                elif line.startswith("FAIL:"):
                    data["failed"] = _safe_int(line)
                elif line.startswith("RETEST:"):
                    data["retests"] = _safe_int(line)
                elif line.startswith("[MODELE]"):
                    in_models = True
                elif line.startswith("---"):
                    in_models = False
                elif in_models and "|" in line and not line.startswith("Model"):
                    parts = [p.strip() for p in line.split("|")]
                    if len(parts) >= 4 and parts[0] and not parts[0].startswith("-"):
                        try:
                            data["models"][parts[0]] = {
                                "pass": int(parts[1]), "fail": int(parts[2]),
                                "retest": int(parts[3])}
                        except ValueError:
                            pass
        data["total"] = data["passed"] + data["failed"]
        return data
    except Exception as e:
        print(f"[SHIFT] Błąd parsowania {filepath}: {e}")
        return {}


# ---------------------------------------------------------------------- #
# ŚCIEŻKI                                                                 #
# ---------------------------------------------------------------------- #
def safe_name(name: str) -> str:
    """HRID trafia do nazwy katalogu — odetnij znaki niedozwolone w NTFS."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or ""))[:64] or "UNKNOWN"


def shift_dir(log_dir: str, operator: str) -> str:
    return os.path.join(log_dir, SHIFT_REPORTS_SUBDIR, safe_name(operator))


def shift_report_path(log_dir: str, operator: str, num: int, start: datetime) -> str:
    return os.path.join(shift_dir(log_dir, operator),
                        f"shift_{num}_{start:%Y-%m-%d}.txt")


# ---------------------------------------------------------------------- #
# DANE ZE STAREJ WERSJI (bez znacznika dziennika)                         #
# ---------------------------------------------------------------------- #
def _legacy_files_for(folder: str, num: int, start: datetime) -> List[str]:
    out = []
    try:
        names = os.listdir(folder)
    except Exception:
        return out
    key_date = f"{start:%Y-%m-%d}"
    for n in names:
        m = _SHIFT_FILE_RE.match(n)
        if m and int(m.group(1)) == num and m.group(2) == key_date:
            out.append(os.path.join(folder, n))
    return out


def legacy_shift_base(log_dir: str, operator: str, num: int,
                      start: datetime) -> dict:
    """Suma plików zmiany zapisanych przez starą wersję (bez znacznika)."""
    parts = []
    for path in _legacy_files_for(shift_dir(log_dir, operator), num, start):
        d = parse_shift_file(path)
        if d and not d.get("journal"):
            parts.append(d)
    return merge_summaries(*parts)


def legacy_shift_reports_for_day(log_dir: str, day: date) -> Dict[str, Dict[str, dict]]:
    """
    {HRID: {nazwa_zmiany: dane}} — tylko pliki ze starej wersji
    (bez znacznika dziennika), dla zmian rozpoczętych w dniu `day`.
    """
    out: Dict[str, Dict[str, dict]] = {}
    root = os.path.join(log_dir, SHIFT_REPORTS_SUBDIR)
    try:
        hrids = sorted(os.listdir(root))
    except Exception:
        return out
    key_date = day.strftime("%Y-%m-%d")
    for hrid in hrids:
        folder = os.path.join(root, hrid)
        if not os.path.isdir(folder):
            continue
        try:
            names = sorted(os.listdir(folder))
        except Exception:
            continue
        for n in names:
            m = _SHIFT_FILE_RE.match(n)
            if not m or m.group(2) != key_date:
                continue
            d = parse_shift_file(os.path.join(folder, n))
            if not d or d.get("journal"):
                continue
            _, name, s, e = shift_bounds(int(m.group(1)), day)
            per = out.setdefault(hrid, {})
            prev = per.get(name)
            merged = merge_summaries(prev, d) if prev else merge_summaries(d)
            merged["shift_name"] = name
            merged["hours"] = hours_text(s, e)
            per[name] = merged
    return out


# ---------------------------------------------------------------------- #
# ZAPIS RAPORTU ZMIANY                                                    #
# ---------------------------------------------------------------------- #
def _atomic_write(path: str, text: str):
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".shift_", suffix=".tmp")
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


def _preserve_legacy(path: str):
    """
    Plik zmiany ze starej wersji (bez znacznika) zostaje przemianowany na
    *_legacy.txt — jego liczby są dalej doliczane, a nowy plik może zostać
    zapisany bez utraty dorobku zmiany.
    """
    if not os.path.exists(path):
        return
    d = parse_shift_file(path)
    if not d or d.get("journal"):
        return
    base = path[:-4] + LEGACY_SUFFIX
    target, i = base + ".txt", 2
    while os.path.exists(target):
        target = f"{base}_{i}.txt"
        i += 1
    os.replace(path, target)
    print(f"[SHIFT] Plik starej wersji zachowany jako {target}")


def write_shift_report(log_dir: str, operator: str, num: int, name: str,
                       start: datetime, end: datetime, journal_summary: dict) -> str:
    """
    Przelicza i zapisuje plik zmiany: dziennik + ewentualna baza ze starej
    wersji. Zwraca ścieżkę. Wyjątek przy błędzie zapisu.
    """
    path = shift_report_path(log_dir, operator, num, start)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _preserve_legacy(path)
    s = merge_summaries(journal_summary, legacy_shift_base(log_dir, operator, num, start))

    lines = [
        f"HRID:       {operator}",
        f"Zmiana:     {name}  ({hours_text(start, end)})",
        f"Data:       {start:%Y-%m-%d}",
        "",
        f"PASS:       {s['passed']}",
        f"FAIL:       {s['failed']}",
        f"RETEST:     {s['retests']}",
        "",
        "[MODELE]",
        f"{'Model':<25} | {'PASS':>5} | {'FAIL':>5} | {'RETEST':>6}",
        f"{'-' * 25}-+-{'-' * 5}-+-{'-' * 5}-+-{'-' * 6}",
    ]
    for mk, c in sorted(s["models"].items()):
        lines.append(f"{mk:<25} | {c['pass']:>5} | {c['fail']:>5} | {c['retest']:>6}")
    lines += ["---", "",
              f"Ostatnia aktu.: {datetime.now():%Y-%m-%d %H:%M:%S}",
              JOURNAL_MARKER]
    _atomic_write(path, "\n".join(lines))
    return path
