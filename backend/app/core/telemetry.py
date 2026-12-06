"""Prometheus metrics instrumentation and optional Langfuse trace decorators."""

import logging
from collections.abc import Callable
from typing import TypeVar

from fastapi import FastAPI
from prometheus_client import Counter, Histogram
from prometheus_fastapi_instrumentator import Instrumentator

from app.core.config import get_settings

logger = logging.getLogger(__name__)
F = TypeVar("F", bound=Callable[..., object])

vericlaim_claims_processed_total = Counter(
    "vericlaim_claims_processed_total",
    "Total claim packets processed through the investigation workflow",
    labelnames=("domain", "status"),
)
vericlaim_cache_hits_total = Counter(
    "vericlaim_cache_hits_total",
    "Total semantic policy cache hits",
    labelnames=("policy_id",),
)
vericlaim_fraud_flags_total = Counter(
    "vericlaim_fraud_flags_total",
    "Total fraud or adversarial prompt-injection flags raised",
    labelnames=("flag_type",),
)
vericlaim_pipeline_latency_seconds = Histogram(
    "vericlaim_pipeline_latency_seconds",
    "End-to-end claim investigation pipeline latency in seconds",
    labelnames=("domain",),
)


def setup_prometheus_instrumentation(app: FastAPI) -> Instrumentator:
    """Attach Prometheus HTTP instrumentation and expose /metrics on the FastAPI app."""
    instrumentator = Instrumentator(
        should_group_status_codes=True,
        should_ignore_untemplated=True,
        excluded_handlers=["/metrics"],
    )
    instrumentator.instrument(app).expose(
        app,
        endpoint="/metrics",
        include_in_schema=True,
    )
    return instrumentator


def record_claim_processed(domain: str, status: str) -> None:
    """Increment the processed claims Prometheus counter."""
    vericlaim_claims_processed_total.labels(domain=domain, status=status).inc()


def record_cache_hit(policy_id: str) -> None:
    """Increment the semantic policy cache hits Prometheus counter."""
    vericlaim_cache_hits_total.labels(policy_id=policy_id or "unknown").inc()


def record_fraud_flag(flag_type: str) -> None:
    """Increment the fraud/security flags Prometheus counter."""
    vericlaim_fraud_flags_total.labels(flag_type=flag_type).inc()


def record_pipeline_latency(domain: str, elapsed_seconds: float) -> None:
    """Observe pipeline execution duration in seconds."""
    vericlaim_pipeline_latency_seconds.labels(domain=domain).observe(
        max(0.0, elapsed_seconds)
    )


def observe(
    func: F | None = None,
    *,
    name: str | None = None,
    as_type: str | None = None,
) -> Callable[[F], F] | F:
    """Optional Langfuse @observe decorator with automatic no-op fallback when unconfigured."""
    settings = get_settings()
    if settings.langfuse_public_key.strip():
        try:
            from langfuse import observe as langfuse_observe  # type: ignore[import-not-found]

            if func is not None:
                return langfuse_observe(func)  # type: ignore[return-value]
            return langfuse_observe(name=name, as_type=as_type)  # type: ignore[return-value]
        except (ImportError, AttributeError, RuntimeError, ValueError) as exc:
            logger.debug("Langfuse @observe unavailable; using no-op decorator: %s", exc)

    def _noop_decorator(target: F) -> F:
        return target

    if func is not None:
        return func
    return _noop_decorator
