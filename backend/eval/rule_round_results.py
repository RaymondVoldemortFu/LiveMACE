"""File-only round_v1 reader for the Rule-Informed CLI."""

import json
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


def evaluate(db, client, directory, account_id, run_id, limit, resume, force, every, load):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "results.json"
    identity = dict(protocol="round_v1", run_id=run_id, judge=client.model, account_id=account_id)
    saved, meta = load(directory)
    if path.exists() and (not resume or any(meta.get(k) != v for k, v in identity.items())):
        raise ValueError("Choose a fresh output directory or resume the same round_v1 run")
    cache = {(r["account_id"], r["round_id"]): r.get("judge_result") for r in saved}
    judge = LLMAuditor(client)
    rounds = {}
    failed = {}
    conflicts = set()
    events = db.query(RuntimeEvent).filter(
        RuntimeEvent.event_type.in_(("run.result", "run.failed"))
    )
    records = db.query(RuleEvaluationResult)
    if account_id is not None:
        events = events.filter_by(account_id=account_id)
        records = records.filter_by(account_id=account_id)
    for event in events.order_by(RuntimeEvent.created_at, RuntimeEvent.sequence).yield_per(25):
        key = (event.account_id, event.decision_round_id)
        if event.event_type == "run.failed":
            failed[key] = event.trace_id
            continue
        metadata = json.loads(event.payload).get("metadata", {})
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
            rounds.setdefault(
                (record.account_id, marker["round_id"]), (record.trace_id, None, None)
            )
    accounts = {key[0] for key in rounds}
    if account_id is not None:
        accounts.add(account_id)
    # Failed events have no protocol/run ID. Report them separately, never assign a score.
    unknown = [
        dict(account_id=k[0], round_id=k[1], trace_id=v)
        for k, v in failed.items()
        if k[0] in accounts and k not in rounds
    ]
    rows = []
    remaining = {(r["account_id"], r["round_id"]): r for r in saved}
    if set(remaining) - set(rounds):
        raise ValueError("Visible rounds exclude previously saved results; use a new directory")
    output = {
        "meta": dict(
            identity,
            expected_visible=len(rounds),
            scope="visible events",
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
    complete = (
        bool(rows)
        and not unknown
        and len(rows) == len(rounds)
        and all("error" not in row for row in rows)
    )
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
