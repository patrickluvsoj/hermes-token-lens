"""M2 engine: generation→evaluation pipeline with a fake host LLM, threshold
hiding, meta budget abort, watermark, inheritance interplay."""
import json
import time
from types import SimpleNamespace

import engine
import token_lens_core as core


class FakeLlm:
    """Stands in for agent.plugin_llm.PluginLlm. Scripted responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete_structured(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        parsed, usage_in, usage_out = item
        return SimpleNamespace(
            text=json.dumps(parsed), provider="fake", model="fake-1",
            agent_id="", parsed=parsed, content_type="json",
            usage=SimpleNamespace(input_tokens=usage_in, output_tokens=usage_out,
                                  total_tokens=usage_in + usage_out,
                                  cache_read_tokens=0, cache_write_tokens=0,
                                  cost_usd=None),
            audit={},
        )


CFG = {"meta_budget_tokens": 50000, "score_threshold": 6, "evolve_rules": True,
       "min_sessions": 10, "refresh_every": 5}


def _seed_sessions(conn, n=10):
    with core.write_txn(conn):
        for i in range(n):
            conn.execute(
                "INSERT OR REPLACE INTO session_rollups (session_id, analyzed_at,"
                " analyzer_version, rules_version, precision, provenance, totals_json,"
                " buckets_json, api_calls, turns, started_ts, ended_ts)"
                " VALUES (?, ?, 1, 1, 'exact', 'recorder', ?, ?, 12, 6, ?, ?)",
                (f"llm-{i}", time.time(),
                 json.dumps({"input": 80_000, "output": 20_000, "cache_read": 10_000,
                             "cache_write": 0, "reasoning": 0, "billed": 110_000}),
                 json.dumps({"system_prompt": 30_000, "history.user": 50_000,
                             "output": 20_000}),
                 time.time() - 120, time.time() - 60),
            )


def _cand(title="Trim the skills index", target="config:skills-index",
          savings=8.0, risk="low"):
    return {"title": title, "target": target, "category": "skill_loading",
            "evidence": "skills are 27% of input per AGGREGATES",
            "est_savings_pct": savings, "risk": risk,
            "risk_note": "agent may stop discovering a removed skill",
            "plan_steps": ["Open dashboard → Skills", "Disable unused skills",
                           "Re-check Token Lens after ~5 sessions"]}


def test_full_run_shows_passing_and_hides_failing(db):
    _seed_sessions(db)
    llm = FakeLlm([
        ({"suggestions": [_cand(), _cand(title="Vague idea", target="misc:vibes")]},
         3000, 500),
        ({"scores": [
            {"index": 0, "total": 8, "verdict_note": "solid"},
            {"index": 1, "total": 3, "verdict_note": "no evidence"},
        ]}, 1000, 200),
    ])
    result = engine.run_llm_refresh(db, llm, CFG)
    assert result["status"] == "done"
    assert result["shown"] == 1 and result["hidden"] == 1
    rows = db.execute("SELECT title, status, kind, scores_json FROM suggestions ORDER BY id").fetchall()
    assert rows[0]["status"] == "shown" and rows[0]["kind"] == "llm"
    assert rows[1]["status"] == "hidden"
    assert json.loads(rows[0]["scores_json"])["total"] == 8


def test_meta_ledger_records_usage_and_purposes(db):
    _seed_sessions(db)
    llm = FakeLlm([
        ({"suggestions": [_cand()]}, 3000, 500),
        ({"scores": [{"index": 0, "total": 9}]}, 1000, 200),
    ])
    engine.run_llm_refresh(db, llm, CFG)
    run = db.execute("SELECT * FROM suggestion_runs WHERE kind='llm'").fetchone()
    assert run["tokens_input"] == 4000 and run["tokens_output"] == 700
    purposes = json.loads(run["purpose_breakdown_json"])
    assert set(purposes) == {"token-lens.suggest", "token-lens.evaluate"}
    assert run["rubric_version"] == 1
    assert run["model"] == "fake-1"


def test_budget_abort_skips_evaluation_and_shows_nothing(db):
    _seed_sessions(db)
    llm = FakeLlm([
        ({"suggestions": [_cand()]}, 60000, 5000),  # generation alone blows 50k
    ])
    result = engine.run_llm_refresh(db, llm, CFG)
    assert result["status"] == "skipped"
    assert "budget" in result["reason"]
    assert len(llm.calls) == 1  # evaluator never called — no further spend
    assert db.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0


def test_llm_failure_marks_skipped_with_reason(db):
    _seed_sessions(db)
    llm = FakeLlm([RuntimeError("provider down")])
    result = engine.run_llm_refresh(db, llm, CFG)
    assert result["status"] == "skipped"
    assert "provider down" in result["reason"]


def test_empty_candidates_is_a_valid_done(db):
    _seed_sessions(db)
    llm = FakeLlm([({"suggestions": []}, 2000, 100)])
    result = engine.run_llm_refresh(db, llm, CFG)
    assert result["status"] == "done"
    assert "clean bill" in result["reason"]
    assert len(llm.calls) == 1  # no evaluator call for zero candidates


def test_watermark_blocks_second_run_at_same_count(db):
    _seed_sessions(db)
    llm = FakeLlm([
        ({"suggestions": []}, 100, 10),
    ])
    assert engine.run_llm_refresh(db, llm, CFG)["status"] == "done"
    again = engine.run_llm_refresh(db, FakeLlm([]), CFG)
    assert again["status"] == "skipped" and "watermark" in again["reason"]


def test_dismissed_llm_suggestion_inherits_on_regeneration(db):
    _seed_sessions(db)
    llm1 = FakeLlm([
        ({"suggestions": [_cand()]}, 1000, 100),
        ({"scores": [{"index": 0, "total": 9}]}, 500, 50),
    ])
    engine.run_llm_refresh(db, llm1, CFG)
    row = db.execute("SELECT id FROM suggestions").fetchone()
    with core.write_txn(db):
        core.set_suggestion_status(db, row["id"], "dismissed")
    _seed_sessions(db, n=16)  # advance the watermark
    llm2 = FakeLlm([
        ({"suggestions": [_cand()]}, 1000, 100),  # same target -> same fingerprint
        ({"scores": [{"index": 0, "total": 9}]}, 500, 50),
    ])
    result = engine.run_llm_refresh(db, llm2, CFG)
    newest = db.execute("SELECT status FROM suggestions ORDER BY id DESC LIMIT 1").fetchone()
    assert newest["status"] == "dismissed"  # same savings: stays dismissed
    assert result["shown"] == 1  # engine counted the rubric pass; status honors the user


def test_bad_category_falls_back_to_unattributed(db):
    _seed_sessions(db)
    cand = _cand()
    cand["category"] = "made_up_category"
    llm = FakeLlm([
        ({"suggestions": [cand]}, 1000, 100),
        ({"scores": [{"index": 0, "total": 9}]}, 500, 50),
    ])
    engine.run_llm_refresh(db, llm, CFG)
    row = db.execute("SELECT category FROM suggestions").fetchone()
    assert row["category"] == "unattributed"


def test_inputs_never_contain_transcripts(db):
    _seed_sessions(db)
    inputs = engine.build_inputs(db)
    blob = json.dumps(inputs)
    assert "messages" not in blob and "content" not in blob
    assert inputs["week_total_tokens"] > 0
    assert "config_snapshot" in inputs


def test_timeout_reaches_both_host_calls(db):
    for index, (settings, expected) in enumerate([({}, 180), ({"llm_timeout_s": "91.5"}, 91.5)]):
        _seed_sessions(db, 10 + index)
        llm = FakeLlm([({"suggestions": [_cand()]}, 50, 40),
                       ({"scores": [{"index": 0, "total": 8}]}, 50, 20)])
        assert engine.run_llm_refresh(db, llm, settings)["status"] == "done"
        assert [call["timeout"] for call in llm.calls] == [expected, expected]


def test_invalid_timeout_falls_back():
    for raw in (None, "slow", False, True, 0, -1, "NaN", "inf", 10**500):
        assert engine.refresh_timeout({"llm_timeout_s": raw}) == 180


def test_failed_evaluation_preserves_same_target_and_partial_usage(db):
    _seed_sessions(db)
    with core.write_txn(db):
        core.insert_suggestion(db, run_id=None, fingerprint="config:skills-index",
                               title="Existing", evidence="old", plan_md="p", category="c",
                               est_savings_pct=5)
    for i, response in enumerate([TimeoutError("slow"), (None, 1, 2),
                                  ({"scores": []}, 1, 2),
                                  ({"scores": [{"index": 0, "total": 11}]}, 1, 2)]):
        _seed_sessions(db, 10 + i)
        llm = FakeLlm([({"suggestions": [_cand()]}, 123, 45), response])
        result = engine.run_llm_refresh(db, llm, CFG)
        assert result["status"] == "skipped"
        row = db.execute("SELECT * FROM analysis_runs ORDER BY run_id DESC").fetchone()
        assert (row["stage"], row["status"], row["candidate_count"]) == ("evaluate", "failed", 1)
        assert result["tokens"] >= 168
        assert [r["title"] for r in db.execute("SELECT title FROM suggestions")] == ["Existing"]


def test_publish_rolls_back_all_cards_on_error(db):
    _seed_sessions(db)
    db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON suggestions WHEN NEW.title='Second'
                  BEGIN SELECT RAISE(ABORT, 'simulated'); END""")
    llm = FakeLlm([({"suggestions": [_cand(), _cand("Second", "other")]}, 30, 40),
                   ({"scores": [{"index": i, "total": 8} for i in range(2)]}, 10, 20)])
    assert engine.run_llm_refresh(db, llm, CFG)["status"] == "skipped"
    assert not db.execute("SELECT * FROM suggestions").fetchall()
    assert db.execute("SELECT stage FROM analysis_runs").fetchone()[0] == "publish"


