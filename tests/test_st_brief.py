from datetime import date, timedelta
import json

import pytest

from st_brief import Bar, get_brief, stock_reading, trailing_bars, valid_bar


def day(i):
    return (date(2026, 8, 1) + timedelta(days=i)).isoformat()


def history():
    prefix = [Bar(day(i), 7, 8, 6.9, 7, 100) for i in range(53)]
    sequence = [
        (5.5, 5.8, 5, 5.5, 100),
        (6.0, 6.30, 5.95, 6.1, 100),
        (5.9, 6.10, 5.55, 5.8, 100),
        (6.1, 6.45, 5.90, 6.28, 100),
        (6.3, 6.55, 6.10, 6.4, 200),
        (6.5, 6.65, 6.27, 6.5, 120),
        (6.4, 6.50, 6.10, 6.2, 100),
    ]
    return prefix + [Bar(day(i), *prices) for i, prices in enumerate(sequence, start=53)]


@pytest.mark.parametrize(("through", "stage"), [
    (55, "weak"), (56, "building"), (57, "breakout"), (58, "held"), (59, "failed"),
])
def test_price_structure_uses_only_information_seen_by_selected_close(through, stage):
    bars = history()[:through + 1]
    reading = stock_reading(bars, [bar.day for bar in bars])
    assert reading["stage"] == stage
    marks = reading["levels"]
    if stage == "weak":
        assert "higher_low" not in marks
    else:
        assert marks["higher_low"] == {"date": day(55), "price": 5.55}
        assert marks["resistance"] == {"date": day(54), "price": 6.30}
    if stage == "building":
        assert marks["intraday_rejection"] is True and "breakout" not in marks
    if stage in {"breakout", "held", "failed"}:
        assert marks["breakout"]["date"] == day(57)
        assert marks["breakout_volume_multiple"] == 2
    if stage == "breakout":
        assert "retest" not in marks
    if stage in {"held", "failed"}:
        assert marks["retest"]["date"] == day(58)


def test_missing_session_limits_the_lookback_without_blocking_a_complete_ma20():
    history_bars = history()
    prices = {("603398", bar.day): bar for bar in history_bars if bar.day != day(33)}
    sessions = [bar.day for bar in history_bars]
    bars = trailing_bars(prices, "603398", sessions)
    assert len(bars) == 26 and day(33) not in [bar.day for bar in bars]
    reading = stock_reading(bars, sessions, range_complete=False)
    assert reading["ma20"] is not None and reading["checks"]["low_zone"] is None


def test_one_price_days_are_separate_from_the_twenty_day_normal_volume_baseline():
    bars = history()
    bars[56] = Bar(day(56), 5.9, 5.9, 5.9, 5.9, 1)
    bars[57] = Bar(day(57), 6.2, 6.2, 6.2, 6.2, 1)
    reading = stock_reading(bars[:59], [bar.day for bar in bars[:59]])
    assert reading["vol20"] == 1.2
    assert reading["vol5"] > reading["vol20"]
    assert valid_bar(day(59), 0, 0, 0, 6.2, 0) is None


def test_explicit_missing_day_does_not_get_replaced_by_reference_or_zeroes(tmp_path):
    reference_path = tmp_path / "reference.json"
    reference_path.write_text(json.dumps({
        "date": "2026-12-02", "mode": "reference", "market": {},
        "stocks": [], "events": [], "coverage": {},
    }))
    arguments = {
        "activity_path": tmp_path / "missing.db", "reference_path": reference_path,
        "today": date(2026, 12, 3),
    }
    reference = get_brief(**arguments)
    assert reference["mode"] == "reference"
    assert reference["date"] == "2026-12-02"
    assert reference["latest_replay"] is None
    missing = get_brief("2026-12-03", **arguments)
    assert missing["date"] == "2026-12-03"
    assert missing["mode"] == "unavailable" and missing["market"] is None and not missing["stocks"]


def test_price_can_reclaim_a_previous_failed_breakout_without_reusing_its_retest():
    bars = history() + [Bar(day(60), 6.2, 6.6, 6.1, 6.5, 130)]
    reading = stock_reading(bars, [bar.day for bar in bars])
    assert reading["stage"] == "breakout"
    assert reading["label"] == "重新站上，等回踩"
    assert reading["levels"]["first_breakout"]["date"] == day(57)
    assert reading["levels"]["previous_failed"]["date"] == day(59)
    assert reading["levels"]["breakout"]["date"] == day(60)
    assert "retest" not in reading["levels"]
