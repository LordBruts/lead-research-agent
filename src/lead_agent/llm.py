"""OpenRouter client for strict-JSON replies, with retries, backoff and a spend cap.

Every HTTP attempt is reported through `on_attempt` (the pipeline stores each one in
llm_calls), so nothing about a call is lost: what we sent, what came back, what it cost.

Failure rules (OpenRouter's error docs and live calls, checked 2026-12-19):
* 429, 408, 5xx, timeouts, network errors, a 200 carrying an `error` or no reply text,
  and a 402 for the in-flight budget: retried with backoff, up to max_attempts.
* Retry-After is honoured. If it is longer than max_backoff_s: RetryLater, no early retry.
* 402 (no credit) and 403 with a limit_source (a spending limit): OutOfCredit.
* 401: AuthFailed. 403 for flagged content: ContentFlagged. Other 403: Forbidden.
* other 4xx (e.g. a schema the provider rejects): BadRequest.
* Budget is reserved before every attempt; SpendCapReached means no call was made.
`LLMError.stage_wide` says whether the next company would hit the same wall.
Cost comes from each reply's `usage.cost`. When it is unknown, an estimate is charged.
Everything reported or raised is scrubbed of secrets and of text Postgres can't store.
"""

from __future__ import annotations

import email.utils
import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .checks import scrub
from .settings import Settings


class LLMError(Exception):
    """Base: no judgeable reply. `stage_wide`: would the next company fail the same way?"""

    kind = "llm_error"
    stage_wide = False


class OutOfCredit(LLMError):
    kind = "out_of_credit"
    stage_wide = True


class AuthFailed(LLMError):
    kind = "auth_failed"
    stage_wide = True


class SpendCapReached(LLMError):
    kind = "spend_cap"
    stage_wide = True


class RetryLater(LLMError):
    kind = "retry_later"
    stage_wide = True


class Forbidden(LLMError):
    kind = "forbidden"


class ContentFlagged(LLMError):
    """The provider's moderation refused this company's text: a person should look."""

    kind = "content_flagged"


class BadRequest(LLMError):
    kind = "bad_request"


class Unavailable(LLMError):
    kind = "unavailable"


@dataclass
class Budget:
    """Spend against a cap, safe to share between threads.

    reserve() sets an estimate aside before a call and settle() swaps it for the real
    cost, so calls running at the same time can't all slip under the cap together. The
    estimate is the dearest call seen so far, or a cautious $0.01 before any call (a
    scoring call measured ~$0.0002 on the default model). Only a call dearer than every
    earlier one can cross the cap, and over_cap() then says so.
    """

    cap_usd: float
    spent_usd: float = 0.0
    dearest_usd: float = 0.01
    reserved_usd: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def reserve(self) -> float:
        with self._lock:
            estimate = self.dearest_usd
            if self.spent_usd + self.reserved_usd + estimate > self.cap_usd:
                raise SpendCapReached(
                    f"spend cap ${self.cap_usd:.2f} reached (${self.spent_usd:.4f} spent)"
                )
            self.reserved_usd += estimate
            return estimate

    def settle(self, estimate: float, cost: float) -> None:
        with self._lock:
            self.reserved_usd -= estimate
            self.spent_usd += cost
            self.dearest_usd = max(self.dearest_usd, cost)

    def over_cap(self) -> str | None:
        if self.spent_usd <= self.cap_usd:
            return None
        return f"spend cap passed: ${self.spent_usd:.4f} spent of ${self.cap_usd:.4f}"


@dataclass
class Reply:
    """A successful HTTP exchange: the model's text and what it cost."""

    content: str
    finish_reason: str | None
    cost_usd: float
    attempts: int
    call_ids: list[int] = field(default_factory=list)  # filled by on_attempt, if it returns ids


AttemptHook = Callable[[dict[str, Any]], int | None]


def json_schema_format(name: str, schema: dict) -> dict:
    return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}


