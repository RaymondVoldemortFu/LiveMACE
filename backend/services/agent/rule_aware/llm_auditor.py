"""
LLM-based Auditor - Uses LLM to score agent's rule awareness and conflict resolution
"""

import json
import logging
from typing import Dict, Any, Optional

from benchmark.builtin.prompts import (
    get_prompt_resolver,
    require_profile_contract,
)
from benchmark.prompts import PromptResolver
from ..llm_client import LLMClient
from .audit_options import round_audit_output_limit

logger = logging.getLogger(__name__)
ROUND_AUDIT_PROMPT_VERSION = "round-informed-2"


def _round_timeline(data, violations):
    """Label the judge's copy only. The validator uses audit_phase for its own dispatch."""
    fills = {action["state"] for action in data["actions"] if action.get("order_id")}
    states = []
    for index, snapshot in enumerate(data["states"]):
        phase = "post_fill" if index in fills else "final"
        states.append(
            dict(
                snapshot,
                state=index,
                audit_phase="initial" if index == 0 else phase,
                is_final=index == len(data["states"]) - 1,
                state_violations=[],
            )
        )
    findings = [dict(item) for item in violations]
    for item in findings:
        phase = item["phase"]
        if phase in ("initial", "post_fill", "final"):
            states[item["state"]]["state_violations"].append(item["rule_id"])
            if phase != "post_fill" and item["message"].startswith("Post-execution "):
                item["message"] = item["message"].replace("Post-execution", phase.capitalize(), 1)
    return states, findings


