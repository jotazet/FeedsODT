"""GTFS-RT kolei (feedsodt/realtime): TripUpdates i alerty z API PLK, dopasowanie pozycji.

Bez sieci: krajowy GTFS to mała sztuczna paczka w tmp_path, odpowiedzi API to słowniki
w kształcie /operations/shortened i /disruptions/shortened.
"""

import datetime as dt
import zipfile
from collections import defaultdict

import pytest
from google.transit import gtfs_realtime_pb2 as rt

from feedsodt.realtime import loop
from feedsodt.realtime.plk import PlkStatic, build_updates, expand_number, numbers_of, to_feed
from feedsodt.realtime.vehicles import (
    TZ,
    National,
    day_base,
    match_by_id,
    match_fallback,
    train_numbers,
)

DAY = dt.date(2026, 11, 18)
D = "20261118"


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text.strip() + "\n")
    return path


@pytest.fixture
def national_zip(tmp_path):
    """Trzy kursy KS 1234 (dziś i wczoraj) i 1236 na linii A-B-C, jeden IC po północy."""
    return _zip(
        tmp_path / "polish_trains.zip",
        {
            "feed_info.txt": """
feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version
x,https://example.invalid,pl,20261101,20261231,v1
""",
            "agency.txt": """
agency_id,agency_name,agency_url,agency_timezone
KS,Koleje Śląskie,https://example.invalid,Europe/Warsaw
IC,PKP Intercity,https://example.invalid,Europe/Warsaw
""",
            "routes.txt": """
route_id,agency_id,route_short_name,route_type
R1,KS,S1,2
R2,IC,IC,2
""",
            "stops.txt": """
stop_id,stop_name,stop_lat,stop_lon
1000,A,50.00,19.00
2000,B,50.10,19.10
3000,C,50.20,19.20
4000,D,51.00,20.00
""",
            "calendar.txt": """
service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date
""",
            "calendar_dates.txt": """
service_id,date,exception_type
PLK_1,20261118,1
PLK_1,20261117,1
PLK_2+1D,20261119,1
""",
            "trips.txt": """
route_id,service_id,trip_id,trip_short_name,plk_train_number
R1,PLK_1,PLK_KS_100_1,1234,
R1,PLK_1,PLK_KS_101_1,1236,
R2,PLK_2+1D,PLK_IC_200_2,5678,
""",
            "stop_times.txt": """
trip_id,arrival_time,departure_time,stop_id,stop_sequence,plk_sequence,platform,track
PLK_KS_100_1,08:00:00,08:00:00,1000,1,1,1,2
PLK_KS_100_1,08:30:00,08:31:00,2000,2,2,,
PLK_KS_100_1,09:00:00,09:00:00,3000,3,3,,
PLK_KS_101_1,10:00:00,10:00:00,1000,1,1,,
PLK_KS_101_1,10:30:00,10:31:00,2000,2,2,,
PLK_KS_101_1,11:00:00,11:00:00,3000,3,3,,
PLK_IC_200_2,00:10:00,00:10:00,1000,1,1,,
PLK_IC_200_2,00:40:00,00:40:00,2000,2,2,,
""",
        },
    )


# ───────────────────────── numery pociągów ─────────────────────────


def test_train_numbers():
    assert expand_number("69304/5") == ["69304", "69305"]
    assert numbers_of({"trip_short_name": "11276 Kwisa", "plk_train_number": "11276/7"}) == [
        "11276",
        "11277",
    ]
    assert train_numbers("69304/5 Kwisa") == {69304, 69305}
    assert train_numbers("11276/11277") == {11276, 11277}
    assert train_numbers("Kwisa") == set()


# ───────────────────────── TripUpdates ─────────────────────────


def _plk_static(national_zip):
    return PlkStatic(national_zip, [DAY - dt.timedelta(days=1), DAY])