def test_retry_releases_only_failed_watermark(db):
    _seed_sessions(db)
    engine.run_llm_refresh(db, FakeLlm([TimeoutError("slow")]), CFG)
    assert core.manual_state(db)[0] == "cooldown"
    with core.write_txn(db):
        db.execute("UPDATE analysis_runs SET completed_at=completed_at-61")
    assert core.manual_state(db)[0] == "ready"
    assert not core.gate_check(db, kind="llm", min_sessions=10, refresh_every=5)[0]
    assert core.gate_check(db, kind="llm", min_sessions=10)[0]
    engine.run_llm_refresh(db, FakeLlm([({"suggestions": []}, 10, 20)]), CFG)
    assert core.manual_state(db)[0] == "unchanged"
    assert core.latest_analysis(db, successful=True)["window_sessions"] == 10
    assert db.execute("SELECT count(*) FROM suggestion_runs").fetchone()[0] == 2


def test_overlap_and_abandoned_run(db):
    _seed_sessions(db)
    with core.write_txn(db):
        rid = core.begin_suggestion_run(db, kind="llm")
        db.execute("INSERT INTO analysis_runs(run_id,status,stage) VALUES (?,'running','evaluate')",
                   (rid,))
    _seed_sessions(db, 11)
    llm = FakeLlm([({"suggestions": []}, 10, 20)])
    assert engine.run_llm_refresh(db, llm, CFG)["status"] == "skipped"
    assert not llm.calls
    with core.write_txn(db):
        db.execute("UPDATE suggestion_runs SET ts=ts-2000")
        core.expire_analysis(db)
    assert core.latest_analysis(db)["error_type"] == "Interrupted"
    assert core.manual_state(db)[0] == "cooldown"


def test_only_success_can_retire_existing_ai_cards(db):
    _seed_sessions(db)
    llm = FakeLlm([({"suggestions": [_cand()]}, 30, 40),
                   ({"scores": [{"index": 0, "total": 9}]}, 10, 10)])
    engine.run_llm_refresh(db, llm, CFG)
    _seed_sessions(db, 11)
    engine.run_llm_refresh(db, FakeLlm([TimeoutError("slow")]), CFG)
    assert len(core.current_suggestions(db)) == 1
    _seed_sessions(db, 12)
    engine.run_llm_refresh(db, FakeLlm([({"suggestions": []}, 20, 20)]), CFG)
    assert not core.current_suggestions(db)