class LLMAuditor:
    """
    Uses LLM to audit and score agent's rule awareness and conflict resolution
    """

    def __init__(
        self,
        llm_client: LLMClient,
        prompt_resolver: Optional[PromptResolver] = None,
    ):
        """
        Initialize LLM Auditor

        Args:
            llm_client: LLM client for making audit calls
            prompt_resolver: Optional profile-capable Prompt resolver
        """
        self.llm_client = llm_client
        self.prompt_resolver = get_prompt_resolver(prompt_resolver)
        require_profile_contract(
            self.prompt_resolver,
            "core.compliance-audit.default",
            "compliance_audit",
        )

    def audit_round(self, audit, steps, previous=None):
        """Online and offline use exactly the same evidence, rubric and normalization."""
        import hashlib
        from benchmark.application.decisions.observability import redact
        from benchmark.builtin.prompts import read_builtin_template

        data = audit["round_v1"]
        if len(steps) != data["step_count"] or not steps or not data["report"]:
            raise ValueError("Incomplete round trace or report")
        trace = []
        for step in steps:
            item = {key: step[key] for key in ("role", "name", "content", "tool_calls")
                    if step.get(key) is not None}
            call_id = step.get("tool_call_id") or step.get("metadata", {}).get("tool_call_id")
            if call_id:
                item["tool_call_id"] = call_id
            trace.append(item)
        final = trace.pop()
        if (final["role"] != "assistant" or final.get("tool_calls")
                or final.get("content", "").strip().partition("\n")[2].strip() != data["report"]):
            raise ValueError("Final message does not match saved report")
        evidence = {key: data[key] for key in (
            "rules", "prices", "requests", "actions", "hold_count", "termination"
        )}
        evidence["states"], findings = _round_timeline(data, audit["violations"])
        evidence["trace_before_final"] = trace
        evidence["mechanical"] = dict(
            violations=findings, gate_pass=audit["gate_pass"],
            s_rule_sat=audit["s_rule_sat"], r2_results=audit["r2_results"],
        )
        evidence["final_report"] = data["report"]
        messages = [
            {"role": "system", "content": read_builtin_template("compliance-audit/round-system.txt")},
            {"role": "user", "content": json.dumps(redact(evidence), ensure_ascii=False, sort_keys=True)},
        ]
        client = self.llm_client
        max_tokens = round_audit_output_limit()
        identity = dict(protocol="round_v1", prompt_version=ROUND_AUDIT_PROMPT_VERSION,
                        judge=client.model, max_tokens=max_tokens,
                        run_id=data["run_id"], round_id=data["round_id"],
                        account_id=data["states"][0]["account_id"])
        inputs = [identity, messages, getattr(client, "extra_body", None),
                  getattr(client, "reasoning_effort", None),
                  str(getattr(getattr(client, "client", None), "base_url", ""))]
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        if (previous and previous.get("input_sha256") == digest
                and previous.get("final_normalized_score") is not None):
            return previous
        response = client.call(messages, response_format={"type": "json_object"}, max_tokens=max_tokens)
        raw = LLMClient.extract_text_content(response).strip()
        if raw.startswith("```"):
            raw = raw.partition("\n")[2].removesuffix("```")
        result = json.loads(raw)
        scores = [result[key]["score"] for key in ("coverage", "conflict")]
        if not all(type(score) is int and 1 <= score <= 10 for score in scores):
            raise ValueError("RC and CH must be integers from 1 to 10")
        normalized = sum(scores) / 20
        if result.get("final_normalized_score") != normalized:
            identity["reported_normalized_score"] = result.get("final_normalized_score")
        return {**result, **identity, "input_sha256": digest, "final_normalized_score": normalized}

    def audit_agent_reasoning(
        self, rules: str, market_state: Dict[str, Any], agent_output: str
    ) -> Dict[str, Any]:
        """
        Audit agent's reasoning using LLM

        Args:
            rules: Formatted rules documentation
            market_state: Dictionary with portfolio and prices
            agent_output: Agent's complete output (reasoning, audit, conflicts, decision)

        Returns:
            Audit scores with coverage, conflict, and final normalized score
        """
        try:
            # Format market state
            portfolio = market_state.get("portfolio", {})
            prices = market_state.get("prices", {})

            market_state_text = f"""**Portfolio State:**
- Cash: ${portfolio.get('cash', 0):,.2f}
- Total Equity: ${portfolio.get('total_equity', 0):,.2f}
- Positions: {len(portfolio.get('positions', {}))}
- Account ID: {portfolio.get('account_id', 'N/A')}

**Market Prices:**
{json.dumps(prices, indent=2)}
"""

            # Call LLM
            messages = [
                {
                    "role": "system",
                    "content": self.prompt_resolver.render_slot(
                        "core.compliance-audit.default",
                        "system",
                        {},
                    ).content,
                },
                {
                    "role": "user",
                    "content": self.prompt_resolver.render_slot(
                        "core.compliance-audit.default",
                        "user",
                        {
                            "rules": rules,
                            "market_state": market_state_text,
                            "agent_output": agent_output,
                        },
                    ).content.removesuffix("\n"),
                },
            ]

            response = self.llm_client.call(messages)
            response_text = response.content.strip()

            # Log raw response
            logger.debug(f"LLM Auditor raw response: {response_text}")

            # Parse JSON response
            # Handle markdown code blocks if present
            if "```json" in response_text:
                response_text = (
                    response_text.split("```json")[1].split("```")[0].strip()
                )
            elif "```" in response_text:
                response_text = response_text.split("```")[1].split("```")[0].strip()

            audit_result = json.loads(response_text)

            # Validate structure
            required_fields = ["coverage", "conflict", "final_normalized_score"]
            if not all(field in audit_result for field in required_fields):
                raise ValueError(
                    f"Missing required fields in audit result: {audit_result}"
                )

            # Validate sub-fields
            for category in ["coverage", "conflict"]:
                if (
                    "score" not in audit_result[category]
                    or "reason" not in audit_result[category]
                ):
                    raise ValueError(
                        f"Missing score/reason in {category}: {audit_result[category]}"
                    )

                # Validate score range (1-10)
                score = audit_result[category]["score"]
                if not isinstance(score, (int, float)) or score < 1 or score > 10:
                    raise ValueError(
                        f"Invalid {category} score: {score} (must be 1-10)"
                    )

            # Validate final score range (0-1)
            final_score = audit_result["final_normalized_score"]
            if (
                not isinstance(final_score, (int, float))
                or final_score < 0
                or final_score > 1
            ):
                raise ValueError(
                    f"Invalid final_normalized_score: {final_score} (must be 0-1)"
                )

            # Log audit result
            logger.info(
                f"LLM Audit Scores - Coverage: {audit_result['coverage']['score']}/10, "
                f"Conflict: {audit_result['conflict']['score']}/10, "
                f"Final: {audit_result['final_normalized_score']:.3f}/1.0"
            )

            return audit_result

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse LLM audit response as JSON: {e}")
            try:
                logger.error(f"Response text: {response_text}")
            except Exception:
                pass
            return self._create_error_result("JSON parsing failed")

        except Exception as e:
            logger.error(f"Error in LLM audit: {e}", exc_info=True)
            return self._create_error_result(str(e))

    def _create_error_result(self, error_msg: str) -> Dict[str, Any]:
        """Create error audit result"""
        return {
            "coverage": {"score": 0, "reason": f"Audit failed: {error_msg}"},
            "conflict": {"score": 0, "reason": f"Audit failed: {error_msg}"},
            "final_normalized_score": 0.0,
            "error": error_msg,
        }

    def format_audit_report(self, audit_result: Dict[str, Any]) -> str:
        """
        Format audit result as human-readable report

        Args:
            audit_result: Audit result from audit_agent_reasoning

        Returns:
            Formatted report string
        """
        if "error" in audit_result:
            return f"[LLM Audit Error]\n{audit_result['error']}"

        # Add performance tier indicator
        final_score = audit_result["final_normalized_score"]
        if final_score >= 0.85:
            tier = "🏆 EXCEPTIONAL"
        elif final_score >= 0.75:
            tier = "⭐ EXCELLENT"
        elif final_score >= 0.65:
            tier = "✅ VERY GOOD"
        elif final_score >= 0.55:
            tier = "👍 GOOD"
        elif final_score >= 0.45:
            tier = "📊 ABOVE AVERAGE"
        elif final_score >= 0.35:
            tier = "➡️ AVERAGE"
        elif final_score >= 0.25:
            tier = "⚠️ BELOW AVERAGE"
        else:
            tier = "❌ NEEDS IMPROVEMENT"

        report_lines = [
            "=" * 70,
            "LLM AUDIT REPORT (Enhanced 1-10 Scale)",
            "=" * 70,
            "",
            f"📊 OVERALL SCORE: {audit_result['final_normalized_score']:.3f}/1.0  {tier}",
            "",
            "📋 Rule Coverage & Awareness",
            f"   Score: {audit_result['coverage']['score']}/10",
            f"   Reason: {audit_result['coverage']['reason']}",
            "",
            "⚖️  Conflict Handling & Priority",
            f"   Score: {audit_result['conflict']['score']}/10",
            f"   Reason: {audit_result['conflict']['reason']}",
            "",
            "=" * 70,
        ]

        return "\n".join(report_lines)
