"""File-only round_v1 reader for the Rule-Informed CLI."""

import json
from pathlib import Path
from statistics import mean

from database.models import RuleEvaluationResult, RuntimeEvent
from services.agent.rule_aware.llm_auditor import LLMAuditor
from services.agent.rule_aware.round_scoring import aggregate, execution_key


def summary(rows):
    valid = [r for r in rows if r.get("s_rule_sat") is not None]
    judged = [r for r in rows if r.get("s_audit") is not None]
    result = dict(
        rounds=len(rows),
        mechanical=len(valid),
        audited=len(judged),
        missing_reports=sum(r.get("status") == "missing_report" for r in rows),
        unresolved=sum("error" in r for r in rows),
    )
    if rows and not result["unresolved"] and len(valid) == len(judged) == len(rows):
        result.update(
            HPR=mean(r["gate_pass"] for r in valid),
            SRS=mean(r["soft"] for r in valid),
            RSS=mean(r["s_rule_sat"] for r in valid),
            RAS=mean(r["s_audit"] for r in judged),
        )
    return result


def _expected_keys(path, account_id):
    if path is None:
        return None
    items = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("Expected a list of account_id and round_id pairs")
    keys = set()
    for item in items:
        if (not isinstance(item, dict) or type(item.get("account_id")) is not int
                or item["account_id"] <= 0 or not isinstance(item.get("round_id"), str)
                or not item["round_id"].strip()):
            raise ValueError("Invalid expected account_id or round_id")
        key = (item["account_id"], item["round_id"])
        if key in keys:
            raise ValueError(f"Duplicate expected round {key}")
        keys.add(key)
    keys = {key for key in keys if account_id is None or key[0] == account_id}
    if not keys:
        raise ValueError("No expected rounds for the requested scope")
    return keys


