"""Offline tests: an event page is visited once; only events dated today or
yesterday are visited again, and only when they have grown.

No network, no OSS: the site and the bucket are in-memory fakes.
"""
import datetime
import re
import sys
import types

import pytest
from lxml import etree

from publisher import publish
from publisher.fetch_deck import GoldfishV2Error
from publisher.fetch_listing import _listed_deck_count

PREVIEW = 2  # decks the fake listing shows before "View All"


def days_ago(n: int) -> str:
    today = datetime.datetime.now(datetime.timezone.utc).date()
    return (today - datetime.timedelta(days=n)).isoformat()


class FakeSite:
    """Stands in for requests.Session."""

    def __init__(self, events: dict[int, list[int]]):
        self.events = events
        self.dates: dict[int, str] = {}  # default: today
        self.title_tag = "h1"
        self.visited: list[int] = []

    def _listing(self) -> str:
        out = ""
        for tid, decks in self.events.items():
            rows = "".join(
                f'<tr><td><a href="/deck/{d}#online">x</a><a href="/deck/{d}#paper">x</a></td></tr>'
                for d in decks[:PREVIEW]
            )
            out += f'<h4><a href="/tournament/{tid}">E{tid}</a></h4><table>{rows}</table>'
            if len(decks) > PREVIEW:
                out += f'<p><a href="/tournament/{tid}">View All\n{len(decks)} Decks</a></p>'
        return f'<div class="similar-events-container">{out}</div>'

    def _event(self, tid: int) -> str:
        rows = "".join(
            f'<tr><td>\n5 - 0\n</td><td><a href="/deck/{d}">x</a></td></tr>'
            for d in self.events[tid]
        )
        t = self.title_tag
        return (
            f"<html><body><main><div><{t}>E{tid}</{t}><p>x</p>"
            f"<p>\nFormat: Standard\n<br/>\n Date: {self.dates.get(tid, days_ago(0))}\n<br/></p>"
            f'<table class="table-tournament">{rows}</table></div></main></body></html>'
        )

    def get(self, url: str, **_):
        m = re.search(r"/tournament/(\d+)", url)
        if m:
            self.visited.append(int(m.group(1)))
        text = self._event(int(m.group(1))) if m else self._listing()
        return types.SimpleNamespace(status_code=200, text=text, close=lambda: None)


@pytest.fixture
def env(monkeypatch):
    bucket: dict = {}

    class FakeUploader:
        def key_for(self, *parts):
            return "/".join(parts)

        def object_exists(self, key):
            return key in bucket

        def get_json(self, key):
            return bucket.get(key)

        def put_json(self, key, payload):
            bucket[key] = payload

        def update_latest_pointer(self, name):
            bucket["latest"] = bucket[f"manifests/{name}"]

    site = FakeSite({1: [11, 12, 13], 2: [21, 22]})
    fetched: list[int] = []
    broken: set[int] = set()

    def fetch_deck_full(deck_id, session):
        fetched.append(deck_id)
        if deck_id in broken:
            raise GoldfishV2Error("boom")
        return {"deck_id": deck_id}

    fake_module = types.SimpleNamespace(OssUploader=FakeUploader)
    monkeypatch.setitem(sys.modules, "publisher.oss_uploader", fake_module)
    monkeypatch.setattr(publish, "_build_session", lambda: site)
    monkeypatch.setattr(publish, "fetch_deck_full", fetch_deck_full)
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)

    def run():
        site.visited.clear()
        fetched.clear()
        return publish.run(["standard"], dry_run=False)

    return types.SimpleNamespace(
        site=site, bucket=bucket, fetched=fetched, broken=broken, run=run
    )


def test_stored_events_are_not_visited_but_stay_in_manifest(env):
    assert env.run() == 0
    assert env.site.visited == [1, 2]  # one GET per event, not two
    first = env.bucket["latest"]

    assert env.run() == 0
    assert env.site.visited == [] and env.fetched == []
    second = env.bucket["latest"]
    assert second["tournaments"] == first["tournaments"]
    assert second["decks"] == first["decks"]
    assert second["stats"]["tournaments_not_visited"] == 2


@pytest.mark.parametrize("age", [0, 1])
def test_recent_event_is_visited_again_only_when_it_grew(env, age):
    env.site.dates[2] = days_ago(age)
    env.run()
    env.run()
    assert env.site.visited == []
    env.site.events[2].append(23)
    assert env.run() == 0
    assert env.site.visited == [2] and env.fetched == [23]
    assert len(env.bucket["tournaments/2.json"]["decks"]) == 3


def test_older_event_is_visited_once_even_if_it_grows(env):
    env.site.dates[2] = days_ago(2)
    env.run()
    assert env.site.visited == [1, 2]  # new to us, so visited in spite of its age
    env.site.events[2].append(23)
    assert env.run() == 0
    assert env.site.visited == [] and env.fetched == []


def test_failed_deck_is_retried_without_visiting_the_event(env):
    env.broken.add(12)
    env.run()
    env.broken.clear()
    assert env.run() == 0
    assert env.site.visited == [] and env.fetched == [12]


def test_stored_events_do_not_hide_a_redesign(env):
    env.run()
    env.site.title_tag = "h6"
    env.site.events[3] = [31]
    assert env.run() == 2


def test_unknown_view_all_text_means_unknown_count():
    html = (
        '<div><h4><a href="/tournament/1">E</a></h4>'
        '<table><tr><td><a href="/deck/11">x</a></td></tr></table>'
        '<p><a href="/tournament/1">See everything</a></p></div>'
    )
    heading = etree.HTML(html).xpath("//h4")[0]
    assert _listed_deck_count(heading, "/tournament/1") is None
