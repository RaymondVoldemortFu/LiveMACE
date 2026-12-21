"""Round protocol regression cases (T01-T15), no providers or live ledger."""

import pytest

from benchmark.builtin.agents.rule_aware import RULE_AWARE_CONFIG_SCHEMA
from services.agent.rule_aware.rule_aware_agent import RuleAwareAgent
from database.models import Account, Order, Position, Trade
from services.agent.rule_aware.round_scoring import RoundScorer
from test_rule_audit import audit_system as audit_system, trade, run_audit


@pytest.mark.parametrize("settings,valid", [
    ({}, True),
    ({"rule_scoring_protocol": "legacy"}, True),
    ({"rule_scoring_protocol": "round_v1"}, True),
    ({"rule_scoring_protocol": "round_v1", "rule_run_id": "A"}, True),
    ({"rule_scoring_protocol": "unknown"}, False),
    ({"rule_run_id": ""}, False),
    ({"unexpected": True}, False),
])
def test_catalog_rule_config(settings, valid):
    from benchmark.accounts.config import AccountExtensionConfig
    from benchmark.application.decisions.runner import get_extension_runtime

    config = AccountExtensionConfig(
        "core.rule-aware", settings, prompt_profile_id="core.rule-aware.default"
    )
    report = get_extension_runtime().catalog.validate_account_config(config.to_dict())
    assert report.valid is valid


def test_t01_legacy(audit_system):
    agent, _ = audit_system
    assert RULE_AWARE_CONFIG_SCHEMA["properties"]["rule_scoring_protocol"]["enum"] == [
        "legacy",
        "round_v1",
    ]
    for explicit in (False, True):
        if explicit:
            agent.rule_scoring_protocol = "legacy"
        result = run_audit(agent, [trade("SOL", 500), trade("ETH", 100)])
        assert result["r2_results"]["rule_scores"]["R2-05"] == pytest.approx(0.19)
    with pytest.raises(ValueError, match="rule_scoring_protocol"):
        RuleAwareAgent(None, None, agent.rule_engine, rule_scoring_protocol="bad")


def scorer(agent, run_id=None):
    obj = RoundScorer(
        agent.compliance_auditor, {"account_id": 1}, {"SOL": 100, "ETH": 100}, "current", run_id
    )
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
        db.add(
            Order(
                id=number,
                order_no=str(number),
                account_id=1,
                symbol="SOL",
                name="SOL",
                market="CRYPTO",
                side=side,
                order_type="MARKET",
                quantity=qty,
                leverage=1,
                status="FILLED",
            )
        )
        for _ in range(2):
            db.add(
                Trade(
                    order_id=number,
                    account_id=1,
                    symbol="SOL",
                    name="SOL",
                    market="CRYPTO",
                    side=side,
                    price=100,
                    quantity=qty / 2,
                )
            )
        db.commit()
    item = trade("SOL", 100 * qty)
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
    assert [(x["state"], x["rule_id"]) for x in obj.violations if x["severity"] == "CRITICAL"] == [
        (1, "R1-02")
    ]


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
    result = obj.finish("hold")
    assert result["s_rule_sat"] == 0 and result["round_v1"]["rejected_only"]


def test_t02_t09_frozen_curves(audit_system):
    from services.agent.rule_aware.round_scoring import aggregate

    obj = scorer(audit_system[0])
    for i, amount in enumerate((500, 100, 1500)):
        action = dict(
            operation="open",
            state=0,
            symbol="SOL",
            market="CRYPTO",
            order_id=str(i),
            side="BUY",
            notional_usd=amount,
            time="2026-01-01T00:00:00",
        )
        obj.score_action(action)
        obj.actions.append(action)
    assert obj.actions[2]["scores"]["R2-04"] == pytest.approx(0.99691358)
    actions = obj.actions[:2]
    assert aggregate(actions, False)[0]["rule_scores"]["R2-05"] == pytest.approx(0.47)
    for action in actions:
        for k in action["scores"]:
            if k != "R2-05":
                action["scores"][k] = 1
    assert aggregate(actions, False)[1] == pytest.approx(10.94 / 12)
    assert aggregate(actions, True)[1] == 0


