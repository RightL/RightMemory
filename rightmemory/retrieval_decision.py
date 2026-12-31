"""Optional System One decision-model gating for embedding retrieval candidates."""
from __future__ import annotations

from http.client import HTTPException
import json
import math
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import DecisionRetrieveConfig
from .debug import ServiceRequestError, service_request
from .retrieval_index import RetrievalEntry


SYSTEM_ONE_PATH = "/v1/systemone"
HELPFUL_QUESTION_ID = "helpful"
HELPFUL_QUESTION: dict[str, Any] = {
    "type": "noul",
    "instructions": (
        "Does this memory entry provide concrete facts, context, decisions, preferences, "
        "applicable guidance, or a pointer to a relevant provider question view (MQ#) "
        "that materially helps answer or handle the query?"
    ),
    "criteria": {
        "false": (
            "Not materially helpful: off-topic, generic, or only shares surface keywords "
            "without supplying needed information, applicable guidance, or a relevant MQ# pointer"
        ),
        "true": (
            "Materially helpful: supplies concrete facts, context, prior decisions, applicable "
            "guidance, or points to a relevant provider question view (MQ#) for the query"
        ),
    },
}
MAX_RESPONSE_BYTES = 1024 * 1024


class DecisionServiceError(ServiceRequestError):
    """The configured decision service did not complete a valid request."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DecisionServiceError("decision service redirects are not supported; configure its final URL")


def decision_endpoint(url: str) -> str:
    normalized = url.rstrip("/")
    path = urlsplit(normalized).path.rstrip("/")
    if path.endswith(SYSTEM_ONE_PATH):
        return normalized
    if path.endswith("/v1"):
        return normalized + "/systemone"
    return normalized + SYSTEM_ONE_PATH


class DecisionServiceClient:
    def __init__(self, config: DecisionRetrieveConfig):
        self.config = config
        self.endpoint = decision_endpoint(config.url)
        self.opener = build_opener(_NoRedirect())

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = Request(self.endpoint, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=self.config.timeout_seconds) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise DecisionServiceError("decision service response is too large")
            result = json.loads(raw)
        except HTTPError as exc:
            detail = ""
            try:
                error = json.loads(exc.read(8192))
                if isinstance(error, dict):
                    message = error.get("detail") or error.get("error")
                    if isinstance(message, str) and message:
                        detail = ": " + message[:300]
            except (OSError, ValueError, UnicodeError, HTTPException):
                pass
            finally:
                exc.close()
            raise DecisionServiceError(f"decision service rejected request: HTTP {exc.code}{detail}") from exc
        except (URLError, OSError, TimeoutError, HTTPException) as exc:
            raise DecisionServiceError(f"decision service is unavailable: {exc}") from exc
        except (ValueError, UnicodeError) as exc:
            raise DecisionServiceError("decision service returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise DecisionServiceError("decision service response must be an object")
        return result

    def score_helpful(self, query: str, candidate_text: str) -> float:
        payload: dict[str, Any] = {
            "state": {
                "query": query,
                "candidate_memory": candidate_text,
            },
            "questions": {
                HELPFUL_QUESTION_ID: HELPFUL_QUESTION,
            },
        }
        if self.config.model is not None:
            payload["model"] = self.config.model
        data = self._request(payload)
        answers = data.get("answers")
        if not isinstance(answers, dict):
            raise DecisionServiceError("decision service response must contain an answers object")
        answer = answers.get(HELPFUL_QUESTION_ID)
        if not isinstance(answer, dict):
            raise DecisionServiceError("decision service response is missing the expected question answer")
        score = answer.get("noul")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise DecisionServiceError("decision service returned a non-numeric noul probability")
        value = float(score)
        if not math.isfinite(value) or value < 0.0 or value > 1.0:
            raise DecisionServiceError("decision service returned a probability outside [0, 1]")
        return value


class RetrievalDecider:
    """Evaluate ranked retrieval candidates independently and drop unhelpful entries."""

    def __init__(
        self,
        config: DecisionRetrieveConfig,
        *,
        client: DecisionServiceClient | None = None,
        trace_event: Callable[..., None] | None = None,
    ) -> None:
        self.config = config
        self.client = client or DecisionServiceClient(config)
        self._trace_event = trace_event

    def filter_entries(self, query: str, entries: list[RetrievalEntry]) -> list[RetrievalEntry]:
        if not entries:
            return []
        started = time.perf_counter()
        kept: list[RetrievalEntry] = []
        try:
            for entry in entries:
                with service_request(SYSTEM_ONE_PATH):
                    score = self.client.score_helpful(query, entry.text)
                if score >= self.config.threshold:
                    kept.append(entry)
        except BaseException as exc:
            if self._trace_event is not None:
                self._trace_event(
                    "retrieval_decision_failed",
                    evaluated_count=len(entries),
                    threshold=self.config.threshold,
                    model=self.config.model,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    error_type=type(exc).__name__,
                )
            raise
        if self._trace_event is not None:
            self._trace_event(
                "retrieval_decision_finished",
                evaluated_count=len(entries),
                kept_count=len(kept),
                threshold=self.config.threshold,
                model=self.config.model,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        return kept
