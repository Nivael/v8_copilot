"""Dated, read-only ST briefs and replayable price-structure observations."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from statistics import mean, median
import sqlite3
from zoneinfo import ZoneInfo

from market_activity import MarketActivityRepository
from market_context import BROAD_MARKET, CSI_2000
from settings import BASE_DB, MARKET_ACTIVITY_DB, MARKET_CONTEXT_DB, P7_INTELLIGENCE_DB, P8_QFQ_DB
from workbench_views import WATCHED

REFERENCE = Path(__file__).with_name("out") / "st_brief_reference.json"
WATCH = frozenset(entry.split(".")[0] for entry in WATCHED)
VERSION = "st_brief_v1"
SESSION_WINDOW = 60
RANGE_CUTOFF = 0.25
VOLUME_CUTOFF = 1.3
RETEST_TOLERANCE = 0.02
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Bar:
    day: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None


def finite(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def valid_bar(day, opening, high, low, close, volume):
    price = [finite(value) for value in (opening, high, low, close)]
    if any(value is None or value <= 0 for value in price):
        return None
    opening, high, low, close = price
    if not low <= min(opening, close) <= max(opening, close) <= high:
        return None
    volume = finite(volume)
    if volume is not None and volume <= 0:
        return None
    return Bar(day, opening, high, low, close, volume)


def volume_multiple(bar, earlier):
    if bar.volume is None or not earlier or any(p.volume is None for p in earlier):
        return None
    return bar.volume / mean(p.volume for p in earlier)


def point(bar, price):
    return {"date": bar.day, "price": price}


def levels(bars):
    """Find a recent low, then its first confirmed higher low and frozen resistance."""
    start = max(0, len(bars) - 15)
    base_index = min(range(start, len(bars)), key=lambda i: (bars[i].low, -i))
    base = bars[base_index]
    output = {"floor": point(base, base.low)}
    higher = next((
        i for i in range(base_index + 2, len(bars) - 1)
        if base.low < bars[i].low < min(bars[i - 1].low, bars[i + 1].low)
    ), None)
    if higher is None:
        return output
    output["higher_low"] = point(bars[higher], bars[higher].low)
    prior_high = max(bars[base_index + 1:higher], key=lambda p: p.high)
    output["resistance"] = point(prior_high, prior_high.high)
    breakout = next((i for i in range(higher + 1, len(bars)) if bars[i].close > prior_high.high), None)
    if breakout is None:
        if any(p.high > prior_high.high for p in bars[higher + 1:]):
            output["intraday_rejection"] = True
        return output
    def record_breakout(index):
        bar = bars[index]
        output["breakout"] = point(bar, bar.close)
        output["breakout_volume_multiple"] = (
            volume_multiple(bar, bars[index - 5:index]) if index >= 5 else None
        )

    record_breakout(breakout)
    for index in range(breakout + 1, len(bars)):
        bar = bars[index]
        if "failed" in output:
            if bar.close > prior_high.high:
                output.setdefault("first_breakout", output["breakout"])
                output["previous_failed"] = output.pop("failed")
                output.pop("retest", None)
                record_breakout(index)
        elif bar.close < prior_high.high:
            output["failed"] = point(bar, bar.close)
        elif "retest" not in output and (
            prior_high.high * (1 - RETEST_TOLERANCE) <= bar.low <= prior_high.high * (1 + RETEST_TOLERANCE)
        ):
            output["retest"] = point(bar, bar.low)
    return output


def stock_reading(bars, sessions, *, range_complete=True):
    last = bars[-1] if bars else None
    if not last or last.day != sessions[-1]:
        return {"stage": "insufficient", "next": "等所选交易日的有效成交行情。"}
    if len(bars) < 20:
        return {"stage": "insufficient", "close": last.close, "next": (
            f"同一复权口径的连续行情仅有 {len(bars)} 根，至少需要 20 根。期内已确认全天停牌单列。"
        )}

    ma5 = mean(p.close for p in bars[-5:])
    ma20 = mean(p.close for p in bars[-20:])
    range_ready = range_complete and len(sessions) == SESSION_WINDOW
    low = min(p.low for p in bars)
    high = max(p.high for p in bars)
    position = (last.close - low) / (high - low) if range_ready and high > low else None
    volume5 = volume_multiple(last, bars[-6:-1])
    # The normal-volume companion excludes completely one-price days.
    normal_earlier = [p for p in bars[:-1] if p.high > p.low][-20:]
    volume20 = volume_multiple(last, normal_earlier) if len(normal_earlier) == 20 else None
    shape = levels(bars)
    floor = shape["floor"]["price"]
    resistance = shape.get("resistance", {}).get("price")
    if "failed" in shape:
        stage = "failed"
        next_check = f"观察能否重新收上 {resistance:.2f}，以及回落是否仍守住 {floor:.2f}。"
    elif "retest" in shape:
        stage = "held"
        next_check = f"下一次收盘继续核对 {resistance:.2f} 是否守住。"
    elif "breakout" in shape:
        stage = "breakout"
        next_check = f"等后续回落触及 {resistance:.2f} 附近，再看收盘能否守住。"
    elif resistance is not None:
        stage = "building"
        next_check = f"已出现较高低点，观察能否收过前一轮反弹高点 {resistance:.2f}。"
    elif last.close > ma5:
        stage = "bouncing"
        next_check = f"等下一次回落，观察是否能在 {floor:.2f} 上方形成新低点。"
    else:
        stage = "weak"
        next_check = f"先看收盘能否回到 5 日线 {ma5:.2f} 上方。"

    reading = {
        "stage": stage, "next": next_check, "close": last.close,
        "ma5": round(ma5, 4), "ma20": round(ma20, 4),
        "above_ma5": last.close > ma5, "above_ma20": last.close > ma20,
        "range_position": position, "vol5": volume5, "vol20": volume20,
        "checks": {
            "low_zone": position < RANGE_CUTOFF if position is not None else None,
            "above_ma5": last.close > ma5,
            "volume": volume5 > VOLUME_CUTOFF if volume5 is not None else None,
        },
        "levels": shape,
        "bars": [{"date": p.day, "close": p.close, "low": p.low, "high": p.high} for p in bars[-20:]],
    }
    if stage == "breakout" and "previous_failed" in shape:
        reading["label"] = "重新站上，等回踩"
    return reading


def read_rows(path, query, parameters):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(query, parameters).fetchall()


def local_dates(path, through):
    return [d for (d,) in read_rows(
        path, "select distinct trade_date from activity_snapshots where trade_date<=? "
        "and daily_row_count>0 and daily_basic_row_count>0 and limit_row_count>0 "
        "order by trade_date desc limit 30", (through,),
    )]


def market_sessions(database, day):
    dates = read_rows(
        database, "select trade_date from benchmark_daily where benchmark_id=? and trade_date<=? "
        "and close>0 order by trade_date desc limit ?",
        (BROAD_MARKET.benchmark_id, day, SESSION_WINDOW),
    )
    return [row[0] for row in reversed(dates)]


def price_history(path, start, day, symbols):
    if not symbols:
        return {}
    marks = ",".join("?" for _ in symbols)
    rows = read_rows(
        path, "select symbol, trade_date, open, high, low, close, volume "
        f"from daily_prices where adjust='qfq' and trade_date between ? and ? and symbol in ({marks})",
        (start, day, *symbols),
    )
    return {(symbol, day): valid_bar(day, *row) for symbol, day, *row in rows}


def describe_market(st_change, benchmark, above20, traded):
    excess = st_change - benchmark if st_change is not None and benchmark is not None else None
    if st_change is None:
        return "板块判断待齐", "等同日板块涨跌、小盘基准和成分股 20 日线覆盖。", excess
    if st_change <= 0:
        return "板块当日走弱" if st_change < 0 else "板块当日持平", (
            "下一次对照小盘表现和站上 20 日线的比例，观察走弱是否扩散。"
        ), excess
    if excess is not None and excess > 0 and above20 > traded / 2:
        return "ST 上涨跑赢小盘，多数站上 20 日线", (
            "下一次观察相对强势和站上 20 日线的比例能否延续。"
        ), excess
    return "ST 有修复，扩散待确认", "下一次同时观察相对小盘的涨跌差和站上 20 日线的比例。", excess


def trailing_bars(prices, symbol, days):
    """An unexplained missing market session breaks the usable series."""
    result = []
    for day in reversed(days):
        bar = prices.get((symbol, day))
        if bar is None:
            break
        result.append(bar)
    return list(reversed(result))


def announcement_brief(day, activity_path, intelligence_path):
    if not intelligence_path.is_file():
        return [], "该日没有已接入本页的本地公告快照。"
    from p7_daily import build_daily_payload

    try:
        packet = build_daily_payload(as_of=day, activity_database=activity_path, intelligence_database=intelligence_path)
    except (sqlite3.DatabaseError, ValueError):
        LOGGER.exception("Unable to read dated ST announcement leads")
        return [], "本地公告索引无法读取。行情部分可以单独核对。"
    cutoff = packet.checked_through.get("announcements")
    if not cutoff or cutoff < day or packet.release_status.get("p7a_announcements") == "unavailable":
        return [], "所选日的本地公告覆盖待更新。"

    events = []
    for item in packet.priority_announcements:
        urls = item.get("source_urls") or []
        titles = item.get("titles") or []
        valid_url = next((url for url in urls if url.startswith("https://")), None)
        if not valid_url or not titles:
            continue
        category = {
            "risk_warning_and_delisting": "risk",
            "regulatory_and_discipline": "investigation",
            "control_and_ownership": "suspension",
        }.get(item["category"], "disclosure")
        events.append({
            "id": item["bundle_id"], "symbol": item["symbol"], "name": "公告线索", "category": category,
            "title": titles[0], "timing": f"{day} · 目录日期，披露时点待核",
            "fact": f"同一主题在本地目录有 {len(item.get('announcement_ids', []))} 份材料。",
            "next": "核对公告正文、实际公开时点、涉及的主体与生效条件。", "source_url": valid_url,
        })
    return events, "以下为本地公告目录的同日线索。正文、上载时间及生效日以原件为准。"


def local_brief(day, activity_path, context_path, base_path, overlay_path, intelligence_path):
    activity = MarketActivityRepository(activity_path)
    snapshot = activity.latest_valid_snapshot(day)
    if snapshot is None:
        return None
    facts = activity.latest_facts(start_date=day, through=day)
    sessions = market_sessions(context_path, day)
    aligned = bool(sessions and sessions[-1] == day)
    active = [f for f in facts if f.suspension_status == "trading" and f.volume is not None and f.volume > 0]
    stocks = []
    if aligned:
        suspended = defaultdict(set)
        for fact in activity.latest_facts(start_date=sessions[0], through=day):
            if fact.suspension_status == "suspended":
                suspended[fact.symbol].add(fact.trade_date)
        symbols = [f.symbol for f in active]
        first = price_history(base_path, sessions[0], day, symbols)
        fallback = price_history(overlay_path, sessions[0], day, symbols)
        symbols_with_prices = {symbol for prices in (first, fallback) for symbol, _ in prices}

    for fact in facts:
        row = {"symbol": fact.symbol, "name": fact.name or fact.symbol, "change": fact.pct_chg, "watch": fact.symbol in WATCH}
        if fact.suspension_status == "suspended":
            reading = {"stage": "suspended", "next": "等下一次有成交的复牌日。", "change": None}
        elif not aligned or fact.symbol not in symbols_with_prices:
            reading = {"stage": "insufficient", "next": "所选日缺少同窗前复权日线或交易日历。", "close": fact.close}
        else:
            # Use a whole history from one price basis. No row-wise adjusted-price splicing.
            known_suspensions = suspended[fact.symbol]
            expected = [key for key in sessions if key not in known_suspensions]
            series = max((trailing_bars(prices, fact.symbol, expected) for prices in (first, fallback)), key=len)
            reading = stock_reading(series, sessions, range_complete=len(series) == len(expected))
        stocks.append({**row, **reading})

    changes = [value for f in active if (value := finite(f.pct_chg)) is not None]
    ma20 = [row["above_ma20"] for row in stocks if "above_ma20" in row]
    small = read_rows(
        context_path, "select pct_change from benchmark_daily where benchmark_id=? and trade_date=?",
        (CSI_2000.benchmark_id, day),
    )
    benchmark = finite(small[0][0]) if small else None
    st_move = mean(changes) if changes else None
    traded = len(active)
    halted = sum(f.suspension_status == "suspended" for f in facts)
    members = snapshot.membership_count
    full = traded + halted == members and len(changes) == traded
    title, next_check, excess = describe_market(st_move, benchmark, sum(ma20), traded)
    if not full:
        title = "板块仅有部分样本"
        next_check = "先补齐有成交成员的当日行情，再更新对整个板块的判断。"
    events, event_note = announcement_brief(day, activity_path, intelligence_path)
    return {
        "mode": "replay",
        "market": {
            "headline": title, "next": next_check,
            "st_name": "ST 样本等权", "st_change": st_move, "benchmark_name": CSI_2000.name,
            "benchmark_change": benchmark, "excess": excess, "up": sum(r > 0 for r in changes),
            "flat": sum(r == 0 for r in changes), "down": sum(r < 0 for r in changes),
            "member_count": members, "ma20_above": sum(ma20), "ma20_total": len(ma20),
            "median_change": median(changes) if changes else None,
            "amount_billion": (
                sum(f.amount for f in active) / 100_000 if active and all(f.amount is not None for f in active) else None
            ),
            "halted": halted,
        },
        "stocks": stocks,
        "events": events,
        "coverage": {
            "prices": f"活动记录 {len(facts)}/{members}，有成交 {traded}，20 日线可算 {len(ma20)}/{traded}。",
            "events": event_note,
            "source": f"本机 Tushare 活动快照 {snapshot.snapshot_id}、前复权日线与同日中证 2000。",
        },
    }


def load_reference(path):
    if not path.is_file():
        return None
    try:
        reference = json.loads(path.read_text(encoding="utf-8"))
        if (
            isinstance(reference, dict) and reference.get("mode") == "reference"
            and datetime.strptime(reference["date"], "%Y-%m-%d").date().isoformat() == reference["date"]
            and isinstance(reference["market"], dict) and isinstance(reference["stocks"], list)
            and isinstance(reference["events"], list) and isinstance(reference["coverage"], dict)
        ):
            return reference
    except (KeyError, OSError, TypeError, ValueError):
        LOGGER.warning("Invalid local ST brief reference; retaining local replay")
    return None


def get_brief(
    day=None, *, activity_path=MARKET_ACTIVITY_DB, context_path=MARKET_CONTEXT_DB,
    base_path=BASE_DB, overlay_path=P8_QFQ_DB, intelligence_path=P7_INTELLIGENCE_DB,
    reference_path=REFERENCE, today=None,
):
    reference = load_reference(reference_path)
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    today_text = today.isoformat()
    dated = {d: "replay" for d in local_dates(activity_path, today_text)} if activity_path.is_file() else {}
    if reference and reference["date"] <= today_text:
        dated.setdefault(reference["date"], "reference")
    dates = [{"date": key, "mode": dated[key]} for key in sorted(dated, reverse=True)]
    selected = day or (dates[0]["date"] if dates else today_text)
    result = None
    if selected <= today_text and dated.get(selected) != "reference" and activity_path.is_file():
        result = local_brief(selected, activity_path, context_path, base_path, overlay_path, intelligence_path)
    if result is None and reference and selected == reference["date"] and selected <= today_text:
        result = {key: value for key, value in reference.items() if key != "date"}
    if result is None:
        result = {
            "mode": "unavailable", "market": None, "stocks": [], "events": [],
            "coverage": {"prices": "该日没有本机成分与行情快照。", "events": "该日无已接入的事件清单。"},
        }
    return {
        **result, "version": VERSION, "date": selected, "dates": dates,
        "latest_replay": next((item["date"] for item in dates if item["mode"] == "replay"), None),
        "today": today_text,
    }
