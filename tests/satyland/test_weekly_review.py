import datetime

from api.utils.weekly_review import (
    REVIEW_COLUMNS,
    compute_weekly_review,
    format_weekly_review,
    trade_r,
    week_bounds,
)

MON = datetime.date(2026, 11, 30)
FRI = datetime.date(2026, 12, 4)


def _trade(**kw):
    base = {
        "date": "2026-12-01", "ticker": "SPY", "direction": "long",
        "setup_type": "flag_into_ribbon", "status": "closed",
        "entered_at": "2026-12-01T14:45:00+00:00",  # 6:45am PT
    }
    base.update(kw)
    return base


def test_week_bounds_mid_week_and_friday():
    assert week_bounds(datetime.date(2026, 12, 2)) == (MON, FRI)
    assert week_bounds(FRI) == (MON, FRI)


def test_trade_r_prefers_logged_value_then_derives():
    assert trade_r({"r_multiple": 1.5}) == 1.5
    assert trade_r({"direction": "long", "entry_price": 100, "stop_price": 99, "exit_price": 102}) == 2.0
    assert trade_r({"direction": "short", "entry_price": 100, "stop_price": 101, "exit_price": 101}) == -1.0
    assert trade_r({"entry_price": 100, "stop_price": 100, "exit_price": 101}) is None
    assert trade_r({"entry_price": 100}) is None


def test_compute_rollup():
    trades = [
        _trade(r_multiple=2.0, pnl=200),
        _trade(r_multiple=-1.0, pnl=-100, status="stopped_out", setup_type="golden_gate",
               entered_at="2026-12-02T19:30:00+00:00", date="2026-12-02"),  # 11:30am PT
        _trade(r_multiple=0.5, pnl=50, date="2026-12-02", entered_at="2026-12-02T16:00:00+00:00"),  # 8am PT
        _trade(status="open"),
    ]
    prev = [_trade(r_multiple=1.0, pnl=100, date="2026-11-24")]
    journals = [
        {"date": "2026-12-01", "followed_rules": True, "emotional_state": "focused", "session_grade": "A"},
        {"date": "2026-12-02", "followed_rules": False, "rules_broken": ["chased entry"],
         "emotional_state": "anxious", "session_grade": "C"},
    ]
    alerts = [
        {"traded": True, "details": {"review": {"result": "Winner"}}},
        {"traded": False, "details": {"review": {"result": "Winner"}}},
        {"traded": False, "details": {"review": {"result": "Loser"}}},
        {"traded": False, "details": {}},
    ]

    r = compute_weekly_review(trades, journals, alerts, prev, MON, FRI)

    assert r["total_trades"] == 3
    assert (r["wins"], r["losses"]) == (2, 1)
    assert r["total_r"] == 1.5
    assert r["total_pnl"] == 150
    assert r["avg_r"] == 0.5
    assert r["best_setup"] == "flag_into_ribbon"
    assert r["worst_setup"] == "golden_gate"
    assert r["time_of_day_breakdown"]["open"]["trades"] == 1
    assert r["time_of_day_breakdown"]["midday"]["trades"] == 1
    assert r["time_of_day_breakdown"]["close"]["trades"] == 1
    assert r["best_trade"]["r"] == 2.0 and r["worst_trade"]["r"] == -1.0
    assert r["rules_followed_pct"] == 50.0
    assert r["rules_broken"] == {"chased entry": 1}
    assert r["emotional_correlation"]["focused"]["total_r"] == 2.0
    assert r["emotional_correlation"]["anxious"]["total_r"] == -0.5
    assert r["open_trades"] == 1
    assert r["prev_week"]["total_r"] == 1.0
    assert (r["alerts_fired"], r["alerts_taken"]) == (4, 1)
    assert r["alert_results"] == {"Winner": 2, "Loser": 1}
    assert r["alerts_passed_winners"] == 1
    assert set(REVIEW_COLUMNS) <= set(r)

    text = format_weekly_review(r)
    assert "WEEKLY REVIEW — Nov 30 to Dec 4" in text
    assert "+1.5R" in text
    assert "Flag Into Ribbon" in text
    assert "Followed rules: *50%*" in text
    assert "Winners you passed on: 1" in text
    assert "1 trade(s) still open" in text


def test_empty_week_posts_cleanly():
    r = compute_weekly_review([], [], [], [], MON, FRI)
    assert r["total_trades"] == 0 and r["best_setup"] is None and r["rules_followed_pct"] is None
    text = format_weekly_review(r)
    assert "No closed trades logged this week." in text
    assert "No journal entries this week." in text
    assert "No alerts fired this week." in text
    assert "coming soon" not in text


def test_closed_trade_without_result_is_flagged():
    r = compute_weekly_review([_trade()], [], [], [], MON, FRI)
    assert r["missing_result"] == 1
    assert "have no R or P&L" in format_weekly_review(r)
