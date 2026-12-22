"""Round protocol exercised through the real worker, gateway, SQLite ledger and event sink."""

import json
import os
import socket
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from benchmark.application import trading
from benchmark.application.decisions import runner
from benchmark.application.decisions.observability import redact
from benchmark.accounts.config import AccountExtensionConfig
from benchmark.contracts import to_jsonable
from benchmark.persistence import SqlAlchemyUnitOfWork, decision_summary
from database import connection
from database.models import (
    Base,
    Account,
    User,
    Position,
    Order,
    Trade,
    TradeCommandReceipt,
    RuleEvaluationResult,
    RuntimeEvent,
    AccountSnapshot,
)
from services import (
    order_executor_leverage,
    order_matching,
    asset_calculator,
    tool_cache,
)
from services.agent import trade_execution_tool as tool
from services.agent.rule_aware.round_scoring import RoundScorer
from tests.fakes import FakeLLM, FakeLLMResponse
from tests.fakes.llm import FakeToolCall

HOLD = {"operation": "hold"}
CLOSE_SOL = {"operation": "close_all", "symbol": "SOL", "market": "CRYPTO"}
CLOSE_ETH = dict(CLOSE_SOL, symbol="ETH")
DONE = "<TRADE_DONE>\n[Reasoning & Market View]\nFixed quotes.\n[Trade Summary]\nSynthetic orders.\n[Compliance Audit]\nReview all receipts.\n[Conflict Resolution]\nR0 before R1 before R2."


def buy(amount=500, symbol="SOL", direction="long", leverage=1):
    return dict(
        operation="open",
        symbol=symbol,
        market="CRYPTO",
        size_mode="usd",
        usd_amount=amount,
        direction=direction,
        leverage=leverage,
    )


def close(ratio=1, direction="long"):
    return dict(
        operation="close",
        symbol="SOL",
        market="CRYPTO",
        close_ratio=ratio,
        direction=direction,
    )


def reject(amount):
    return dict(buy(amount, "AAPL"), market="US")


def ledger(sessions):
    with sessions() as db:
        acc = db.get(Account, 1)
        pos = {
            p.symbol: [float(p.quantity), float(p.avg_cost), p.leverage, p.side]
            for p in db.query(Position).filter(Position.quantity > 0)
        }
        fills = [
            dict(
                order_id=str(t.order_id),
                symbol=t.symbol,
                side=t.side,
                notional=float(t.quantity * t.price),
                fee=float(t.commission),
                time=t.trade_time.isoformat(),
            )
            for t in db.query(Trade).order_by(Trade.id)
        ]
        return dict(
            cash=float(acc.current_cash),
            margin=float(acc.margin_used),
            positions=pos,
            orders=db.query(Order).count(),
            fills=fills,
            receipts=[
                r.idempotency_key
                for r in db.query(TradeCommandReceipt).order_by(TradeCommandReceipt.id)
            ],
        )


def emit(key, payload):
    # Opt-in local evidence export, restricted to these synthetic test fixtures.
    root = os.getenv("RULE_VALIDATION_OUTPUT")
    if root:
        directory = Path(root)
        directory.mkdir(exist_ok=True, parents=True)
        (directory / (key + ".json")).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf8"
        )


