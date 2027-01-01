from datetime import date, timedelta

import pandas as pd
import pytest

from fella_fund.analysis import Analysis, month_starts, xirr
from fella_fund.config import Benchmark, Fella, Fund, Job, Secrets
from fella_fund.prices import PriceBook


def book(prices: dict[str, dict[date, float]]) -> PriceBook:
    frames = {}
    for t, rows in prices.items():
        df = pd.DataFrame({"close": rows, "adj_close": rows}).sort_index()
        frames[t] = df
    return PriceBook(frames, adjusted=True)


def daily(start: date, end: date, f) -> dict[date, float]:
    """Weekday prices from f(day_index)."""
    out, d, i = {}, start, 0
    while d <= end:
        if d.weekday() < 5:
            out[d] = f(i)
            i += 1
        d += timedelta(days=1)
    return out


START, END = date(2024, 7, 15), date(2025, 1, 15)
FLAT = daily(START, END, lambda i: 100.0)
UP = daily(START, END, lambda i: 100.0 + i)
DOWN = daily(START, END, lambda i: 200.0 - i * 0.5)


def fund(fellas, awards=None) -> Fund:
    return Fund("Test Fund", date(2024, 8, 1), 10_000, True,
                [Benchmark("SPY", "S&P 500")], fellas, awards or {})


def test_month_starts():
    assert month_starts(date(2024, 8, 1), date(2024, 11, 1)) == [
        date(2024, 8, 1), date(2024, 9, 1), date(2024, 10, 1), date(2024, 11, 1)]
    assert month_starts(date(2024, 8, 15), date(2024, 10, 2)) == [date(2024, 9, 1), date(2024, 10, 1)]


def test_xirr_matches_simple_annual_return():
    r = xirr([(date(2020, 1, 1), -100.0), (date(2021, 1, 1), 110.0)])
    assert r == pytest.approx(1.1 ** (365 / 366) - 1, abs=1e-6)
    assert xirr([(date(2020, 1, 1), 100.0)]) is None


def test_buy_uses_last_close_before_the_1st():
    # Sep 1 2024 was a Sunday: the buy is priced at Friday Aug 30's close.
    a = Analysis(fund([Fella("A", [Job("Up", "UP", date(2024, 8, 1))])]),
                 book({"UP": UP, "SPY": FLAT}), date(2024, 9, 2))
    sep = [l for l in a.lots if l.buy_date == date(2024, 9, 1)][0]
    assert sep.basis_date == date(2024, 8, 30)
    assert sep.basis == UP[date(2024, 8, 30)]


def test_job_change_holds_old_shares_and_sitting_out_skips_buys():
    joe = Fella("Joe", [
        Job("Up Co", "UP", date(2024, 8, 1), date(2024, 9, 15)),
        Job("Grad school", None, date(2024, 9, 16), date(2024, 10, 31)),
        Job("Down Co", "DOWN", date(2024, 11, 1)),
    ])
    a = Analysis(fund([joe]), book({"UP": UP, "DOWN": DOWN, "SPY": FLAT}), date(2024, 12, 5))
    assert [(l.buy_date, l.ticker) for l in a.lots] == [
        (date(2024, 8, 1), "UP"), (date(2024, 9, 1), "UP"),
        (date(2024, 11, 1), "DOWN"), (date(2024, 12, 1), "DOWN")]
    pos = a.by_person()["Joe"]
    assert pos.contributed == 40_000
    # UP shares are still held and valued at today's UP price.
    up_value = sum(l.shares for l in a.lots if l.ticker == "UP") * a.prices.latest("UP")[1]
    assert a.by_ticker()["UP"].value == pytest.approx(up_value)
    assert a.job_changes(date(2024, 9, 1), date(2024, 10, 1)) == [
        "Joe left Up Co", "Joe started at Grad school (sitting out)"]


