"""Config-only model role selection and transport adapters for the qualified worker."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator
from temporalio import activity

from .contracts import ID, Closed, Pin
from .evaluation import CostCeiling, CostUsage, TokenUsage, UsageRecord
from .model_port import ROLE_TABLE, AdapterNotConfigured, ModelCall, ModelReply, Slot
from .review_rubrics import EVIDENCE_CRITERIA, EVIDENCE_RUBRIC, OPPORTUNITY_CRITERIA, OPPORTUNITY_RUBRIC
from .skeleton import DESK_TIMEOUT

EnvRef = Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$")]
Positive = Annotated[int, Field(gt=0)]


class ProviderCompletionError(AdapterNotConfigured):
    """A safe transport classification; native output can contain private material."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def subscription_timeout(route: ProviderRoute) -> float:
    seconds = 120
    if route.transport == "codex" and route.reasoning_effort == "xhigh":
        seconds = DESK_TIMEOUT.total_seconds()
    if activity.in_activity():
        info = activity.info()
        now = datetime.now(UTC)
        for started, limit in ((info.started_time, info.start_to_close_timeout),
                               (info.scheduled_time, info.schedule_to_close_timeout)):
            if limit is not None:
                seconds = min(seconds, (started + limit - now).total_seconds())
    if seconds <= 0:
        raise ProviderCompletionError("provider_cli_timeout", "The activity deadline expired before CLI dispatch")
    return seconds


def codex_completion(output: str | bytes, *, interrupted=False) -> tuple[str, tuple[int, int] | None] | None:
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    types = [event["type"] for event in events]
    if interrupted:
        boundaries = [kind for kind in types if kind.startswith(("thread.", "turn.")) or kind == "error"]
        if (boundaries != ["thread.started", "turn.started", "turn.completed"]
                or types[-1] != "turn.completed"):
            return None
        events = events[types.index("turn.started") + 1:]
    turn = next((event for event in reversed(events) if event["type"] == "turn.completed"), None)
    message = next((event["item"]["text"] for event in reversed(events)
                    if event["type"] == "item.completed" and event["item"]["type"] == "agent_message"), None)
    if turn is None or message is None:
        return None
    counts = token_counts(turn.get("usage") or {}, "input_tokens", "output_tokens")
    if interrupted and (counts is None or not isinstance(json.loads(message), dict)):
        return None
    return message, counts


def environment(ref: str) -> str:
    value = os.environ.get(ref)
    if not value:
        raise AdapterNotConfigured(f"required environment reference not set: {ref}")
    return value


class ProviderRoute(Closed):
    transport: Literal["codex", "claude", "openai", "anthropic", "compatible"]
    model: ID
    # Omit unset Codex options from saved route fingerprints so existing calls can resume.
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    service_tier: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    max_input_bytes: Positive
    max_input_tokens: Positive
    max_output_tokens: Positive
    endpoint_ref: EnvRef | None = None
    credential_ref: EnvRef | None = None
    # If omitted or unusable, meter the call by tokens instead of pretending it is free.
    input_per_million: CostCeiling | None = None
    output_per_million: CostCeiling | None = None
    price_pin: Pin | None = None

    @field_validator("model")
    @classmethod
    def model_identifier(cls, model):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*", model):
            raise ValueError("use a literal provider model identifier")
        return model

    @model_validator(mode="after")
    def check_transport(self):
        if self.transport != "codex" and (self.reasoning_effort is not None or self.service_tier is not None):
            raise ValueError("reasoning_effort and service_tier require the Codex transport")
        if self.transport in ("codex", "claude"):
            if self.endpoint_ref or self.credential_ref:
                raise ValueError("subscription CLIs use the provisioned local login")
        elif self.transport == "compatible":
            if not self.endpoint_ref:
                raise ValueError("compatible provider requires an endpoint reference")
        elif not self.credential_ref or self.endpoint_ref:
            raise ValueError("official API requires a credential reference and uses its fixed endpoint")
        price = (self.input_per_million, self.output_per_million, self.price_pin)
        if any(price) and (not all(price) or self.input_per_million.currency != self.output_per_million.currency):
            raise ValueError("pricing requires both rates in one currency and a price pin")
        return self

    @property
    def max_tokens(self) -> int:
        return self.max_input_tokens + self.max_output_tokens

    def cost_at(self, input_tokens, output_tokens):
        if self.price_pin is None:
            return None
        return CostCeiling(
            amount=(self.input_per_million.amount * input_tokens + self.output_per_million.amount *
                    output_tokens) / 1_000_000,
            currency=self.input_per_million.currency,
        )


