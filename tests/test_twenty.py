"""The Twenty client against FakeTwenty: matching, retries, auth, custom-field setup."""

from pathlib import Path

import pytest

from lead_agent import twenty as tw
from lead_agent.settings import load_settings

from faketwenty import FakeTwenty

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(twenty):
    c = tw.Twenty(load_settings(ROOT))
    yield c
    c.close()


def rec(domain, **fields):
    return {"domainName": {"primaryLinkUrl": domain}, **fields}


@pytest.mark.parametrize(
    "url",
    [
        "brindlewood.example",
        "https://brindlewood.example/",
        "www.Brindlewood.EXAMPLE",
        "HTTP://www.brindlewood.example/about",
    ],
)
def test_domains_normalise_like_twenty(url):
    assert tw.norm_domain(url) == "brindlewood.example"


def test_upsert_twice_is_one_company(client, twenty):
    first = client.upsert([rec("brindlewood.example", name="Brindlewood IT")])
    again = client.upsert([rec("https://www.brindlewood.example", fitScore=80)])
    assert first == again  # same id back
    [only] = twenty.companies
    assert only["name"] == "Brindlewood IT"  # not sent the second time, so kept
    assert only["fitScore"] == 80


def test_find_tells_live_from_binned(client, twenty):
    twenty.add("live.example", name="Live")
    twenty.add("gone.example", name="Gone")
    twenty.bin("gone.example")
    assert set(client.find(["live.example", "gone.example", "new.example"])) == {"live.example"}
    assert set(client.find(["live.example", "gone.example"], binned=True)) == {"gone.example"}


def test_calls_are_paced(client, twenty):
    for _ in range(3):
        client.find(["a.example"])
    # The first call has nothing to wait for; the next ones keep Twenty's 100 a minute.
    assert len(twenty.sleeps) >= 2
    assert all(0 < s <= client.cfg.min_interval_s for s in twenty.sleeps)


def test_server_errors_are_retried_then_succeed(client, twenty):
    twenty.fail_next = [503, 502]
    assert client.upsert([rec("brindlewood.example", name="B")])
    assert len(twenty.upserts) == 1  # the two failures never reached the handler
    assert len(twenty.companies) == 1


def test_still_down_after_retries_is_unavailable(client, twenty):
    twenty.fail_next = [503] * 10
    with pytest.raises(tw.Unavailable, match="503") as err:
        client.find(["a.example"])
    assert err.value.stage_wide
    assert client.calls == client.cfg.max_attempts_per_call


def test_nothing_listening_is_unavailable(monkeypatch):
    monkeypatch.setattr(tw, "_sleep", lambda s: None)
    client = tw.Twenty(load_settings(ROOT))  # conftest points TWENTY_URL at a dead port
    with pytest.raises(tw.Unavailable, match="ConnectError"):
        client.find(["a.example"])


def test_bad_key_stops_at_once(client, twenty):
    twenty.bad_key = True
    with pytest.raises(tw.AuthFailed, match="TWENTY_API_KEY"):
        client.find(["a.example"])
    assert client.calls == 1  # no point retrying a wrong key


def test_a_rejected_record_is_not_stage_wide(client, twenty):
    twenty.reject_domains = {"bad.example"}
    with pytest.raises(tw.Rejected) as err:
        client.upsert([rec("bad.example", name="Bad")])
    assert not err.value.stage_wide


def test_no_key_is_not_configured(monkeypatch):
    monkeypatch.setenv("TWENTY_API_KEY", "")
    with pytest.raises(tw.NotConfigured, match="TWENTY_API_KEY"):
        tw.Twenty(load_settings(ROOT))


def test_setup_creates_missing_fields_once(monkeypatch):
    monkeypatch.setattr(tw, "_sleep", lambda s: None)
    with FakeTwenty(custom_fields=False) as fake:
        monkeypatch.setenv("TWENTY_URL", fake.base)
        client = tw.Twenty(load_settings(ROOT))
        with pytest.raises(tw.NotConfigured, match="twenty setup"):
            client.require_fields()
        assert client.setup_fields() == [f.name for f in tw.FIELDS]
        assert client.setup_fields() == []  # second time: nothing to do
        client.require_fields()
        assert fake.fields["fitBand"] == "SELECT"


def test_setup_never_changes_an_existing_field(monkeypatch):
    monkeypatch.setattr(tw, "_sleep", lambda s: None)
    with FakeTwenty(custom_fields=False) as fake:
        fake.fields["fitScore"] = "TEXT"  # someone made one by hand, differently
        monkeypatch.setenv("TWENTY_URL", fake.base)
        client = tw.Twenty(load_settings(ROOT))
        with pytest.raises(tw.NotConfigured, match="fitScore is TEXT"):
            client.setup_fields()
        assert ("POST", "/rest/metadata/fields") not in fake.calls


def test_select_option_values_follow_twentys_pattern():
    import re

    for spec in tw.FIELDS:
        for value, _, _ in spec.options:
            assert re.fullmatch(r"[A-Z0-9]+_[A-Z0-9]+", value), value


def test_find_matches_a_domain_however_it_was_typed(client, twenty):
    # Twenty's `[in]` filter is exact, and a hand-made company keeps what the user typed.
    twenty.add("https://www.Brindlewood.EXAMPLE/", name="Typed by hand")
    found = client.find(["brindlewood.example"])
    assert found["brindlewood.example"]["name"] == "Typed by hand"


def test_find_keeps_only_the_domains_asked_for(client, twenty):
    twenty.add("data.example", name="Contains a.example")  # an ilike match, not ours
    assert client.find(["a.example"]) == {}


def test_find_follows_pages_and_chunks(client, twenty):
    twenty.page_cap = 2
    domains = [f"firm{i}.example" for i in range(30)]  # more than one chunk of 25
    for d in domains:
        twenty.add(d)
    assert set(client.find(domains)) == set(domains)
    lookups = [c for c in twenty.calls if c == ("GET", "/rest/companies")]
    assert len(lookups) == 13 + 3  # 25 in 13 pages, then 5 in 3
