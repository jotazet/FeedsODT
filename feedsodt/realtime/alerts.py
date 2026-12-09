"""GTFS-RT Service Alerts kolei z API PKP PLK (/disruptions) dla krajowego GTFS mkuran.pl.

Utrudnienie PLK podaje pary (kurs, stacja) w affectedRoutes; każda para to jeden
informed_entity z trip_id, start_date i stop_id. Według GTFS-RT pola selektora łączy AND,
więc taki alert dotyczy kursu tylko na tej stacji: OTP pokazuje go na odcinku podróży,
który przez nią jedzie, ale nie przy kursie jako całości. Selektor samego kursu (bez
stop_id) dostaje więc:
  * kurs (odcinek _LEGn), którego wszystkie postoje są w utrudnieniu, np. autobus
    komunikacji zastępczej; jak w GTFS-RT Best Practices, które każą oznaczyć linię
    zamiast każdego jej przystanku. Kurs objęty częściowo zostaje z parami (kurs, stacja).
  * wszystkie odcinki pociągu z utrudnienia, którego komunikat to sam kod typu
    (np. „utr_48" Kolizja ze zwierzętami): to przyczyna opóźnienia pociągu, a stacja
    z pary mówi tylko, gdzie ją zgłoszono. Przy stacji alert udawałby jej problem,
    a pasażer wsiadający dalej nie wiedziałby, czemu pociąg jest opóźniony. Nie dotyczy
    typów ze skutkiem na odcinku (EFFECT), np. komunikacji zastępczej.
Selektorów samej stacji nie ma: oznaczałyby też pociągi, których utrudnienie nie dotyczy.
Para ze stacją, przez którą pociąg przejeżdża bez postoju, poza przyczyną opóźnienia
przepada: nie ma jej w stop_times, a przypięcie sąsiednich postojów oznaczałoby też
jadących w przeciwną stronę (GTFS-RT nie ma selektora „przejazd przez odcinek").

Ten sam odcinek z autobusem PLK zgłasza często dwoma utrudnieniami: „pociąg został
odwołany, wprowadzono komunikację zastępczą" (utr_31) i „obowiązuje komunikacja
zastępcza" (utr_32); 09.12.2026 miało tak 105 ze 146 pociągów z więcej niż jednym
alertem. Pociąg, którego postoje z obu utrudnień się pokrywają, zostaje tylko w pierwszym
(pełniejsza treść), z selektorami z obu.

API nie podaje okresu ważności utrudnienia, tylko daty kursów. active_period to więc
czas dotkniętych kursów, które jeszcze nie skończyły: od początku dnia rozkładowego
najwcześniejszego do rozkładowego końca najpóźniejszego. Bez tego jutrzejsza komunikacja
zastępcza byłaby aktywna już dziś. Kurs wypada z alertu tak jak z TripUpdates
(FINISHED_GRACE_S), alert razem z ostatnim kursem; inaczej ok. 2/3 selektorów to kursy
z wczoraj.

Przyczyna i skutek tylko tam, gdzie wynikają wprost z nazwy typu w słowniku API;
reszta zostaje UNKNOWN. Treść komunikatu: PKP Polskie Linie Kolejowe S.A.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
from collections import defaultdict
from pathlib import Path

from google.transit import gtfs_realtime_pb2 as rt

from .plk import FINISHED_GRACE_S, RateLimited, TUBuilder, ymd
from .vehicles import TZ, day_base, write_feed

log = logging.getLogger(__name__)

A = rt.Alert
_CAUSES = {
    A.ACCIDENT: (1, 2, 3, 48, 71, 72),
    A.WEATHER: (7, 8, 61),
    A.TECHNICAL_PROBLEM: (10, 11, 12, 13, 15, 37, 38, 39, 40, 41, 42, 43, 62, 74),
    A.STRIKE: (30, 35, 60),
    A.MEDICAL_EMERGENCY: (45,),
    A.POLICE_ACTIVITY: (46,),
    A.CONSTRUCTION: (23,),
    A.MAINTENANCE: (19, 20),
}
CAUSE = {f"utr_{n:02d}": cause for cause, ns in _CAUSES.items() for n in ns}
EFFECT = {
    "utr_31": A.MODIFIED_SERVICE,  # odwołany na odcinku, komunikacja zastępcza
    "utr_32": A.MODIFIED_SERVICE,  # komunikacja zastępcza na odcinku
    "utr_98": A.NO_SERVICE,  # stacja odwołana
    "utr_99": A.NO_SERVICE,  # odwołany na odcinku
}
#: Para typów o tym samym odcinku: pociąg z DUPLICATE przechodzi do alertu KEPT.
KEPT, DUPLICATE = "utr_31", "utr_32"
CODE_RE = re.compile(r"^utr_[0-9]+$")
#: Koniec zdania: kropka i spacja, ale nie po skrótach z komunikatów PLK („przez st. Warszawa").
SENTENCE_RE = re.compile(r"(?<=\.)(?<!\bst\.)(?<!\bok\.)(?<!\bnr\.)(?<!\bul\.)(?<!\bgodz\.) ")
#: Ponowna próba pobrania słownika typów (ok. 1 MB) po błędzie, nie co przebieg.
TYPES_RETRY_S = 3600


def texts(message, typed, types):
    """(nagłówek, opis). Część komunikatów to sam kod typu (np. 'utr_48'): wtedy
    nagłówkiem jest nazwa ze słownika, bez opisu. Komunikat z kodem typu (np. komunikacja
    zastępcza) zaczyna się zdaniem, które mówi wszystko; komunikat bez kodu to
    „Miejsce. Przyczyna. Skutki...", więc nagłówkiem są dwa pierwsze zdania."""
    message = " ".join(message.split())  # API wstawia czasem po dwie spacje
    if CODE_RE.match(message):
        return types.get(message, message), ""
    header = " ".join(SENTENCE_RE.split(message)[: 1 if typed else 2])
    return header, ("" if header == message else message)