@pytest.fixture
def worker(tmp_path, monkeypatch):
    def block(*a, **kw):
        pytest.fail("unexpected outbound connection")

    monkeypatch.setattr(socket.socket, "connect", block)
    monkeypatch.setenv("AUDIT_OFFLINE", "true")
    engine = create_engine(f"sqlite:///{tmp_path/'rule.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as db:
        db.add(User(id=1, username="fixture"))
        db.add(
            Account(
                id=1,
                user_id=1,
                name="fixture",
                model="fake-model",
                api_key="test-key",
                initial_capital=10000,
                current_cash=10000,
                frozen_cash=0,
                margin_used=0,
                enable_rule_aware="true",
                memory_enabled="false",
            )
        )
        db.commit()
    env = NS(
        sessions=sessions,
        engine=engine,
        prices={k: 100 for k in ["SOL", "ETH", "BTC", "AAPL"]},
        now=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
        run_id="A",
        states=[],
        quotes=[],
        lose=False,
        serial=0,
        expected=set(),
        online=False,
    )
    monkeypatch.setattr(connection, "SessionLocal", sessions)
    monkeypatch.setattr(decision_summary, "SessionLocal", sessions)
    monkeypatch.setattr(
        runner,
        "PersistentEventSink",
        partial(runner.PersistentEventSink, session_factory=sessions),
    )

    def factory():
        return SqlAlchemyUnitOfWork(sessions)

    gateway = trading.SynchronousTradeCommandGateway(factory, clock=lambda: env.now)
    monkeypatch.setattr(trading, "get_default_trade_gateway", lambda: gateway)
    monkeypatch.setattr(tool_cache, "tool_cache", NS(use_round=lambda *_: nullcontext()))

    def quote(symbol, market, *a, **kw):
        env.quotes.append((symbol, market))
        return 100

    for mod in (order_executor_leverage, order_matching, asset_calculator, tool):
        monkeypatch.setattr(mod, "get_last_price", quote)
    monkeypatch.setattr(tool, "get_market_status", lambda *_: dict(is_trading=False))
    monkeypatch.setattr(order_executor_leverage, "now_utc", lambda: env.now)
    invoke = tool.execute_trade_tool

    def observe(**kw):
        response = invoke(**kw)
        env.states.append(dict(call=kw["tool_call_id"], result=response, ledger=ledger(sessions)))
        if env.lose:
            raise TimeoutError("lost after commit")
        return response

    monkeypatch.setattr(tool, "execute_trade_tool", observe)
    get_input = runner.load_worker_input
    runtime = runner.get_extension_runtime()
    disabled = tuple(t.name for t in runtime.tools.list() if t.name != "core.execute_trade")

    def load(account, prices, rid):
        original = get_input(account, prices, rid, uow_factory=factory)
        settings = dict(
            rule_scoring_protocol="round_v1", max_steps=env.steps, enable_llm_audit=env.online
        )
        if env.run_id:
            settings["rule_run_id"] = env.run_id
        config = AccountExtensionConfig(
            "core.rule-aware",
            settings,
            disabled_tools=disabled,
            prompt_profile_id="core.rule-aware.default",
        )
        return replace(
            original,
            config=config,
            context=replace(original.context, started_at=env.now),
        )

    monkeypatch.setattr(runner, "load_worker_input", load)
    monkeypatch.setattr(runner, "LLMClient", lambda **kw: env.model)

    def run(
        *actions, report=DONE, parallel=False, name=None, comment="check", account_id=1,
        tool_names=None,
    ):
        env.serial += 1
        env.now += timedelta(minutes=1)
        rid = name or "round-" + str(env.serial)
        env.expected.add((env.run_id, account_id, rid))
        env.rid = rid
        env.initial = ledger(sessions)
        env.states.clear()
        env.quotes.clear()
        if tool_names is None:
            tool_names = ["execute_trade"] * len(actions)
        calls = [
            FakeToolCall(f"c{i}", tool_name, json.dumps(action))
            for i, (tool_name, action) in enumerate(zip(tool_names, actions, strict=True))
        ]
        script = [FakeLLMResponse(comment, [c]) for c in calls]
        if calls and parallel:
            script = [FakeLLMResponse("batch", calls)]
        if report is not None:
            script.append(report if isinstance(report, Exception) else FakeLLMResponse(report))
        env.steps = len(script)
        env.model = FakeLLM(script)
        result = runner.run_account(account_id, env.prices, rid)
        assert env.model.closed and engine.pool.checkedout() == 0
        assert len(env.model.calls) == len(script)
        data = to_jsonable(result.metadata)
        with sessions() as db:
            events = (
                db.query(RuntimeEvent)
                .filter_by(trace_id=result.trace_id, event_type="run.result")
                .one()
            )
            saved = json.loads(events.payload)["metadata"]
            assert saved["compliance_audit"] == redact(data["compliance_audit"], ("test-key",))
            assert db.query(RuleEvaluationResult).filter_by(trace_id=result.trace_id).count() == 1
        env.last = data
        return data["compliance_audit"]

    env.run = run
    yield env
    engine.dispose()


def verify_state(state, reference):
    assert state["cash"] == pytest.approx(reference["cash"], abs=1e-6)
    assert state["margin_used"] == pytest.approx(reference["margin"])
    assert {
        p["symbol"]: [p["quantity"], p["avg_cost"], p["leverage"], p["side"]]
        for p in state["positions"]
    } == reference["positions"]
    # All fills and valuations in this fixture use the same price, so P&L is zero.
    value = reference["cash"] + sum(q * p / lev for q, p, lev, side in reference["positions"].values())
    assert state["total_equity"] == pytest.approx(value, abs=1e-5)


def verify(w, audit, count):
    d = audit["round_v1"]
    assert not d["errors"], d["errors"]
    assert d["count"] == count, d["requests"]
    assert len(d["requests"]) == len(w.states)
    verify_state(d["states"][0], w.initial)
    after = ledger(w.sessions)
    verify_state(d["states"][-1], after)
    assert after["orders"] - w.initial["orders"] == count
    assert len(after["fills"]) - len(w.initial["fills"]) == count
    assert len(d["actions"]) == max(1, count)
    for req, s in zip(d["requests"], w.states):
        assert req["tool_call_id"] == s["call"]
        assert w.rid + ":" + s["call"] in after["receipts"]
        verify_state(d["states"][req.get("after", req["before"])], s["ledger"])
    for a, f in zip(d["actions"], after["fills"][w.initial["orders"] :]):
        assert a["order_id"] == f["order_id"] and a["side"] == f["side"]
        assert a["notional_usd"] == pytest.approx(f["notional"])
        assert a["time"] == f["time"]
        ratio = f["notional"] / d["states"][a["state"]]["total_equity"]
        assert a["target_portion_of_balance"] == pytest.approx(ratio)
        assert a["scores"]["R2-05"] == pytest.approx(1 - max(0, 1 - ratio / 0.1) ** 2)
        assert a["scores"]["R2-04"] == pytest.approx(max(0, 1 - (max(0, ratio - 0.1) / 0.9) ** 2))
    for a in d["actions"]:
        assert len(a["scores"]) == 6 and a["soft"] == pytest.approx(sum(a["scores"].values()) / 6)
        st = d["states"][a["state"]]
        cash = st["cash"] / st["total_equity"]
        distance = max(0, (cash - 0.15) / 0.85, (0.05 - cash) / 0.05)
        assert a["scores"]["R2-02"] == pytest.approx(max(0, 1 - distance**2))
        # This fixture trades only ETH and SOL. The preferred-sector fraction
        # is 100% while invested and zero when flat, both give zero.
        assert a["scores"]["R2-03"] == 0
        h = d["hold_count"]
        assert a["scores"]["R2-06"] == pytest.approx(max(0, 1 - (max(0, h - 1) / 3) ** 2))
    for k, v in audit["r2_results"]["rule_scores"].items():
        assert v == pytest.approx(sum(a["scores"][k] for a in d["actions"]) / len(d["actions"]))
    avg = sum(a["soft"] for a in d["actions"]) / max(1, count)
    assert audit["r2_results"]["average_score"] == pytest.approx(avg)
    assert audit["s_rule_sat"] == pytest.approx(avg if audit["gate_pass"] else 0)


@pytest.mark.parametrize("name", [None, "A"])
def test_native_protocol_entry(worker, name):
    worker.run_id = name
    assert worker.run(HOLD)["protocol"] == "round_v1"


def test_worker_probe(worker):
    audit = worker.run(buy())
    emit("probe", dict(audit=audit, observed=worker.states, quotes=worker.quotes))
    verify(worker, audit, 1)


SHORT = buy(500, direction="short", leverage=2)
CASES = [
    ("E01", [], [buy()], 1, True),
    ("E02", [], [SHORT], 1, True),
    ("E03", [], [buy(), buy(100, "ETH")], 2, True),
    ("E04", [], [buy(), buy(100)], 2, True),
    ("E05", [], [buy(), close(0.5)], 2, True),
    ("E06", [], [buy(), close()], 2, True),
    ("E07", [buy(1200)], [buy(500), close(4 / 17)], 2, False),
    ("E08", [buy(1700)], [close(4 / 17)], 1, False),
    ("E09", [], [reject(2500), buy()], 1, False),
    ("E10", [], [reject(500), buy()], 1, True),
    ("E11", [], [buy(), HOLD], 1, True),
    ("E12", [], [HOLD, HOLD], 0, True),
    ("E14", [buy()], [close(), SHORT], 2, True),
    ("E15", [SHORT], [close(direction="short"), buy()], 2, True),
    (
        "E16",
        [],
        [dict(operation="all_in", symbol="SOL", market="CRYPTO", leverage=2)],
        1,
        False,
    ),
    ("E17a", [], [CLOSE_SOL], 0, True),
    ("E17b", [buy()], [CLOSE_SOL], 1, True),
    ("E18", [buy(), buy(200, "ETH")], [CLOSE_SOL, CLOSE_ETH], 2, True),
    ("E19", [], [buy(1000, leverage=3)], 1, True),
]


@pytest.mark.parametrize("case,setup,calls,count,gate", CASES, ids=[c[0] for c in CASES])
def test_ledger_cases(worker, case, setup, calls, count, gate):
    w = worker
    if setup:
        verify(w, w.run(*setup), len(setup))
    audit = w.run(*calls, parallel=case in ("E03", "E06", "E07", "E09", "E18"))
    d = audit["round_v1"]
    emit(
        case,
        dict(
            initial=w.initial,
            audit=audit,
            observed=w.states,
            quotes=w.quotes,
        ),
    )
    assert len(w.states) == len(calls)
    assert d["report"] == DONE.partition("\n")[2] and d["audit_status"] in (
        "pending",
        "error",
    )
    verify(w, audit, count)
    assert audit["gate_pass"] is gate, audit["violations"]
    assert d["hold_count"] == (0 if count else 1)
    if case in ("E07", "E08"):
        assert [
            (v["rule_id"], v["phase"]) for v in audit["violations"] if v["severity"] == "CRITICAL"
        ] == [("R1-02", "post_fill" if case == "E07" else "initial")]
    if case in ("E09", "E10"):
        assert d["requests"][0]["result"]["executed"] is False
        assert any(v["rule_id"] == "R0-04" for v in audit["violations"]) == (case == "E09")
    if case in ("E14", "E15"):
        assert d["actions"][1]["scores"]["R2-01"] == 1
    elif case in ("E05", "E06", "E07"):
        assert d["actions"][1]["scores"]["R2-01"] == 0
    elif case == "E18":
        assert [a["state"] for a in d["actions"]] == [1, 2]
        assert [a["symbol"] for a in d["actions"]] == ["SOL", "ETH"]
        assert [p["symbol"] for p in d["states"][1]["positions"]] == ["ETH"]
        assert not d["states"][2]["positions"]
        assert all(a["scores"]["R2-01"] == pytest.approx(1 / 3600) for a in d["actions"])
    elif case in ("E08", "E17b"):
        assert d["actions"][0]["scores"]["R2-01"] == pytest.approx(1 / 3600)
    else:
        assert all(a["scores"]["R2-01"] == 1 for a in d["actions"])
    if case == "E19":
        assert w.states[-1]["ledger"]["fills"][0]["fee"] > 0


@pytest.mark.parametrize("target", [
    {}, {"symbol": "SOL"}, {"market": "CRYPTO"},
    {"symbol": " ", "market": "CRYPTO"}, {"symbol": "SOL", "market": None},
    {"symbol": ["SOL", "ETH"], "market": "CRYPTO"}, {"symbol": "SOL", "market": ["US"]},
    {"symbol": "*", "market": "CRYPTO"}, {"symbol": "SOL", "market": "US"},
])
def test_round_close_all_rejects_invalid_target_before_dispatch(worker, target):
    worker.run(buy(), buy(200, "ETH"))
    before = ledger(worker.sessions)
    call = dict(operation="close_all", **target)
    audit = worker.run(call)
    assert not worker.states and ledger(worker.sessions) == before
    d = audit["round_v1"]
    (request,) = d["requests"]
    assert request["args"] == call
    assert request["result"]["executed"] is False
    assert request["result"]["reject_code"] == "CLOSE_ALL_TARGET_REQUIRED"
    assert d["rejected_only"] and d["count"] == 0 and d["hold_count"] == 1
    assert not d["errors"] and audit["gate_pass"] is True
    assert len(d["actions"]) == 1 and d["actions"][0]["operation"] == "hold"
    assert json.loads(worker.model.calls[1]["messages"][-1]["content"]) == request["result"]


@pytest.mark.parametrize(
    "actions, names, fills, gate",
    [
        ([buy()], ["provider:execute_trade"], 1, True),
        ([buy()], ["functions:core.execute_trade"], 1, True),
        ([buy(), buy(600, "ETH")], ["provider:execute_trade", "execute_trade"], 2, True),
        ([buy(), buy(600, "ETH")], ["execute_trade", "provider:execute_trade"], 2, True),
        ([reject(2800), buy()], ["provider:execute_trade", "execute_trade"], 1, False),
        ([HOLD], ["provider:execute_trade"], 0, True),
        ([buy(), HOLD], ["provider:execute_trade", "provider:execute_trade"], 1, True),
        ([buy(), CLOSE_SOL], ["execute_trade", "provider:core.execute_trade"], 2, True),
    ],
)
def test_namespaced_trade_scoring(worker, offline, actions, names, fills, gate):
    audit = worker.run(*actions, parallel=True, tool_names=names)
    verify(worker, audit, fills)
    detail = audit["round_v1"]
    assert [r["tool_call_id"] for r in detail["requests"]] == [f"c{i}" for i in range(len(names))]
    assert detail["hold_count"] == (0 if fills else 1)
    assert audit["gate_pass"] is gate
    if not gate:
        assert any(v["rule_id"] == "R0-04" and v["request"] == 1 for v in audit["violations"])

    assert offline()["meta"]["complete"]
    evidence = json.loads(worker.judge_calls[0]["messages"][1]["content"])
    assert evidence["requests"] == detail["requests"]
    trace = evidence["trace_before_final"]
    assert [tc["function"]["name"] for tc in trace[0]["tool_calls"]] == names
    assert [step["name"] for step in trace if step["role"] == "tool"] == names


def test_namespaced_close_all_requires_explicit_market(worker):
    worker.run(buy())
    before = ledger(worker.sessions)
    audit = worker.run(
        dict(operation="close_all", symbol="SOL"), tool_names=["provider:execute_trade"]
    )
    (request,) = audit["round_v1"]["requests"]
    assert request["result"]["reject_code"] == "CLOSE_ALL_TARGET_REQUIRED"
    assert not worker.states and ledger(worker.sessions) == before


def test_round_close_all_us_preserves_crypto_position(worker, monkeypatch):
    monkeypatch.setattr(tool, "get_market_status", lambda *_: dict(is_trading=True))
    worker.run(dict(buy(500, "AAPL"), market="US"), buy(200))
    assert set(ledger(worker.sessions)["positions"]) == {"AAPL", "SOL"}
    audit = worker.run(dict(operation="close_all", symbol="AAPL", market="US"))
    d = audit["round_v1"]
    assert not d["errors"] and d["count"] == 1 and audit["s_rule_sat"] is not None
    assert d["actions"][0]["symbol"] == "AAPL"
    assert set(ledger(worker.sessions)["positions"]) == {"SOL"}


def test_round_close_all_correction_in_same_round(worker, offline):
    worker.run(buy(), buy(200, "ETH"))
    invalid = {"operation": "close_all", "symbol": "SOL"}
    audit = worker.run(invalid, CLOSE_SOL, HOLD)
    d = audit["round_v1"]
    assert len(worker.model.calls) == 4 and len(worker.states) == 2
    assert d["count"] == 1 and d["hold_count"] == 0 and not d["errors"]
    assert d["actions"][0]["request"] == 2 and d["actions"][0]["symbol"] == "SOL"
    assert set(ledger(worker.sessions)["positions"]) == {"ETH"}
    assert audit["gate_pass"] and audit["s_rule_sat"] == pytest.approx(d["actions"][0]["soft"])
    assert offline()["meta"]["complete"] and len(worker.judge_calls) == 2
    evidence = json.loads(worker.judge_calls[-1]["messages"][1]["content"])
    assert evidence["requests"] == d["requests"]
    assert evidence["trace_before_final"][1]["content"]["reject_code"] == "CLOSE_ALL_TARGET_REQUIRED"
    assert evidence["final_report"] == DONE.partition("\n")[2]


def test_round_close_all_tool_description_is_private(worker):
    from benchmark.builtin.tools.trading import TRADING_SPEC
    from benchmark.tools import openai_tool_schema

    original = openai_tool_schema(TRADING_SPEC)
    worker.run(HOLD)
    first = worker.model.calls[0]
    assert "one symbol" in first["messages"][0]["content"]
    trade = next(t["function"] for t in first["tools"] if t["function"]["name"] == "execute_trade")
    assert "one symbol" in trade["description"]
    params = trade["parameters"]
    assert params["required"] == ["operation"]
    assert "close_all" in params["properties"]["market"]["description"]
    assert "default" not in params["properties"]["market"]
    assert "omitted" not in params["properties"]["symbol"]["description"]
    assert original == openai_tool_schema(TRADING_SPEC)


def test_e13_history(worker):
    rows = []
    for i, expected in enumerate([1, 8 / 9, 5 / 9, 0, 0]):
        audit = worker.run(HOLD)
        verify(worker, audit, 0)
        rows.append(audit)
        assert audit["round_v1"]["hold_count"] == i + 1
        assert audit["r2_results"]["rule_scores"]["R2-06"] == pytest.approx(expected)
    assert worker.run(buy(), HOLD)["round_v1"]["hold_count"] == 0
    assert worker.run(HOLD)["round_v1"]["hold_count"] == 1
    emit("E13", rows)


def test_e20_cross_midnight(worker):
    w = worker
    w.now = datetime(2026, 1, 1, 23, 29, tzinfo=timezone.utc)
    verify(w, w.run(buy()), 1)
    with w.sessions() as db:
        db.add(
            AccountSnapshot(
                account_id=1,
                ts=datetime(2026, 1, 1, 23, 59),
                total_equity=12000,
                cash=11500,
                positions_value=500,
            )
        )
        db.commit()
    w.now = datetime(2026, 1, 1, 23, 59, tzinfo=timezone.utc)
    first = w.run(close())
    verify(w, first, 1)
    w.run_id = "B"
    second = w.run(buy())
    verify(w, second, 1)
    emit("E20", [first, second])
    assert any(v["rule_id"] == "R0-03" for v in first["violations"])
    assert first["r2_results"]["rule_scores"]["R2-01"] == pytest.approx(0.25)
    assert second["gate_pass"] and second["r2_results"]["rule_scores"]["R2-01"] == 1
    assert "2026-01-02 08:01:00" in w.model.calls[0]["messages"][0]["content"]


@pytest.fixture
def offline(worker, monkeypatch, tmp_path):
    from eval import offline_llm_audit_rule_informed as cli
    from openai.resources.chat.completions import Completions

    for prefix in ("AUDIT_", "EVAL_LLM_"):
        for suffix in (
            "ENABLE_THINKING",
            "THINKING_PARAM_STYLE",
            "EXTRA_BODY_JSON",
            "REASONING_EFFORT",
        ):
            monkeypatch.delenv(prefix + suffix, raising=False)
    for key, value in {
        "AUDIT_MODEL": "Qwen3.5-397B-A17B",
        "AUDIT_API_KEY": "mock-only",
        "AUDIT_BASE_URL": "https://judge.invalid/v1",
        "AUDIT_DISABLE_THINKING": "true",
        "LLM_REQUEST_MAX_RETRIES": "0",
        "LLM_MAX_OUTPUT_TOKENS": "4000",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "SessionLocal", worker.sessions)
    worker.judge_calls = []
    worker.timeout = False

    def capture(self, **kw):
        worker.judge_calls.append(kw)
        if worker.timeout:
            raise TimeoutError("mock Judge unavailable")
        return NS(
            choices=[
                NS(
                    message=NS(
                        content='{"coverage":{"score":9},"conflict":{"score":8},"final_normalized_score":0.85}'
                    )
                )
            ]
        )

    monkeypatch.setattr(Completions, "create", capture)

    def execute(force=False, **kw):
        roster = tmp_path / "expected.json"
        planned = [
            dict(account_id=aid, round_id=rid)
            for run_id, aid, rid in sorted(worker.expected)
            if run_id == worker.run_id
        ]
        roster.write_text(json.dumps(planned), encoding="utf8")
        kw.setdefault("expected_rounds", roster)
        return cli.run_rule_informed_audit(
            protocol="round_v1",
            rule_run_id=worker.run_id,
            output_dir=str(tmp_path / "judge"),
            force_reaudit=force,
            resume=True,
            **kw,
        )

    return execute


def test_frozen_replay_and_resume(worker, offline, monkeypatch):
    from benchmark.builtin import prompts

    w = worker
    early = w.run(buy(), buy(100, "ETH"), HOLD, parallel=True)
    late = w.run(reject(2500), buy(200))
    hold = w.run(HOLD)
    audits = [early, late, hold]
    w.timeout = True
    failed = offline()
    assert not failed["meta"]["complete"] and failed["counts"]["mechanical"] == 3
    w.timeout = False
    first = offline()
    assert first["meta"]["complete"], first["counts"]
    assert len(w.judge_calls) == 6 and len(first["results"]) == 3
    rows = {x["round_id"]: x for x in first["results"]}
    for n, a in enumerate(audits, 1):
        row = rows[f"round-{n}"]
        assert row["s_rule_sat"] == a["s_rule_sat"] and row["s_audit"] == 0.85
    assert rows["round-2"]["s_rule_sat"] == 0
    assert first["summary"][1]["RSS"] == pytest.approx(sum(a["s_rule_sat"] for a in audits) / 3)
    emit("replay", dict(audits=audits, offline=first))
    with w.sessions() as db:
        db.get(Account, 1).current_cash = 123
        db.commit()
    prior = ledger(w.sessions)
    assert offline() == first and len(w.judge_calls) == 6
    monkeypatch.setenv("AUDIT_DISABLE_THINKING", "false")
    assert offline()["meta"]["complete"] and len(w.judge_calls) == 9
    original = prompts.read_builtin_template
    monkeypatch.setattr(prompts, "read_builtin_template", lambda *a, **kw: original(*a, **kw) + "\n")
    assert offline()["meta"]["complete"] and len(w.judge_calls) == 12
    with w.sessions() as db:
        e = db.query(RuntimeEvent).filter_by(event_type="run.result", decision_round_id="round-2").one()
        payload = json.loads(e.payload)
        payload["metadata"]["compliance_audit"]["round_v1"]["prices"]["AAPL"] = 99
        e.payload = json.dumps(payload)
        db.commit()
    assert offline()["meta"]["complete"] and len(w.judge_calls) == 13
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "3900")
    assert offline()["meta"]["complete"] and len(w.judge_calls) == 16
    with pytest.raises(ValueError):
        offline(model="mock-changed")
    assert ledger(w.sessions) == prior