def test_build_updates_maps_times_skipped_stops_and_confirmation(national_zip):
    static = _plk_static(national_zip)
    stats = defaultdict(int)
    trains = [
        {
            "od": "2026-11-18",
            "sid": 100,
            "oid": 1,
            "st": [
                {"psn": 1, "asn": 1, "id": 1000, "ad": "2026-11-18T08:02:00", "cf": True},
                {"psn": 2, "asn": 2, "id": 2000, "cn": True},
                {"psn": 3, "asn": 3, "id": 3000, "aa": "2026-11-18T09:05:00+01:00"},
            ],
        }
    ]
    [update] = build_updates(static, trains, stats)
    assert update["trip_id"] == "PLK_KS_100_1" and update["start_date"] == D
    feed = to_feed([update], 1)
    stu = feed.entity[0].trip_update.stop_time_update
    assert [s.stop_sequence for s in stu] == [1, 2, 3]
    assert stu[0].departure.time == int(dt.datetime(2026, 11, 18, 8, 2, tzinfo=TZ).timestamp())
    assert stu[0].departure.uncertainty == 0  # potwierdzony
    assert stu[1].schedule_relationship == rt.TripUpdate.StopTimeUpdate.SKIPPED
    assert stu[2].arrival.uncertainty == 1  # prognoza
    assert stats["dopasowane (id)"] == 1


def test_build_updates_day_offset_cancellation_and_unmatched(national_zip):
    static = _plk_static(national_zip)
    stats = defaultdict(int)
    trains = [
        # Kurs PLK z 18.11, który w GTFS jest usługą 19.11 (PLK_2+1D).
        {"od": "2026-11-18", "sid": 200, "oid": 2, "st": [], "s": "X"},
        {"od": "2026-11-18", "sid": 999, "oid": 9, "st": []},
        {"od": "2027-03-01", "sid": 100, "oid": 1, "st": []},
    ]
    [update] = build_updates(static, trains, stats)
    assert update["cancelled"] and update["start_date"] == "20261119"
    feed = to_feed([update], 1)
    assert feed.entity[0].trip_update.trip.schedule_relationship == rt.TripDescriptor.CANCELED
    assert stats["niedopasowane"] == 1 and stats["poza zakresem dat GTFS"] == 1


def test_build_updates_detour_uses_fallback_stops(national_zip):
    static = _plk_static(national_zip)
    stats = defaultdict(int)
    trains = [
        {
            "od": "2026-11-18",
            "sid": 100,
            "oid": 1,
            "st": [
                {"psn": 1, "asn": 1, "id": 1000, "ad": "2026-11-18T08:00:00"},
                {"psn": 2, "asn": 2, "id": 4000, "aa": "2026-11-18T09:30:00"},
            ],
        }
    ]
    [update] = build_updates(static, trains, stats)
    feed = to_feed([update], 1)
    tu = feed.entity[0].trip_update
    assert tu.trip.schedule_relationship == rt.TripDescriptor.REPLACEMENT
    assert [s.stop_id for s in tu.stop_time_update] == ["1000_FALLBACK", "4000_FALLBACK"]
    assert stats["objazd"] == 1


def _times_after_fix(national_zip, stops):
    """Czasy (HH:MM) kursu PLK_KS_100_1 po build_updates, kolejno przyjazd/odjazd."""
    stats = defaultdict(int)
    train = {"od": "2026-11-18", "sid": 100, "oid": 1, "st": []}
    for psn, (sid, aa, ad) in enumerate(stops, start=1):
        s = {"psn": psn, "asn": psn, "id": sid, "cf": True}
        if aa:
            s["aa"] = f"2026-11-18T{aa}:00"
        if ad:
            s["ad"] = f"2026-11-18T{ad}:00"
        train["st"].append(s)
    [update] = build_updates(_plk_static(national_zip), [train], stats)
    stu = to_feed([update], 1).entity[0].trip_update.stop_time_update
    hhmm = [
        dt.datetime.fromtimestamp(getattr(u, ev).time, TZ).strftime("%H:%M")
        for u in stu
        for ev in ("arrival", "departure")
        if u.HasField(ev)
    ]
    return hhmm, stu, stats["czasy cofnięte -> poprawione"]