def build_alerts(static, disruptions, types, now, stats, actual_end=None):
    """Lista słowników alertu z /disruptions/shortened (pole ds), posortowana po id.
    Selektor to (trip_id, start_date, stop_id); stop_id "" = cały kurs.
    actual_end: (trip_id, start_date) -> rzeczywisty koniec kursu z TripUpdates; kurs
    opóźniony zostaje w alercie do późniejszego z końców, tak jak w TripUpdates."""
    actual_end = actual_end or {}
    by_pseq = {}  # id(kurs) -> pseq -> postoje; stacja łącząca odcinki jest w obu
    stops_of = {}  # trip_id odcinka -> zbiór jego stop_id; wypełnia go budowa by_pseq
    found = []  # (utrudnienie, komunikat, kod, pociągi)
    for d in disruptions:
        message = (d.get("msg") or "").strip()
        bare_code = bool(CODE_RE.match(message))
        code = d.get("tc") or (message if bare_code else "")
        whole_train = bare_code and code not in EFFECT
        trains = {}  # (id(kurs), data) -> [selektory, koniec]
        for r in d.get("ar") or []:
            try:
                od = ymd(r["od"])
            except (KeyError, ValueError):
                stats["alert: błędna para"] += 1
                continue
            trip, _how = static.trip(r.get("sid"), r.get("oid"), od)
            if trip is None:
                stats["alert: para niedopasowana"] += 1
                continue
            index = by_pseq.get(id(trip))
            if index is None:
                index = by_pseq[id(trip)] = defaultdict(list)
                for s in trip["st"]:
                    index[s.pseq].append(s)
                    stops_of.setdefault(s.tid, set()).add(s.stop_id)
            # Przyczyna opóźnienia: każdy postój pociągu, więc niżej każdy odcinek w całości.
            # Stacja z pary bywa wtedy przejazdem bez postoju, którego nie ma w stop_times
            # (plk_sequence liczy też przejazdy).
            stops = trip["st"] if whole_train else index.get(r.get("seq"))
            if not stops:
                stats["alert: para niedopasowana"] += 1
                continue
            date = f"{trip['gtfs_date']:%Y%m%d}"
            for stop in stops:
                end = max(static.end_at(stop.tid, date), actual_end.get((stop.tid, date), 0))
                if end < now - FINISHED_GRACE_S:
                    stats["alert: kurs zakończony"] += 1
                    continue
                train = trains.setdefault((id(trip), date), [set(), 0])
                train[0].add((stop.tid, date, stop.stop_id))
                train[1] = max(train[1], end)
        found.append((d, message, code, trains))
    # Ten sam odcinek pociągu w dwóch utrudnieniach: jeden alert z selektorami z obu.
    kept = defaultdict(list)
    for _d, _message, code, trains in found:
        if code == KEPT:
            for key, train in trains.items():
                kept[key].append(train)
    for _d, _message, code, trains in found:
        if code != DUPLICATE:
            continue
        for key in trains.keys() & kept.keys():
            selectors, end = trains[key]
            for train in kept[key]:
                if train[0] & selectors:
                    train[0] |= selectors
                    train[1] = max(train[1], end)
                    del trains[key]
                    stats["alert: odcinek w drugim utrudnieniu"] += 1
                    break
    out = []
    for d, message, code, trains in found:
        selectors, ends = set(), {}
        for (_trip, date), (train_selectors, end) in trains.items():
            selectors |= train_selectors
            ends[date] = max(ends.get(date, 0), end)
        # Kurs z każdym postojem w utrudnieniu: jeden selektor kursu zamiast par.
        covered = defaultdict(set)
        for tid, date, stop_id in selectors:
            covered[tid, date].add(stop_id)
        for (tid, date), stop_ids in covered.items():
            if stop_ids >= stops_of[tid]:
                selectors -= {(tid, date, s) for s in stop_ids}
                selectors.add((tid, date, ""))
                stats["alert: kurs w całości"] += 1
        if not selectors:
            stats["alert bez trwających kursów"] += 1
            continue
        header, description = texts(message, bool(d.get("tc")), types)
        out.append(
            {
                "id": str(d["id"]),
                "header": header,
                "description": description,
                "cause": CAUSE.get(code),
                "effect": EFFECT.get(code),
                "start": day_base(min(ends)),
                "end": max(ends.values()),
                "selectors": sorted(selectors),
            }
        )
        stats["alert"] += 1
    return sorted(out, key=lambda a: a["id"])