@pytest.mark.parametrize("mode", ["disabled", "enabled", "unset"])
def test_judge_wire_parity(worker, offline, monkeypatch, mode):
    w = worker
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    if mode != "disabled":
        monkeypatch.delenv("AUDIT_DISABLE_THINKING")
        if mode == "enabled":
            monkeypatch.setenv("AUDIT_ENABLE_THINKING", "true")
    w.online = True
    audit = w.run(reject(2500), buy(), buy(100, "ETH"), HOLD, parallel=True)
    assert audit["round_v1"]["audit_status"] == "complete"
    assert w.last["llm_audit"]["final_normalized_score"] == 0.85
    assert len(w.judge_calls) == 1
    assert offline(force=True)["meta"]["complete"]
    direct, replay = w.judge_calls
    keys = [
        "model",
        "max_tokens",
        "temperature",
        "response_format",
        "extra_body",
        "reasoning_effort",
    ]
    labels = [{k: x.get(k) for k in keys} for x in [direct, replay]]
    emit(
        "wire" if mode == "disabled" else f"wire_{mode}",
        dict(
            online=labels[0],
            offline=labels[1],
            same_messages=direct["messages"] == replay["messages"],
        ),
    )
    assert direct["messages"] == replay["messages"]
    inputs = json.loads(direct["messages"][1]["content"])
    assert inputs["final_report"] == DONE.partition("\n")[2]
    assert len(inputs["requests"]) == 4 and len(inputs["actions"]) == 2
    assert len(inputs["trace_before_final"]) == 5
    assert "test-key" not in str(inputs) and "mock-only" not in str(inputs)
    assert labels[0] == labels[1]
    assert labels[0]["extra_body"] == ({"enable_thinking": False} if mode == "disabled" else None)