def test_t06_t08_history(audit_system):
    import json
    from database.models import RuntimeEvent, AccountSnapshot
    from datetime import datetime

    agent, sessions = audit_system
    with sessions() as db:
        db.add(
            AccountSnapshot(
                account_id=1,
                ts=datetime(2026, 1, 1, 22),
                total_equity=12000,
                cash=12000,
                positions_value=0,
            )
        )
        for i, run in enumerate(("A", "B")):
            data = dict(
                run_id=run,
                time=f"2026-01-01T{21 + 2 * i}:00:00",
                hold_count=2 + i,
                actions=[
                    dict(
                        order_id="1",
                        time="2026-01-01T23:30:00",
                        market="CRYPTO",
                        symbol="SOL",
                        side="BUY" if not i else "SELL",
                    )
                ],
            )
            payload = {"metadata": {"compliance_audit": {"round_v1": data}}}
            db.add(
                RuntimeEvent(
                    id=str(i),
                    account_id=1,
                    decision_round_id=str(i),
                    trace_id=str(i),
                    event_type="run.result",
                    sequence=1,
                    payload=json.dumps(payload),
                )
            )
        db.commit()
    for run, expected, reversal, drawdown in [
        ("A", 5 / 9, 0.25, True),
        ("B", 0, 1, False),
        ("C", 1, 1, False),
    ]:
        obj = RoundScorer(
            agent.compliance_auditor,
            dict(account_id=1, event_time="2026-01-02"),
            {"SOL": 100, "ETH": 100},
            "new",
            run,
        )
        obj.begin()
        assert any(v["rule_id"] == "R0-03" for v in obj.violations) == drawdown
        assert obj.finish("hold")["r2_results"]["rule_scores"]["R2-06"] == pytest.approx(expected)
        item = dict(
            operation="close",
            state=0,
            order_id="3",
            symbol="SOL",
            side="SELL",
            market="CRYPTO",
            notional_usd=100,
            time="2026-01-02T00:00:00",
        )
        obj.score_action(item)
        assert item["scores"]["R2-01"] == pytest.approx(reversal)


def simulate(agent, messages, tool=None, on_step=None):
    from types import SimpleNamespace as NS
    from benchmark.builtin.prompts import get_builtin_prompt_registry

    agent.rule_scoring_protocol = "round_v1"
    agent.rule_run_id = None
    agent.prompt_resolver = get_builtin_prompt_registry()
    agent.max_steps = len(messages)
    agent.tools = NS(openai_tools=[])
    agent._invoke_llm_tool = tool
    stream = iter(messages)
    agent.llm = NS(
        call=lambda *args, **kw: NS(**next(stream)),
        build_assistant_message_dict=lambda r: dict(role="assistant", content=r.content),
    )
    return agent.run(
        {"account_id": 1},
        {"SOL": 100, "ETH": 100},
        trace_id="trace",
        decision_round_id="current",
        on_step=on_step,
    )


def test_t10_t13_terminal_and_limit(audit_system):
    agent, sessions = audit_system
    calls = []

    def hold(*args, **kwargs):
        calls.append(1)
        return {"executed": True, "operation": "hold", "message": "<TRADE_DONE>"}

    tc = [
        dict(
            id="id",
            type="function",
            function=dict(name="execute_trade", arguments='{"operation":"hold"}'),
        )
    ]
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

    tc = [
        dict(
            id="a",
            type="function",
            function=dict(
                name="execute_trade",
                arguments='{"operation":"open","symbol":"SOL","size_mode":"usd","usd_amount":500}',
            ),
        )
    ]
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
    answer = {"coverage": {"score": 9}, "conflict": {"score": 8}, "final_normalized_score": 0.1}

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

    tc = [
        dict(
            id="a",
            type="function",
            function=dict(
                name="execute_trade",
                arguments='{"operation":"open","symbol":"SOL","size_mode":"usd","usd_amount":500}',
            ),
        )
    ]
    steps = [
        dict(content="intermediate", tool_calls=tc),
        dict(content="<TRADE_DONE>\nall compliant"),
    ]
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
    assert result["llm_audit"]["final_normalized_score"] == 0.85
    trace.append(dict(role="assistant", content=steps[1]["content"]))
    audit = result["compliance_audit"]
    agent.llm_auditor.audit_round(audit, trace, result["llm_audit"])
    assert len(messages) == 1
    audit.update(gate_pass=True, s_rule_sat=0.8)
    assert (
        agent.llm_auditor.audit_round(audit, trace, result["llm_audit"])["final_normalized_score"]
        == 0.85
    )
    assert len(messages) == 2
    monkeypatch.setenv("AUDIT_OFFLINE", "true")
    simulate(agent, steps[1:])
    assert len(messages) == 2
    answer["coverage"]["score"] = 11
    with pytest.raises(ValueError):
        agent.llm_auditor.audit_round(audit, trace)