def to_feed(alerts, ts):
    m = rt.FeedMessage()
    m.header.gtfs_realtime_version = "2.0"
    m.header.incrementality = rt.FeedHeader.FULL_DATASET
    m.header.timestamp = ts
    for a in alerts:
        e = m.entity.add()
        e.id = a["id"]
        al = e.alert
        p = al.active_period.add()
        p.start, p.end = a["start"], a["end"]
        for trip_id, start_date, stop_id in a["selectors"]:
            sel = al.informed_entity.add()
            sel.trip.trip_id, sel.trip.start_date = trip_id, start_date
            if stop_id:
                sel.stop_id = stop_id
        if a["cause"] is not None:
            al.cause = a["cause"]
        if a["effect"] is not None:
            al.effect = a["effect"]
        al.header_text.translation.add(text=a["header"], language="pl")
        if a["description"]:
            al.description_text.translation.add(text=a["description"], language="pl")
    return m


class AlertsBuilder:
    """Alerty w przebiegu TU: ten sam klient API (odstępy, limit) i statyczny GTFS."""

    def __init__(self, tu: TUBuilder):
        self.tu = tu
        self.types, self.types_day = {}, None  # słownik typów utrudnień, raz dziennie
        self.types_try = 0.0

    def run_once(self, out_path: Path) -> None:
        """Po TUBuilder.run_once. Błąd inny niż limit zostawia poprzedni plik i nie
        zatrzymuje TU; plik, który się starzeje, wyłapuje healthcheck."""
        try:
            today = dt.datetime.now(TZ).date()
            days = (today - dt.timedelta(days=1), today + dt.timedelta(days=1))
            # Słowniki to ok. 1 MB (głównie nazwy stacji), samo ds ok. 130 kB.
            fresh_types = self.types_day != today and time.time() - self.types_try >= TYPES_RETRY_S
            if fresh_types:
                self.types_try = time.time()
            r = self.tu.api.disruptions(*days, dictionaries=fresh_types)
            if fresh_types:
                self.types, self.types_day = r.get("dt") or self.types, today
            ds = r.get("ds") or []
            stats = defaultdict(int)
            now = int(time.time())
            found = build_alerts(self.tu.static, ds, self.types, now, stats, self.tu.actual_end)
            feed = to_feed(found, now)
            write_feed(feed, out_path)
            log.info(
                "alerty: %d utrudnień z API -> %d encji; %s",
                len(ds),
                len(feed.entity),
                dict(stats),
            )
        except RateLimited:
            raise
        except Exception as ex:
            log.error("błąd alertów: %r", ex)