def test_awards_ties_and_overrides():
    fellas = [Fella(n, [Job(n, t, date(2024, 8, 1))])
              for n, t in [("A", "UP"), ("B", "UP"), ("C", "DOWN")]]
    a = Analysis(fund(fellas), book({"UP": UP, "DOWN": DOWN, "SPY": FLAT}), date(2024, 10, 2))
    aug = a.months[0]
    assert aug.complete and aug.fotm == ["A", "B"] and aug.slotm == ["C"]
    live = a.months[-1]
    assert not live.complete and live.fotm == ["A", "B"] and live.slotm == ["C"]
    assert a.award_counts()["A"] == (2, 0)  # only completed months count toward records

    a2 = Analysis(fund(fellas, {date(2024, 8, 1): (["C"], [])}),
                  book({"UP": UP, "DOWN": DOWN, "SPY": FLAT}), date(2024, 10, 2))
    assert a2.months[0].fotm == ["C"] and a2.months[0].slotm == []


def test_benchmark_shadow_and_streaks():
    a = Analysis(fund([Fella("A", [Job("Up", "UP", date(2024, 8, 1))])]),
                 book({"UP": UP, "SPY": FLAT}), date(2024, 12, 2))
    p = a.portfolio
    assert p.bench_value["SPY"] == pytest.approx(p.contributed)  # flat index
    assert p.value > p.contributed and p.xirr > 0
    assert a.streaks("SPY")["A"] == (4, 4)
    h = a.history()
    assert h["fund"].iloc[-1] == pytest.approx(p.value)
    assert h["SPY"].iloc[-1] == pytest.approx(p.bench_value["SPY"])


def test_short_lot_is_the_inverse_of_the_index():
    long = Fella("L", [Job("Up", "UP", date(2024, 8, 1))])
    short = Fella("S", [Job("Short Up", "UP", date(2024, 8, 1), short=True)])
    a = Analysis(fund([long, short]), book({"UP": UP, "SPY": FLAT}), date(2024, 12, 2))
    aug = a.months[0]
    basis = next(l.basis for l in a.lots if l.short and l.buy_date == date(2024, 8, 1))
    end = a.prices.close_before("UP", date(2024, 9, 1))[1]
    assert aug.returns["S"] == pytest.approx(1 - end / basis)
    assert aug.returns["S"] == pytest.approx(-aug.returns["L"])
    # A long and an equally sized short in the same ticker cancel out to cash.
    by_person = a.by_person()
    assert by_person["S"].value + by_person["L"].value == pytest.approx(2 * by_person["S"].contributed)
    assert a.portfolio.value == pytest.approx(a.portfolio.contributed)
    # Longs and shorts are separate holdings, and the history matches the position.
    assert a.by_ticker()["UP"].contributed == a.by_ticker()["UP-SHORT"].contributed == 50_000
    assert a.history()["fund"].iloc[-1] == pytest.approx(a.portfolio.value)
    assert a.history()["UP-SHORT"].iloc[-1] == pytest.approx(a.by_ticker()["UP-SHORT"].value)


def test_short_requires_ticker():
    f = fund([Fella("A", [Job("X", None, date(2024, 1, 1), short=True)])])
    assert any("short" in p for p in f.validate())


def test_validate_catches_overlapping_jobs():
    f = fund([Fella("A", [Job("X", "X", date(2024, 1, 1)), Job("Y", "Y", date(2024, 6, 1))])])
    assert f.validate()  # first job never ended


def test_email_recipients_are_bcc_only(tmp_path):
    from fella_fund import newsletter

    img = tmp_path / "chart.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    s = Secrets("me@example.com", "pw", "smtp.example.com", 465, "Managers",
                ["a@example.com", "b@example.com"], "me@example.com", None, None)
    msg = newsletter._message({"subject": "Hi", "html": "<img src='cid:chart'>",
                               "chart": img, "image": None}, s, s.recipients)
    raw = msg.as_string()
    assert "a@example.com" not in raw and "b@example.com" not in raw
    assert "Content-ID: <chart>" in raw


