"""Scalanie kilku paczek GTFS o rozłącznych oknach dat w jeden feed.

Po co: GZM nie publikuje jednego pliku w wielu wersjach, tylko tnie jeden feed na
kilka paczek — najbliższe dni pojedynczo, dalszą przyszłość w blokach. Paczka
o najnowszej dacie publikacji obejmuje najodleglejsze dni, więc „weź najnowszy plik"
daje feed bez ani jednego kursu na najbliższe dwa tygodnie. Dopiero komplet paczek
to kompletny rozkład.

Na czym polega trudność: paczki nie są rozłączne w przestrzeni identyfikatorów.
Sprawdzone na żywych danych GZM (9 paczek, 21.08–10.09.2026):

* ``service_id`` „8" występuje w kilku paczkach i w każdej znaczy inne daty,
* ``trip_id`` powtarza się między sąsiednimi oknami (18529 wspólnych na 21416),
* ``stops`` — 7573 wspólnych rekordów, **zero** różnic w atrybutach,
* ``shape_id`` — 2176 wspólnych, **zero** różnic w geometrii,
* ``routes`` — 9 różnic na 460 (same opisy),
* ``agency`` — spójne.

Stąd strategia: prefiks paczki dostają wyłącznie ``service_id`` i ``trip_id``
(bo tylko one kolidują znaczeniowo), a tabele statyczne są deduplikowane.

Wyjątek od prefiksu: kurs, który we wszystkich paczkach, w których występuje,
ma identyczne wiersze standardowych tabel GTFS (poza ``service_id``), zostaje
jednym kursem z ``trip_id`` źródła i kalendarzem złożonym z dni tych paczek. Po
``trip_id`` źródła GTFS-RT organizatora dopasowuje się do kursów: z prefiksem
żadna z 727 pozycji pojazdów GZM nie trafiała w kurs (07.12.2026). Kurs różniący
się między paczkami dostaje prefiks jak dotąd, bo jeden ``trip_id`` nie może
nieść dwóch rozkładów.

Tabele rozszerzeń (``*_ext.txt``) nie blokują połączenia, a dla wspólnego kursu
idą z pierwszej paczki: GZM numeruje w ``trip_order_ext.txt`` przystanki trasy
w każdej paczce od nowa, więc 5 053 kursy o identycznych ``stop_times`` różniły
się tylko tam, a 77 z nich jechało akurat w chwili sprawdzenia.
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .config import FeedWindow, Package
from .tables import CSV_DIALECT, read_table, zip_entry

log = logging.getLogger(__name__)

#: Kolumny, których wartości muszą zostać rozdzielone między paczkami.
PREFIXED_COLUMNS = ("trip_id", "service_id")

#: Nagłówek calendar_dates.txt, gdy żadna paczka go nie ma, a złożone kalendarze
#: muszą gdzieś trafić.
CALENDAR_DATES_HEADER = ["service_id", "date", "exception_type"]

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

#: Dedup po kluczu głównym: wygrywa wersja najczęstsza wśród paczek.
#:
#: Nie „pierwsza", bo pierwsza paczka bywa anomalią. Przykład z żywych danych:
#: okno 20260821 to pojedynczy piątek, w którym linia 5011 kursowała skróconym
#: wariantem (159 kursów, kraniec „Chorzów Teatr Rozrywki"). W ośmiu pozostałych
#: oknach ta sama linia jedzie do Chebzia. Pierwszeństwo dawało nazwę
#: jednodniowego objazdu całemu 21-dniowemu feedowi; głosowanie daje 8:1
#: na wariant normalny.
PK_DEDUP = {
    "agency.txt": "agency_id",
    "stops.txt": "stop_id",
    "routes.txt": "route_id",
    "fare_attributes.txt": "fare_id",
}

#: Dedup całych grup wierszy — jeden shape_id to wiele punktów.
GROUP_DEDUP = {"shapes.txt": "shape_id"}

#: Generowany od nowa, nie kopiowany.
GENERATED = ("feed_info.txt",)

#: Nagłówek feed_info.txt, gdy żadna paczka go nie ma.
DEFAULT_FEED_INFO = [
    "feed_publisher_name",
    "feed_publisher_url",
    "feed_lang",
    "feed_start_date",
    "feed_end_date",
    "feed_version",
]

#: schedule_ZTM_2026.08.21_10917_0417.zip -> 10917
_PACKAGE_SEQ_RE = re.compile(r"_(\d{3,7})_\d{3,6}(?:\.[A-Za-z_]+)?\.zip$")


class MergeError(Exception):
    """Paczek nie da się bezpiecznie scalić — lepiej zostawić poprzedni plik."""


@dataclass
class MergeStats:
    rows: Counter = field(default_factory=Counter)
    conflicts: Counter = field(default_factory=Counter)
    #: Które kolumny się różniły — bez tego "215 konfliktów" nic nie mówi
    #: o tym, czy zginął opis trasy, czy jej typ.
    conflict_fields: dict[str, Counter] = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)
    #: Kursy, które zachowały trip_id źródła.
    kept_trip_ids: int = 0


@dataclass
class TripPlan:
    """Kursy, które zachowują ``trip_id`` źródła, i ich kalendarze."""

    #: trip_id -> etykieta paczki, z której idą jego wiersze (pozostałe są pomijane).
    owner: dict[str, str] = field(default_factory=dict)
    #: trip_id -> service_id w scalonym pliku.
    service: dict[str, str] = field(default_factory=dict)
    #: Złożone service_id -> dni (YYYYMMDD), wypisywane do calendar_dates.txt.
    combined: dict[str, set[str]] = field(default_factory=dict)


def _label_for(package: Package, index: int) -> str:
    """Numer kolejny paczki z nazwy pliku — czytelny w trip_id i w feed_version."""
    match = _PACKAGE_SEQ_RE.search(package.filename)
    if match:
        return match.group(1)
    return f"w{index}"


def _labels(packages: list[Package]) -> list[str]:
    labels = [_label_for(package, index) for index, package in enumerate(packages)]
    # Prefiksy muszą być unikalne, inaczej rozdzielenie identyfikatorów nic nie daje.
    if len(set(labels)) != len(labels):
        log.warning("numery paczek nie są unikalne, używam prefiksów pozycyjnych")
        return [f"w{index}" for index in range(len(packages))]
    return labels


def _read_header(archive: zipfile.ZipFile, name: str) -> list[str] | None:
    with archive.open(name) as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        for row in csv.reader(stream):
            return row
    return None


def _iter_rows(archive: zipfile.ZipFile, name: str):
    """Strumieniowo, wiersz po wierszu — stop_times.txt to setki MB tekstu."""
    with archive.open(name) as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.reader(stream)
        next(reader, None)  # nagłówek zweryfikowany osobno
        yield from reader


def _collect_headers(
    archives: list[zipfile.ZipFile], packages: list[Package]
) -> dict[str, list[str]]:
    """Zbiera nagłówki i twardo pilnuje ich zgodności między paczkami.

    Cicha zmiana schematu u źródła jest gorsza niż nieudany przebieg: scalony plik
    wyglądałby poprawnie, a miałby poprzesuwane kolumny.
    """
    headers: dict[str, list[str]] = {}
    origin: dict[str, str] = {}

    for archive, package in zip(archives, packages):
        for name in archive.namelist():
            if name.endswith("/"):
                continue
            header = _read_header(archive, name)
            if header is None:
                continue
            known = headers.get(name)
            if known is None:
                headers[name] = header
                origin[name] = package.filename
            elif known != header:
                raise MergeError(
                    f"{name}: różne nagłówki w paczkach {origin[name]} i {package.filename}\n"
                    f"  {origin[name]}: {','.join(known)}\n"
                    f"  {package.filename}: {','.join(header)}"
                )
    return headers


def _mode_for(name: str, header: list[str]) -> tuple[str, str | None]:
    """Zwraca (tryb, kolumna). Tryb wynika z zawartości nagłówka, więc nowe tabele
    rozszerzeń GZM obsłużą się same."""
    if name in GROUP_DEDUP and GROUP_DEDUP[name] in header:
        return "group", GROUP_DEDUP[name]
    if name in PK_DEDUP and PK_DEDUP[name] in header:
        return "pk", PK_DEDUP[name]
    if any(column in header for column in PREFIXED_COLUMNS):
        # Po prefiksowaniu identyfikatory są unikalne z definicji — nie ma czego deduplikować.
        return "prefix", None
    return "row", None


def _write_feed_info(
    out: zipfile.ZipFile,
    archives: list[zipfile.ZipFile],
    header: list[str],
    window: FeedWindow,
    labels: list[str],
    stamp: tuple[int, int, int, int, int, int],
) -> None:
    template: dict[str, str] = {}
    for archive in archives:
        if "feed_info.txt" not in archive.namelist():
            continue
        raw = archive.read("feed_info.txt").decode("utf-8-sig", errors="replace")
        rows = list(csv.DictReader(io.StringIO(raw)))
        if rows:
            template = dict(rows[0])
            break

    template["feed_start_date"] = f"{window.start:%Y%m%d}"
    template["feed_end_date"] = f"{window.end:%Y%m%d}"
    template["feed_version"] = "merged:" + "+".join(labels)

    # Bez tych kolumn nadpisane wartości zniknęłyby przy zapisie wg nagłówka.
    columns = list(header)
    for required in ("feed_start_date", "feed_end_date", "feed_version"):
        if required not in columns:
            columns.append(required)

    with out.open(zip_entry("feed_info.txt", stamp), "w") as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8", newline="")
        writer = csv.writer(stream, **CSV_DIALECT)
        writer.writerow(columns)
        writer.writerow([template.get(column, "") for column in columns])
        stream.flush()
        stream.detach()


def merge(packages: list[Package], dest: Path) -> MergeStats:
    """Scala paczki w jeden plik ZIP pod `dest`.

    Zakłada, że okna paczek są rozłączne — o to dba `gtfs.chain_from_today`.
    Paczki zachodzące na siebie zdublowałyby kursy w dniach wspólnych.
    """
    if not packages:
        raise MergeError("brak paczek do scalenia")
    if len(packages) == 1:
        raise MergeError("scalanie jednej paczki nie ma sensu — użyj innej polityki")

    ordered = sorted(packages, key=lambda package: (package.window.start, package.window.end))
    labels = _labels(ordered)
    window = FeedWindow(
        start=min(package.window.start for package in ordered),
        end=max(package.window.end for package in ordered),
    )
    stats = MergeStats()
    stamp = (window.start.year, window.start.month, window.start.day, 0, 0, 0)

    archives = [zipfile.ZipFile(package.path) for package in ordered]
    try:
        headers = _collect_headers(archives, ordered)
        plan = _plan_trips(archives, labels, headers)
        stats.kept_trip_ids = len(plan.owner)
        if plan.combined:
            headers.setdefault("calendar_dates.txt", CALENDAR_DATES_HEADER)
        dest.parent.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(
            dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as out:
            for name in sorted(headers):
                if name in GENERATED:
                    continue
                header = headers[name]
                mode, key_column = _mode_for(name, header)
                _merge_table(
                    out, archives, labels, name, header, mode, key_column, stamp, stats, plan
                )

            _write_feed_info(
                out,
                archives,
                headers.get("feed_info.txt", DEFAULT_FEED_INFO),
                window,
                labels,
                stamp,
            )
    finally:
        for archive in archives:
            archive.close()

    log.info(
        "scalono %d paczek (%s) -> %s, %.1f MB, %d kursów, %d z trip_id źródła",
        len(ordered),
        "+".join(labels),
        dest.name,
        dest.stat().st_size / 1e6,
        stats.rows.get("trips.txt", 0),
        stats.kept_trip_ids,
    )
    for table, count in stats.conflicts.items():
        fields = stats.conflict_fields.get(table, Counter())
        log.warning(
            "%s: %d rekordów miało różne warianty między paczkami "
            "(wybrano najczęstszy); różnice w polach: %s",
            table,
            count,
            ", ".join(f"{column} x{number}" for column, number in fields.most_common()) or "—",
        )
    for table, count in stats.skipped.items():
        log.warning("%s: pominięto %d wierszy o złej liczbie kolumn", table, count)
    return stats


def _merge_table(
    out: zipfile.ZipFile,
    archives: list[zipfile.ZipFile],
    labels: list[str],
    name: str,
    header: list[str],
    mode: str,
    key_column: str | None,
    stamp: tuple[int, int, int, int, int, int],
    stats: MergeStats,
    plan: TripPlan,
) -> None:
    prefix_indexes = [
        header.index(column) for column in PREFIXED_COLUMNS if column in header
    ]
    trip_index = header.index("trip_id") if "trip_id" in header else -1
    service_index = header.index("service_id") if "service_id" in header else -1
    key_index = header.index(key_column) if key_column else -1

    if mode == "pk":
        rows = _vote(archives, name, header, key_index, stats)
        _write_rows(out, name, header, stamp, rows, stats)
        return

    # Porównujemy całe wiersze, nie skróty — tabele w trybie "row" są małe,
    # a skrót mógłby po cichu zgubić rekord.
    seen_rows: set[tuple[str, ...]] = set()
    emitted_groups: set[str] = set()

    with out.open(zip_entry(name, stamp), "w") as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8", newline="", write_through=False)
        writer = csv.writer(stream, **CSV_DIALECT)
        writer.writerow(header)

        for archive, label in zip(archives, labels):
            if name not in archive.namelist():
                continue
            group_ids: set[str] = set()

            for row in _iter_rows(archive, name):
                if len(row) != len(header):
                    stats.skipped[name] += 1
                    continue

                if mode == "prefix":
                    trip = row[trip_index] if trip_index >= 0 else None
                    if trip in plan.owner:
                        # Ten sam kurs w kilku paczkach: wiersze raz, z paczki-właściciela.
                        if plan.owner[trip] != label:
                            continue
                        if service_index >= 0:
                            row[service_index] = plan.service[trip]
                    else:
                        for index in prefix_indexes:
                            row[index] = f"{label}_{row[index]}"

                elif mode == "group":
                    group = row[key_index]
                    if group in emitted_groups:
                        continue
                    # Do zbioru globalnego dopiero po całej paczce, żeby nie uciąć
                    # jej własnych kolejnych punktów tego samego kształtu.
                    group_ids.add(group)

                elif mode == "row":
                    current = tuple(row)
                    if current in seen_rows:
                        continue
                    seen_rows.add(current)

                writer.writerow(row)
                stats.rows[name] += 1

            emitted_groups |= group_ids

        if name == "calendar_dates.txt":
            for service, days in plan.combined.items():
                for day in sorted(days):
                    row = [""] * len(header)
                    row[header.index("service_id")] = service
                    row[header.index("date")] = day
                    row[header.index("exception_type")] = "1"
                    writer.writerow(row)
                    stats.rows[name] += 1

        stream.flush()
        stream.detach()


def _plan_trips(
    archives: list[zipfile.ZipFile], labels: list[str], headers: dict[str, list[str]]
) -> TripPlan:
    """Wybiera kursy, które mogą zachować ``trip_id`` źródła.

    Kurs kwalifikuje się, gdy jego wiersze w standardowych tabelach z ``trip_id``
    (trips, stop_times, frequencies…) są w każdej paczce takie same, z pominięciem
    ``service_id``. Porównujemy skróty, bo stop_times.txt to setki MB.
    """
    tables = [
        name
        for name in sorted(headers)
        if "trip_id" in headers[name] and not name.endswith("_ext.txt")
    ]
    digests: dict[str, dict[str, bytes]] = {}
    services: dict[str, dict[str, str]] = {}
    days: dict[str, set[str]] = {}

    for archive, label in zip(archives, labels):
        current = {}
        for name in tables:
            if name not in archive.namelist():
                continue
            header = headers[name]
            trip_index = header.index("trip_id")
            service_index = header.index("service_id") if "service_id" in header else -1
            for row in _iter_rows(archive, name):
                if len(row) != len(header):
                    continue
                trip = row[trip_index]
                if service_index >= 0:
                    if name == "trips.txt":
                        services.setdefault(trip, {})[label] = row[service_index]
                    del row[service_index]
                digest = current.get(trip)
                if digest is None:
                    digest = current[trip] = hashlib.sha1()
                digest.update(("\x1f".join([name, *row]) + "\n").encode())
        for trip, digest in current.items():
            digests.setdefault(trip, {})[label] = digest.digest()
        for service, dates in _service_dates(archive).items():
            days[f"{label}_{service}"] = dates

    plan = TripPlan()
    for trip, by_label in digests.items():
        own = services.get(trip, {})
        if len(set(by_label.values())) != 1 or own.keys() != by_label.keys():
            continue
        parts = [f"{label}_{service}" for label, service in own.items()]
        plan.owner[trip] = next(iter(own))
        plan.service[trip] = "+".join(parts)
        if len(parts) > 1 and plan.service[trip] not in plan.combined:
            plan.combined[plan.service[trip]] = set().union(
                *(days.get(part, set()) for part in parts)
            )
    return plan


def _service_dates(archive: zipfile.ZipFile) -> dict[str, set[str]]:
    """Dni kursowania każdego service_id paczki: calendar.txt plus wyjątki."""
    result: dict[str, set[str]] = {}
    for row in read_table(archive, "calendar.txt"):
        day = datetime.strptime(row["start_date"], "%Y%m%d").date()
        end = datetime.strptime(row["end_date"], "%Y%m%d").date()
        dates = result.setdefault(row["service_id"], set())
        while day <= end:
            if row.get(WEEKDAYS[day.weekday()]) == "1":
                dates.add(f"{day:%Y%m%d}")
            day += timedelta(days=1)
    for row in read_table(archive, "calendar_dates.txt"):
        dates = result.setdefault(row["service_id"], set())
        if row.get("exception_type") == "1":
            dates.add(row["date"])
        elif row.get("exception_type") == "2":
            dates.discard(row["date"])
    return result


def _vote(
    archives: list[zipfile.ZipFile],
    name: str,
    header: list[str],
    key_index: int,
    stats: MergeStats,
) -> list[tuple[str, ...]]:
    """Dla każdego klucza wybiera wersję wiersza występującą w największej
    liczbie paczek. Przy remisie wygrywa napotkana pierwsza (Counter zachowuje
    kolejność wstawiania).

    Tabele w tym trybie mają setki albo tysiące wierszy, więc trzymanie ich
    w pamięci nic nie kosztuje — w odróżnieniu od stop_times.txt, które idzie
    strumieniowo.
    """
    votes: dict[str, Counter] = {}
    order: list[str] = []

    for archive in archives:
        if name not in archive.namelist():
            continue
        for row in _iter_rows(archive, name):
            if len(row) != len(header):
                stats.skipped[name] += 1
                continue
            key = row[key_index]
            if key not in votes:
                votes[key] = Counter()
                order.append(key)
            votes[key][tuple(row)] += 1

    chosen: list[tuple[str, ...]] = []
    for key in order:
        variants = votes[key]
        winner, _ = variants.most_common(1)[0]
        if len(variants) > 1:
            stats.conflicts[name] += 1
            for other in variants:
                if other == winner:
                    continue
                stats.conflict_fields.setdefault(name, Counter()).update(
                    column
                    for column, kept, dropped in zip(header, winner, other)
                    if kept != dropped
                )
        chosen.append(winner)
    return chosen


def _write_rows(
    out: zipfile.ZipFile,
    name: str,
    header: list[str],
    stamp: tuple[int, int, int, int, int, int],
    rows: list[tuple[str, ...]],
    stats: MergeStats,
) -> None:
    with out.open(zip_entry(name, stamp), "w") as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8", newline="", write_through=False)
        writer = csv.writer(stream, **CSV_DIALECT)
        writer.writerow(header)
        writer.writerows(rows)
        stats.rows[name] += len(rows)
        stream.flush()
        stream.detach()