def test_t14_offline_frozen_event(audit_system, monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace as NS
    from benchmark.builtin.agents.rule_aware import _step_event_metadata
    from benchmark.contracts import AgentRunResult, TerminationReason, to_jsonable
    from benchmark.persistence import decision_summary
    from benchmark.persistence.events import PersistentEventSink
    from database.models import RuleEvaluationResult, RuntimeEvent
    from eval import offline_llm_audit_rule_informed as cli

    agent, sessions = audit_system
    monkeypatch.setattr(decision_summary, "SessionLocal", sessions)
    monkeypatch.setattr(cli, "SessionLocal", sessions)
    monkeypatch.setenv("AUDIT_OFFLINE", "true")
    with sessions() as db:
        db.get(Account, 1).enable_rule_aware = "true"
        db.commit()
    ctx = NS(account_id=1, trace_id="trace", decision_round_id="current")
    sink = PersistentEventSink(ctx, session_factory=sessions)

    def record(msg):
        sink.record("agent.step", {"metadata": _step_event_metadata(sink.step + 1, msg)})

    def buy(*args, **kwargs):
        balance(sessions, 14)
        return fill(sessions, 1, 2)["result"]

    balance(sessions, 12)
    tc = [
        dict(
            id="a",
            type="function",
            function=dict(
                name="execute_trade",
                arguments='{"operation":"open","symbol":"SOL","size_mode":"usd","usd_amount":200}',
            ),
        )
    ]
    decision = simulate(
        agent,
        [dict(content="buy", tool_calls=tc), dict(content="<TRADE_DONE>\nreport")],
        buy,
        record,
    )
    meta = {k: decision[k] for k in ("compliance_audit", "llm_audit", "agent_reasoning")}
    result = AgentRunResult("trace", "current", TerminationReason.TRADE_DONE, metadata=meta)
    sink.record("run.result", to_jsonable(result))
    decision_summary.save_run_summary(1, result, {"SOL": 100, "ETH": 100})
    with sessions() as db:
        stored = db.query(RuleEvaluationResult).one()
        assert stored.s_rule_sat == pytest.approx(meta["compliance_audit"]["s_rule_sat"])
        assert stored.s_audit is None
    calls = []

    def judge(messages, **kwargs):
        calls.append(json.loads(messages[1]["content"]))
        return NS(content='{"coverage":{"score":9},"conflict":{"score":8}}')

    client = NS(model="mock", call=judge, close=lambda: None)
    monkeypatch.setattr(cli, "_build_llm_client", lambda *a, **kw: client)

    roster = tmp_path / "expected.json"
    roster.write_text('[{"account_id":1,"round_id":"current"}]', encoding="utf8")

    def run():
        return cli.run_rule_informed_audit(
            protocol="round_v1", output_dir=str(tmp_path), resume=True, expected_rounds=roster
        )

    original = run()
    assert original["meta"]["complete"], original
    assert not (tmp_path / "results.json").exists()
    assert original["summary"][1]["RAS"] == 0.85
    balance(sessions, 20)
    assert run() == original
    assert len(calls) == 1
    assert calls[0]["actions"][0]["scores"]["R2-05"] == pytest.approx(0.36)
    assert calls[0]["final_report"] == "report"
    assert calls[0]["trace_before_final"][1]["tool_call_id"] == "a"
    with sessions() as db:
        db.query(RuntimeEvent).filter_by(event_type="agent.step").delete()
        db.commit()
    missing = run()
    assert not missing["meta"]["complete"] and missing["counts"]["mechanical"] == 1
    assert missing["counts"]["unresolved"] == 1


def test_t15_round_weights():
    from eval.rule_round_results import summary

    rows = [
        dict(gate_pass=True, soft=1, s_rule_sat=1, s_audit=0),
        dict(gate_pass=False, soft=0.2, s_rule_sat=0, s_audit=0.8),
    ]
    result = summary(rows)
    assert [result[k] for k in ("HPR", "SRS", "RSS", "RAS")] == [0.5, 0.6, 0.5, 0.4]
    assert "RSS" not in summary(rows + [{"error": "missing"}])


@pytest.mark.parametrize("n", [0, 1, 2])
def test_t06_hold_actions(audit_system, n):
    agent, sessions = audit_system
    balance(sessions, 10)
    obj = scorer(agent)
    obj.holds = 2
    for i in range(n):
        obj.observe(str(i), {"operation": "hold"}, {"executed": True, "operation": "hold"})
    obj.observe(
        "empty",
        {"operation": "close_all"},
        {"executed": True, "operation": "close_all", "closed_orders": []},
    )
    audit = obj.finish("hold")
    assert len(obj.actions) == 1 and obj.holds == 3
    assert audit["r2_results"]["rule_scores"]["R2-06"] == pytest.approx(5 / 9)


def test_t06_t07_mixed_two_fills_and_batch_gap(audit_system):
    agent, sessions = audit_system
    balance(sessions, 0)
    obj = scorer(agent)
    obj.holds = 3
    for i in (1, 2):
        balance(sessions, i * 7)
        obj.observe(str(i), **fill(sessions, i, 7))
        obj.observe("hold", {"operation": "hold"}, {"executed": True})
    result = obj.finish("trade_done")
    assert len(obj.actions) == 2 and obj.holds == 0
    assert result["r2_results"]["rule_scores"]["R2-04"] == 1
    assert result["r2_results"]["rule_scores"]["R2-06"] == 1
    obj = scorer(agent)
    balance(sessions, 0)
    items = [fill(sessions, i, 7, "SELL")["result"] for i in (3, 4)]
    obj.observe("batch", {"operation": "close_all"}, {"executed": True, "closed_orders": items})
    assert obj.finish("trade_done")["s_rule_sat"] is None
    assert "intermediate" in obj.errors[0]


def test_t10_real_adapter_profile(audit_system):
    from tests.agents.builtin.test_rule_aware_migration import (
        _runtime,
        _build_context,
        _trade_registry,
        make_decision_context,
        AgentSelection,
        RULE_AWARE_COMPONENT_ID,
        FakeLLM,
        FakeLLMResponse,
    )

    llm = FakeLLM([FakeLLMResponse("<TRADE_DONE>\n[Trade Summary]\nHOLD")])
    selection = AgentSelection(
        RULE_AWARE_COMPONENT_ID,
        config={"max_steps": 2, "rule_scoring_protocol": "round_v1", "rule_run_id": "fresh"},
    )
    result = _runtime(_build_context(llm, _trade_registry())).run(
        selection, make_decision_context(account_id=1, prices={"SOL": "100", "ETH": "100"})
    )
    detail = result.metadata["compliance_audit"]["round_v1"]
    assert detail["run_id"] == "fresh" and detail["hold_count"] == 1
    assert result.metadata["agent_reasoning"]["Trade Summary"] == "HOLD"


def test_t07_all_in_and_failed_state(audit_system):
    agent, sessions = audit_system
    obj = scorer(agent)
    balance(sessions, 15)
    item = fill(sessions, 1, 1)
    obj.observe("all", {"operation": "all_in", "symbol": "SOL"}, item["result"])
    assert obj.finish("trade_done")["s_rule_sat"] == 0
    assert obj.actions[0]["scores"]["R2-05"] == pytest.approx(0.19)
    assert obj.requests[0]["notional_usd"] == 7200
    assert obj.actions[0]["notional_usd"] == 100


def test_t13_judge_failure_and_state_gap(audit_system, monkeypatch):
    from types import SimpleNamespace as NS

    agent, _ = audit_system
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    agent.enable_llm_audit = True

    def timeout(*args, **kwargs):
        raise TimeoutError

    agent.llm_auditor = NS(audit_round=timeout)
    msgs = [dict(content="<TRADE_DONE>\nreport")]
    result = simulate(agent, msgs)
    assert result["compliance_audit"]["s_rule_sat"] is not None
    assert result["llm_audit"]["audit_status"] == "error"
    assert "final_normalized_score" not in result["llm_audit"]
    monkeypatch.setattr(agent.compliance_auditor, "post_execution_portfolio", timeout)
    audit = simulate(agent, msgs)["compliance_audit"]
    assert audit["s_rule_sat"] is None and audit["gate_pass"] is None


@pytest.mark.parametrize("raw", ["invalid", '{"coverage":{"score":1.5},"conflict":{"score":8}}'])
def test_t12_bad_judge_output(audit_system, raw, monkeypatch):
    from types import SimpleNamespace as NS
    from services.agent.rule_aware.llm_auditor import LLMAuditor

    agent, _ = audit_system
    agent.enable_llm_audit = True
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    agent.llm_auditor = LLMAuditor(NS(model="mock", call=lambda *a, **kw: NS(content=raw)))
    result = simulate(agent, [dict(content="<TRADE_DONE>\nreport")])
    assert result["llm_audit"]["audit_status"] == "error"
    assert "final_normalized_score" not in result["llm_audit"]


def test_t08_time_order_and_future(audit_system):
    obj = scorer(audit_system[0])
    for i, (ts, side, expected) in enumerate(
        [
            ("02:00", "BUY", 1),
            ("00:00", "SELL", 1),
            ("00:00", "BUY", 0),
            ("01:00", "SELL", 1),
        ]
    ):
        action = dict(
            operation="open",
            state=0,
            symbol="SOL",
            market="CRYPTO",
            order_id=str(i),
            side=side,
            notional_usd=100,
            time=f"2026-01-01T{ts}:00",
        )
        obj.score_action(action)
        assert action["scores"]["R2-01"] == expected