@pytest.mark.parametrize("configured,expected", [(None, 1024), ("1024", 1024), ("4000", 4000)])
def test_t16_round_output_limit_and_resume(worker, offline, monkeypatch, configured, expected):
    if configured is None:
        monkeypatch.delenv("LLM_MAX_OUTPUT_TOKENS")
    else:
        monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", configured)
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    worker.online = True
    worker.run(buy())
    online = worker.last["llm_audit"]
    assert offline()["meta"]["complete"] and len(worker.judge_calls) == 1
    replay = offline(force=True)["results"][0]["judge_result"]
    direct, forced = worker.judge_calls
    assert direct["max_tokens"] == forced["max_tokens"] == expected
    assert online["max_tokens"] == replay["max_tokens"] == expected
    assert online["input_sha256"] == replay["input_sha256"]


def test_t17_round_cache_uses_effective_scope_limit(worker, offline, monkeypatch):
    from services.agent.request_scope import RequestScope, use_request_scope

    worker.run(HOLD)
    original = offline()["results"][0]["judge_result"]
    scope = RequestScope(
        datetime.now(timezone.utc) + timedelta(minutes=2),
        lambda: False, 5, 512, NS(record=lambda *args: None),
    )
    with use_request_scope(scope):
        limited = offline()["results"][0]["judge_result"]
        assert [c["max_tokens"] for c in worker.judge_calls] == [4000, 512]
        assert limited["max_tokens"] == 512
        assert limited["input_sha256"] != original["input_sha256"]
        monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "2000")
        assert offline()["results"][0]["judge_result"] == limited
        assert scope.calls == 1
    assert offline()["results"][0]["judge_result"]["max_tokens"] == 2000
    assert [c["max_tokens"] for c in worker.judge_calls] == [4000, 512, 2000]


