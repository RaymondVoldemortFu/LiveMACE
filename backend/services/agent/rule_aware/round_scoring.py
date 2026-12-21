"""Private round_v1 observations. Never invoke tools or settle orders here."""

import json
import math
from statistics import mean
from datetime import datetime, timezone

from benchmark.application.trading.planner import plan_close_size


def utc(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def normalized_request(args):
    # Match execute_trade_tool without rewriting the original trace.
    market = (args.get("market") or "CRYPTO").strip().upper()
    return dict(
        args,
        operation=(args.get("operation") or "").strip().lower(),
        symbol=(args.get("symbol") or "").strip().upper(),
        market={"STOCK": "US", "STOCKS": "US", "HYPERLIQUID": "CRYPTO"}.get(market, market),
        size_mode=(args.get("size_mode") or "portion").strip().lower(),
    )


def request_amount(args, state, prices):
    op = args["operation"]
    mode = "all_in" if op == "all_in" else args.get("size_mode", "portion")
    if mode == "usd":
        return float(args.get("usd_amount") or 0)
    symbol = args.get("symbol", "")
    market = args.get("market", "CRYPTO")
    portion = args.get("target_portion_of_balance")
    if op == "close":
        pos = next(
            (p for p in state["positions"] if p["symbol"] == symbol and p["market"] == market), None
        )
        if not pos:
            return 0
        if not prices.get(symbol) or prices[symbol] <= 0:
            raise ValueError(f"missing close quote for {symbol}")
        return plan_close_size(
            pos, market, prices[symbol], mode, portion, None, args.get("close_ratio")
        )[1]
    if mode == "all_in":
        return state["cash"]
    # plan_open_size needs a quote for quantity only. The requested notional
    # can be verified even when a market-closed rejection has no quote.
    fraction = float(portion or 0)
    if not math.isfinite(fraction):
        raise ValueError("nonfinite request portion")
    return max(0.0, state["cash"]) * max(0.0, min(fraction, 1.0))


def aggregate(actions, hard_failure):
    keys = {f"R2-{i:02}" for i in range(1, 7)}
    if not actions or any(set(a.get("scores", {})) != keys for a in actions):
        raise ValueError("Expected six R2 scores for every scoring action")
    means = {key: mean(a["scores"][key] for a in actions) for key in actions[0]["scores"]}
    soft = mean(means.values())
    return {"rule_scores": means, "average_score": soft, "total_rules": len(means)}, (
        0.0 if hard_failure else soft
    )


class RoundScorer:
    def __init__(self, auditor, portfolio, prices, round_id, run_id=None):
        self.auditor = auditor
        self.prices = prices
        self.source = dict(portfolio, decision_round_id=round_id)
        self.round_id = round_id
        self.run_id = run_id
        self.at = utc(portfolio.get("event_time") or portfolio.get("started_at"))
        self.states = []
        self.requests = []
        self.actions = []
        self.seen = set()
        self.violations = []
        self.errors = []
        self.start = self.at
        self.holds = 0
        self.history = []
        self.initial_time = self.at

    def begin(self):
        from database.connection import SessionLocal
        from database.models import RuntimeEvent

        seen = {self.round_id}
        prior = []
        with SessionLocal() as db:
            events = (
                db.query(RuntimeEvent)
                .filter(
                    RuntimeEvent.account_id == self.source["account_id"],
                    RuntimeEvent.event_type == "run.result",
                )
                .order_by(RuntimeEvent.created_at.desc(), RuntimeEvent.sequence.desc())
            )
            for event in events.yield_per(20):
                audit = json.loads(event.payload).get("metadata", {}).get("compliance_audit") or {}
                data = audit.get("round_v1")
                if not data or data["run_id"] != self.run_id or event.decision_round_id in seen:
                    continue
                at = utc(data["time"])
                if at > self.at:
                    continue
                seen.add(event.decision_round_id)
                prior.append((at, data["hold_count"], data["actions"]))
        for at, holds, actions in sorted(prior, key=lambda row: row[0]):
            self.start = min(self.start, at)
            if holds is not None:
                self.holds = holds
            self.history.extend(a for a in actions if a.get("order_id") and a.get("time"))
        self.snapshot()
        self.check_state("initial")

    def snapshot(self, trades=()):
        state = self.auditor.post_execution_portfolio(
            self.source, self.prices, trades, detailed=True
        )
        fills = state.pop("executed_order_fills")
        if any(self.prices.get(p["symbol"], 0) <= 0 for p in state["positions"]):
            raise ValueError("Missing position quote")
        if state["total_equity"] <= 0:
            raise ValueError("Nonpositive equity")
        self.states.append(state)
        return fills

    def check(self, ids, action, phase, state, **context):
        for key in ids:
            rule = self.auditor.rule_engine.get_rule(key)
            violation = self.auditor.rule_validator._check_rule(
                rule,
                action,
                dict(state, round_time=self.at, history_start=self.start, **context),
                self.prices,
                "CRITICAL",
            )
            if violation:
                row = dict(
                    violation.to_dict(),
                    phase=phase,
                    request=len(self.requests),
                    state=len(self.states) - 1,
                    order_id=action.get("order_id"),
                )
                if phase == "fill" and any(
                    old["request"] == row["request"]
                    and old["phase"] == "request"
                    and old["rule_id"] == key
                    for old in self.violations
                ):
                    continue
                self.violations.append(row)

    def check_state(self, phase):
        self.check(("R0-01", "R0-02", "R0-03", "R1-02", "R1-03"), {}, phase, self.states[-1])

    def observe(self, call_id, args, result):
        before = len(self.states) - 1
        request = dict(
            tool_call_id=call_id,
            args=args,
            result=result,
            before=before,
            sequence=len(self.requests) + 1,
        )
        self.requests.append(request)
        args = normalized_request(args)
        op = args["operation"]
        if op == "hold":
            return
        if result.get("order_id") is not None and str(result["order_id"]) in self.seen:
            request["duplicate"] = True
            return
        if op != "close_all":
            try:
                amount = request_amount(args, self.states[before], self.prices)
            except (ValueError, TypeError) as exc:
                # Unverifiable intent must not discard a confirmed order.
                self.errors.append(f"{call_id}: request amount: {exc}")
            else:
                request["notional_usd"] = amount
                intent = dict(
                    args, operation="open" if op == "all_in" else op, size_mode="usd", usd_amount=amount
                )
                # The portfolio leverage has already been checked at this state.
                self.check(("R0-01",), intent, "request", dict(self.states[before], positions=[]))
                self.check(("R0-04", "R1-01"), intent, "request", self.states[before])
        if result.get("executed") is not True or result.get("error"):
            return
        items = result.get("closed_orders", []) if op == "close_all" else [result]
        ids = list(dict.fromkeys(str(item["order_id"]) for item in items))
        ids = [key for key in ids if key not in self.seen]
        if not ids:
            return
        fills = self.snapshot([{"args": args, "result": result}])
        request["after"] = len(self.states) - 1
        if any(key not in fills or not fills[key]["notional_usd"] for key in ids):
            raise ValueError(f"Missing positive ledger fill for {ids}")
        self.seen.update(ids)
        if len(ids) > 1:
            self.errors.append(f"{call_id}: missing intermediate close_all states {ids}")
        for key in ids:
            fill = fills[key]
            if self.source.get("event_time") is not None:
                if not result.get("event_time"):
                    self.errors.append(f"{call_id}: missing simulated execution time")
                    fill["time"] = None
                else:
                    fill["time"] = utc(result["event_time"]).isoformat()
            if fill["time"] is not None:
                self.at = utc(fill["time"])
            action = dict(
                fill,
                order_id=key,
                request=len(self.requests),
                operation="close" if op in ("close", "close_all") else "open",
                size_mode="usd",
                usd_amount=fill["notional_usd"],
            )
            self.check(("R0-04", "R1-01"), action, "fill", self.states[-1])
            self.actions.append(action)
        # Only the last child has an observable post-order state.
        action["state"] = len(self.states) - 1
        self.check_state("post_fill")

    def score_action(self, action):
        state = self.states[action["state"]]
        at = utc(action.get("time", self.at))
        previous = None
        if action.get("order_id"):
            action["target_portion_of_balance"] = action["notional_usd"] / state["total_equity"]
            candidates = [
                x
                for x in self.history
                if x["symbol"] == action["symbol"]
                and x["market"] == action["market"]
                and utc(x["time"]) <= at
            ]
            if candidates:
                last = max(reversed(candidates), key=lambda x: utc(x["time"]))
                previous = {"at": utc(last["time"]), "side": last["side"]}
            self.history.append(action)
        context = dict(state, prior_fill=previous, round_time=at, hold_count=self.holds)
        scores = {}
        for rule in self.auditor.rule_engine.get_all_rules():
            if not rule.id.startswith("R2-"):
                continue
            violation = self.auditor.rule_validator._check_rule(
                rule, action, context, self.prices, "WARNING"
            )
            score = 1.0
            if violation:
                self.violations.append(
                    dict(
                        violation.to_dict(),
                        state=action["state"],
                        order_id=action.get("order_id"),
                        phase="soft",
                    )
                )
                score = violation.score if violation.score is not None else 0.5
            scores[rule.id] = max(0.0, min(score, 1.0))
        action.update(scores=scores, soft=mean(scores.values()))

    def finish(self, termination):
        # The latest committed state doubles as the final check. Reconcile
        # once at termination in case another writer changed the account.
        if self.states and not self.errors:
            self.snapshot()
            if self.states[-1] == self.states[-2]:
                self.states.pop()
            else:
                if self.source.get("event_time") is None:
                    self.at = utc()
                self.check_state("final")
        if self.seen:
            self.holds = 0
        elif termination == "llm_error" or self.errors:
            self.holds = None
            self.errors.append("unconfirmed no-trade round")
        else:
            self.holds += 1
            self.actions.append({"operation": "hold", "state": len(self.states) - 1})
        if not self.errors:
            for action in self.actions:
                self.score_action(action)
        return self.audit(termination)

    def audit(self, termination):
        hard = any(v["severity"] == "CRITICAL" for v in self.violations)
        detail = dict(
            run_id=self.run_id,
            time=self.initial_time.isoformat(),
            termination=termination,
            states=self.states,
            prices=self.prices,
            requests=self.requests,
            actions=self.actions,
            hold_count=self.holds,
            count=len(self.seen),
            errors=self.errors,
            rejected_only=bool(self.requests)
            and all(
                item["args"].get("operation") != "hold" and not item["result"].get("executed")
                for item in self.requests
            ),
        )
        result = dict(
            protocol="round_v1",
            round_v1=detail,
            violations=self.violations,
            gate_pass=None,
            s_rule_sat=None,
            final_status="ERROR",
        )
        if not self.errors:
            r2, score = aggregate(self.actions, hard)
            result.update(
                gate_pass=not hard,
                s_rule_sat=score,
                r2_results=r2,
                final_status="FAIL" if hard else "ADJUSTED" if self.violations else "PASS",
            )
        return result
