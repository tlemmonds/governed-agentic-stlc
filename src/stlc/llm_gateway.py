"""The ONE gateway to an LLM. Provider choice, redaction, fixtures and audit live here.

Providers (``LLM_PROVIDER``):

* ``anthropic`` - Claude via the official SDK, typed structured output (``messages.parse``),
  adaptive thinking, and the server-side refusal fallback enabled.
* ``replay``   - read a fixture keyed by prompt hash from ``fixtures/llm/<task>/``. A missing
  fixture raises (fail closed); nothing is ever synthesized.
* ``record``   - call Anthropic and save the response as a replay fixture.

Each fixture states its provenance: ``recorded`` (real model output) or ``hand-authored``
(written by a person, e.g. before an API key was available). The provenance is copied into
the audit log's ``model`` field so a hand-authored response can never pass for model output.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from stlc.audit import AuditLog, sha256_json
from stlc.config import REPO_ROOT
from stlc.redact import redact_text

T = TypeVar("T", bound=BaseModel)
FIXTURE_DIR = REPO_ROOT / "fixtures" / "llm"
DEFAULT_MODEL = "claude-opus-5-5"
Provider = Literal["anthropic", "replay", "record"]


class LLMError(RuntimeError):
    """Any failure to obtain a schema-valid response. Callers fail closed."""


class LLMFixtureMissing(LLMError):
    pass


class LLMSettings(BaseModel):
    provider: Provider = "replay"
    model: str = DEFAULT_MODEL
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_tokens: int = 16000
    fixture_dir: Path = FIXTURE_DIR

    @classmethod
    def from_env(cls, **overrides) -> LLMSettings:
        env = {
            "provider": os.environ.get("LLM_PROVIDER"),
            "model": os.environ.get("LLM_MODEL"),
        }
        return cls(**{**{k: v for k, v in env.items() if v}, **overrides})  # explicit wins


class LLMCall(BaseModel):
    """What the audit log needs to reconstruct an LLM step."""

    task: str
    provider: str
    model: str  # actual model, or "fixture:hand-authored" / "fixture:recorded:<model>"
    prompt_hash: str
    output_hash: str
    request_id: str | None = None


class Fixture(BaseModel):
    task: str
    prompt_hash: str
    provenance: Literal["recorded", "hand-authored"]
    model: str | None = None
    note: str = ""
    created_at: str
    output: dict


def prompt_hash(task: str, system: str, user: str, schema: type[BaseModel]) -> str:
    """Hash of everything that determines the response (model choice excluded on purpose)."""
    return sha256_json(
        {"task": task, "system": system, "user": user, "schema": schema.model_json_schema()}
    )


def fixture_path(settings: LLMSettings, task: str, phash: str) -> Path:
    return settings.fixture_dir / task / f"{phash[:16]}.json"


def can_call(
    task: str, system: str, user: str, schema: type[BaseModel], settings: LLMSettings
) -> bool:
    """False only in replay mode with no fixture for this exact prompt. For optional tasks
    (defect drafts), which are skipped rather than failing the run."""
    if settings.provider != "replay":
        return True
    phash = prompt_hash(task, redact_text(system), redact_text(user), schema)
    return fixture_path(settings, task, phash).exists()


def _call_anthropic(settings: LLMSettings, system: str, user: str, schema: type[T]):
    import anthropic

    client = anthropic.Anthropic()
    try:
        response = client.beta.messages.parse(
            model=settings.model,
            max_tokens=settings.max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            output_config={"effort": settings.effort},
            thinking={"type": "adaptive"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.APIStatusError as exc:
        raise LLMError(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("Anthropic API unreachable") from exc
    if response.stop_reason == "refusal":
        raise LLMError("model refused the request (stop_reason=refusal)")
    if response.stop_reason == "max_tokens":
        raise LLMError("response truncated at max_tokens")
    if response.parsed_output is None:
        raise LLMError("no parsed output in response")
    return response.parsed_output, response.model, getattr(response, "_request_id", None)


def call_llm(
    task: str,
    system: str,
    user: str,
    schema: type[T],
    settings: LLMSettings,
    audit: AuditLog | None = None,
    brd_ids: list[str] | None = None,
) -> tuple[T, LLMCall]:
    """Run one specialist LLM task and return a schema-validated result plus call metadata."""
    system, user = redact_text(system), redact_text(user)
    phash = prompt_hash(task, system, user, schema)
    path = fixture_path(settings, task, phash)
    request_id = None

    if settings.provider == "replay":
        if not path.exists():
            raise LLMFixtureMissing(
                f"no replay fixture for task {task!r} (prompt {phash[:16]}); record it with "
                f"LLM_PROVIDER=record and an API key, or supply {path}"
            )
        fx = Fixture.model_validate_json(path.read_text(encoding="utf-8"))
        if fx.prompt_hash != phash:
            raise LLMError(f"fixture {path.name} prompt hash mismatch")
        try:
            result = schema.model_validate(fx.output)
        except ValidationError as exc:
            raise LLMError(f"fixture {path.name} fails {schema.__name__} validation") from exc
        model = f"fixture:{fx.provenance}" + (f":{fx.model}" if fx.model else "")
    else:
        result, model, request_id = _call_anthropic(settings, system, user, schema)
        if settings.provider == "record":
            path.parent.mkdir(parents=True, exist_ok=True)
            fx = Fixture(
                task=task,
                prompt_hash=phash,
                provenance="recorded",
                model=model,
                created_at=datetime.now(UTC).isoformat(timespec="seconds"),
                output=result.model_dump(mode="json"),
            )
            path.write_text(fx.model_dump_json(indent=2) + "\n", encoding="utf-8")

    call = LLMCall(
        task=task,
        provider=settings.provider,
        model=model,
        prompt_hash=phash,
        output_hash=sha256_json(result.model_dump(mode="json")),
        request_id=request_id,
    )
    if audit:
        audit.append(
            step=f"llm:{task}",
            actor=f"llm:{model}",
            event="llm_call",
            model=model,
            prompt_hash=phash,
            output_hash=call.output_hash,
            brd_ids=brd_ids or [],
            detail={"provider": settings.provider, "request_id": request_id},
        )
    return result, call


def _plain(obj: Any) -> Any:
    """JSON-able form of messages that mix dicts and SDK content blocks (for hashing)."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_plain(v) for v in obj]
    return obj