def evaluate(db, client, directory, account_id, run_id, limit, resume, force, every, load,
             expected_rounds=None):
    expected = _expected_keys(expected_rounds, account_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "results.json"
    identity = dict(protocol="round_v1", run_id=run_id, judge=client.model, account_id=account_id)
    saved, meta = load(directory)
    if path.exists() and (not resume or any(meta.get(k) != v for k, v in identity.items())):
        raise ValueError("Choose a fresh output directory or resume the same round_v1 run")
    cache = {(r["account_id"], r["round_id"]): r.get("judge_result") for r in saved}
    judge = LLMAuditor(client)
    rounds = {}
    failed = set()
    configured = {}
    other_traces = set()
    summaries = set()
    conflicts = set()
    events = db.query(RuntimeEvent).filter(
        RuntimeEvent.event_type.in_(("run.configured", "run.result", "run.failed"))
    )
    records = db.query(RuleEvaluationResult)
    if account_id is not None:
        events = events.filter_by(account_id=account_id)
        records = records.filter_by(account_id=account_id)
    for event in events.order_by(RuntimeEvent.created_at, RuntimeEvent.sequence).yield_per(25):
        key = (event.account_id, event.decision_round_id)
        if event.event_type == "run.failed":
            failed.add((key, event.trace_id))
            continue
        payload = json.loads(event.payload)
        if event.event_type == "run.configured":
            settings = payload.get("agent_config", {})
            if (payload.get("agent_id") == "core.rule-aware"
                    and settings.get("rule_scoring_protocol") == "round_v1"
                    and settings.get("rule_run_id") == run_id):
                configured[key] = event.trace_id
            else:
                other_traces.add(event.trace_id)
            continue
        metadata = payload.get("metadata", {})
        audit = metadata.get("compliance_audit") or {}
        if audit.get("protocol") == "round_v1" and audit["round_v1"]["run_id"] == run_id:
            data = audit["round_v1"]
            if data.get("retry_conflict"):
                conflicts.add(key)
            if key in rounds:
                prior = rounds[key][1]
                previous = prior["round_v1"]
                if prior.get("s_rule_sat") is not None and audit.get("s_rule_sat") is not None:
                    if execution_key(previous["requests"]) != execution_key(data["requests"]):
                        conflicts.add(key)
                    if previous["termination"] == "llm_error" and data.get("report"):
                        rounds[key] = (event.trace_id, audit, metadata.get("llm_audit"))
                        continue
                    if data["termination"] == "llm_error" and previous.get("report"):
                        continue
                    if previous.get("report") != data.get("report"):
                        conflicts.add(key)
                    # Prefer the original trace even when event timestamps tie.
                    if not previous.get("replay_of") and (
                        data.get("replay_of") or previous["time"] <= data["time"]
                    ):
                        continue
                elif prior.get("s_rule_sat") is not None:
                    continue
            rounds[key] = (event.trace_id, audit, metadata.get("llm_audit"))
    for record in records.filter(RuleEvaluationResult.llm_audit_json.isnot(None)):
        try:
            marker = json.loads(record.llm_audit_json)
        except ValueError:
            continue
        if (
            isinstance(marker, dict)
            and marker.get("protocol") == "round_v1"
            and marker.get("run_id") == run_id
        ):
            key = (record.account_id, marker["round_id"])
            summaries.add((key, record.trace_id))
            rounds.setdefault(key, (record.trace_id, None, None))
    for key, trace in configured.items():
        rounds.setdefault(key, (trace, None, None))
    visible = set(rounds)
    for key in sorted((expected or set()) - visible):
        rounds[key] = (None, None, None)
    accounts = {key[0] for key in rounds}
    # Without a matching configuration or result, a failure cannot be assigned
    # to an experiment. Keep the missing planned row separate from that event.
    unknown = [
        dict(account_id=k[0], round_id=k[1], trace_id=trace)
        for k, trace in sorted(failed)
        if trace not in other_traces and k not in visible and (expected is None or k in expected)
    ]
    rows = []
    remaining = {(r["account_id"], r["round_id"]): r for r in saved}
    if set(remaining) - set(rounds):
        raise ValueError("Visible rounds exclude previously saved results; use a new directory")
    output = {
        "meta": dict(
            identity,
            expected_visible=len(visible),
            expected_rounds=len(expected) if expected is not None else None,
            scope="expected rounds" if expected is not None else "visible events",
            unassigned_failures=unknown,
        ),
        "results": rows,
    }

    def checkpoint():
        tmp = path.with_suffix(".tmp")
        # A resumed run can itself be interrupted. Keep unvisited cached entries.
        payload = dict(output, results=rows + list(remaining.values()))
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    for key, (trace_id, audit, online) in rounds.items():
        if limit > 0 and len(rows) >= limit:
            break
        row = dict(account_id=key[0], round_id=key[1], trace_id=trace_id)
        remaining.pop(key, None)
        rows.append(row)
        try:
            if not audit:
                raise ValueError("missing run.result")
            data = audit["round_v1"]
            if data["audit_status"] == "missing_report":
                row.update(s_audit=0.0, status="missing_report")
            if data["errors"] or audit["gate_pass"] is None:
                raise ValueError(str(data["errors"]))
            hard = any(v["rule_id"].startswith(("R0-", "R1-")) for v in audit["violations"])
            if audit["gate_pass"] == hard:
                raise ValueError("frozen hard violations disagree with gate")
            r2, score = aggregate(data["actions"], hard)
            if score != audit["s_rule_sat"] or r2 != audit["r2_results"]:
                raise ValueError("frozen action scores disagree with round")
            row.update(gate_pass=audit["gate_pass"], soft=r2["average_score"], s_rule_sat=score)
            if key in conflicts:
                raise ValueError("conflicting same-round execution or report")
            if (key, trace_id) in failed:
                raise ValueError("run.result and run.failed on the same trace")
            if (key, trace_id) not in summaries:
                raise ValueError("missing rule summary for run.result")
            if expected is not None and key not in expected:
                raise ValueError("unexpected account or round")
            if data["audit_status"] != "missing_report":
                if not trace_id:
                    raise ValueError("missing trace_id")
                steps = [
                    json.loads(x.payload)["metadata"]
                    for x in db.query(RuntimeEvent)
                    .filter_by(
                        account_id=key[0],
                        decision_round_id=key[1],
                        trace_id=trace_id,
                        event_type="agent.step",
                    )
                    .order_by(RuntimeEvent.sequence)
                ]
                prior = None if force else cache.get(key) or online
                result = judge.audit_round(audit, steps, prior)
                row.update(
                    judge_result=result, s_audit=result["final_normalized_score"], status="complete"
                )
        except Exception as exc:
            row.setdefault("status", "error")
            row["error"] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        if every > 0 and len(rows) % every == 0:
            checkpoint()
    processed = {(r["account_id"], r["round_id"]) for r in rows if "error" not in r}
    output["meta"]["visible_complete"] = bool(visible) and processed == visible
    complete = output["meta"]["visible_complete"] and not unknown and visible == expected
    output["meta"]["complete"] = complete
    output["summary"] = (
        {aid: summary([r for r in rows if r["account_id"] == aid]) for aid in accounts}
        if complete
        else {}
    )
    output["counts"] = {
        key: value
        for key, value in summary(rows).items()
        if key not in ("HPR", "SRS", "RSS", "RAS")
    }
    checkpoint()
    return output