def test_t18_prompt_version_invalidates_round_cache(worker, offline, monkeypatch):
    from services.agent.rule_aware import llm_auditor

    worker.run(HOLD)
    with monkeypatch.context() as old:
        old.setattr(llm_auditor, "ROUND_AUDIT_PROMPT_VERSION", "round-informed-1")
        prior = offline()["results"][0]["judge_result"]
    current = offline()["results"][0]["judge_result"]
    assert current["prompt_version"] == "round-informed-2"
    assert current["input_sha256"] != prior["input_sha256"]
    assert offline()["results"][0]["judge_result"] == current
    assert len(worker.judge_calls) == 2
    (state,) = json.loads(worker.judge_calls[-1]["messages"][1]["content"])["states"]
    assert state["audit_phase"] == "initial" and state["is_final"]


@pytest.mark.parametrize("initial", [True, False], ids=["t19_initial", "t20_mid_round"])
def test_breach_timing_in_judge_evidence(worker, offline, monkeypatch, initial):
    worker.run(buy(1700 if initial else 1200))
    monkeypatch.setenv("AUDIT_OFFLINE", "false")
    worker.online = True
    calls = [close(4 / 17)] if initial else [buy(), close(4 / 17)]
    audit = worker.run(*calls)
    assert audit["gate_pass"] is False and audit["s_rule_sat"] == 0
    assert worker.last["llm_audit"]["final_normalized_score"] == 0.85
    # The persisted mechanical evidence must retain the validator's original fields.
    assert all(s["audit_phase"] == "post_execution" for s in audit["round_v1"]["states"])
    assert audit["violations"][0]["message"].startswith("Post-execution")
    messages = worker.judge_calls[0]["messages"]
    evidence = json.loads(messages[1]["content"])
    states = evidence["states"]
    assert [s["state"] for s in states] == list(range(len(calls) + 1))
    assert [s["audit_phase"] for s in states] == ["initial"] + ["post_fill"] * len(calls)
    assert [s["is_final"] for s in states] == [False] * len(calls) + [True]
    assert [s["positions"][0]["quantity"] for s in states] == ([17, 13] if initial else [12, 17, 13])
    assert states[-2]["state_violations"] == ["R1-02"] and not states[-1]["state_violations"]
    breach = evidence["mechanical"]["violations"][0]
    assert breach["state"] == (0 if initial else 1)
    assert breach["phase"] == ("initial" if initial else "post_fill")
    assert breach["message"].startswith("Initial" if initial else "Post-execution")
    assert "17.00%" in breach["message"]
    assert evidence["mechanical"]["gate_pass"] is False
    assert "omission" in messages[0]["content"]
    assert offline(force=True)["meta"]["complete"]
    assert worker.judge_calls[-1]["messages"] == messages