def test_time_going_back_fixes_only_the_outlier(national_zip):
    # Zawyżony przyjazd na B: poprawiony on, a nie odjazd z B i przyjazd na C.
    hhmm, stu, fixed = _times_after_fix(
        national_zip, [(1000, None, "08:00"), (2000, "09:40", "08:31"), (3000, "09:00", None)]
    )
    assert hhmm == ["08:00", "08:31", "08:31", "09:00"]
    assert fixed == 1
    assert stu[1].arrival.uncertainty == 1  # już nie potwierdzony
    assert stu[0].departure.uncertainty == 0  # czasów w porządku nie rusza


def test_time_going_back_raises_a_stale_low_time(national_zip):
    # Opóźniony kurs, a odjazd z B został z rozkładu, przed przyjazdem.
    hhmm, _, fixed = _times_after_fix(
        national_zip,
        [(1000, "08:28", "08:30"), (2000, "09:00", "08:01"), (3000, "09:30", None)],
    )
    assert hhmm == ["08:28", "08:30", "09:00", "09:00", "09:30"]
    assert fixed == 1


def test_finished_trips_leave_the_feed_after_both_ends(national_zip):
    from feedsodt.realtime.plk import FINISHED_GRACE_S, drop_finished

    static = _plk_static(national_zip)

    def at(day, hh, mm):
        return int(dt.datetime(2026, 11, day, hh, mm, tzinfo=TZ).timestamp())

    def kept(updates, now):
        return [u["trip_id"] for u in drop_finished(static, updates, now, defaultdict(int))]

    # KS 1234: rozkład do 09:00; przyjechał przed czasem, o 08:50.
    early = {"trip_id": "PLK_KS_100_1", "start_date": D,
             "stop_times": [{"stop_sequence": 3, "arrival": at(18, 8, 50)}]}
    # Ten sam kurs opóźniony: przyjazd 10:00.
    late = dict(early, stop_times=[{"stop_sequence": 3, "arrival": at(18, 10, 0)}])
    # IC 5678 odwołany, bez czasów; rozkład do 00:40 dnia 19.11.
    cancelled = {"trip_id": "PLK_IC_200_2", "start_date": "20261119", "stop_times": [],
                 "cancelled": True}
    grace = FINISHED_GRACE_S // 60

    # Przyjechał wcześniej: zostaje do rozkładowego końca (+ zapas).
    assert kept([early], at(18, 8, 55)) == ["PLK_KS_100_1"]
    assert kept([early], at(18, 9, grace - 1)) == ["PLK_KS_100_1"]
    assert kept([early], at(18, 9, grace + 1)) == []
    # Opóźniony: zostaje do rzeczywistego końca (+ zapas).
    assert kept([late], at(18, 10, grace - 1)) == ["PLK_KS_100_1"]
    assert kept([late], at(18, 10, grace + 1)) == []
    # Odwołany: do rozkładowego końca.
    assert kept([cancelled], at(19, 0, 30)) == ["PLK_IC_200_2"]
    assert kept([cancelled], at(19, 0, 40 + grace + 1)) == []


def test_build_updates_matches_by_train_number(national_zip):
    static = _plk_static(national_zip)
    # /schedules/shortened powiązał nieznane (sid, oid) z numerem 1234.
    static.alt[(555, 5, DAY)] = ("KS", "1234", DAY)
    stats = defaultdict(int)
    [update] = build_updates(
        static,
        [{"od": "2026-11-18", "sid": 555, "oid": 5, "st": [{"psn": 1, "asn": 1, "id": 1000}]}],
        stats,
    )
    assert update["trip_id"] == "PLK_KS_100_1"
    assert stats["dopasowane (numer)"] == 1


# ───────────────────────── VehiclePositions ─────────────────────────


def _at(hh, mm, date=D):
    return day_base(date) + hh * 3600 + mm * 60


def _vehicle(trip_id, lat, lon):
    v = rt.VehiclePosition()
    v.trip.trip_id = trip_id
    v.position.latitude, v.position.longitude = lat, lon
    return v


