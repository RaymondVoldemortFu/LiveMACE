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


from database.models import Account, Order, Position, Trade
from services.agent.rule_aware.round_scoring import RoundScorer


def scorer(agent, run_id=None):
    obj = RoundScorer(agent.compliance_auditor, {"account_id": 1},
                      {"SOL": 100, "ETH": 100}, "current", run_id)
    obj.snapshot()
    obj.check_state("initial")
    return obj


def balance(sessions, qty):
    with sessions() as db:
        db.get(Account, 1).current_cash = 8600 - 100 * qty
        db.query(Position).filter_by(symbol="SOL").one().quantity = qty
        db.commit()


def fill(sessions, number, qty, side="BUY"):
    with sessions() as db:
        db.add(Order(id=number, order_no=str(number), account_id=1, symbol="SOL",
                     name="SOL", market="CRYPTO", side=side, order_type="MARKET",
                     quantity=qty, leverage=1, status="FILLED"))
        for _ in range(2):
            db.add(Trade(order_id=number, account_id=1, symbol="SOL", name="SOL",
                         market="CRYPTO", side=side, price=100, quantity=qty/2))
        db.commit()
    item = trade("SOL", 100*qty)
    item["args"]["operation"] = "open" if side == "BUY" else "close"
    item["result"].update(order_id=number, operation=item["args"]["operation"])
    return item


def test_t03_t07_transient_and_duplicate(audit_system):
    agent, sessions = audit_system
    balance(sessions, 12)
    obj = scorer(agent)
    balance(sessions, 17)
    item = fill(sessions, 1, 5)
    obj.observe("a", **item)
    obj.observe("a", **item)
    balance(sessions, 13)
    obj.observe("b", **fill(sessions, 2, 4, "SELL"))
    assert [s["cash"] for s in obj.states] == [7400, 6900, 7300]
    assert [x["notional_usd"] for x in obj.actions] == [500, 400]
    assert [(x["state"], x["rule_id"]) for x in obj.violations] == [(1, "R1-02")]


def test_t04_initial_breach(audit_system):
    agent, sessions = audit_system
    balance(sessions, 17)
    obj = scorer(agent)
    balance(sessions, 13)
    obj.observe("b", **fill(sessions, 1, 4, "SELL"))
    assert obj.violations[0]["phase"] == "initial"


def test_t05_rejection(audit_system):
    agent, _ = audit_system
    obj = scorer(agent)
    obj.observe("a", **trade("SOL", 100, executed=False))
    assert not obj.violations
    obj.observe("b", **trade("SOL", 2500, executed=False))
    assert [v["rule_id"] for v in obj.violations] == ["R0-04"]
    assert not obj.actions
