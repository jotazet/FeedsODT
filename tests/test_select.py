"""Testy przebiegu źródła today_forward, gdy jedna z paczek jest wadliwa.

Całe ``run_source`` z podstawionym portalem: liczy się to, co zostaje
opublikowane, a nie sama lista wybranych paczek.
"""

from __future__ import annotations

import shutil
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from conftest import feed_tables, write_gtfs
from feedsodt import runner
from feedsodt.config import Candidate
from feedsodt.http import DownloadInfo
from feedsodt.publish import Index

TODAY = date.today()


@pytest.fixture
def portal(tmp_path, monkeypatch):
    """Podstawiony portal: publish(paczki) robi jeden przebieg i zwraca status
    oraz ostatni dzień opublikowanego feedu."""
    app = SimpleNamespace(
        output_dir=tmp_path / "gtfs", work_dir=tmp_path / "work", interval_days=1
    )
    app.output_dir.mkdir()
    cfg = SimpleNamespace(
        name="test", output="test.zip", resolver="html", select="today_forward",
        transform="", shape="", prefer_newest=False,
    )
    index = Index.load(app.output_dir)

    def download(session, url, target, filename, auth=None):
        shutil.copy(tmp_path / filename, target)
        return DownloadInfo(path=target, filename=filename)

    monkeypatch.setattr(runner, "download_to", download)

    def publish(*packages):
        candidates = []
        for number, (first, last, valid) in enumerate(packages):
            tables = feed_tables(
                start=TODAY + timedelta(days=first),
                end=TODAY + timedelta(days=last),
                service_id=f"S{number}",
                trip_ids=(f"T{number}",),
            )
            if not valid:
                tables["agency.txt"].append(
                    {**tables["agency.txt"][0], "agency_id": "2", "agency_url": ""}
                )
            name = f"p{number}.zip"
            write_gtfs(tmp_path / name, tables)
            candidates.append(Candidate(url=name, filename=name))
        monkeypatch.setattr(runner, "get_resolver", lambda _: lambda cfg, session: candidates)

        result = runner.run_source(cfg, None, app, index)
        end = index.entry("test").get("feed_end")
        return result.status, end and (date.fromisoformat(end) - TODAY).days

    return publish


def test_wadliwa_paczka_ustepuje_nastepnej_dobrej(portal):
    """Wrocław: najnowsza paczka ma pusty agency_url, starsza obejmuje te same dni."""
    assert portal((0, 13, False), (-6, 11, True)) == ("updated", 11)


def test_urwany_lancuch_nie_zastepuje_dluzszego_feedu(portal):
    """GZM: wadliwa paczka w środku łańcucha urywa go po jednym dniu."""
    assert portal((0, 0, True), (1, 1, True), (2, 14, True)) == ("updated", 14)
    assert portal((0, 0, True), (1, 1, False), (2, 15, True)) == ("failed", 14)


def test_urwany_lancuch_wchodzi_gdy_nie_skraca_feedu(portal):
    """Bez opublikowanego feedu krótki rozkład jest lepszy niż żaden."""
    assert portal((0, 0, True), (1, 1, False), (2, 14, True)) == ("updated", 0)


def test_zrodlo_moze_skrocic_feed_samo(portal):
    """Bez wadliwych paczek decyduje źródło, także gdy wycofa dalsze dni."""
    assert portal((0, 14, True)) == ("updated", 14)
    assert portal((0, 7, True)) == ("updated", 7)