class RouteSlots(Closed):
    primary: ID
    fallback: ID | None = None


class ModelRouting(Closed):
    providers: dict[ID, ProviderRoute]
    roles: dict[ID, RouteSlots]
    shared_provider: ID | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_routes(self):
        if self.shared_provider is not None and self.shared_provider not in self.providers:
            raise ValueError(f"unknown shared_provider: {self.shared_provider}")
        for role, slots in self.roles.items():
            ROLE_TABLE.spec(role)
            for name in (slots.primary, slots.fallback):
                if name is not None and name not in self.providers:
                    raise ValueError(f"unconfigured route for {role}")
        return self

    def route(self, role: str, slot: Slot) -> ProviderRoute:
        ROLE_TABLE.spec(role)
        slots = self.roles.get(role)
        if slots and self.shared_provider is not None:
            target = self.shared_provider if slot == "primary" else None
        else:
            target = getattr(slots, slot, None)
        if target is None:
            raise AdapterNotConfigured(f"no configured route for {role}/{slot}")
        return self.providers[target]


def prompt_for(request: Mapping) -> str:
    payload = dict(request)
    # Render the text bound by the saved reference. Existing ledger calls keep their identity.
    rubric = payload.get("rubric_ref")
    if rubric is not None:
        if rubric == EVIDENCE_RUBRIC.model_dump(mode="json"):
            payload["rubric_criteria"] = EVIDENCE_CRITERIA
        elif rubric == OPPORTUNITY_RUBRIC.model_dump(mode="json"):
            payload["rubric_criteria"] = OPPORTUNITY_CRITERIA
    return "Analyze this SPE task. Return a single JSON object only.\n" + json.dumps(
        payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str,
    )