@pytest.fixture
def monthly(monkeypatch, tmp_path):
    """`fella monthly` for Dec 2026 on a fake mail server: (what it did, the server class)."""
    import smtplib

    from fella_fund import cli, newsletter

    done = []
    chart = tmp_path / "chart.png"
    chart.write_bytes(b"\x89PNG\r\n\x1a\n")

    class Smtp:
        refused, quit_error = {}, None

        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def login(self, *a): pass

        def send_message(self, *a, **k):
            done.append("send")
            return self.refused

        def __exit__(self, *a):
            if self.quit_error:
                raise self.quit_error

    monkeypatch.setattr(smtplib, "SMTP_SSL", Smtp)
    monkeypatch.setattr(newsletter, "SENT_LOG", tmp_path / "state" / "sent.json")
    monkeypatch.setattr(newsletter, "render", lambda *a: {
        "subject": "Hi", "html": "<img src='cid:chart'>", "chart": chart, "image": None, "month": "2026-12-01"})
    monkeypatch.setattr(newsletter, "write_preview", lambda *a: "preview")
    monkeypatch.setattr(cli, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(cli, "_load", lambda args: (None, None, None))
    monkeypatch.setattr(cli.config, "load_secrets", lambda: Secrets(
        "me@example.com", "pw", "smtp.example.com", 465, "Managers",
        ["a@example.com", "b@example.com"], "me@example.com", None, None))
    monkeypatch.setattr(cli, "cmd_update", lambda args: None)
    monkeypatch.setattr(cli, "cmd_build", lambda args: done.append("build"))
    monkeypatch.setattr(cli, "cmd_publish", lambda args: done.append("publish"))
    return done, Smtp


def test_repeated_monthly_run_publishes_without_resending(monthly):
    from fella_fund import cli

    done, _ = monthly
    cli.main(["monthly"])
    cli.main(["monthly"])
    assert done == ["send", "build", "publish", "build", "publish"]
    with pytest.raises(SystemExit):
        cli.main(["email", "--send"])
    assert done.count("send") == 1


def test_a_failed_quit_does_not_cause_a_second_send(monthly):
    import smtplib

    from fella_fund import cli

    done, smtp = monthly
    smtp.quit_error = smtplib.SMTPResponseException(421, b"closing")
    with pytest.raises(smtplib.SMTPResponseException):
        cli.main(["monthly"])
    cli.main(["monthly"])
    assert done == ["send", "build", "publish"]


def test_refused_recipients_are_counted_but_not_named(monthly, capsys):
    from fella_fund import cli

    _, smtp = monthly
    smtp.refused = {"b@example.com": (550, b"no such user")}
    cli.main(["monthly"])
    out = capsys.readouterr().out
    assert "refused 1 recipient" in out and "Sent to 1 recipients." in out
    assert "b@example.com" not in out


@pytest.mark.parametrize("secrets, reason", [
    (b'[smtp]\nuser = "me@example.com"\n', "Connection unexpectedly closed"),
    (b'[smtp]\nuser = "me@example.com\napp_password = "hunter2"\n', "TOMLDecodeError"),
    (b'[smtp]\napp_password = "hunter2"\n', "KeyError"),
    (b'[smtp]\napp_password = "hunter2\xff"\n', "UnicodeDecodeError"),
])
def test_alert_goes_to_joe_inbox_when_the_email_fails(monkeypatch, tmp_path, capsys, secrets, reason):
    import smtplib

    from fella_fund import cli, config, newsletter

    def closed(*a):
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    fake = tmp_path / "go" / "bin" / "joe-inbox"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/sh\n{ echo "$@"; cat; } > "$HOME/alert"\n')
    fake.chmod(0o755)
    path = tmp_path / "secrets.toml"
    path.write_bytes(secrets)
    load = config.load_secrets
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config, "load_secrets", lambda: load(path))
    monkeypatch.setattr(newsletter, "send_plain", closed)

    cli.main(["alert", "fella-monthly.service"])
    alert = (tmp_path / "alert").read_text()
    assert "Fella Fund: fella-monthly.service failed" in alert
    assert reason in alert
    assert "hunter2" not in alert + capsys.readouterr().out