class _SourceStatic:
    def __init__(self, nums, stops=None):
        self.nums, self.stops = nums, stops or {}


def _national(national_zip):
    return National(national_zip, {"KS"}, [str(int(D) - 1), D])


def test_match_by_id_picks_the_trip_running_now(national_zip):
    nat = _national(national_zip)
    src = _SourceStatic({"rt-1": {1234}})
    v = _vehicle("rt-1", 50.05, 19.05)
    # Ten sam numer jedzie wczoraj i dziś: wygrywa kurs w oknie czasowym.
    (match, how, dist), err = match_by_id(nat, src, "KS", v, _at(8, 15), None)
    assert err is None and match == ("PLK_KS_100_1", D)
    assert dist < 1


def test_match_by_id_refuses_a_vehicle_long_after_its_trip(national_zip):
    nat = _national(national_zip)
    src = _SourceStatic({"rt-1": {1234}})
    res, err = match_by_id(nat, src, "KS", _vehicle("rt-1", 50.2, 19.2), _at(12, 0), None)
    assert res is None and "okn" in err


def test_match_by_id_skips_cancelled_trips(national_zip):
    nat = _national(national_zip)
    nat.canceled = {("PLK_KS_100_1", D)}
    src = _SourceStatic({"rt-1": {1234}})
    res, err = match_by_id(nat, src, "KS", _vehicle("rt-1", 50.05, 19.05), _at(8, 15), None)
    assert res is None


def test_match_fallback_publishes_only_an_unambiguous_trip(national_zip):
    nat = _national(national_zip)
    # Bez czasów TU: jeden kurs w pobliżu o 08:15 -> dopasowany po pozycji.
    (match, how, _), err = match_fallback(nat, "KS", _vehicle("x", 50.05, 19.05), _at(8, 15), [])
    assert match == ("PLK_KS_100_1", D) and how == "fallback:pozycja"
    # Daleko od każdego kursu -> nic.
    res, err = match_fallback(nat, "KS", _vehicle("x", 52.0, 21.0), _at(8, 15), [])
    assert res is None


def test_match_fallback_by_times(national_zip):
    nat = _national(national_zip)
    times = [_at(8, 0), _at(8, 30), _at(8, 31)]
    (match, how, _), err = match_fallback(nat, "KS", _vehicle("x", 50.05, 19.05), _at(8, 15), times)
    assert match == ("PLK_KS_100_1", D) and how.startswith("fallback:czasy")


# ───────────────────────── pętla ─────────────────────────


def test_tu_wait_spreads_the_daily_limit_until_midnight():
    now = dt.datetime(2026, 11, 18, 12, 0, tzinfo=TZ)
    plenty = {"limits": {"Daily-Remaining": 20000}, "requests": 3}
    assert loop.next_tu_wait(plenty, 60, now) == 60
    # 12 h do północy, 120 zapytań po 3 -> 40 przebiegów: co 18 minut.
    scarce = {"limits": {"Daily-Remaining": 120}, "requests": 3}
    assert loop.next_tu_wait(scarce, 60, now) == pytest.approx(12 * 3600 / 40)


def test_failure_wait_backs_off_and_waits_for_key_activation():
    assert loop.failure_wait(RuntimeError("HTTP 500"), 0) == (1, 60)
    assert loop.failure_wait(RuntimeError("HTTP 500"), 6) == (6, 30 * 64)
    assert loop.failure_wait(RuntimeError("HTTP 403 PendingActivation"), 3) == (0, 300)


