"""GTFS-RT Service Alerts kolei z API PKP PLK (/disruptions) dla krajowego GTFS mkuran.pl.

Utrudnienie PLK podaje pary (kurs, stacja) w affectedRoutes; każda para to jeden
informed_entity z trip_id, start_date i stop_id. W planerze ODT taki selektor
(StopOnTrip) liczy się i dla kursu, i dla stacji, więc alerty stacyjne nie potrzebują
osobnych selektorów: te oznaczałyby też pociągi, których utrudnienie nie dotyczy.

API nie podaje okresu ważności utrudnienia, tylko daty kursów. active_period to więc
czas dotkniętych kursów, które jeszcze nie skończyły: od początku dnia rozkładowego
najwcześniejszego do rozkładowego końca najpóźniejszego. Bez tego jutrzejsza komunikacja zastępcza byłaby
aktywna już dziś.

Przyczyna i skutek tylko tam, gdzie wynikają wprost z nazwy typu w słowniku API;
reszta zostaje UNKNOWN. Treść komunikatu: PKP Polskie Linie Kolejowe S.A.
"""

from __future__ import annotations

import datetime as dt
import re

from google.transit import gtfs_realtime_pb2 as rt

from .vehicles import day_base

#: Jak FINISHED_GRACE_S w plk.py: kurs wypada z alertu 10 min po rozkładowym końcu, alert
#: razem z ostatnim kursem. Inaczej ok. 2/3 selektorów to kursy z wczoraj (dateFrom).
FINISHED_GRACE_S = 600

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
CODE_RE = re.compile(r"^utr_[0-9]+$")
SENTENCE_RE = re.compile(r"(?<=\.) ")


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


def build_alerts(static, disruptions, types, now, stats):
    """Lista słowników alertu z /disruptions/shortened (pole ds), posortowana po id."""
    out = []
    for d in disruptions:
        message = (d.get("msg") or "").strip()
        code = d.get("tc") or (message if CODE_RE.match(message) else "")
        selectors, start = set(), None
        for r in d.get("ar") or []:
            try:
                od = dt.date.fromisoformat(r["od"][:10])
            except (KeyError, ValueError):
                stats["alert: błędna para"] += 1
                continue
            trip, _how = static.trip(r.get("sid"), r.get("oid"), od)
            stop = trip and next((s for s in trip["st"] if s[1] == r.get("seq")), None)
            if not stop:
                stats["alert: para niedopasowana"] += 1
                continue
            base = day_base(f"{trip['gtfs_date']:%Y%m%d}")
            if base + static.end.get(stop[2], 0) < now - FINISHED_GRACE_S:
                stats["alert: kurs zakończony"] += 1
                continue
            selectors.add((stop[2], f"{trip['gtfs_date']:%Y%m%d}", stop[6]))
            start = base if start is None else min(start, base)
        if not selectors:
            stats["alert bez trwających kursów"] += 1
            continue
        end = max(day_base(d) + static.end.get(t, 0) for t, d, _ in selectors)
        header, description = texts(message, bool(d.get("tc")), types)
        out.append(
            {
                "id": str(d["id"]),
                "header": header,
                "description": description,
                "cause": CAUSE.get(code),
                "effect": EFFECT.get(code),
                "start": start,
                "end": end,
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
            sel.stop_id = stop_id
        if a["cause"] is not None:
            al.cause = a["cause"]
        if a["effect"] is not None:
            al.effect = a["effect"]
        al.header_text.translation.add(text=a["header"], language="pl")
        if a["description"]:
            al.description_text.translation.add(text=a["description"], language="pl")
    return m