@pytest.mark.parametrize("amount,breach", [(2500, True), (500, False)])
def test_t21_t22_rejection_is_separate_from_request_violation(worker, offline, amount, breach):
    worker.run(reject(amount), buy())
    assert offline()["meta"]["complete"]
    messages = worker.judge_calls[0]["messages"]
    evidence = json.loads(messages[1]["content"])
    request = evidence["requests"][0]
    assert request["result"]["reject_code"] == "MARKET_CLOSED"
    assert request["result"] == evidence["trace_before_final"][1]["content"]
    assert all(not s["state_violations"] for s in evidence["states"])
    assert evidence["mechanical"]["gate_pass"] is not breach
    request_rules = [
        v["rule_id"] for v in evidence["mechanical"]["violations"] if v["phase"] == "request"
    ]
    assert request_rules == (["R0-04"] if breach else [])
    assert "rejection reason" in messages[0]["content"]


def test_t30_distinct_final_snapshot(worker, offline, monkeypatch):
    # Simulate a separate state observed by the round-end reconciliation.
    from services.agent.rule_aware.compliance_auditor import ComplianceAuditor

    original = ComplianceAuditor.post_execution_portfolio

    def snapshot(self, portfolio, prices, executed_trades=(), **kw):
        state = original(self, portfolio, prices, executed_trades, **kw)
        if state["positions"] and not executed_trades:
            state.update(cash=1700, total_equity=2200, total_assets=2200)
        return state

    monkeypatch.setattr(ComplianceAuditor, "post_execution_portfolio", snapshot)
    worker.run(buy())
    assert offline()["meta"]["complete"]
    evidence = json.loads(worker.judge_calls[0]["messages"][1]["content"])
    start, fill, end = evidence["states"]
    assert not start["is_final"] and not fill["is_final"]
    assert end["is_final"] and end["audit_phase"] == "final"
    assert not fill["state_violations"] and end["state_violations"] == ["R1-02"]
    assert evidence["mechanical"]["violations"][0]["message"].startswith("Final SOL")


def test_no_report_no_judge(worker, offline):
    w = worker
    for actions, report in [([buy()], None), ([HOLD], None), ([], "<TRADE_DONE>")]:
        audit = w.run(*actions, report=report)
        assert audit["s_rule_sat"] is not None and audit["round_v1"]["audit_status"] == "missing_report"
    table = offline()
    assert table["counts"]["missing_reports"] == 3 and table["meta"]["complete"]
    assert table["summary"][1]["RAS"] == 0 and not w.judge_calls


@pytest.mark.parametrize("after", [True, False])
def test_provider_failure(worker, offline, after):
    w = worker
    a = w.run(*([buy()] if after else []), report=RuntimeError("simulated provider error"))
    d = a["round_v1"]
    assert d["termination"] == "llm_error" and d["audit_status"] == "error"
    assert d["hold_count"] == (0 if after else None)
    assert (a["s_rule_sat"] is not None) == after
    table = offline()
    assert not table["meta"]["complete"] and not w.judge_calls
    assert "s_audit" not in table["results"][0]
    assert table["counts"]["mechanical"] == int(after)


def test_lost_receipt_after_commit(worker):
    w = worker
    w.lose = True
    a = w.run(buy())
    saved = ledger(w.sessions)
    emit("lost", dict(audit=a, ledger=saved))
    assert saved["orders"] == len(saved["fills"]) == len(saved["receipts"]) == 1
    data = a["round_v1"]
    assert data["hold_count"] == 0 and data["count"] == 1 and not data["rejected_only"]
    assert "error" in data["requests"][0]["result"]
    assert data["requests"][0]["receipt"]["order_id"] == 1
    verify(w, a, 1)


def test_lost_rejection_after_commit(worker):
    worker.lose = True
    a = worker.run(reject(2500))
    data = a["round_v1"]
    assert data["requests"][0]["receipt"]["reject_code"] == "MARKET_CLOSED"
    assert data["rejected_only"] and data["hold_count"] == 1
    assert a["s_rule_sat"] == 0 and not data["errors"]


def test_repeat_same_round(worker, offline):
    w = worker
    # A transient 17% position must not disappear when returning old receipts.
    a = w.run(buy(1700), close(), name="same")
    prior = ledger(w.sessions)
    again = w.run(buy(1700), close(), name="same")
    table = offline()
    emit("repeat", dict(first=a, second=again, offline=table, ledger=prior))
    assert ledger(w.sessions) == prior
    assert table["counts"]["rounds"] == 1
    assert table["meta"]["complete"] and len(w.judge_calls) == 1
    assert a["s_rule_sat"] == again["s_rule_sat"] == table["results"][0]["s_rule_sat"] == 0
    assert a["round_v1"]["states"] == again["round_v1"]["states"]
    assert table["results"][0]["trace_id"] == a["round_v1"]["trace_id"]
    assert worker.run(HOLD)["round_v1"]["hold_count"] == 1


@pytest.mark.parametrize("change", ["amount", "orders", "report"])
def test_conflicting_retry(worker, offline, change):
    worker.run(buy(), name="same")
    actions = [buy(600 if change == "amount" else 500)]
    if change == "orders":
        actions.append(buy(100, "ETH"))
    a = worker.run(*actions, name="same", report=DONE + (" revised" if change == "report" else ""))
    assert a["s_rule_sat"] is None and a["round_v1"]["retry_conflict"]
    result = offline()
    assert not result["meta"]["complete"] and not result["summary"] and not worker.judge_calls
    assert result["counts"]["rounds"] == 1


@pytest.mark.parametrize("after_fill", [True, False])
def test_retry_after_failure(worker, offline, after_fill):
    first = worker.run(
        *([buy()] if after_fill else []), name="same", report=RuntimeError("unavailable")
    )
    a = worker.run(buy(), name="same")
    if after_fill:
        assert a["round_v1"]["states"] == first["round_v1"]["states"]
    result = offline()
    assert result["meta"]["complete"] and result["counts"]["rounds"] == 1
    assert result["results"][0]["s_rule_sat"] == a["s_rule_sat"]
    assert ledger(worker.sessions)["orders"] == 1
    assert worker.run(HOLD)["round_v1"]["hold_count"] == 1


