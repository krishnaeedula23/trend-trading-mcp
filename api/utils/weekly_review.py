"""Weekly performance rollup for the Friday Weekly Review touchpoint.

Pure functions only (no Supabase, no Slack) so the math is easy to test.
Inputs are rows as returned by Supabase from the `trades`, `journal_entries`
and `trading_alerts` tables.
"""

import datetime
from collections import Counter
from zoneinfo import ZoneInfo

_PT = ZoneInfo("America/Los_Angeles")

FINISHED_STATUSES = ("closed", "stopped_out")
OPEN_STATUSES = ("open", "incomplete")

# Session buckets by entry time, Pacific (market 6:30am–1:00pm PT)
TIME_BUCKETS = (
    ("open", datetime.time(7, 30)),     # first hour
    ("midday", datetime.time(11, 0)),   # 7:30–11:00
    ("close", datetime.time(23, 59)),   # 11:00 onward
)


def week_bounds(today: datetime.date) -> tuple[datetime.date, datetime.date]:
    """Monday and Friday of the trading week containing `today`."""
    monday = today - datetime.timedelta(days=today.weekday())
    return monday, monday + datetime.timedelta(days=4)


def trade_r(trade: dict) -> float | None:
    """Realized R: the logged r_multiple, else derived from entry/stop/exit."""
    r = trade.get("r_multiple")
    if r is not None:
        return float(r)
    entry, stop, exit_ = trade.get("entry_price"), trade.get("stop_price"), trade.get("exit_price")
    if entry is None or stop is None or exit_ is None:
        return None
    risk = abs(entry - stop)
    if risk == 0:
        return None
    move = exit_ - entry if trade.get("direction") == "long" else entry - exit_
    return move / risk


def _outcome(trade: dict) -> int | None:
    """+1 win, -1 loss, 0 scratch, None unknown. R first, P&L as fallback."""
    value = trade_r(trade)
    if value is None:
        value = trade.get("pnl")
    if value is None:
        return None
    return (value > 0) - (value < 0)


def _time_bucket(trade: dict) -> str | None:
    entered = trade.get("entered_at")
    if not entered:
        return None
    try:
        ts = datetime.datetime.fromisoformat(str(entered).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    t = ts.astimezone(_PT).time()
    for name, before in TIME_BUCKETS:
        if t < before:
            return name
    return "close"


def _stats(trades: list[dict]) -> dict:
    """Win/loss, R and P&L totals for a list of finished trades."""
    outcomes = [_outcome(t) for t in trades]
    rs = [r for r in (trade_r(t) for t in trades) if r is not None]
    pnls = [t["pnl"] for t in trades if t.get("pnl") is not None]
    wins = sum(1 for o in outcomes if o == 1)
    losses = sum(1 for o in outcomes if o == -1)
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": wins / len(trades) if trades else 0.0,
        "total_r": sum(rs),
        "avg_r": sum(rs) / len(rs) if rs else 0.0,
        "total_pnl": sum(pnls),
    }