def test_static_copy_refreshes_once_a_day_after_0250(tmp_path, monkeypatch):
    from feedsodt.realtime import vehicles

    def at(day, hh, mm):
        return dt.datetime(2026, 11, day, hh, mm, tzinfo=TZ).timestamp()

    assert vehicles.last_refresh("02:50", at(19, 2, 49)) == at(18, 2, 50)
    assert vehicles.last_refresh("02:50", at(19, 2, 50)) == at(19, 2, 50)
    assert vehicles.last_refresh("02:50", at(19, 23, 0)) == at(19, 2, 50)

    downloads = []
    monkeypatch.setattr(vehicles, "download_to", lambda _s, _u, tmp, _n: downloads.append(tmp.write_bytes(b"x")))
    path = tmp_path / "national.zip"
    path.write_bytes(b"old")
    import os

    os.utime(path, (at(19, 2, 0), at(19, 2, 0)))  # kopia sprzed 02:50
    monkeypatch.setattr(vehicles.time, "time", lambda: at(19, 3, 0))
    vehicles.cached("https://example.invalid/n.zip", path, "02:50")
    assert len(downloads) == 1
    os.utime(path, (at(19, 2, 55), at(19, 2, 55)))  # świeża kopia z dziś
    monkeypatch.setattr(vehicles.time, "time", lambda: at(19, 23, 0))
    vehicles.cached("https://example.invalid/n.zip", path, "02:50")
    assert len(downloads) == 1


def test_vehicle_positions_survive_a_fallback_tu_outage(national_zip, tmp_path, monkeypatch):
    """Bez własnego TU i bez kasznii plik pozycji dalej powstaje (czasy z rozkładu)."""
    import requests

    from feedsodt.realtime import vehicles

    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "national.zip").write_bytes(national_zip.read_bytes())

    def down(_session, _url):
        raise requests.ConnectionError("kasznia leży")

    monkeypatch.setattr(vehicles, "http_get", down)
    cfg = {
        "static_refresh_at": "02:50",
        "national": {"static": "https://example.invalid/n.zip", "rt": "https://example.invalid/rt"},
        "sources": [],
    }
    out = tmp_path / "vp.pb"
    vehicles.VPBuilder(cfg, cache).run_once(out)
    assert out.exists()


def test_healthcheck_watches_trip_updates_and_alerts_only_with_a_key(tmp_path, monkeypatch):
    import os
    import time

    (tmp_path / "rt").mkdir()
    vp, tu = tmp_path / "rt" / loop.VP_FILE, tmp_path / "rt" / loop.TU_FILE
    vp.write_bytes(b"")
    tu.write_bytes(b"")
    old = time.time() - loop.TU_STALE_S - 1
    os.utime(tu, (old, old))
    monkeypatch.setenv("FEEDSODT_OUTPUT_DIR", str(tmp_path))

    def code():
        with pytest.raises(SystemExit) as ex:
            loop.healthcheck()
        return ex.value.code

    monkeypatch.delenv("PKP_PLK_APIKEY", raising=False)
    assert code() == 0
    monkeypatch.setenv("PKP_PLK_APIKEY", "x")
    assert code() == 1  # TripUpdates stoi
    alerts = tmp_path / "rt" / loop.ALERTS_FILE
    tu.write_bytes(b"")
    alerts.write_bytes(b"")
    assert code() == 0
    os.utime(alerts, (old, old))
    assert code() == 1  # alerty stoją
    vp.unlink()
    monkeypatch.delenv("PKP_PLK_APIKEY")
    assert code() == 1  # brak pozycji


def test_shared_tu_expires():
    shared = loop.SharedTU()
    feed = rt.FeedMessage()
    shared.put(feed)
    assert shared.fresh() is feed
    assert shared.fresh(now=shared.at + loop.TU_MAX_AGE_S + 1) is None


# ───────────────────────── alerty ─────────────────────────


def _pair(sid, oid, seq, od="2026-11-18"):
    return {"sid": sid, "oid": oid, "od": od, "stid": 0, "seq": seq}