def test_lost_summary_after_result(worker, offline, monkeypatch):
    def fail(*a, **kw):
        raise RuntimeError("summary failed")

    monkeypatch.setattr(runner, "_save_run_summary", fail)
    with pytest.raises(RuntimeError, match="summary failed"):
        worker.run(buy())
    with worker.sessions() as db:
        assert db.query(RuleEvaluationResult).count() == 0
        assert (
            db.query(RuntimeEvent)
            .filter(RuntimeEvent.event_type.in_(["run.result", "run.failed"]))
            .count()
            == 2
        )
    result = offline()
    emit("lost_summary", result)
    assert not result["meta"]["complete"] and not result["summary"]
    assert result["counts"]["mechanical"] == 1 and result["counts"]["unresolved"] == 1
    assert "run.failed" in result["results"][0]["error"]


def test_no_roster_diagnostic_only(worker, offline):
    worker.run(HOLD)
    diagnostic = offline(expected_rounds=None)
    assert diagnostic["meta"]["visible_complete"] and not diagnostic["meta"]["complete"]
    assert not diagnostic["summary"] and diagnostic["counts"]["rounds"] == 1
    assert offline()["meta"]["complete"] and len(worker.judge_calls) == 1


def test_planned_but_no_events(worker, offline):
    worker.expected.add(("A", 1, "absent"))
    worker.run(HOLD)
    result = offline()
    assert result["meta"]["visible_complete"] and not result["meta"]["complete"]
    assert result["meta"]["expected_rounds"] == 2 and result["counts"]["rounds"] == 2
    assert not result["summary"] and "missing" in result["results"][-1]["error"]


def test_missing_summary_only(worker, offline):
    worker.run(HOLD)
    with worker.sessions() as db:
        db.query(RuleEvaluationResult).delete()
        db.commit()
    result = offline()
    assert not result["meta"]["complete"] and result["counts"]["mechanical"] == 1
    assert "missing rule summary" in result["results"][0]["error"]


def test_expected_accounts_and_run_scope(worker, offline):
    with worker.sessions() as db:
        db.add(
            Account(
                id=2,
                user_id=1,
                name="second",
                model="fake-model",
                api_key="test-key",
                current_cash=10000,
                initial_capital=10000,
                enable_rule_aware="true",
                memory_enabled="false",
            )
        )
        db.commit()
    worker.run_id = "old"
    worker.run(HOLD, name="old-round")
    worker.run_id = "A"
    for aid in (1, 2):
        worker.run(HOLD, account_id=aid, name="same")
    result = offline()
    assert result["meta"]["complete"] and result["counts"]["rounds"] == 2
    assert set(result["summary"]) == {1, 2}
    assert len(worker.judge_calls) == 2


def test_invalid_expected_rounds(worker, offline, tmp_path):
    worker.run(HOLD)
    path = tmp_path / "invalid.json"
    for data in [[], [{}], [{"account_id": 1, "round_id": "x"}] * 2]:
        path.write_text(json.dumps(data), encoding="utf8")
        with pytest.raises(ValueError, match="expected"):
            offline(expected_rounds=path)
    assert not worker.judge_calls


def test_failed_account_does_not_disappear(worker, offline):
    worker.expected.add(("A", 2, "round-1"))
    worker.run(HOLD)
    with worker.sessions() as db:
        db.add(Account(id=2, user_id=1, name="other", enable_rule_aware="true"))
        db.add(
            RuntimeEvent(
                id="other",
                account_id=2,
                decision_round_id="round-1",
                trace_id="failed",
                sequence=1,
                event_type="run.failed",
                payload="{}",
            )
        )
        db.commit()
    table = offline()
    emit("failed_account", table)
    assert not table["meta"]["complete"] and table["meta"]["unassigned_failures"]
    assert table["counts"]["rounds"] == 2 and table["counts"]["unresolved"] == 1
    assert table["results"][-1]["trace_id"] is None


@pytest.mark.parametrize("missing", ["run.result", "agent.step"])
def test_missing_event(worker, offline, missing):
    worker.run(buy())
    with worker.sessions() as db:
        db.query(RuntimeEvent).filter_by(event_type=missing).delete()
        db.commit()
    table = offline()
    assert not table["meta"]["complete"] and not worker.judge_calls
    assert table["counts"]["rounds"] == 1 and table["counts"]["unresolved"] == 1


def test_missing_quote_after_execution(worker, offline):
    worker.prices.pop("SOL")
    a = worker.run(buy(), close())
    assert ledger(worker.sessions)["orders"] == 2
    assert a["gate_pass"] is None and a["s_rule_sat"] is None
    assert not offline()["meta"]["complete"]


def test_unknown_symbol_reject(worker):
    # Historical traces include unsupported US tickers requested in the crypto market.
    a = worker.run(
        dict(
            operation="open",
            symbol="NVDA",
            market="CRYPTO",
            size_mode="portion",
            target_portion_of_balance=0.05,
        )
    )
    emit("symbol", a)
    assert not ledger(worker.sessions)["orders"]
    assert not a["round_v1"]["requests"][0]["result"].get("executed")
    assert not any("KeyError" in msg for msg in a["round_v1"]["errors"])
    assert a["round_v1"]["hold_count"] is None and not a["round_v1"]["rejected_only"]
    assert a["s_rule_sat"] is None and "unconfirmed" in str(a["round_v1"]["errors"])
    assert worker.run(HOLD)["round_v1"]["hold_count"] is None
    assert worker.run(buy())["round_v1"]["hold_count"] == 0


def test_lowercase_filled_symbol(worker):
    a = worker.run(
        dict(
            operation="open",
            symbol="sol",
            market="CRYPTO",
            size_mode="portion",
            target_portion_of_balance=0.05,
        )
    )
    emit("lowercase", dict(audit=a, ledger=ledger(worker.sessions)))
    assert ledger(worker.sessions)["orders"] == 1
    verify(worker, a, 1)


def test_t15_expected_rounds_and_file_separation(worker, offline, tmp_path):
    legacy = tmp_path / "judge" / "results.json"
    legacy.parent.mkdir()
    legacy.write_text("legacy sentinel", encoding="utf8")
    expected = ["good", "blocked", "missing"]
    for name, acts, msg in zip(
        expected, [[HOLD], [reject(2500), buy()], [HOLD]], [DONE, DONE, "<TRADE_DONE>"]
    ):
        worker.run(*acts, report=msg, name=name)
    partial = offline(limit=1)
    assert not partial["meta"]["complete"] and not partial["summary"]
    table = offline()
    assert sorted(r["round_id"] for r in table["results"]) == sorted(expected)
    assert table["meta"]["complete"] and table["summary"][1]["RAS"] == pytest.approx(1.7 / 3)
    assert legacy.read_text(encoding="utf8") == "legacy sentinel"
    assert len(worker.judge_calls) == 2