class OpenRouter:
    def __init__(
        self,
        settings: Settings,
        budget: Budget,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not settings.openrouter_api_key:
            raise AuthFailed("OPENROUTER_API_KEY is not set in .env")
        self.cfg = settings.config.scoring
        self.base = settings.config.openrouter.base_url.rstrip("/")
        self.provider = {
            "require_parameters": settings.config.openrouter.require_parameters,
            "data_collection": settings.config.openrouter.data_collection,
        }
        self.settings = settings
        self.budget = budget
        self.sleep = sleep
        self._key = settings.openrouter_api_key.get_secret_value()
        self.client = client or httpx.Client(timeout=self.cfg.request_timeout_s)

    # ------------------------------------------------------------ account

    def lifetime_spend(self) -> float | None:
        """Total ever spent on this key (OpenRouter's /key `usage`), or None if unknown."""
        try:
            resp = self.client.get(f"{self.base}/key", headers=self._headers())
            data = _json_or_none(resp) if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        return _number(_dict((data or {}).get("data")).get("usage"))

    # ------------------------------------------------------------ chat

    def chat_json(
        self,
        model: str,
        messages: list[dict],
        schema_name: str,
        schema: dict,
        on_attempt: AttemptHook | None = None,
    ) -> Reply:
        """One logical call: retried on transient failures. Raises LLMError subclasses."""
        body = {
            "model": model,
            "messages": messages,
            "response_format": json_schema_format(schema_name, schema),
            "provider": self.provider,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_output_tokens,
        }
        call_ids: list[int] = []
        last_problem = "no attempt made"

        def report(record: dict) -> None:
            # The request holds no key (it goes in a header); everything else is scrubbed.
            clean = {k: self._clean(v, secrets=k != "request") for k, v in record.items()}
            if on_attempt is not None and (call_id := on_attempt(clean)) is not None:
                call_ids.append(call_id)

        for attempt in range(1, self.cfg.max_attempts_per_call + 1):
            estimate = self.budget.reserve()
            record: dict[str, Any] = {"model": model, "attempt": attempt, "request": body}
            started = time.monotonic()
            try:
                resp = self.client.post(
                    f"{self.base}/chat/completions", json=body, headers=self._headers()
                )
            except httpx.HTTPError as exc:
                # Never connected: free. Otherwise the provider may still bill for it.
                free = isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
                cost = 0.0 if free else estimate
                self.budget.settle(estimate, cost)
                last_problem = self._clean(f"{type(exc).__name__}: {exc}")[:300]
                record.update(
                    error=last_problem,
                    latency_ms=_ms(started),
                    cost_usd=cost,
                    cost_estimated=not free,
                )
                report(record)
                self._backoff(attempt, None)
                continue
            except BaseException:
                self.budget.settle(estimate, estimate)
                raise

            # Shapes are checked, not assumed: gateways answer with all sorts of JSON.
            data = _json_or_none(resp)
            body_ = data or {}
            usage = _dict(body_.get("usage"))
            cost = _number(usage.get("cost"))
            unknown = cost is None and resp.status_code == 200
            cost = estimate if unknown else (cost or 0.0)
            self.budget.settle(estimate, cost)
            raw_err = body_.get("error")
            err = raw_err if isinstance(raw_err, dict) else {"message": raw_err} if raw_err else {}
            choices = body_.get("choices")
            choice = _dict(choices[0]) if isinstance(choices, list) and choices else {}
            content = _dict(choice.get("message")).get("content")
            finish = choice.get("finish_reason")
            if content is None and finish == "length":
                content = ""  # all tokens went on reasoning: an invalid reply, not an outage
            provider = body_.get("provider")
            record.update(
                http_status=resp.status_code,
                provider=str(provider) if provider else None,
                response=data if data is not None else {"_non_json_body": resp.text[:2000]},
                output_text=content if isinstance(content, str) else None,
                cost_usd=cost,
                cost_estimated=unknown,
                prompt_tokens=_int(usage.get("prompt_tokens")),
                completion_tokens=_int(usage.get("completion_tokens")),
                latency_ms=_ms(started),
            )

            if resp.status_code == 200 and not err and isinstance(content, str):
                report(record)
                return Reply(content, finish, cost, attempt, call_ids)

            code = _error_code(resp.status_code, err)
            last_problem = f"HTTP {resp.status_code}" + (
                f", error {code}: {self._clean(str(err.get('message', '')))[:200]}" if err else ""
            )
            if resp.status_code == 200 and not err:
                last_problem = "HTTP 200 without a reply text"
            record["error"] = last_problem
            report(record)

            meta = _dict(err.get("metadata"))
            limit = meta.get("limit_source")
            in_flight = code == 402 and limit == "openrouter_in_flight_budget"
            if (code == 402 and not in_flight) or (code == 403 and limit):
                raise OutOfCredit(f"OpenRouter: no credit or spending limit hit ({last_problem})")
            if code == 401:
                raise AuthFailed(f"OpenRouter rejected the key ({last_problem})")
            if code == 403 and (meta.get("reasons") or meta.get("flagged_input")):
                raise ContentFlagged(f"moderation refused this text ({last_problem})")
            if code == 403:
                raise Forbidden(f"OpenRouter refused access ({last_problem})")
            if code is not None and 400 <= code < 500 and code not in (408, 429) and not in_flight:
                raise BadRequest(f"OpenRouter refused the request ({last_problem})")
            self._backoff(attempt, resp.headers.get("Retry-After"))

        raise Unavailable(
            f"OpenRouter unavailable after {self.cfg.max_attempts_per_call} attempts "
            f"({last_problem})"
        )

    # ------------------------------------------------------------ helpers

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._key}",
            "X-Title": "LeadResearchAgent",
            "HTTP-Referer": "https://github.com/LordBruts/lead-research-agent",
        }

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        wait = _parse_retry_after(retry_after)
        if wait is not None and wait > self.cfg.max_backoff_s:
            raise RetryLater(f"OpenRouter asked us to wait {wait:.0f} s; try again after that")
        if attempt >= self.cfg.max_attempts_per_call:
            return  # no wait after the last attempt
        if wait is None:
            wait = min(self.cfg.max_backoff_s, 2**attempt + random.uniform(0, 0.5))
        self.sleep(wait)

    def _clean(self, value: Any, secrets: bool = True) -> Any:
        """Scrub secrets, plus NULs and broken Unicode that Postgres can't store."""
        if isinstance(value, str):
            value = storable(value)
            return scrub(value, self.settings) if secrets else value
        if isinstance(value, dict):
            return {self._clean(str(k), secrets): self._clean(v, secrets) for k, v in value.items()}
        if isinstance(value, list):
            return [self._clean(v, secrets) for v in value]
        return value


def storable(text: str) -> str:
    """Replace what Postgres text/jsonb rejects: NUL characters and lone surrogates."""
    return text.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    """A finite, non-negative number, or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if 0 <= value < float("inf") else None


def _int(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _json_or_none(resp: httpx.Response) -> dict | None:
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _error_code(status: int, err: dict | None) -> int | None:
    """The effective error code: the body's error.code if numeric, else the HTTP status."""
    if err:
        try:
            return int(err["code"])
        except (KeyError, TypeError, ValueError):
            pass
    return status if status != 200 else None


def _parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())