def test_alert_selects_trip_stops_by_sequence_and_spans_their_trips(national_zip):
    from feedsodt.realtime.alerts import build_alerts, to_feed

    stats = defaultdict(int)
    ds = [
        {
            "id": 7,
            "tc": "utr_32",
            "msg": "Na odcinku od stacji A do stacji C obowiązuje komunikacja zastępcza.",
            # para 2 dwa razy (API potrafi powtórzyć), kurs 1236 na stacji C,
            # kurs spoza GTFS i stacja spoza kursu pomijane
            "ar": [_pair(100, 1, 2), _pair(100, 1, 2), _pair(101, 1, 3), _pair(999, 9, 1),
                   _pair(100, 1, 9)],
        }
    ]
    [alert] = build_alerts(_plk_static(national_zip), ds, {}, _at(7, 0), stats)
    assert alert["selectors"] == [("PLK_KS_100_1", D, "2000"), ("PLK_KS_101_1", D, "3000")]
    assert (alert["start"], alert["end"]) == (day_base(D), _at(11, 0))
    assert stats["alert: para niedopasowana"] == 2

    feed = to_feed([alert], 1)
    a = feed.entity[0].alert
    assert feed.entity[0].id == "7"
    assert a.effect == rt.Alert.MODIFIED_SERVICE and not a.HasField("cause")
    assert a.header_text.translation[0].text == ds[0]["msg"]
    assert a.header_text.translation[0].language == "pl"
    assert not a.description_text.translation  # nagłówek to cały komunikat
    sel = a.informed_entity[1]
    assert (sel.trip.trip_id, sel.trip.start_date, sel.stop_id) == ("PLK_KS_101_1", D, "3000")


def test_alert_texts_code_only_and_free_text():
    from feedsodt.realtime.alerts import texts

    types = {"utr_48": "Kolizja ze zwierzętami"}
    assert texts("utr_48", False, types) == ("Kolizja ze zwierzętami", "")
    assert texts("utr_77", False, types) == ("utr_77", "")  # kod spoza słownika
    free = "Łochów - Tłuszcz.  Wypadek z udziałem zwierzyny. Mogą wystąpić opóźnienia."
    assert texts(free, False, types) == (
        "Łochów - Tłuszcz. Wypadek z udziałem zwierzyny.",
        "Łochów - Tłuszcz. Wypadek z udziałem zwierzyny. Mogą wystąpić opóźnienia.",
    )
    typed = "Na odcinku od stacji A do stacji B pociąg został odwołany. Wprowadzono ZKA."
    assert texts(typed, True, types)[0] == "Na odcinku od stacji A do stacji B pociąg został odwołany."


def test_alert_cause_from_code_in_message(national_zip):
    from feedsodt.realtime.alerts import build_alerts

    ds = [{"id": 1, "msg": "utr_48", "ar": [_pair(100, 1, 1)]}]
    [alert] = build_alerts(_plk_static(national_zip), ds, {}, _at(7, 0), defaultdict(int))
    assert alert["cause"] == rt.Alert.ACCIDENT and alert["effect"] is None


def test_alert_drops_finished_trips_then_the_alert(national_zip):
    from feedsodt.realtime.alerts import FINISHED_GRACE_S, build_alerts

    static = _plk_static(national_zip)
    ds = [{"id": 1, "tc": "utr_32", "msg": "x.", "ar": [_pair(100, 1, 1), _pair(101, 1, 1)]}]
    grace = FINISHED_GRACE_S // 60

    def selected(now):
        found = build_alerts(static, ds, {}, now, defaultdict(int))
        return [t for a in found for t, _, _ in a["selectors"]]

    # KS 1234 do 09:00, KS 1236 do 11:00
    assert selected(_at(9, grace - 1)) == ["PLK_KS_100_1", "PLK_KS_101_1"]
    assert selected(_at(9, grace + 1)) == ["PLK_KS_101_1"]
    assert selected(_at(11, grace + 1)) == []



def test_alert_keeps_a_delayed_trip_until_its_actual_end(national_zip):
    from feedsodt.realtime.alerts import FINISHED_GRACE_S, build_alerts

    static = _plk_static(national_zip)
    ds = [{"id": 1, "msg": "utr_48", "ar": [_pair(100, 1, 3)]}]
    late = _at(10, 0)  # KS 1234 rozkładowo do 09:00, przyjechał o 10:00
    now = late + FINISHED_GRACE_S - 60
    assert build_alerts(static, ds, {}, now, defaultdict(int)) == []
    [alert] = build_alerts(static, ds, {}, now, defaultdict(int), {("PLK_KS_100_1", D): late})
    assert alert["end"] == late