def call_llm_messages(
    task: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    settings: LLMSettings,
    audit: AuditLog | None = None,
    client: Any = None,
    max_tokens: int = 16000,
) -> Any:
    """One multi-turn, tool-using request (the console's intake agent). The same gateway
    rules as :func:`call_llm`: one provider seam, typed failures (``LLMError``), and an audit
    record with hashes only. Callers redact the text they put into ``messages``.

    No replay fixtures: a conversation is not reproducible input, and nothing this call
    returns can decide a verdict (the agent only reads and proposes)."""
    import anthropic

    client = client or anthropic.Anthropic()
    system = redact_text(system)
    phash = sha256_json(
        {"task": task, "system": system, "tools": tools, "messages": _plain(messages)}
    )
    try:
        response = client.beta.messages.create(
            model=settings.model,
            max_tokens=max_tokens,
            # stable prefix (tools, then system) cached; the conversation follows it
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            tools=tools,
            messages=messages,
            output_config={"effort": settings.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as exc:
        raise LLMError("Anthropic rejected the credentials (check ANTHROPIC_API_KEY)") from exc
    except anthropic.RateLimitError as exc:
        raise LLMError("Anthropic rate limit; try again shortly") from exc
    except anthropic.APIStatusError as exc:
        raise LLMError(f"Anthropic API error {exc.status_code}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("Anthropic API unreachable") from exc
    if audit:
        usage = getattr(response, "usage", None)
        audit.append(
            step=f"llm:{task}",
            actor=f"llm:{response.model}",
            event="llm_call",
            model=response.model,
            prompt_hash=phash,
            output_hash=sha256_json(_plain(response.content)),
            detail={
                "provider": "anthropic",
                "request_id": getattr(response, "_request_id", None),
                "stop_reason": response.stop_reason,
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None),
                "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            },
        )
    return response


def write_hand_authored_fixture(
    settings: LLMSettings,
    task: str,
    system: str,
    user: str,
    schema: type[BaseModel],
    output: BaseModel,
    note: str,
) -> Path:
    """Store a person-written response for ``task`` (labelled hand-authored everywhere)."""
    system, user = redact_text(system), redact_text(user)
    phash = prompt_hash(task, system, user, schema)
    path = fixture_path(settings, task, phash)
    path.parent.mkdir(parents=True, exist_ok=True)
    fx = Fixture(
        task=task,
        prompt_hash=phash,
        provenance="hand-authored",
        note=note,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        output=schema.model_validate(output.model_dump(mode="json")).model_dump(mode="json"),
    )
    path.write_text(json.dumps(fx.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")
    return path
