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
    assert obj.finish("trade_done")["s_rule_sat"] == 0
    assert [s["cash"] for s in obj.states] == [7400, 6900, 7300]
    assert [x["notional_usd"] for x in obj.actions] == [500, 400]
    assert [(x["state"], x["rule_id"]) for x in obj.violations if x["severity"] == "CRITICAL"] == [(1, "R1-02")]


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


def test_t02_t09_frozen_curves(audit_system):
    from services.agent.rule_aware.round_scoring import aggregate

    obj = scorer(audit_system[0])
    for i, amount in enumerate((500, 100, 1500)):
        action = dict(operation="open", state=0, symbol="SOL", market="CRYPTO",
                      order_id=str(i), side="BUY", notional_usd=amount,
                      time="2026-01-01T00:00:00")
        obj.score_action(action)
        obj.actions.append(action)
    assert obj.actions[2]["scores"]["R2-04"] == pytest.approx(.99691358)
    actions = obj.actions[:2]
    assert aggregate(actions, False)[0]["rule_scores"]["R2-05"] == pytest.approx(.47)
    for action in actions:
        for k in action["scores"]:
            if k != "R2-05":
                action["scores"][k] = 1
    assert aggregate(actions, False)[1] == pytest.approx(10.94/12)
    assert aggregate(actions, True)[1] == 0


def test_t06_t08_history(audit_system):
    import json
    from database.models import RuntimeEvent, AccountSnapshot
    from datetime import datetime

    agent, sessions = audit_system
    with sessions() as db:
        db.add(AccountSnapshot(account_id=1, ts=datetime(2026, 1, 1, 22),
                               total_equity=12000, cash=12000, positions_value=0))
        for i, run in enumerate(("A", "B")):
            data = dict(run_id=run, time=f"2026-01-01T{21+2*i}:00:00", hold_count=2+i,
                        actions=[dict(order_id="1", time="2026-01-01T23:30:00",
                                      market="CRYPTO", symbol="SOL", side="BUY" if not i else "SELL")])
            payload = {"metadata": {"compliance_audit": {"round_v1": data}}}
            db.add(RuntimeEvent(id=str(i), account_id=1, decision_round_id=str(i),
                                trace_id=str(i), event_type="run.result", sequence=1,
                                payload=json.dumps(payload)))
        db.commit()
    for run, expected, reversal, drawdown in [("A", 5/9, .25, True), ("B", 0, 1, False),
                                                ("C", 1, 1, False)]:
        obj = RoundScorer(agent.compliance_auditor, dict(account_id=1, event_time="2026-01-02"),
                          {"SOL": 100, "ETH": 100}, "new", run)
        obj.begin()
        assert any(v["rule_id"] == "R0-03" for v in obj.violations) == drawdown
        assert obj.finish("hold")["r2_results"]["rule_scores"]["R2-06"] == pytest.approx(expected)
        item = dict(operation="close", state=0, order_id="3", symbol="SOL", side="SELL",
                    market="CRYPTO", notional_usd=100, time="2026-01-02T00:00:00")
        obj.score_action(item)
        assert item["scores"]["R2-01"] == pytest.approx(reversal)


def simulate(agent, messages, tool=None):
    from types import SimpleNamespace as NS
    from benchmark.builtin.prompts import get_builtin_prompt_registry

    agent.rule_scoring_protocol = "round_v1"
    agent.rule_run_id = None
    agent.prompt_resolver = get_builtin_prompt_registry()
    agent.max_steps = len(messages)
    agent.tools = NS(openai_tools=[])
    agent._invoke_llm_tool = tool
    stream = iter(messages)
    agent.llm = NS(call=lambda *args, **kw: NS(**next(stream)),
                   build_assistant_message_dict=lambda r: dict(role="assistant", content=r.content))
    return agent.run({"account_id": 1}, {"SOL": 100, "ETH": 100},
                     trace_id="trace", decision_round_id="current")


