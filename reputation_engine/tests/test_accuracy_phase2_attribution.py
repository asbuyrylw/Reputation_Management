"""Phase 2.6: honest attribution -- pickup lag, control questions, negatives kept."""

from __future__ import annotations

import json

from conftest import requires_db

TARGET = ["is acme legit?", "acme reviews"]
CONTROL = ["what is acme?", "acme pricing", "acme alternatives"]


def _setup(conn, *, base_t, base_c, after_t, after_c, published_days_before_audit=30):
    """Two audits (before/after) answering target + control prompts, and one batch whose single
    article went live `published_days_before_audit` days before the 'after' audit finished."""
    bid = conn.execute("INSERT INTO businesses (name, domain) VALUES ('Acme','a.com') RETURNING id").fetchone()["id"]

    def run(days_ago, t_val, c_val):
        rid = conn.execute("INSERT INTO audit_runs (business_id, finished_at, status) "
                           "VALUES (%s, now() - make_interval(days => %s), 'complete') RETURNING id",
                           (bid, days_ago)).fetchone()["id"]
        for p in TARGET:
            conn.execute("INSERT INTO answers (run_id,business_id,engine,prompt,answer_text,goal_alignment,failed) "
                         "VALUES (%s,%s,'e',%s,'x',%s,false)", (rid, bid, p, t_val))
        for p in CONTROL:
            conn.execute("INSERT INTO answers (run_id,business_id,engine,prompt,answer_text,goal_alignment,failed) "
                         "VALUES (%s,%s,'e',%s,'x',%s,false)", (rid, bid, p, c_val))
        return rid

    r0 = run(60, base_t, base_c)
    run(0, after_t, after_c)
    batch = conn.execute(
        "INSERT INTO content_batches (business_id, gap_key, target_prompts, baseline, status) "
        "VALUES (%s,'g1',%s,%s,'open') RETURNING id",
        (bid, json.dumps(TARGET), json.dumps({"run_id": r0, "n": 2, "alignment": base_t, "sov": 0.0}))).fetchone()["id"]
    asset = conn.execute("INSERT INTO assets (business_id, published_status, published_at) "
                         "VALUES (%s,'live', now() - make_interval(days => %s)) RETURNING id",
                         (bid, published_days_before_audit)).fetchone()["id"]
    conn.execute("INSERT INTO content_drafts (business_id, batch_id, content_type, status, published_asset_id) "
                 "VALUES (%s,%s,'article','approved',%s)", (bid, batch, asset))
    conn.commit()
    return bid, batch


@requires_db
def test_model_wide_shift_is_not_credited_to_the_batch(fresh_schema, monkeypatch):
    from rep_engine import content_impact as ci
    monkeypatch.setattr(ci, "_target_alignment", lambda biz: 0.5)
    # target rose 0.0 -> 0.3, but the untargeted control questions rose by the same 0.3
    bid, batch = _setup(fresh_schema, base_t=0.0, base_c=0.0, after_t=0.3, after_c=0.3)
    out = ci.measure_batch(bid, batch)
    assert out["alignment_delta"] == 0.3 and out["control_delta"] == 0.3
    assert out["gap_pct_closed"] == 0.0          # all of it was drift, none of it ours


@requires_db
def test_targeted_excess_over_control_is_credited(fresh_schema, monkeypatch):
    from rep_engine import content_impact as ci
    monkeypatch.setattr(ci, "_target_alignment", lambda biz: 0.5)
    bid, batch = _setup(fresh_schema, base_t=0.0, base_c=0.0, after_t=0.3, after_c=0.05)
    out = ci.measure_batch(bid, batch)
    assert out["gap_pct_closed"] == 0.5          # (0.3 - 0.05) / (0.5 - 0.0)


@requires_db
def test_regression_is_kept_negative_not_floored(fresh_schema, monkeypatch):
    from rep_engine import content_impact as ci
    monkeypatch.setattr(ci, "_target_alignment", lambda biz: 0.5)
    bid, batch = _setup(fresh_schema, base_t=0.0, base_c=0.0, after_t=-0.2, after_c=0.0)
    out = ci.measure_batch(bid, batch)
    assert out["gap_pct_closed"] == -0.4 and "Regressed" in out["recommendation"]


@requires_db
def test_piece_published_just_before_the_audit_gets_no_credit_yet(fresh_schema, monkeypatch):
    from rep_engine import content_impact as ci
    monkeypatch.setattr(ci, "_target_alignment", lambda biz: 0.5)
    monkeypatch.setenv("IMPACT_PICKUP_LAG_DAYS", "7")
    bid, batch = _setup(fresh_schema, base_t=0.0, base_c=0.0, after_t=0.3, after_c=0.0,
                        published_days_before_audit=1)
    out = ci.measure_batch(bid, batch)
    assert out["published_pieces"] == 0 and out["gap_pct_closed"] is None
    assert "too new to measure" in out["recommendation"]


def test_learned_weight_non_performer_predicts_zero_not_industry_default(monkeypatch):
    from rep_engine import roi_predictor as rp
    lever = rp._lever_for("publish_faq") if hasattr(rp, "_lever_for") else None
    pts, basis, _ = rp.gain_for("publish_faq", own={lever: -0.01}, priors={})
    assert pts == 0.0 and basis == "this client"


def test_feedback_floor_no_longer_drops_negative_windows():
    from rep_engine import feedback_loop as fb
    assert max(-0.2, fb.MIN_GAIN_FLOOR) == -0.2