def compute_weekly_review(
    trades: list[dict],
    journals: list[dict],
    alerts: list[dict],
    prev_trades: list[dict],
    week_start: datetime.date,
    week_end: datetime.date,
) -> dict:
    """Roll up one week of trades, journal entries and alerts.

    Keys that match `weekly_reviews` columns are listed in REVIEW_COLUMNS;
    the rest are only used for the Slack post and the API response.
    """
    finished = [t for t in trades if t.get("status") in FINISHED_STATUSES]
    still_open = [t for t in trades if t.get("status") in OPEN_STATUSES]
    week = _stats(finished)
    prev = _stats([t for t in prev_trades if t.get("status") in FINISHED_STATUSES])

    # Per setup (ranked by total R: what each setup contributed this week)
    by_setup: dict[str, list[dict]] = {}
    for t in finished:
        by_setup.setdefault(t.get("setup_type") or "unknown", []).append(t)
    setup_breakdown = {s: _stats(ts) for s, ts in by_setup.items()}
    ranked = sorted(setup_breakdown, key=lambda s: setup_breakdown[s]["total_r"], reverse=True)
    best_setup = ranked[0] if ranked else None
    worst_setup = ranked[-1] if len(ranked) > 1 else None

    # Per time of day
    by_bucket: dict[str, list[dict]] = {}
    for t in finished:
        by_bucket.setdefault(_time_bucket(t) or "unknown", []).append(t)
    time_of_day = {b: _stats(ts) for b, ts in by_bucket.items()}

    # Best and worst single trade by R
    with_r = [(trade_r(t), t) for t in finished if trade_r(t) is not None]
    best_trade = max(with_r, key=lambda x: x[0]) if with_r else None
    worst_trade = min(with_r, key=lambda x: x[0]) if len(with_r) > 1 else None

    # Journal: rules, emotions, grades
    rated = [j for j in journals if j.get("followed_rules") is not None]
    rules_followed_pct = (
        100.0 * sum(1 for j in rated if j["followed_rules"]) / len(rated) if rated else None
    )
    broken = Counter(r for j in journals for r in (j.get("rules_broken") or []))
    by_date = {}
    for t in finished:
        by_date.setdefault(t.get("date"), []).append(t)
    emotional: dict[str, dict] = {}
    for j in journals:
        state = j.get("emotional_state")
        if not state:
            continue
        day = _stats(by_date.get(j.get("date"), []))
        e = emotional.setdefault(state, {"days": 0, "trades": 0, "total_r": 0.0})
        e["days"] += 1
        e["trades"] += day["trades"]
        e["total_r"] += day["total_r"]
    for e in emotional.values():
        e["avg_r"] = e["total_r"] / e["trades"] if e["trades"] else 0.0

    # Alerts: how many fired, how many were taken, how the reviewed ones played out
    alert_results = Counter(
        ((a.get("details") or {}).get("review") or {}).get("result")
        for a in alerts
        if ((a.get("details") or {}).get("review") or {}).get("result")
    )
    passed_winners = sum(
        1 for a in alerts
        if not a.get("traded")
        and ((a.get("details") or {}).get("review") or {}).get("result") == "Winner"
    )

    return {
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "total_trades": week["trades"],
        "wins": week["wins"],
        "losses": week["losses"],
        "win_rate": week["win_rate"],
        "total_pnl": week["total_pnl"],
        "total_r": week["total_r"],
        "avg_r": week["avg_r"],
        "best_setup": best_setup,
        "worst_setup": worst_setup,
        "setup_breakdown": setup_breakdown,
        "time_of_day_breakdown": time_of_day,
        "rules_followed_pct": rules_followed_pct,
        "emotional_correlation": emotional,
        # Extras for the post / response only
        "prev_week": prev,
        "open_trades": len(still_open),
        "missing_result": sum(1 for t in finished if _outcome(t) is None),
        "best_trade": _trade_summary(best_trade),
        "worst_trade": _trade_summary(worst_trade),
        "journal_days": len(journals),
        "rules_broken": dict(broken.most_common()),
        "session_grades": [j.get("session_grade") for j in journals if j.get("session_grade")],
        "alerts_fired": len(alerts),
        "alerts_taken": sum(1 for a in alerts if a.get("traded")),
        "alert_results": dict(alert_results),
        "alerts_passed_winners": passed_winners,
    }


REVIEW_COLUMNS = (
    "week_start", "week_end", "total_trades", "wins", "losses", "win_rate",
    "total_pnl", "total_r", "avg_r", "best_setup", "worst_setup",
    "setup_breakdown", "time_of_day_breakdown", "rules_followed_pct",
    "emotional_correlation",
)


def _trade_summary(pair: tuple[float, dict] | None) -> dict | None:
    if not pair:
        return None
    r, t = pair
    return {
        "date": t.get("date"),
        "ticker": t.get("ticker"),
        "direction": t.get("direction"),
        "setup_type": t.get("setup_type"),
        "r": r,
        "pnl": t.get("pnl"),
    }


def _setup_name(setup: str) -> str:
    return setup.replace("_", " ").title()


def _delta(now: float, before: float, fmt: str) -> str:
    return f" ({'+' if now - before >= 0 else '-'}{fmt.format(abs(now - before))} vs last week)"


