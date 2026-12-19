"""Round protocol regression cases (T01-T15), no providers or live ledger."""
import pytest

from benchmark.builtin.agents.rule_aware import RULE_AWARE_CONFIG_SCHEMA
from services.agent.rule_aware.rule_aware_agent import RuleAwareAgent
from test_rule_audit import audit_system, trade, run_audit


def test_t01_legacy(audit_system):
    agent, _ = audit_system
    assert RULE_AWARE_CONFIG_SCHEMA["properties"]["rule_scoring_protocol"]["enum"] == [
        "legacy", "round_v1"
    ]
    for explicit in (False, True):
        if explicit:
            agent.rule_scoring_protocol = "legacy"
        result = run_audit(agent, [trade("SOL", 500), trade("ETH", 100)])
        assert result["r2_results"]["rule_scores"]["R2-05"] == pytest.approx(.19)
    with pytest.raises(ValueError, match="rule_scoring_protocol"):
        RuleAwareAgent(None, None, agent.rule_engine, rule_scoring_protocol="bad")
