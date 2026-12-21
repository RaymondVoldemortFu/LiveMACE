"""Provider options shared by the online round judge and offline audit CLI."""

import json
import os
from typing import Any, Dict, Optional

from ..request_scope import current_request_scope


def round_audit_output_limit() -> int:
    """Match the worker default and account for its cap before checking the audit cache."""
    limit = int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "1024"))
    scope = current_request_scope()
    return min(limit, scope.max_output_tokens) if scope is not None else limit


def _parse_optional_bool(value: Optional[str]) -> Optional[bool]:
    """Parse common env-style boolean values; return None for unset/unknown."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return None


_OPENAI_REASONING_EFFORT_VALUES = {
    "auto",
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
}


def _normalize_reasoning_effort(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip().lower().replace("-", "_")
    if not normalized:
        return None
    if normalized not in _OPENAI_REASONING_EFFORT_VALUES:
        allowed = ", ".join(sorted(_OPENAI_REASONING_EFFORT_VALUES))
        raise ValueError(f"Invalid reasoning effort '{value}'. Expected one of: {allowed}")
    return normalized


def _is_openai_reasoning_model(model: Optional[str]) -> bool:
    model_lower = (model or "").strip().lower()
    return model_lower.startswith(("gpt-5", "o1", "o3", "o4"))


def _resolve_thinking_param_style() -> str:
    return (
        os.getenv("AUDIT_THINKING_PARAM_STYLE")
        or os.getenv("EVAL_LLM_THINKING_PARAM_STYLE")
        or ""
    ).strip().lower().replace("-", "_")


def _should_disable_thinking(disable_thinking: bool) -> bool:
    env_disable = _parse_optional_bool(os.getenv("AUDIT_DISABLE_THINKING"))
    env_enable = _parse_optional_bool(
        os.getenv("AUDIT_ENABLE_THINKING") or os.getenv("EVAL_LLM_ENABLE_THINKING")
    )
    return disable_thinking or env_disable is True or env_enable is False


def _resolve_audit_reasoning_effort(
    *,
    model: Optional[str],
    reasoning_effort: Optional[str] = None,
    disable_thinking: bool = False,
) -> Optional[str]:
    """
    Resolve OpenAI-native reasoning_effort for Chat Completions.

    For GPT-5/o-series models, --disable-thinking means reasoning_effort=none.
    Non-OpenAI thinking toggles remain in extra_body via _build_audit_extra_body.
    """
    explicit = _normalize_reasoning_effort(
        reasoning_effort
        or os.getenv("AUDIT_REASONING_EFFORT")
        or os.getenv("EVAL_LLM_REASONING_EFFORT")
    )
    if explicit:
        return explicit

    style = _resolve_thinking_param_style()
    if _should_disable_thinking(disable_thinking) and (
        style in {"openai", "reasoning", "reasoning_effort"}
        or (not style and _is_openai_reasoning_model(model))
    ):
        return "none"

    return None


def _build_audit_extra_body(
    *,
    model: Optional[str] = None,
    extra_body_json: Optional[str] = None,
    disable_thinking: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Build provider-specific OpenAI-compatible request body extensions.

    Provider-specific thinking toggles are not standardized across OpenAI-compatible
    gateways. This helper supports the local cases we use:
    - Qwen3/Qwen3.5 / DashScope-style:
      extra_body={"enable_thinking": false}
    - vLLM-style Qwen gateways:
      extra_body={"chat_template_kwargs": {"enable_thinking": false}}
    - DeepSeek V4 OpenAI-compatible API:
      extra_body={"thinking": {"type": "disabled"}}
    """
    raw_extra_body = (
        extra_body_json
        or os.getenv("AUDIT_EXTRA_BODY_JSON")
        or os.getenv("EVAL_LLM_EXTRA_BODY_JSON")
    )
    extra_body: Dict[str, Any] = {}
    if raw_extra_body:
        try:
            parsed = json.loads(raw_extra_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid extra body JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--extra-body-json / AUDIT_EXTRA_BODY_JSON must be a JSON object")
        extra_body.update(parsed)

    should_disable_thinking = _should_disable_thinking(disable_thinking)

    if should_disable_thinking:
        style = _resolve_thinking_param_style()
        model_lower = (model or "").strip().lower()
        if not style:
            if _is_openai_reasoning_model(model):
                style = "openai"
            else:
                style = "deepseek" if "deepseek" in model_lower else "top_level"

        if style in {"openai", "reasoning", "reasoning_effort"}:
            pass
        elif style in {"deepseek", "deepseek_v4"}:
            thinking = extra_body.setdefault("thinking", {})
            if not isinstance(thinking, dict):
                raise ValueError("extra_body.thinking must be a JSON object")
            thinking["type"] = "disabled"
        elif style in {"vllm", "chat_template", "chat_template_kwargs"}:
            chat_template_kwargs = extra_body.setdefault("chat_template_kwargs", {})
            if not isinstance(chat_template_kwargs, dict):
                raise ValueError("extra_body.chat_template_kwargs must be a JSON object")
            chat_template_kwargs["enable_thinking"] = False
        elif style in {"both", "all"}:
            extra_body["enable_thinking"] = False
            chat_template_kwargs = extra_body.setdefault("chat_template_kwargs", {})
            if not isinstance(chat_template_kwargs, dict):
                raise ValueError("extra_body.chat_template_kwargs must be a JSON object")
            chat_template_kwargs["enable_thinking"] = False
            thinking = extra_body.setdefault("thinking", {})
            if not isinstance(thinking, dict):
                raise ValueError("extra_body.thinking must be a JSON object")
            thinking["type"] = "disabled"
        else:
            # Default: DashScope/Qwen OpenAI-compatible style.
            extra_body["enable_thinking"] = False

    return extra_body or None