def format_weekly_review(review: dict) -> str:
    """Slack mrkdwn for the Friday Weekly Review post."""
    start = datetime.date.fromisoformat(review["week_start"])
    end = datetime.date.fromisoformat(review["week_end"])
    lines = [
        "─" * 40,
        f"📅  *WEEKLY REVIEW — {start:%b %-d} to {end:%b %-d}*",
        "─" * 40,
        "",
    ]

    prev = review["prev_week"]
    if review["total_trades"] == 0:
        lines.append("*📊 Results*")
        lines.append("  No closed trades logged this week.")
        if prev["trades"]:
            lines.append(f"  Last week: {prev['trades']} trades | {prev['total_r']:+.1f}R | ${prev['total_pnl']:+,.0f}")
    else:
        lines += [
            "*📊 Results*",
            f"  Trades: *{review['total_trades']}*  |  W/L: {review['wins']}/{review['losses']}"
            f"  |  Win rate: *{review['win_rate']:.0%}*",
            f"  Total: *{review['total_r']:+.1f}R*{_delta(review['total_r'], prev['total_r'], '{:.1f}R')}",
            f"  P&L: *${review['total_pnl']:+,.0f}*{_delta(review['total_pnl'], prev['total_pnl'], '${:,.0f}')}",
            f"  Avg R per trade: {review['avg_r']:+.2f}R",
        ]
        best, worst = review["best_trade"], review["worst_trade"]
        if best:
            lines.append(f"  Best: {best['ticker']} {_setup_name(best['setup_type'] or '?')} {best['r']:+.1f}R ({best['date']})")
        if worst:
            lines.append(f"  Worst: {worst['ticker']} {_setup_name(worst['setup_type'] or '?')} {worst['r']:+.1f}R ({worst['date']})")

        lines += ["", "*🎯 By setup*"]
        ranked = sorted(review["setup_breakdown"].items(), key=lambda kv: kv[1]["total_r"], reverse=True)
        for setup, s in ranked:
            lines.append(
                f"  `{_setup_name(setup):<24}` {s['trades']} trades | {s['win_rate']:.0%} win | "
                f"{s['total_r']:+.1f}R (avg {s['avg_r']:+.2f}R)"
            )

        tod = review["time_of_day_breakdown"]
        if any(b in tod for b in ("open", "midday", "close")):
            lines += ["", "*🕐 By time of day (PT)*"]
            labels = {"open": "Open (6:30–7:30)", "midday": "Midday (7:30–11)", "close": "Close (11–1)"}
            for bucket, label in labels.items():
                if bucket in tod:
                    s = tod[bucket]
                    lines.append(f"  `{label:<17}` {s['trades']} trades | {s['win_rate']:.0%} win | {s['total_r']:+.1f}R")

    lines += ["", "*🧭 Discipline*"]
    if review["journal_days"]:
        lines.append(f"  Journal entries: {review['journal_days']}/5 days")
    else:
        lines.append("  No journal entries this week.")
    if review["rules_followed_pct"] is not None:
        lines.append(f"  Followed rules: *{review['rules_followed_pct']:.0f}%* of journaled days")
    if review["rules_broken"]:
        top = ", ".join(f"{rule} ({n}x)" for rule, n in list(review["rules_broken"].items())[:3])
        lines.append(f"  Rules broken: {top}")
    if review["session_grades"]:
        lines.append(f"  Session grades: {' '.join(review['session_grades'])}")
    if review["emotional_correlation"]:
        moods = sorted(review["emotional_correlation"].items(), key=lambda kv: kv[1]["total_r"], reverse=True)
        lines.append("  Mood vs results: " + ", ".join(
            f"{state} {e['total_r']:+.1f}R over {e['days']}d" for state, e in moods
        ))

    lines += ["", "*🔔 Alerts*"]
    if review["alerts_fired"]:
        lines.append(f"  Fired: {review['alerts_fired']}  |  Taken: {review['alerts_taken']}")
        results = review["alert_results"]
        if results:
            lines.append("  Played out: " + ", ".join(f"{k} {v}" for k, v in sorted(results.items())))
        if review["alerts_passed_winners"]:
            lines.append(f"  Winners you passed on: {review['alerts_passed_winners']}")
    else:
        lines.append("  No alerts fired this week.")

    flags = []
    if review["open_trades"]:
        flags.append(f"{review['open_trades']} trade(s) still open or missing details")
    if review["missing_result"]:
        flags.append(f"{review['missing_result']} closed trade(s) have no R or P&L")
    if flags:
        lines += ["", "⚠️ " + "; ".join(flags) + "."]

    lines += ["", "─" * 40]
    if review["total_trades"]:
        lines.append("_Review the losers first. What would you do differently next week?_")
    else:
        lines.append("_Log trades and journal daily so next Friday's review has something to show._")
    return "\n".join(lines)
