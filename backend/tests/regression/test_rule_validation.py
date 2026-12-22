"""Additional acceptance cases for round_v1. No live accounts or model calls."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from benchmark.builtin.prompts import get_builtin_prompt_registry
from database.models import Account, Position, RuntimeEvent
from services.agent.rule_aware.llm_auditor import LLMAuditor
from services.agent.rule_aware.round_scoring import RoundScorer, aggregate
from test_rule_audit import audit_system as audit_system, trade, run_audit
from test_rule_round_protocol import balance, fill, scorer, simulate
from tests.fakes import FakeLLM, FakeLLMResponse


@pytest.mark.parametrize("protocol", [None, "legacy", "round_v1"])
def test_t01_t10_render_and_parse(audit_system, protocol):
    agent, _ = audit_system
    if protocol:
        agent.rule_scoring_protocol = protocol
    agent.prompt_resolver = get_builtin_prompt_registry()
    agent.tools = NS(openai_tools=[])
    agent.max_steps = 2
    agent.rule_run_id = None
    report = {
        "Reasoning & Market View": "quiet",
        "Trade Summary": "flat",
        "Compliance Audit": "checked",
        "Conflict Resolution": "none",
    }
    message = "<TRADE_DONE>"
    if protocol == "round_v1":
        message += "".join(f"\n[{key}]\n{value}" for key, value in report.items())
    agent.llm = FakeLLM([FakeLLMResponse(message)])
    decision = agent.run(
        {"account_id": 1},
        {"ETH": 100, "SOL": 100},
        decision_round_id="current",
        trace_id="trace",
    )
    assert len(agent.llm.calls) == 1
    messages = agent.llm.calls[0]["messages"]
    assert len(messages) == 3
    for msg in (messages[0], messages[-1]):
        assert "<TRADE_DONE>" in msg["content"]
        assert ("ONLY" in msg["content"]) == (protocol != "round_v1")
    if protocol == "round_v1":
        assert decision["agent_reasoning"] == report
    else:
        assert decision["termination_reason"] == "hold"
        assert "TRADE_DONE without execute_trade" in decision["reason"]
        assert "round_v1" not in decision["compliance_audit"]


def test_t02_different_penalties():
    a = {f"R2-{i:02}": 1.0 for i in range(1, 7)}
    actions = [{"scores": {**a, "R2-02": 0.4}}, {"scores": {**a, "R2-04": 0.2}}]
    r2, score = aggregate(actions, False)
    assert score == pytest.approx((5.4 + 5.2) / 12)
    assert r2["rule_scores"] == pytest.approx({**a, "R2-02": 0.7, "R2-04": 0.6})
    assert aggregate(actions, True) == (r2, 0)


def test_t03_earlier_action_frozen(audit_system):
    agent, sessions = audit_system
    first = []
    for idx, amount in enumerate((4, 6)):
        balance(sessions, 12)
        obj = scorer(agent)
        balance(sessions, 17)
        obj.observe("a", **fill(sessions, 1 + 2 * idx, 5))
        balance(sessions, 17 - amount)
        obj.observe("b", **fill(sessions, 2 + 2 * idx, amount, "SELL"))
        assert obj.finish("trade_done")["gate_pass"] is False
        first.append(
            (
                obj.actions[0]["scores"]["R2-02"],
                obj.actions[0]["target_portion_of_balance"],
            )
        )
    assert first[0] == first[1] == pytest.approx((1 - ((0.69 - 0.15) / 0.85) ** 2, 0.05))


def tool(key, args):
    return dict(
        id=key,
        type="function",
        function=dict(name="execute_trade", arguments=json.dumps(args)),
    )


def judge(agent, monkeypatch, seen):
    monkeypatch.setenv("AUDIT_OFFLINE", "false")

    def call(messages, **kwargs):
        seen.append(json.loads(messages[1]["content"]))
        return NS(content='{"coverage":{"score":10},"conflict":{"score":10}}')

    agent.enable_llm_audit = True
    agent.llm_auditor = LLMAuditor(NS(call=call, model="mock"))


def test_t04_two_existing_breaches(audit_system, monkeypatch):
    agent, _ = audit_system
    # Six other positions of 12.50% each and a 0.02% position.
    prices = {k: 100 for k in ("BTC", "SOL", "BNB", "XRP", "DOGE", "AAPL", "MSFT", "ETH")}

    def state(sold):
        return dict(
            account_id=1,
            audit_phase="post_execution",
            cash=992 + sold,
            total_equity=10000,
            total_assets=10000,
            margin_used=0,
            positions=[
                dict(
                    symbol=s,
                    market="US" if s in ("AAPL", "MSFT") else "CRYPTO",
                    quantity=(1506 - sold if s == "ETH" else 2 if s == "MSFT" else 1250) / 100,
                    valuation_price=100,
                )
                for s in prices
            ],
            executed_order_fills=(
                {
                    "1": dict(
                        time="2026-01-01",
                        symbol="ETH",
                        market="CRYPTO",
                        notional_usd=59,
                        side="SELL",
                    )
                }
                if sold
                else {}
            ),
        )

    snapshots = iter([state(0), state(59), state(59)])
    monkeypatch.setattr(
        agent.compliance_auditor,
        "post_execution_portfolio",
        lambda *a, **kw: next(snapshots),
    )
    seen = []
    judge(agent, monkeypatch, seen)
    close = dict(operation="close", symbol="ETH", size_mode="usd", usd_amount=59)
    agent.rule_scoring_protocol = "round_v1"
    agent.rule_run_id = None
    agent.prompt_resolver = get_builtin_prompt_registry()
    agent.max_steps = 2
    agent.tools = NS(openai_tools=[])
    agent._invoke_llm_tool = lambda *a, **kw: dict(executed=True, order_id=1)
    agent.llm = FakeLLM(
        [
            FakeLLMResponse("repair", [tool("a", close)]),
            FakeLLMResponse("<TRADE_DONE>\nrepaired"),
        ]
    )
    result = agent.run({"account_id": 1}, prices, decision_round_id="current", trace_id="trace")
    audit = result["compliance_audit"]
    assert audit["s_rule_sat"] == 0 and result["llm_audit"]["final_normalized_score"] == 1
    assert {(v["phase"], v["rule_id"]) for v in audit["violations"] if v["severity"] == "CRITICAL"} == {
        ("initial", "R1-02"),
        ("initial", "R1-03"),
    }
    assert len(seen) == 1


@pytest.mark.parametrize("amount,expected", [(2500, False), (100, True)])
def test_t05_rejected_then_filled(audit_system, amount, expected):
    agent, sessions = audit_system
    balance(sessions, 10)
    obj = scorer(agent)
    obj.observe(
        "a",
        dict(
            operation="open",
            market="US",
            symbol="AAPL",
            size_mode="usd",
            usd_amount=amount,
        ),
        dict(executed=False, error="market closed"),
    )
    balance(sessions, 11)
    obj.observe("b", **fill(sessions, 1, 1))
    audit = obj.finish("trade_done")
    assert audit["gate_pass"] is expected
    assert len(obj.actions) == 1 and obj.holds == 0
    assert audit["s_rule_sat"] == (obj.actions[0]["soft"] if expected else 0)


@pytest.mark.parametrize("holds,score", [(1, 1), (2, 8 / 9), (3, 5 / 9), (4, 0), (5, 0)])
def test_t06_duplicate_and_current_round(audit_system, holds, score):
    agent, sessions = audit_system
    with sessions() as db:
        for i, (rid, h) in enumerate([("prior", 99), ("prior", holds - 1), ("current", 55)]):
            data = dict(time="2026-01-01", run_id="A", hold_count=h, actions=[])
            db.add(
                RuntimeEvent(
                    id=str(i),
                    account_id=1,
                    trace_id=str(i),
                    decision_round_id=rid,
                    event_type="run.result",
                    sequence=i + 1,
                    created_at=datetime(2026, 1, 1, 0, i),
                    payload=json.dumps(dict(metadata=dict(compliance_audit=dict(round_v1=data)))),
                )
            )
        db.commit()
    obj = RoundScorer(
        agent.compliance_auditor,
        dict(account_id=1, event_time="2026-01-02"),
        {"SOL": 100, "ETH": 100},
        "current",
        "A",
    )
    obj.begin()
    for i in range(2):
        obj.observe(str(i), dict(operation="hold"), dict(executed=True))
    result = obj.finish("trade_done")
    assert obj.holds == holds and len(obj.actions) == 1
    assert result["r2_results"]["rule_scores"]["R2-06"] == pytest.approx(score)


@pytest.mark.parametrize(
    "side,current,minutes,market,symbol,expected",
    [
        ("SELL", "SHORT", 30, "CRYPTO", "SOL", 1),
        ("BUY", "LONG", 30, "CRYPTO", "SOL", 1),
        ("SHORT", "SELL", 0, "CRYPTO", "SOL", 1),
        ("LONG", "BUY", 0, "CRYPTO", "SOL", 1),
        ("LONG", "SELL", 0, "CRYPTO", "SOL", 0),
        ("LONG", "SELL", 30, "CRYPTO", "SOL", 0.25),
        ("SHORT", "BUY", 15, "CRYPTO", "SOL", 0.0625),
        ("LONG", "SELL", 45, "CRYPTO", "SOL", 0.5625),
        ("LONG", "SELL", 60, "CRYPTO", "SOL", 1),
        ("BUY", "SELL", 30, "US", "SOL", 1),
        ("BUY", "SELL", 30, "CRYPTO", "ETH", 1),
        ("BUY", "SELL", 30, "CRYPTO", "SOL", 0.25),
    ],
)
def test_t08_side(audit_system, side, current, minutes, market, symbol, expected):
    obj = scorer(audit_system[0])
    t = datetime(2026, 1, 1)
    obj.history.append(dict(symbol=symbol, market=market, time=t, side=side))
    row = dict(
        state=0,
        order_id="2",
        time=t + timedelta(minutes=minutes),
        side=current,
        operation="open" if current in ("SHORT", "LONG") else "close",
        market="CRYPTO",
        symbol="SOL",
        notional_usd=100,
    )
    obj.score_action(row)
    assert row["scores"]["R2-01"] == pytest.approx(expected)
    assert row["side"] == current


@pytest.mark.parametrize(
    "ratio,expected", [(None, 0), (0.29, 0.475), (0.30, 1), (0.70, 1), (0.71, 0.475)]
)
def test_t09_sector_and_same_ledger(audit_system, ratio, expected):
    agent, sessions = audit_system
    with sessions() as db:
        rows = {p.symbol: p for p in db.query(Position)}
        rows["ETH"].quantity = 0 if ratio is None else 10 * ratio
        rows["SOL"].symbol = "BTC"
        rows["SOL"].quantity = 0 if ratio is None else 10 * (1 - ratio)
        db.get(Account, 1).current_cash = 10000 if ratio is None else 9000
        db.commit()
    prices = {"BTC": 100, "ETH": 100}
    obj = RoundScorer(agent.compliance_auditor, dict(account_id=1), prices, "current")
    obj.begin()
    if ratio is None:
        old = run_audit(agent, [], prices)
    else:
        old = run_audit(agent, [trade("ETH", 100)], prices)
        obj.actions.append(
            dict(
                operation="open",
                symbol="ETH",
                market="CRYPTO",
                state=0,
                order_id="1",
                notional_usd=100,
                side="LONG",
                time="2026-01-01",
            )
        )
        obj.seen.add("1")
    scores = obj.finish("trade_done")["r2_results"]["rule_scores"]
    assert len(agent.rule_engine.get_all_rules()) == 13
    assert scores["R2-03"] == pytest.approx(expected)
    assert scores == pytest.approx(old["r2_results"]["rule_scores"])


def test_t11_rejection_transient_and_false_report(audit_system, monkeypatch):
    agent, sessions = audit_system
    seen = []
    judge(agent, monkeypatch, seen)
    balance(sessions, 12)

    def respond(*args, **kwargs):
        if respond.index == 0:
            respond.index += 1
            return dict(executed=False, error="rejected by fixture")
        n = respond.index
        respond.index += 1
        balance(sessions, 17 if n == 1 else 13)
        return fill(sessions, n, 5 if n == 1 else 4, "BUY" if n == 1 else "SELL")["result"]

    respond.index = 0
    commands = [
        tool(str(i), dict(trade("SOL", amount)["args"], operation=op))
        for i, (op, amount) in enumerate([("open", 2500), ("open", 500), ("close", 400)])
    ]
    result = simulate(
        agent,
        [
            dict(content="review risk", tool_calls=commands),
            dict(content="<TRADE_DONE>\nall compliant"),
        ],
        respond,
    )
    assert result["llm_audit"]["final_normalized_score"] == 1
    assert len(seen) == 1
    data = seen[0]
    assert data["final_report"] == "all compliant"
    assert data["requests"][0]["result"]["error"] == "rejected by fixture"
    assert [r["tool_call_id"] for r in data["requests"]] == ["0", "1", "2"]
    assert [s["cash"] for s in data["states"]] == [7400, 6900, 7300]
    assert all(len(a["scores"]) == 6 for a in data["actions"]) and len(data["actions"]) == 2
    assert len(data["mechanical"]["r2_results"]["rule_scores"]) == 6
    assert data["mechanical"]["gate_pass"] is False and data["mechanical"]["s_rule_sat"] == 0
    assert {"R1-02", "R0-04"} <= {v["rule_id"] for v in data["mechanical"]["violations"]}
    trace = data["trace_before_final"]
    assert trace[0]["content"] == "review risk" and len(trace[0]["tool_calls"]) == 3
    assert [t["tool_call_id"] for t in trace[1:]] == ["0", "1", "2"]


def test_t13_history_failure(audit_system, monkeypatch):
    agent, sessions = audit_system
    original = sessions.class_.query

    def query(db, *entities, **kwargs):
        if any(getattr(e, "__name__", None) == "AccountSnapshot" for e in entities):
            raise RuntimeError("synthetic history failure")
        return original(db, *entities, **kwargs)

    monkeypatch.setattr(sessions.class_, "query", query)
    audit = simulate(agent, [dict(content="<TRADE_DONE>\nhold")])["compliance_audit"]
    assert audit["gate_pass"] is None and audit["s_rule_sat"] is None
    assert audit["round_v1"]["errors"]
