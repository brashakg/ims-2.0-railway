"""F-TZ-2: the opt-in IMS_TEST_CLOCK switch in conftest parses an ISO instant
to the UTC-naive value freezegun is started with, and is inert when unset."""
import datetime as dt

from conftest import _session_clock_from_env


def test_unset_means_no_clock_change(monkeypatch):
    monkeypatch.delenv("IMS_TEST_CLOCK", raising=False)
    monkeypatch.delenv("IMS_TEST_IST_CLOCK", raising=False)
    assert _session_clock_from_env() is None


def test_iso_instant_with_z_offset_and_naive(monkeypatch):
    monkeypatch.delenv("IMS_TEST_IST_CLOCK", raising=False)
    want = (dt.datetime(2026, 12, 31, 18, 45), "IMS_TEST_CLOCK")
    for value in ("2026-12-31T18:45:00Z", "2027-01-01T00:15:00+05:30", "2026-12-31T18:45:00"):
        monkeypatch.setenv("IMS_TEST_CLOCK", value)
        assert _session_clock_from_env() == want, value


def test_exact_clock_wins_over_ist_clock(monkeypatch):
    monkeypatch.setenv("IMS_TEST_IST_CLOCK", "01:40")
    monkeypatch.setenv("IMS_TEST_CLOCK", "2028-02-29T12:00:00Z")
    assert _session_clock_from_env() == (dt.datetime(2028, 2, 29, 12, 0), "IMS_TEST_CLOCK")


def test_ist_clock_still_works(monkeypatch):
    monkeypatch.delenv("IMS_TEST_CLOCK", raising=False)
    monkeypatch.setenv("IMS_TEST_IST_CLOCK", "2026-09-01 01:40")
    assert _session_clock_from_env() == (dt.datetime(2026, 8, 31, 20, 10), "IMS_TEST_IST_CLOCK")