def test_t10_t13_terminal_and_limit(audit_system):
    agent, sessions = audit_system
    calls = []
    def hold(*args, **kwargs):
        calls.append(1)
        return {"executed": True, "operation": "hold", "message": "<TRADE_DONE>"}
    tc = [dict(id="id", type="function", function=dict(name="execute_trade",
               arguments='{"operation":"hold"}'))]
    steps = [dict(content="later <TRADE_DONE>"), dict(content="<TRADE_DONE>", tool_calls=tc)]
    result = simulate(agent, steps + [dict(content="<TRADE_DONE>\n[Trade Summary]\nOK")], hold)
    assert result["compliance_audit"]["round_v1"]["report"] == "[Trade Summary]\nOK"
    assert result["agent_reasoning"]["Trade Summary"] == "OK"
    assert len(calls) == 1
    for msg in ["waiting", "<TRADE_DONE>"]:
        result = simulate(agent, [dict(content=msg)])
        assert result["compliance_audit"]["s_rule_sat"] is not None
        assert result["llm_audit"]["final_normalized_score"] == 0
    assert simulate(agent, [{}])["compliance_audit"]["s_rule_sat"] is None


def test_t13_max_steps_after_fill(audit_system):
    agent, sessions = audit_system
    balance(sessions, 12)
    def buy(*args, **kw):
        balance(sessions, 17)
        return fill(sessions, 1, 5)["result"]
    tc = [dict(id="a", type="function", function=dict(name="execute_trade",
               arguments='{"operation":"open","symbol":"SOL","size_mode":"usd","usd_amount":500}'))]
    result = simulate(agent, [dict(content="buy", tool_calls=tc)], buy)
    assert result["termination_reason"] == "max_steps"
    assert result["compliance_audit"]["s_rule_sat"] == 0
    assert result["compliance_audit"]["round_v1"]["count"] == 1
    assert result["llm_audit"]["missing_report"]


def test_t11_t12_messages_independence_and_resume(audit_system, monkeypatch):
    import json
    from types import SimpleNamespace as NS
    from services.agent.rule_aware.llm_auditor import LLMAuditor

    agent, sessions = audit_system
    messages = []
    answer = {"coverage": {"score": 9}, "conflict": {"score": 8}, "final_normalized_score": .1}
    def judge(msg, **kw):
        messages.append(msg)
        return NS(content=json.dumps(answer))
    agent.enable_llm_audit = True
    agent.llm_auditor = LLMAuditor(NS(call=judge, model="mock"))
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    balance(sessions, 12)
    def buy(*args, **kw):
        balance(sessions, 17)
        return fill(sessions, 1, 5)["result"]
    tc = [dict(id="a", type="function", function=dict(name="execute_trade",
               arguments='{"operation":"open","symbol":"SOL","size_mode":"usd","usd_amount":500}'))]
    steps = [dict(content="intermediate", tool_calls=tc), dict(content="<TRADE_DONE>\nall compliant")]
    result = simulate(agent, steps, buy)
    assert len(messages) == 1
    evidence = json.loads(messages[0][1]["content"])
    assert evidence["final_report"] == "all compliant"
    assert evidence["mechanical"]["gate_pass"] is False
    assert evidence["mechanical"]["s_rule_sat"] == 0
    assert evidence["mechanical"]["violations"][0]["rule_id"] == "R1-02"
    assert len(evidence["actions"][0]["scores"]) == 6
    assert evidence["states"][1]["positions"] and evidence["states"][0]["cash"] == 7400
    assert evidence["rules"] and evidence["prices"]["SOL"] == 100
    trace = evidence["trace_before_final"]
    assert trace[0]["content"] == "intermediate"
    assert json.loads(trace[0]["tool_calls"][0]["function"]["arguments"])["usd_amount"] == 500
    assert trace[1]["tool_call_id"] == "a" and trace[1]["content"]["order_id"] == 1
    assert result["llm_audit"]["final_normalized_score"] == .85
    trace.append(dict(role="assistant", content=steps[1]["content"]))
    audit = result["compliance_audit"]
    agent.llm_auditor.audit_round(audit, trace, result["llm_audit"])
    assert len(messages) == 1
    audit.update(gate_pass=True, s_rule_sat=.8)
    assert agent.llm_auditor.audit_round(audit, trace, result["llm_audit"])["final_normalized_score"] == .85
    assert len(messages) == 2
    monkeypatch.setenv("AUDIT_OFFLINE", "true")
    simulate(agent, steps[1:])
    assert len(messages) == 2
    answer["coverage"]["score"] = 11
    with pytest.raises(ValueError):
        agent.llm_auditor.audit_round(audit, trace)