def test_alert_names_both_legs_at_the_joining_station():
    from feedsodt.realtime.alerts import build_alerts
    from feedsodt.realtime.plk import Stop

    class Static:
        trip_ = {
            "gtfs_date": DAY,
            "st": [
                Stop(1, 1, "T_LEG0", "1", "", "", "1_RAIL"),
                Stop(2, 2, "T_LEG0", "2", "", "", "2_RAIL_1"),
                Stop(3, 2, "T_LEG1", "2", "", "", "2_RAIL_2"),
                Stop(4, 3, "T_LEG1", "3", "", "", "3_RAIL"),
            ],
            "trip_ids": ["T_LEG0", "T_LEG1"],
        }

        def trip(self, sid, oid, od):
            return self.trip_, "id"

        def end_at(self, tid, start_date):
            return day_base(start_date) + 86_000

    ds = [{"id": 1, "msg": "B. Awaria rozjazdu.", "ar": [_pair(1, 1, 2)]}]
    [alert] = build_alerts(Static(), ds, {}, _at(8, 0), defaultdict(int))
    assert alert["selectors"] == [("T_LEG0", D, "2_RAIL_1"), ("T_LEG1", D, "2_RAIL_2")]

    # Sam kod typu to przyczyna opóźnienia pociągu: cały pociąg, każdy odcinek.
    ds = [{"id": 1, "msg": "utr_48", "ar": [_pair(1, 1, 2)]}]
    [alert] = build_alerts(Static(), ds, {}, _at(8, 0), defaultdict(int))
    assert alert["selectors"] == [("T_LEG0", D, ""), ("T_LEG1", D, "")]

    # ...także zgłoszona na przejeździe bez postoju (plk_sequence spoza stop_times).
    ds = [{"id": 1, "msg": "utr_48", "ar": [_pair(1, 1, 5)]}]
    [alert] = build_alerts(Static(), ds, {}, _at(8, 0), defaultdict(int))
    assert alert["selectors"] == [("T_LEG0", D, ""), ("T_LEG1", D, "")]
    ds = [{"id": 1, "msg": "B. Wypadek.", "ar": [_pair(1, 1, 5)]}]
    assert build_alerts(Static(), ds, {}, _at(8, 0), defaultdict(int)) == []

    # Odcinek, który już dojechał, wypada; pozostały zostaje w całości.
    class Finished(Static):
        def end_at(self, tid, start_date):
            return day_base(start_date) + (3600 if tid == "T_LEG0" else 86_000)

    ds = [{"id": 1, "msg": "utr_48", "ar": [_pair(1, 1, 2)]}]
    [alert] = build_alerts(Finished(), ds, {}, _at(8, 0), defaultdict(int))
    assert alert["selectors"] == [("T_LEG1", D, "")]

    # ...ale nie typ ze skutkiem na odcinku (komunikacja zastępcza).
    ds = [{"id": 1, "msg": "utr_32", "ar": [_pair(1, 1, 2)]}]
    [alert] = build_alerts(Static(), ds, {}, _at(8, 0), defaultdict(int))
    assert alert["selectors"] == [("T_LEG0", D, "2_RAIL_1"), ("T_LEG1", D, "2_RAIL_2")]


def test_alert_selects_whole_trip_when_every_stop_is_affected(national_zip):
    from feedsodt.realtime.alerts import build_alerts, to_feed

    stats = defaultdict(int)
    ds = [
        {
            "id": 1,
            "tc": "utr_32",
            "msg": "Na odcinku od stacji A do stacji C obowiązuje komunikacja zastępcza.",
            "ar": [_pair(100, 1, 1), _pair(100, 1, 2), _pair(100, 1, 3), _pair(101, 1, 3)],
        }
    ]
    [alert] = build_alerts(_plk_static(national_zip), ds, {}, _at(7, 0), stats)
    assert alert["selectors"] == [("PLK_KS_100_1", D, ""), ("PLK_KS_101_1", D, "3000")]
    assert stats["alert: kurs w całości"] == 1

    whole, at_c = to_feed([alert], 1).entity[0].alert.informed_entity
    assert whole.trip.trip_id == "PLK_KS_100_1" and not whole.HasField("stop_id")
    assert at_c.stop_id == "3000"