class RoutedAdapter:
    """Constructing or validating this adapter never executes a CLI or sends HTTP."""

    kind = "provider"

    def __init__(self, routing: ModelRouting, *, enabled: bool = False):
        self.routing = routing
        self.enabled = enabled

    def invoke(self, call: ModelCall, request: Mapping) -> ModelReply:
        if not self.enabled:
            raise AdapterNotConfigured("live model invocation is disabled")
        route = self.routing.route(call.role, call.slot)
        if route.model != call.model:
            raise AdapterNotConfigured("model call does not match the configured route")
        prompt = prompt_for(request)
        try:
            return self.invoke_route(call, route, prompt)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise ProviderCompletionError(
                "provider_reply_invalid", f"{route.transport} returned an invalid provider reply"
            ) from None

    def invoke_route(self, call, route, prompt):
        if route.transport in ("codex", "claude"):
            text, counts = self.run_subscription(route, prompt)
        else:
            text, counts = self.run_api(route, prompt)
        return ModelReply(output=json.loads(text), usage=usage_for(call, route, counts))

    @staticmethod
    def run_subscription(route: ProviderRoute, prompt: str) -> tuple[str, tuple[int, int] | None]:
        if route.transport == "codex":
            args = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
                    "--ephemeral", "--ignore-user-config", "--ignore-rules",
                    "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "apps",
                    "--disable", "plugins", "-c", 'web_search="disabled"']
            if route.reasoning_effort is not None:
                args.extend(["-c", f"model_reasoning_effort={json.dumps(route.reasoning_effort)}"])
            if route.service_tier is not None:
                args.extend(["-c", f"service_tier={json.dumps(route.service_tier)}"])
            args.extend(["-m", route.model, "-"])
        else:
            args = ["claude", "-p", "--output-format", "json", "--model", route.model,
                    "--tools", "", "--no-session-persistence", "--setting-sources", "",
                    "--disable-slash-commands", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        timeout = subscription_timeout(route)
        try:
            config_env = {name: os.environ[name] for name in (
                "HOME", "PATH", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
            ) if name in os.environ}
            with TemporaryDirectory(prefix="spe-subscription-") as cwd:
                result = subprocess.run(args, input=prompt, text=True, capture_output=True, timeout=timeout,
                                        check=True, cwd=cwd, env=config_env)
        except subprocess.TimeoutExpired as error:
            # POSIX retains bytes already read from stdout. A completed, measured turn may
            # reach the pipe before the process hangs during shutdown. Never resend here.
            if route.transport == "codex" and error.stdout:
                try:
                    completed = codex_completion(error.stdout, interrupted=True)
                except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                    completed = None
                if completed:
                    return completed
            raise ProviderCompletionError(
                "provider_cli_timeout", f"{route.transport} CLI exceeded its {timeout:g}s total deadline"
            ) from None
        except subprocess.CalledProcessError as error:
            raise ProviderCompletionError(
                "provider_cli_nonzero_exit", f"{route.transport} CLI exited with status {error.returncode}"
            ) from None
        except OSError:
            raise ProviderCompletionError("provider_cli_unavailable", f"{route.transport} CLI could not be run") from None
        if route.transport == "claude":
            envelope = json.loads(result.stdout)
            if envelope.get("is_error") or envelope.get("subtype") != "success":
                raise ProviderCompletionError(
                    "provider_completion_unconfirmed", "claude did not return a confirmed completion"
                )
            usage = envelope.get("usage") or {}
            extra = (usage.get("cache_creation_input_tokens", 0), usage.get("cache_read_input_tokens", 0))
            return envelope["result"], token_counts(usage, "input_tokens", "output_tokens", extra=extra)

        completed = codex_completion(result.stdout)
        if completed is None:
            raise ProviderCompletionError(
                "provider_completion_unconfirmed", "codex did not return a confirmed completion"
            )
        return completed

    @staticmethod
    def run_api(route: ProviderRoute, prompt: str) -> tuple[str, tuple[int, int] | None]:
        secret = SecretStr(environment(route.credential_ref)) if route.credential_ref else None
        if route.transport == "anthropic":
            url = "https://api.anthropic.com/v1/messages"
            headers = {"x-api-key": secret.get_secret_value(), "anthropic-version": "2023-06-01"}
            payload = {"model": route.model, "max_tokens": route.max_output_tokens,
                       "messages": [{"role": "user", "content": prompt}]}
        else:
            headers = {"Authorization": f"Bearer {secret.get_secret_value()}"} if secret else {}
            if route.transport == "openai":
                url = "https://api.openai.com/v1/chat/completions"
                limit = {"max_completion_tokens": route.max_output_tokens}
            else:
                base = httpx.URL(environment(route.endpoint_ref))
                if (base.scheme not in ("http", "https") or not base.host or base.userinfo
                        or base.query or base.fragment or
                        (base.scheme == "http" and base.host not in ("127.0.0.1", "::1", "localhost"))):
                    raise AdapterNotConfigured("use HTTPS or a loopback HTTP compatible endpoint")
                url = f"{str(base).rstrip('/')}/chat/completions"
                limit = {"max_tokens": route.max_output_tokens}
            payload = {"model": route.model, **limit, "messages": [{"role": "user", "content": prompt}],
                       "response_format": {"type": "json_object"}}
        try:
            with httpx.Client(timeout=120, follow_redirects=False, trust_env=False) as client:
                response = client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                envelope = response.json()
        except (httpx.HTTPError, ValueError):
            raise AdapterNotConfigured(f"{route.transport} did not return a confirmed completion") from None
        usage = envelope.get("usage") or {}
        if route.transport == "anthropic":
            text = "".join(row["text"] for row in envelope["content"] if row["type"] == "text")
            extra = (usage.get("cache_creation_input_tokens", 0), usage.get("cache_read_input_tokens", 0))
            return text, token_counts(usage, "input_tokens", "output_tokens", extra=extra)
        return envelope["choices"][0]["message"]["content"], token_counts(
            usage, "prompt_tokens", "completion_tokens",
        )


def token_counts(raw, input_key, output_key, *, extra=()):
    counts = (raw.get(input_key), raw.get(output_key), *extra)
    if any(type(n) is not int or n < 0 for n in counts):
        return None
    result = counts[0] + sum(extra), counts[1]
    return result if any(result) else None


def usage_for(call: ModelCall, route: ProviderRoute, counts: tuple[int, int] | None) -> UsageRecord:
    if counts is None:
        tokens = TokenUsage(state="unknown", input_tokens=None, output_tokens=None)
        cost = None
    else:
        tokens = TokenUsage(state="measured", input_tokens=counts[0], output_tokens=counts[1])
        cost = route.cost_at(*counts)
    return UsageRecord(
        step_id=call.role, invocation_id=call.call_id, model_call=True, tokens=tokens,
        cost=(CostUsage(state="measured", amount=cost.amount, currency=cost.currency, price_pin=route.price_pin)
              if cost is not None else CostUsage(state="unknown", amount=None, currency=None, price_pin=None)),
        reason="provider_usage" if counts is not None else "provider_usage_unknown",
    )
