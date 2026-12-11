"""#6: the LLM refresh must hand the host an explicit timeout.

The host's plugin-LLM facade falls back to a 30s auxiliary timeout when the
caller passes none, but a 4k-token structured generation routinely exceeds it
(a measured 3,437-token reply at 1,487 prompt tokens took 35.2s). Every refresh
therefore died as APITimeoutError. These tests pin the contract: the configured
`llm_timeout_s` reaches BOTH stages, and malformed config can never produce a
missing or absurd timeout.
"""
import json
import time
from types import SimpleNamespace

import engine
import token_lens_core as core


class RecordingLlm:
    """Records every call's kwargs so the timeout contract is observable."""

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


BASE_CFG = {"meta_budget_tokens": 50000, "score_threshold": 6, "evolve_rules": True,
            "min_sessions": 10, "refresh_every": 5}


def _seed_sessions(conn, n=10, tag="timeout"):
    with core.write_txn(conn):
        for i in range(n):
            conn.execute(
                "INSERT OR REPLACE INTO session_rollups (session_id, analyzed_at,"
                " analyzer_version, rules_version, precision, provenance, totals_json,"
                " buckets_json, api_calls, turns, started_ts, ended_ts)"
                " VALUES (?, ?, 1, 1, 'exact', 'recorder', ?, ?, 12, 6, ?, ?)",
                (f"{tag}-{i}", time.time(),
                 json.dumps({"input": 80_000, "output": 20_000, "cache_read": 10_000,
                             "cache_write": 0, "reasoning": 0, "billed": 110_000}),
                 json.dumps({"system_prompt": 30_000, "history.user": 50_000,
                             "output": 20_000}),
                 time.time() - 120, time.time() - 60),
            )


def _cand():
    return {"title": "Trim the skills index", "target": "config:skills-index",
            "category": "skill_loading",
            "evidence": "skills are 27% of input per AGGREGATES",
            "est_savings_pct": 8.0, "risk": "low",
            "plan_steps": ["Open dashboard → Skills", "Disable unused skills",
                           "Re-check Token Lens after ~5 sessions"]}


def _two_stage(suggest_cand=None):
    return [
        ({"suggestions": [suggest_cand or _cand()]}, 1500, 3000),
        ({"scores": [{"index": 0, "total": 8, "verdict_note": "solid"}]}, 900, 200),
    ]


def test_configured_timeout_reaches_both_stages(db):
    _seed_sessions(db)
    llm = RecordingLlm(_two_stage())
    cfg = dict(BASE_CFG, llm_timeout_s=300)

    result = engine.run_llm_refresh(db, llm, cfg)

    assert result["status"] == "done"
    assert len(llm.calls) == 2, "expected a generation call and an evaluation call"
    for call in llm.calls:
        assert call["timeout"] == 300, f"{call['purpose']} missing the configured timeout"


def test_default_timeout_applies_when_unset(db):
    _seed_sessions(db)
    llm = RecordingLlm(_two_stage())

    engine.run_llm_refresh(db, llm, BASE_CFG)

    for call in llm.calls:
        assert call["timeout"] == engine.LLM_TIMEOUT_DEFAULT_S
    # the default must actually beat the measured 35.2s generation, with margin
    assert engine.LLM_TIMEOUT_DEFAULT_S >= 120


def test_malformed_timeout_config_falls_back(db):
    for idx, bad in enumerate(("not-a-number", None, 0, -5)):
        # a fresh session count per iteration: the run watermark skips a repeat
        _seed_sessions(db, n=10 + idx, tag=f"bad{idx}")
        llm = RecordingLlm(_two_stage())
        cfg = dict(BASE_CFG, llm_timeout_s=bad)

        engine.run_llm_refresh(db, llm, cfg)

        assert llm.calls, f"no call issued for llm_timeout_s={bad!r}"
        assert llm.calls[0]["timeout"] == engine.LLM_TIMEOUT_DEFAULT_S


def test_timeout_failure_is_recorded_not_raised(db):
    """A slow provider must fail the run, not the session-finalize hook."""
    _seed_sessions(db)
    llm = RecordingLlm([TimeoutError("Request timed out.")])

    result = engine.run_llm_refresh(db, llm, BASE_CFG)

    assert result["status"] == "skipped"
    assert "Request timed out" in result["reason"]
    row = db.execute(
        "SELECT purpose_breakdown_json FROM suggestion_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    breakdown = json.loads(row["purpose_breakdown_json"])
    assert "token-lens.suggest.error" in breakdown
