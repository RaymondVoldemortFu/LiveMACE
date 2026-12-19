"""Private round_v1 observations. Never invoke tools or settle orders here."""
from datetime import datetime, timezone

from benchmark.application.trading.planner import plan_close_size, plan_open_size


def utc(value=None):
    if value is None:
        value = datetime.now(timezone.utc)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def request_amount(args, state, prices):
    op = args["operation"]
    mode = "all_in" if op == "all_in" else args.get("size_mode", "portion")
    if mode == "usd":
        return float(args.get("usd_amount") or 0)
    symbol = args.get("symbol", "")
    market = args.get("market", "CRYPTO")
    portion = args.get("target_portion_of_balance")
    if op == "close":
        pos = next((p for p in state["positions"]
                    if p["symbol"] == symbol and p["market"] == market), None)
        if not pos:
            return 0
        return plan_close_size(pos, market, prices[symbol], mode, portion, None,
                               args.get("close_ratio"))[1]
    if mode == "all_in":
        return state["cash"]
    if not portion:
        return 0
    return plan_open_size({"current_cash": state["cash"]}, prices[symbol], market,
                          mode, portion, None)[1]


class RoundScorer:
    def __init__(self, auditor, portfolio, prices, round_id, run_id=None):
        self.auditor = auditor
        self.prices = prices
        self.source = dict(portfolio, decision_round_id=round_id)
        self.round_id = round_id
        self.run_id = run_id
        self.at = utc(portfolio.get("event_time"))
        self.states = []
        self.requests = []
        self.actions = []
        self.seen = set()
        self.violations = []
        self.errors = []
        self.start = self.at

    def snapshot(self, trades=()):
        state = self.auditor.post_execution_portfolio(
            self.source, self.prices, trades, detailed=True
        )
        fills = state.pop("executed_order_fills")
        if state["total_equity"] <= 0:
            raise ValueError("Nonpositive equity")
        self.states.append(state)
        return fills

    def check(self, ids, action, phase, state, **context):
        for key in ids:
            rule = self.auditor.rule_engine.get_rule(key)
            violation = self.auditor.rule_validator._check_rule(
                rule, action, dict(state, round_time=self.at, history_start=self.start,
                                   **context), self.prices, "CRITICAL"
            )
            if violation:
                row = dict(violation.to_dict(), phase=phase, request=len(self.requests),
                           state=len(self.states)-1, order_id=action.get("order_id"))
                if phase == "fill" and any(
                    old["request"] == row["request"] and old["phase"] == "request"
                    and old["rule_id"] == key for old in self.violations
                ):
                    continue
                self.violations.append(row)

    def check_state(self, phase):
        self.check(("R0-01", "R0-02", "R0-03", "R1-02", "R1-03"),
                   {}, phase, self.states[-1])

    def observe(self, call_id, args, result):
        before = len(self.states)-1
        request = dict(tool_call_id=call_id, args=args, result=result, before=before)
        self.requests.append(request)
        op = args.get("operation", "").lower()
        if op == "hold":
            return
        if op != "close_all":
            amount = request_amount(args, self.states[before], self.prices)
            request["notional_usd"] = amount
            intent = dict(args, operation="open" if op == "all_in" else op,
                          size_mode="usd", usd_amount=amount)
            self.check(("R0-01", "R0-04", "R1-01"), intent, "request", self.states[before])
        if result.get("executed") is not True or result.get("error"):
            return
        items = result.get("closed_orders", []) if op == "close_all" else [result]
        ids = list(dict.fromkeys(str(item["order_id"]) for item in items))
        ids = [key for key in ids if key not in self.seen]
        if not ids:
            return
        fills = self.snapshot([{"args": args, "result": result}])
        request["after"] = len(self.states)-1
        self.seen.update(ids)
        if len(ids) > 1:
            self.errors.append(f"{call_id}: missing intermediate close_all states {ids}")
        for key in ids:
            fill = fills[key]
            self.at = utc(fill["time"])
            action = dict(fill, order_id=key, request=len(self.requests),
                          operation="close" if op in ("close", "close_all") else "open",
                          size_mode="usd", usd_amount=fill["notional_usd"])
            self.check(("R0-04", "R1-01"), action, "fill", self.states[-1])
            self.actions.append(action)
        # Only the last child has an observable post-order state.
        action["state"] = len(self.states)-1
        self.check_state("post_fill")