def test_alert_merges_the_same_section_reported_twice(national_zip):
    """PLK zgłasza odcinek z autobusem jako utr_31 i utr_32; pociąg dostaje jeden alert."""
    from feedsodt.realtime.alerts import build_alerts

    static = _plk_static(national_zip)
    cancelled = {"id": 1, "tc": "utr_31", "msg": "Odwołany. Wprowadzono komunikację zastępczą."}
    replaced = {"id": 2, "tc": "utr_32", "msg": "Obowiązuje komunikacja zastępcza."}
    ds = [
        # Kolejność z API jest dowolna: zdublowane utrudnienie bywa pierwsze.
        replaced | {"ar": [_pair(100, 1, 1), _pair(100, 1, 2), _pair(100, 1, 3), _pair(101, 1, 3)]},
        cancelled | {"ar": [_pair(100, 1, 1), _pair(100, 1, 2)]},
    ]
    stats = defaultdict(int)
    first, second = build_alerts(static, ds, {}, _at(7, 0), stats)
    assert (first["id"], first["selectors"]) == ("1", [("PLK_KS_100_1", D, "")])
    assert (second["id"], second["selectors"]) == ("2", [("PLK_KS_101_1", D, "3000")])
    assert stats["alert: odcinek w drugim utrudnieniu"] == 1
    # Okres ważności jak dla kursu zgłoszonego raz, także z postojem tylko z utr_32.
    [alone] = build_alerts(static, [replaced | {"ar": [_pair(100, 1, 3)]}], {}, _at(7, 0), stats)
    assert (first["start"], first["end"]) == (alone["start"], alone["end"])

    # Inny odcinek tego samego pociągu to osobne utrudnienie.
    ds = [cancelled | {"ar": [_pair(100, 1, 1)]}, replaced | {"ar": [_pair(100, 1, 3)]}]
    first, second = build_alerts(static, ds, {}, _at(7, 0), defaultdict(int))
    assert first["selectors"] == [("PLK_KS_100_1", D, "1000")]
    assert second["selectors"] == [("PLK_KS_100_1", D, "3000")]


def test_alert_header_does_not_split_at_abbreviations():
    from feedsodt.realtime.alerts import texts

    msg = "Warszawa Gdańska. Opóźnienia ok. 20 minut. Pociągi przez st. Warszawa Centralna."
    assert texts(msg, False, {})[0] == "Warszawa Gdańska. Opóźnienia ok. 20 minut."


def test_alerts_builder_keeps_the_file_on_error_and_fetches_types_once(national_zip, tmp_path):
    from feedsodt.realtime.alerts import AlertsBuilder
    from feedsodt.realtime.plk import RateLimited

    class Api:
        calls, fail = [], None

        def disruptions(self, d_from, d_to, dictionaries=False):
            self.calls.append(dictionaries)
            if self.fail:
                raise self.fail
            return {"ds": [], "dt": {"utr_48": "Kolizja"} if dictionaries else None}

    class Tu:
        api, static, actual_end = Api(), _plk_static(national_zip), {}

    alerts, out = AlertsBuilder(Tu()), tmp_path / "alerts.pb"
    alerts.run_once(out)
    alerts.run_once(out)
    assert Tu.api.calls == [True, False]  # słownik raz dziennie
    assert alerts.types == {"utr_48": "Kolizja"}
    out.write_bytes(b"poprzedni")
    Tu.api.fail = RuntimeError("HTTP 500")
    alerts.run_once(out)  # błąd alertów nie wychodzi do pętli TU
    assert out.read_bytes() == b"poprzedni"
    Tu.api.fail = RateLimited("429")
    with pytest.raises(RateLimited):  # limit wspólny z TU: pętla ma odczekać
        alerts.run_once(out)