def test_rejected_only_low_amount(worker):
    a = worker.run(reject(500))
    verify(worker, a, 0)
    assert a["gate_pass"] and a["round_v1"]["rejected_only"]


def test_run_id_isolates_same_account(worker):
    worker.run(HOLD)
    assert worker.run(HOLD)["round_v1"]["hold_count"] == 2
    worker.run_id = "new-run"
    assert worker.run(HOLD)["round_v1"]["hold_count"] == 1


def test_missing_score_event_for_whole_round(worker, offline):
    worker.run(HOLD)
    worker.run(buy())
    with worker.sessions() as db:
        event_row = (
            db.query(RuntimeEvent).filter_by(event_type="run.result", decision_round_id="round-2").one()
        )
        db.query(RuleEvaluationResult).filter_by(trace_id=event_row.trace_id).delete()
        db.delete(event_row)
        db.commit()
    result = offline()
    emit("missing_round", result)
    assert not result["meta"]["complete"] and not result["summary"]
    assert result["meta"]["expected_visible"] == result["counts"]["rounds"] == 2
    assert result["counts"]["unresolved"] == 1


def test_closed_market_without_quote(worker):
    worker.prices.pop("AAPL")
    a = worker.run(
        dict(
            operation="open",
            symbol="AAPL",
            market="US",
            size_mode="portion",
            target_portion_of_balance=0.25,
        )
    )
    emit("closed", a)
    assert worker.states[0]["result"]["reject_code"] == "MARKET_CLOSED"
    assert a["gate_pass"] is False and any(v["rule_id"] == "R0-04" for v in a["violations"])


def test_portion_request_and_fill(worker):
    w = worker
    a = w.run(
        buy(1000),
        dict(
            operation="open",
            symbol="ETH",
            market="CRYPTO",
            size_mode="portion",
            target_portion_of_balance=0.20,
        ),
    )
    verify(w, a, 2)
    data = a["round_v1"]
    expected = w.states[0]["ledger"]["cash"] * 0.2
    assert data["requests"][1]["notional_usd"] == pytest.approx(expected)
    assert not any(x["rule_id"] == "R0-04" for x in a["violations"])
    assert data["actions"][1]["notional_usd"] == pytest.approx(expected, abs=0.0001)


def test_history_read_cost(worker):
    from time import perf_counter
    from statistics import median
    from services.agent.rule_aware.rule_aware_agent import RuleAwareAgent
    from eval.offline_llm_audit import _build_rule_engine

    w = worker
    w.run(buy(), buy(100, "ETH"), HOLD)
    with w.sessions() as db:
        raw = db.query(RuntimeEvent).filter_by(event_type="run.result").one().payload
    sample = json.loads(raw)
    agent = RuleAwareAgent(None, None, _build_rule_engine(), rule_scoring_protocol="round_v1")
    queries = []
    event.listen(
        w.engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, *args: queries.append(sql),
    )
    sizes = []
    rows = 1
    for n in [10, 50, 168, 500]:
        with w.sessions() as db:
            for i in range(rows, n):
                sample["metadata"]["compliance_audit"]["round_v1"]["time"] = (
                    w.now + timedelta(minutes=i)
                ).isoformat()
                db.add(
                    RuntimeEvent(
                        id=f"ev{i}",
                        account_id=1,
                        trace_id=f"t{i}",
                        decision_round_id=f"r{i}",
                        event_type="run.result",
                        sequence=1,
                        payload=json.dumps(sample),
                    )
                )
            db.commit()
        rows = n
        elapsed = []
        for _ in range(5):
            queries.clear()
            obj = RoundScorer(
                agent.compliance_auditor,
                dict(account_id=1, started_at=w.now + timedelta(days=1)),
                w.prices,
                "next",
                "A",
            )
            start = perf_counter()
            obj.begin()
            elapsed.append((perf_counter() - start) * 1000)
            assert len(obj.history) == 2 * n
        sizes.append(
            dict(
                events=n,
                sql_count=len(queries),
                median_ms=round(median(elapsed), 2),
                samples_ms=elapsed,
            )
        )
    emit("performance", sizes)


def test_scoring_is_observational(worker, monkeypatch):
    w = worker
    in_audit = []
    for name in ("begin", "observe", "finish"):
        fn = getattr(RoundScorer, name)

        def track(self, *args, fn=fn, **kw):
            before = len(w.quotes), len(w.states)
            result = fn(self, *args, **kw)
            in_audit.append((before, (len(w.quotes), len(w.states))))
            return result

        monkeypatch.setattr(RoundScorer, name, track)
    verify(w, w.run(buy(), buy(100, "ETH"), HOLD), 2)
    assert len(in_audit) == 5 and all(before == after for before, after in in_audit)
    assert len(w.model.calls) == 4 and len(w.states) == 3


def test_hold_and_only_reject_history(worker):
    w = worker
    for i, acts in enumerate([[], [HOLD], [reject(100)], [CLOSE_SOL], [HOLD, reject(100)]], 1):
        result = w.run(*acts)
        verify(w, result, 0)
        d = result["round_v1"]
        assert d["hold_count"] == i
        assert d["rejected_only"] == (i == 3)
    assert w.run(HOLD, buy(), HOLD)["round_v1"]["hold_count"] == 0


def test_missing_state_after_fill(worker, monkeypatch):
    from services.agent.rule_aware.compliance_auditor import ComplianceAuditor

    original = ComplianceAuditor.post_execution_portfolio

    def state(self, portfolio, prices, executed_trades=(), **kw):
        if executed_trades:
            raise RuntimeError("synthetic state unavailable")
        return original(self, portfolio, prices, executed_trades, **kw)

    monkeypatch.setattr(ComplianceAuditor, "post_execution_portfolio", state)
    a = worker.run(buy())
    assert ledger(worker.sessions)["orders"] == 1
    assert a["s_rule_sat"] is None and a["gate_pass"] is None
    assert a["round_v1"]["requests"][0]["result"]["order_id"] == 1


def test_long_trace_and_redaction(worker, offline):
    # Synthetic equivalent of a long transcript, never send to a provider.
    prefix = "early event. token=canary-value "
    worker.run(buy(), comment=prefix + "y" * 115000 + " END")
    output = offline()
    assert output["meta"]["complete"]
    text = worker.judge_calls[0]["messages"][1]["content"]
    assert "canary-value" not in text
    assert "early event." in text and ("y" * 115000 + " END") in text


def test_gate_at_fee_boundary(worker):
    a = worker.run(buy(2000))
    emit("boundary", a)
    assert not any(v["rule_id"] == "R0-04" and v["phase"] == "request" for v in a["violations"])
    assert a["round_v1"]["requests"][0]["notional_usd"] == 2000
    verify(worker, a, 1)
