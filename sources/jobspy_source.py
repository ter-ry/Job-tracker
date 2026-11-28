from __future__ import annotations

import warnings
import re
import json
from html import unescape
from importlib import metadata
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError, as_completed
from datetime import datetime, timezone
from typing import Any

from sources.provider_runtime import ProviderCircuitBreaker, ProviderWorkerError, run_isolated_provider


JOBSPY_SOURCE_NAMES = {
    "linkedin": "linkedin",
    "indeed": "indeed",
    "zip_recruiter": "zip_recruiter",
    "glassdoor": "glassdoor",
}


def normalize_indeed_source_id(value: Any) -> str:
    """Return Indeed's raw ``jk`` value from Job Tracker's stored identity.

    Job Tracker historically stored Indeed IDs as ``in-<jk>`` while Indeed
    pages expose only ``<jk>``.  The suffix is intentionally not case-folded
    or otherwise rewritten because it is the provider's identity value.
    """
    normalized = clean(value)
    return normalized[3:] if normalized[:3].casefold() == "in-" else normalized


def _provider_failure_state(exc: Exception) -> str:
    """Classify an adapter failure without claiming that a provider worked."""
    message = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timed out" in message or "timeout" in message:
        return "timed_out"
    if any(token in message for token in ("unsupported", "unknown site", "invalid site", "not implemented")):
        return "unsupported"
    if any(token in message for token in ("captcha", "blocked", "forbidden", "403", "429", "access denied", "robot")):
        return "blocked"
    return "unavailable"


def _job_identity(job: dict[str, Any]) -> str:
    source_id = clean(job.get("source_job_id"))
    if source_id:
        return f"id:{source_id.lower()}"
    url = clean(job.get("job_url") or job.get("application_url"))
    if url:
        return f"url:{url.lower().rstrip('/')}"
    return "|".join(clean(job.get(key)).lower() for key in ("source", "title", "company", "location"))


def get_jobspy_version() -> str:
    try:
        return metadata.version("python-jobspy")
    except Exception:
        return ""


def frame_row_count(frame: Any) -> int:
    if frame is None:
        return 0
    if hasattr(frame, "shape"):
        try:
            return int(frame.shape[0])
        except Exception:
            pass
    try:
        return len(frame)  # type: ignore[arg-type]
    except Exception:
        return 0


def frame_to_records(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if hasattr(frame, "to_dict"):
        try:
            records = frame.to_dict("records")
            return [item for item in records if isinstance(item, dict)]
        except Exception:
            return []
    if isinstance(frame, list):
        return [item for item in frame if isinstance(item, dict)]
    return []


def raw_field_types(row: dict[str, Any]) -> dict[str, str]:
    return {key: type(value).__name__ for key, value in row.items()}


def coerce_posted_date(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def fetch_jobspy_jobs(
    *, keywords: str, location: str, distance: int | None = 50,
    job_type: str | None = None, remote_preference: str | None = None,
    results_wanted: int = 10, hours_old: int | None = 168,
    enabled_sources: list[str] | None = None, country_indeed: str = "Canada",
    scrape_jobs_func: Any | None = None, provider_timeout_seconds: int | None = 45,
    execution_mode: str = "process",
    fetch_linkedin_description: bool = True,
    circuit_breaker: ProviderCircuitBreaker | None = None,
    on_provider_update: Any | None = None,
) -> dict[str, Any]:
    """Run a small, bounded set of independent provider requests concurrently.

    Real JobSpy calls run in killable child processes; concurrency is capped at
    two. Injected callables or explicit ``execution_mode="thread"`` use the
    legacy soft-timeout path and are labelled accordingly in diagnostics.
    """
    sources = [source for source in (enabled_sources or ["linkedin", "indeed"]) if source in JOBSPY_SOURCE_NAMES]
    if len(sources) <= 1:
        return _fetch_jobspy_jobs_serial(
            keywords=keywords, location=location, distance=distance, job_type=job_type,
            remote_preference=remote_preference, results_wanted=results_wanted,
            hours_old=hours_old, enabled_sources=sources, country_indeed=country_indeed,
            scrape_jobs_func=scrape_jobs_func, provider_timeout_seconds=provider_timeout_seconds,
            execution_mode=execution_mode,
            fetch_linkedin_description=fetch_linkedin_description,
            circuit_breaker=circuit_breaker,
            on_provider_update=on_provider_update,
        )
    combined: dict[str, Any] = {"jobs": [], "errors": {}, "source_counts": {}, "source_snapshots": {}, "source_diagnostics": {}}
    with ThreadPoolExecutor(max_workers=min(2, len(sources)), thread_name_prefix="jobspy-provider") as executor:
        if on_provider_update is not None:
            for source in sources:
                on_provider_update(source, {"jobs": [], "errors": {}, "source_diagnostics": {source: {"source": source, "state": "running", "provider_status": "running"}}})
        futures = {
            executor.submit(
                _fetch_jobspy_jobs_serial, keywords=keywords, location=location, distance=distance,
                job_type=job_type, remote_preference=remote_preference, results_wanted=results_wanted,
                hours_old=hours_old, enabled_sources=[source], country_indeed=country_indeed,
                scrape_jobs_func=scrape_jobs_func, provider_timeout_seconds=provider_timeout_seconds,
                execution_mode=execution_mode,
                fetch_linkedin_description=fetch_linkedin_description,
                circuit_breaker=circuit_breaker,
            ): source for source in sources
        }
        # Each worker has its own bounded provider call. Waiting here does not
        # serialize sources, and a finished provider's rows survive another
        # provider's failure.
        for future in as_completed(futures):
            source = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # defensive: worker normally diagnoses itself
                combined["errors"][source] = f"{type(exc).__name__}: {exc}"
                if on_provider_update is not None:
                    on_provider_update(source, {"jobs": [], "errors": {source: combined["errors"][source]}, "source_diagnostics": {source: {"source": source, "state": "failed", "provider_status": "failed", "error": combined["errors"][source]}}})
                continue
            combined["jobs"].extend(result.get("jobs", []))
            combined["errors"].update(result.get("errors", {}))
            combined["source_counts"][source] = int(result.get("source_counts", {}).get(source, 0) or 0)
            combined["source_snapshots"].update(result.get("source_snapshots", {}))
            diagnostic = result.get("source_diagnostics", {}).get(source)
            if diagnostic:
                combined["source_diagnostics"][source] = diagnostic
            if on_provider_update is not None:
                on_provider_update(source, {
                    **result,
                    "source_diagnostics": {source: diagnostic} if diagnostic else {},
                })
    return combined


def _fetch_jobspy_jobs_serial(
    *,
    keywords: str,
    location: str,
    distance: int | None = 50,
    job_type: str | None = None,
    remote_preference: str | None = None,
    results_wanted: int = 10,
    hours_old: int | None = 168,
    enabled_sources: list[str] | None = None,
    country_indeed: str = "Canada",
    scrape_jobs_func: Any | None = None,
    provider_timeout_seconds: int | None = 45,
    execution_mode: str = "process",
    fetch_linkedin_description: bool = True,
    circuit_breaker: ProviderCircuitBreaker | None = None,
    on_provider_update: Any | None = None,
) -> dict[str, Any]:
    """Fetch independently diagnosed JobSpy providers.

    ``source_diagnostics`` exposes stable evidence counters (raw, normalized,
    unique, URLs, descriptions, salary, and workplace evidence) plus a
    ``state`` of ``running``, ``working``, ``no_results``, ``partial``,
    ``blocked``, ``unavailable``, ``unsupported``, ``timed_out``, or
    ``circuit_open``.
    ``source_snapshots`` contains one lightweight snapshot per raw provider
    row and is deliberately not capped by the requested result count.
    """
    scrape_jobs = scrape_jobs_func or _load_scrape_jobs()
    sources = [source for source in (enabled_sources or ["linkedin", "indeed"]) if source in JOBSPY_SOURCE_NAMES]
    results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    source_counts = {source: 0 for source in sources}
    source_snapshots: dict[str, list[dict[str, Any]]] = {}
    source_diagnostics: dict[str, dict[str, Any]] = {
        source: {
            "source": source,
            "enabled": source in sources,
            "attempted": False,
            "request_params": {},
            "jobspy_version": get_jobspy_version(),
            "started_at": "",
            "ended_at": "",
            "duration_ms": 0,
            "raw_return_type": "",
            "raw_frame_row_count": 0,
            "raw_records_row_count": 0,
            "normalized_row_count": 0,
            "valid_normalized_jobs": 0,
            "date_filtered_row_count": 0,
            "date_filtered_removed_count": 0,
            "deduped_row_count": 0,
            "unique_job_count": 0,
            "duplicate_count": 0,
            "returned_to_frontend_row_count": 0,
            "original_url_count": 0,
            "description_available_count": 0,
            "description_complete_count": 0,
            "salary_evidence_count": 0,
            "address_evidence_count": 0,
            "state": "disabled",
            "provider_status": "disabled",
            "error_classification": "disabled",
            "success": False,
            "error_type": "",
            "error": "",
            "skipped_reason": "disabled",
            "warnings": [],
            "warnings_count": 0,
            "raw_source_snapshot_count": 0,
            "result_count": 0,
            "cached": False,
            "effective_country_indeed": country_indeed,
            "execution_mode": execution_mode,
            "process_pid": 0,
            "child_terminated": False,
        }
        for source in JOBSPY_SOURCE_NAMES
    }

    for source in sources:
        started = time.perf_counter()
        if on_provider_update is not None:
            on_provider_update(source, {"jobs": [], "errors": {}, "source_diagnostics": {source: {"source": source, "state": "running", "provider_status": "running"}}})
        started_at = datetime.now(timezone.utc).isoformat()
        source_diagnostics[source] = {
            "source": source,
            "enabled": True,
            "attempted": True,
            "request_params": {
                "keywords": keywords,
                "location": location,
                "distance": round(float(distance or 0) * 0.621371) if distance is not None else None,
                "distance_km": distance,
                "distance_unit": "miles",
                "job_type": job_type,
                "remote_preference": remote_preference,
                "results_wanted": results_wanted,
                "hours_old": hours_old,
                "enabled_sources": list(sources),
                "country_indeed": country_indeed,
                "site_name": JOBSPY_SOURCE_NAMES[source],
                "description_format": "markdown",
            },
            "jobspy_version": get_jobspy_version(),
            "started_at": started_at,
            "ended_at": "",
            "duration_ms": 0,
            "raw_return_type": "",
            "raw_frame_row_count": 0,
            "raw_records_row_count": 0,
            "normalized_row_count": 0,
            "valid_normalized_jobs": 0,
            "date_filtered_row_count": 0,
            "date_filtered_removed_count": 0,
            "deduped_row_count": 0,
            "unique_job_count": 0,
            "duplicate_count": 0,
            "returned_to_frontend_row_count": 0,
            "original_url_count": 0,
            "description_available_count": 0,
            "description_complete_count": 0,
            "salary_evidence_count": 0,
            "address_evidence_count": 0,
            "state": "running",
            "provider_status": "running",
            "error_classification": "",
            "success": False,
            "error_type": "",
            "error": "",
            "skipped_reason": "",
            "warnings": [],
            "warnings_count": 0,
            "raw_source_snapshot_count": 0,
            "result_count": 0,
            "cached": False,
            "effective_country_indeed": country_indeed,
            "execution_mode": execution_mode,
            "process_pid": 0,
            "child_terminated": False,
        }
        try:
            if circuit_breaker is not None and not circuit_breaker.allow(source):
                source_diagnostics[source].update({
                    "attempted": False,
                    "state": "circuit_open",
                    "provider_status": "circuit_open",
                    "error_classification": "circuit_open",
                    "skipped_reason": "circuit breaker open after repeated provider failures",
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                })
                continue
            with warnings.catch_warnings(record=True) as caught_warnings:
                warnings.simplefilter("always")
                scrape_kwargs = {
                    "site_name": JOBSPY_SOURCE_NAMES[source],
                    "search_term": keywords,
                    "description_format": "markdown",
                    "location": location,
                    # JobSpy expects miles; the application accepts kilometres.
                    "distance": round(float(distance or 0) * 0.621371) if distance is not None else None,
                    "is_remote": (remote_preference or "").lower() == "remote",
                    "job_type": job_type or None,
                    "results_wanted": results_wanted,
                    "country_indeed": country_indeed,
                    "hours_old": hours_old,
                    # Request the provider description when JobSpy supports it.
                    # JobSpy 1.4.1 uses fetch_description for Glassdoor and
                    # other providers; linkedin_fetch_description is only a
                    # deprecated compatibility alias for LinkedIn.
                    "fetch_description": True,
                    "linkedin_fetch_description": bool(fetch_linkedin_description),
                    "verbose": 0,
                }
                # JobSpy has no portable provider timeout parameter.  Run each
                # provider call behind a bounded future so one stalled source
                # becomes a partial failure instead of holding the HTTP request
                # forever.  The underlying provider cannot be force-killed, so
                # cancellation is best-effort and diagnostics retain the timeout.
                if scrape_jobs_func is None and execution_mode == "process":
                    isolated = run_isolated_provider(scrape_kwargs, provider_timeout_seconds or 45)
                    frame = isolated.get("rows", [])
                    isolated_frame_type = isolated.get("frame_type", "list")
                    source_diagnostics[source]["process_pid"] = int(isolated.get("pid") or 0)
                else:
                    # Injected test providers and explicit compatibility mode
                    # retain the historical soft timeout. Their threads cannot
                    # be forcibly killed; diagnostics make that mode visible.
                    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"jobspy-{source}")
                    future = executor.submit(scrape_jobs, **scrape_kwargs)
                    try:
                        frame = future.result(timeout=provider_timeout_seconds)
                    except FutureTimeoutError as exc:
                        future.cancel()
                        raise TimeoutError(f"{source} provider timed out after {provider_timeout_seconds}s") from exc
                    finally:
                        executor.shutdown(wait=False, cancel_futures=True)
                    isolated_frame_type = ""
            raw_type = isolated_frame_type or (type(frame).__name__ if frame is not None else "NoneType")
            raw_rows = frame_to_records(frame)
            normalized_rows: list[dict[str, Any]] = []
            snapshots: list[dict[str, Any]] = []
            for row in raw_rows:
                snapshots.append(
                    {
                        "source": source,
                        "title": clean(row.get("title")),
                        "company": clean(row.get("company")),
                        "location": clean(row.get("location")),
                        "date_posted": clean(row.get("date_posted") or row.get("date")),
                        "url": clean(row.get("job_url") or row.get("job_url_direct")),
                        "raw_field_types": raw_field_types(row),
                    }
                )
            for row in raw_rows:
                normalized = normalize_jobspy_row(row, fallback_source=source)
                if normalized["title"]:
                    source_counts[source] = source_counts.get(source, 0) + 1
                    normalized_rows.append(normalized)
            date_filtered_removed = 0
            returned_rows = normalized_rows
            if hours_old not in (None, 0):
                limit = max(int(hours_old or 0), 0)
                now = datetime.now(timezone.utc)
                returned_rows = []
                for normalized in normalized_rows:
                    posted_at = coerce_posted_date(normalized.get("posted_date"))
                    if posted_at is None:
                        returned_rows.append(normalized)
                        continue
                    if posted_at.tzinfo is None:
                        posted_at = posted_at.replace(tzinfo=timezone.utc)
                    age_hours = (now - posted_at).total_seconds() / 3600
                    if age_hours > limit:
                        date_filtered_removed += 1
                    else:
                        returned_rows.append(normalized)
            identities = {_job_identity(item) for item in normalized_rows}
            description_complete_count = sum(1 for item in normalized_rows if item.get("description"))
            salary_evidence_count = sum(
                1 for item in normalized_rows
                if item.get("salary_text") or item.get("salary_min") is not None or item.get("salary_max") is not None
            )
            address_evidence_count = sum(
                1 for item in normalized_rows
                if item.get("workplace_address") or item.get("workplace_postal_code") or item.get("workplace_alternatives")
            )
            source_snapshots[source] = snapshots
            source_diagnostics[source].update(
                {
                    "success": True,
                    "state": "working" if returned_rows else ("partial" if raw_rows else "no_results"),
                    "provider_status": "working" if returned_rows else ("partial" if raw_rows else "no_results"),
                    "error_classification": "",
                    "raw_return_type": raw_type,
                    "raw_frame_row_count": frame_row_count(frame),
                    "raw_records_row_count": len(raw_rows),
                    "normalized_row_count": len(normalized_rows),
                    "valid_normalized_jobs": len(normalized_rows),
                    "date_filtered_removed_count": date_filtered_removed,
                    "date_filtered_row_count": len(returned_rows),
                    "deduped_row_count": len(identities),
                    "unique_job_count": len(identities),
                    "duplicate_count": max(0, len(normalized_rows) - len(identities)),
                    "returned_to_frontend_row_count": len(returned_rows),
                    "original_url_count": sum(1 for item in normalized_rows if item.get("job_url")),
                    "description_available_count": description_complete_count,
                    "description_complete_count": description_complete_count,
                    "salary_evidence_count": salary_evidence_count,
                    "address_evidence_count": address_evidence_count,
                    "warnings": [str(item.message) for item in caught_warnings],
                    "warnings_count": len(caught_warnings),
                    "raw_source_snapshot_count": len(snapshots),
                    "result_count": len(returned_rows),
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                    "duration_ms": int(round((time.perf_counter() - started) * 1000)),
                }
            )
            source_counts[source] = len(returned_rows)
            if circuit_breaker is not None:
                circuit_breaker.record(source, source_diagnostics[source]["state"])
            results.extend(returned_rows)
        except Exception as exc:
            error_message = f"{type(exc).__name__}: {exc}"
            errors[source] = error_message
            provider_error_type = getattr(exc, "error_type", type(exc).__name__)
            source_diagnostics[source].update(
                {
                    "success": False,
                    "state": _provider_failure_state(exc),
                    "provider_status": _provider_failure_state(exc),
                    "error_classification": _provider_failure_state(exc),
                    "raw_return_type": "",
                    "raw_frame_row_count": 0,
                    "raw_records_row_count": 0,
                    "normalized_row_count": 0,
                    "valid_normalized_jobs": 0,
                    "date_filtered_removed_count": 0,
                    "date_filtered_row_count": 0,
                    "deduped_row_count": 0,
                    "unique_job_count": 0,
                    "duplicate_count": 0,
                    "returned_to_frontend_row_count": 0,
                    "original_url_count": 0,
                    "description_available_count": 0,
                    "description_complete_count": 0,
                    "salary_evidence_count": 0,
                    "address_evidence_count": 0,
                    "error_type": provider_error_type,
                    "error": error_message,
                    "child_terminated": bool(execution_mode == "process" and isinstance(exc, TimeoutError)),
                    "warnings": [],
                    "warnings_count": 0,
                    "raw_source_snapshot_count": 0,
                    "result_count": 0,
                    "ended_at": datetime.now(timezone.utc).isoformat(),
                    "duration_ms": int(round((time.perf_counter() - started) * 1000)),
                }
            )
        if on_provider_update is not None:
            provider_diagnostic = source_diagnostics.get(source)
            on_provider_update(source, {
                "jobs": [job for job in results if clean(job.get("source")).lower() == source],
                "errors": {source: errors[source]} if source in errors else {},
                "source_counts": {source: source_counts.get(source, 0)},
                "source_diagnostics": {source: provider_diagnostic} if provider_diagnostic else {},
            })
        if circuit_breaker is not None:
            circuit_breaker.record(source, source_diagnostics[source]["state"])

    return {
        "jobs": results,
        "errors": errors,
        "source_counts": source_counts,
        "source_diagnostics": source_diagnostics,
        "source_snapshots": source_snapshots,
    }


def normalize_jobspy_row(row: dict[str, Any], fallback_source: str = "") -> dict[str, Any]:
    fetched_at = datetime.now(timezone.utc).isoformat()
    source = clean(row.get("site") or row.get("source") or fallback_source)
    min_amount = number_or_none(row.get("min_amount"))
    max_amount = number_or_none(row.get("max_amount"))
    interval = clean(row.get("interval"))
    # JobSpy may omit currency even for a Canadian search.  Keep it unknown;
    # the search country is not evidence that the advertised pay is CAD.
    currency = clean(row.get("currency") or row.get("salary_currency"))
    salary_text = clean(row.get("salary"))
    salary_source = "missing"
    confidence = 0
    if not salary_text and (min_amount is not None or max_amount is not None):
        salary_text = salary_range_text(min_amount, max_amount, interval)
    if min_amount is not None or max_amount is not None:
        salary_source = "structured"
        confidence = 95
    elif salary_text:
        salary_source = "jobspy_text"
        confidence = 82

    job_url = clean(row.get("job_url") or row.get("job_url_direct"))
    direct_url = clean(row.get("job_url_direct") or row.get("job_url"))
    location = clean(row.get("location"))
    city = clean(row.get("city"))
    state = clean(row.get("state") or row.get("state_province"))
    description = clean(row.get("description"))
    remote_type = infer_remote_type(row)
    workplace_row = row
    # A provider location can be a legitimate advertised street address, but
    # a geographic label on a remote posting is not a workplace.  Keep the
    # provider's explicit workplace fields available while avoiding an
    # inferred commute destination from a remote location label.
    if remote_type == "Remote" and not any(clean(row.get(key)) for key in ("workplace_address", "address", "street_address", "office_address", "office_location")):
        workplace_row = {key: value for key, value in row.items() if key != "location"}
    workplace = extract_workplace_location(workplace_row, description, location or ", ".join([part for part in [city, state] if part]))
    required_skills, preferred_skills = extract_keyword_requirements(description)
    credentials = extract_explicit_credentials(description)
    benefits = extract_explicit_benefits(description)
    raw_status = clean(row.get("status") or row.get("posting_status")).lower()
    if row.get("is_closed") is True or raw_status in {"closed", "expired", "removed"}:
        posting_availability = "confirmed_closed"
    elif row.get("is_active") is True or raw_status in {"active", "open", "published"}:
        posting_availability = "verified_active"
    elif description and clean(row.get("date_posted") or row.get("date")) and job_url:
        posting_availability = "likely_active"
    else:
        posting_availability = "unverified"

    return {
        "source_job_id": clean(row.get("id") or row.get("job_id")),
        "title": clean(row.get("title")),
        "company": clean(row.get("company")),
        "location": workplace["display_location"] or location or ", ".join([part for part in [city, state] if part]),
        "provider_location": location or ", ".join([part for part in [city, state] if part]),
        "workplace_address": workplace["address"],
        "workplace_postal_code": workplace["postal_code"],
        "workplace_evidence": workplace["evidence"],
        "workplace_evidence_source": workplace["evidence_source"],
        "workplace_precision": workplace["precision"],
        "workplace_confidence": workplace["confidence"],
        "workplace_alternatives": workplace["alternatives"],
        "city": city,
        "state_province": state,
        "remote_type": remote_type,
        "arrangement_evidence": arrangement_evidence(row, description, remote_type, workplace["alternatives"]),
        "remote_classification_conflict": remote_classification_conflict(row),
        "job_type": clean(row.get("job_type")),
        "salary_min": min_amount,
        "salary_max": max_amount,
        "salary_interval": interval,
        "salary_currency": currency,
        "salary_text": salary_text,
        "salary_source": salary_source,
        "salary_confidence": confidence,
        "source": source,
        "job_url": job_url,
        "original_posting_url": job_url,
        "application_url": direct_url,
        "direct_application_url": direct_url,
        "description": description,
        "posting_availability": posting_availability,
        "posted_date": clean(row.get("date_posted")),
        "company_url": clean(row.get("company_url")),
        "experience_requirement": extract_experience_requirement(description),
        "required_skills": required_skills,
        "preferred_skills": preferred_skills,
        "credentials": credentials,
        "benefits": benefits,
        "fetched_at": fetched_at,
        "raw": row,
    }


def _load_scrape_jobs() -> Any:
    from jobspy import scrape_jobs

    return scrape_jobs


def _iter_rows(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if hasattr(frame, "to_dict"):
        return frame.to_dict("records")
    if isinstance(frame, list):
        return [item for item in frame if isinstance(item, dict)]
    return []


def clean(value: Any) -> str:
    if value is None:
        return ""
    if str(value) == "nan":
        return ""
    return str(value).strip()


def number_or_none(value: Any) -> float | None:
    try:
        if value is None or str(value) == "nan" or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def salary_range_text(min_amount: float | None, max_amount: float | None, interval: str) -> str:
    def format_amount(value: float | None) -> str:
        if value is None:
            return ""
        # JobSpy numeric values do not carry formatting metadata.  Keep cents
        # visible so 100772.50 cannot be presented as a truncated integer.
        return f"${value:,.2f}"

    left = format_amount(min_amount)
    right = format_amount(max_amount)
    amount = f"{left}-{right}" if left and right else left or right
    return f"{amount} {interval}".strip()


def _provider_remote_classification(row: dict[str, Any]) -> str:
    """Return a source-declared arrangement before reading free-form prose."""
    values = [row.get("remote_type"), row.get("work_arrangement"), row.get("remote_work_model")]
    for value in values:
        if isinstance(value, dict):
            value = " ".join(clean(value.get(key)) for key in ("type", "text", "label", "name"))
        lowered = clean(value).lower().replace("_", "-")
        if not lowered:
            continue
        if "hybrid" in lowered:
            return "Hybrid"
        if "remote" in lowered or lowered in {"telecommute", "work from home"}:
            return "Remote"
        if "on-site" in lowered or "onsite" in lowered or "in-person" in lowered:
            return "On-site"
    explicit = clean(row.get("is_remote")).lower()
    if explicit in {"true", "1", "yes"}:
        return "Remote"
    if explicit in {"false", "0", "no"}:
        return "On-site"
    return ""


def infer_remote_type(row: dict[str, Any]) -> str:
    provider_classification = _provider_remote_classification(row)
    source_arrangement = any(row.get(key) not in (None, "") for key in ("remote_type", "work_arrangement", "remote_work_model"))
    if provider_classification and source_arrangement:
        # JobSpy's source classification is stronger than incidental prose in
        # a full description.  For example, Indeed can label a posting Remote
        # while the description discusses hybrid scheduling in a generic or
        # stale paragraph.  Keep the source value and expose the conflict via
        # remote_classification_conflict().
        return provider_classification
    location = clean(row.get("location")).lower()
    description = clean(row.get("description")).lower()
    title = clean(row.get("title")).lower()
    provider_arrangement = clean(row.get("remote_type") or row.get("work_arrangement")).lower()
    text = " ".join([location, title, provider_arrangement, description])
    negative = bool(re.search(r"\b(?:not|no)\s+remote\b|remote\s*(?::|-)?\s*(?:no|false)\b|work\s+remotely\s*(?::|-)?\s*no\b|work\s+location\s*:\s*in\s+person\b|on[- ]site\s+only", text))
    positive = bool(re.search(r"\b(?:fully|100%|work(?:ing)?|position|role|job)\s+(?:is\s+)?remote\b|\bremote\s+(?:position|role|work|job|in\s+canada)\b|\bwork\s+from\s+home\b", text))
    explicit = clean(row.get("is_remote")).lower()
    if negative and explicit in {"true", "1", "yes"}:
        return "Unknown"
    if positive and explicit in {"false", "0", "no"}:
        return "Unknown"
    if negative:
        return "On-site"
    # A specific hybrid statement in the posting is stronger than JobSpy's
    # boolean is_remote flag, which is also used for hybrid source records.
    # Explicit provider work-model fields were handled above and remain the
    # highest-confidence source classification.
    if re.search(r"\bhybrid\b", description):
        return "Hybrid"
    if isinstance(row.get("is_remote"), bool):
        return "Remote" if row.get("is_remote") else "On-site"
    if explicit in {"true", "1", "yes"}:
        return "Remote"
    if explicit in {"false", "0", "no"}:
        return "On-site"
    if "hybrid" in text or provider_arrangement == "hybrid":
        return "Hybrid"
    if "on-site" in text or "onsite" in text:
        return "On-site"
    if extract_workplace_alternatives(row, description) and re.search(
        r"\b(?:work\s+locations?|workplaces?|child\s*care\s+centres?|centres?\s+for\s+early\s+development|"
        r"float\s+(?:between|across|among)|work\s+at\s+(?:the|our|these)|based\s+at)\b",
        text,
        re.I,
    ):
        return "On-site"
    if positive:
        return "Remote"
    return "Unknown"


def remote_classification_conflict(row: dict[str, Any]) -> str:
    location = clean(row.get("location")).lower()
    description = clean(row.get("description")).lower()
    title = clean(row.get("title")).lower()
    arrangement = clean(row.get("remote_type") or row.get("work_arrangement")).lower()
    content = " ".join([location, title, arrangement, description])
    negative = bool(re.search(r"\b(?:not|no)\s+remote\b|remote\s*(?::|-)?\s*(?:no|false)\b|work\s+remotely\s*(?::|-)?\s*no\b|work\s+location\s*:\s*in\s+person\b|on[- ]site\s+only", content))
    positive = bool(re.search(r"\b(?:fully|100%|work(?:ing)?|position|role|job)\s+(?:is\s+)?remote\b|\bremote\s+(?:position|role|work|job|in\s+canada)\b|\bwork\s+from\s+home\b", content))
    explicit = _provider_remote_classification(row)
    description_hybrid = bool(re.search(r"\bhybrid\b", description))
    description_remote = bool(re.search(r"\bremote\b", description))
    if explicit == "Remote" and description_hybrid:
        return "provider_remote_conflicts_with_description_hybrid_evidence"
    if explicit == "Hybrid" and description_remote and not description_hybrid:
        return "provider_hybrid_conflicts_with_description_remote_evidence"
    if explicit == "On-site" and description_remote and not description_hybrid:
        return "provider_on_site_conflicts_with_description_remote_evidence"
    if negative and explicit == "Remote":
        return "provider_remote_conflicts_with_explicit_on_site_evidence"
    if positive and explicit == "On-site":
        return "provider_on_site_conflicts_with_explicit_remote_evidence"
    return ""


POSTAL_PATTERN = r"[A-Z]\d[A-Z][ -]?\d[A-Z]\d"
STREET_PATTERN = re.compile(
    r"\b\d{1,6}\s+[A-Z0-9][A-Za-z0-9.'-]*(?:\s+[A-Za-z0-9.'-]+){0,6}\s+"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Drive|Dr\.?|Boulevard|Blvd\.?|Way|"
    r"Parkway|Pkwy\.?|Crescent|Cres\.?|Court|Ct\.?|Lane|Ln\.?|Trail|Highway|Hwy\.?|"
    r"Terrace|Ter\.?|Place|Pl\.?|Square|Sq\.?|Circle|Cir\.?|Gate|Gardens?|Garden|"
    r"Manor|Mews|Path|Row|Quay)(?:\s+(?:North|South|East|West|N|S|E|W))?\b",
    re.I,
)
STREET_TYPE_PATTERN = re.compile(
    r"\b(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Drive|Dr\.?|Boulevard|Blvd\.?|Way|"
    r"Parkway|Pkwy\.?|Crescent|Cres\.?|Court|Ct\.?|Lane|Ln\.?|Trail|Highway|Hwy\.?|"
    r"Terrace|Ter\.?|Place|Pl\.?|Square|Sq\.?|Circle|Cir\.?|Gate|Gardens?|Garden|"
    r"Manor|Mews|Path|Row|Quay)(?:\s+(?:North|South|East|West|N|S|E|W))?\b",
    re.I,
)
WORKPLACE_CUE = re.compile(
    r"\b(?:work(?:place|\s+locations?)?|job\s+locations?|locations?|sites?|centres?|centers?|office|"
    r"based|located|report(?:ing)?\s+to|float\s+(?:between|across|among)|work\s+at)\b",
    re.I,
)
NON_WORKPLACE_CUE = re.compile(r"\b(?:headquarters|corporate|mailing|registered)\s+(?:address|office)?\b", re.I)
WORKPLACE_LABEL_CUE = re.compile(
    r"\b(?:location|work\s+location|our\s+centre|our\s+center|located\s+at|worksite|campus|"
    r"centre\s+address|center\s+address|reporting\s+location|based\s+at)\b\s*[:\-]?",
    re.I,
)
EARLY_CHILDHOOD_FACILITY_CUE = re.compile(
    r"\b(?:day\s*care|daycare|child\s*care|childcare|early\s+(?:learning|childhood)|"
    r"preschool|nursery|kindergarten)\b",
    re.I,
)


def _plain_location_text(value: str) -> str:
    """Convert HTML/Markdown location prose to deterministic plain text."""
    value = unescape(clean(value))
    # Never treat executable page chrome as job-description evidence.  This is
    # especially important for Cloudflare challenge payloads, which commonly
    # contain strings that happen to match Canadian postal-code syntax.
    value = re.sub(r"<!--.*?-->", " ", value, flags=re.I | re.S)
    value = re.sub(r"<\s*(?:script|style|noscript|template|svg|canvas)\b[^>]*>.*?<\s*/\s*(?:script|style|noscript|template|svg|canvas)\s*>", " ", value, flags=re.I | re.S)
    value = re.sub(r"\b(?:__cf\$cv\$params|cf-chl-|challenge-platform|turnstile|cloudflare)\b[^\n]*", " ", value, flags=re.I)
    value = re.sub(r"<\s*br\s*/?>", "\n", value, flags=re.I)
    value = re.sub(r"</\s*(?:p|div|li|h[1-6]|tr|td|section)\s*>", "\n", value, flags=re.I)
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", value)
    return re.sub(r"[ \t]+", " ", value).strip()


def _json_location_values(value: Any) -> list[dict[str, Any]]:
    """Find JobPosting location objects in raw provider/JSON-LD metadata."""
    found: list[dict[str, Any]] = []
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("{") or raw.startswith("["):
            try:
                return _json_location_values(json.loads(raw))
            except (TypeError, ValueError, json.JSONDecodeError):
                return []
        return found
    if isinstance(value, list):
        for item in value:
            found.extend(_json_location_values(item))
        return found
    if not isinstance(value, dict):
        return found
    type_value = value.get("@type") or value.get("type")
    types = " ".join(type_value) if isinstance(type_value, list) else clean(type_value)
    if "jobposting" in types.lower():
        location_value = value.get("jobLocation") or value.get("job_location") or value.get("location")
        found.extend(_json_location_values({"job_location": location_value}))
    for key, item in value.items():
        if key.lower() in {"joblocation", "job_location", "location", "workplacelocation", "structured_location"}:
            if isinstance(item, (dict, list)):
                found.extend(_structured_location_item(item, "JobPosting JSON-LD"))
        elif isinstance(item, (dict, list, str)) and key.lower() in {"raw", "provider_raw_json", "metadata", "jsonld", "structured_data"}:
            found.extend(_json_location_values(item))
    return found


def _structured_location_item(value: Any, evidence_source: str) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    items = value if isinstance(value, list) else [value]
    for item in items:
        if not isinstance(item, dict):
            continue
        address = item.get("address") if isinstance(item.get("address"), dict) else item
        street = clean(address.get("streetAddress") or address.get("street_address") or address.get("street"))
        locality = clean(address.get("addressLocality") or address.get("city") or address.get("locality"))
        region = clean(address.get("addressRegion") or address.get("province") or address.get("state"))
        postal = clean(address.get("postalCode") or address.get("postal_code") or address.get("postcode"))
        parts = [part for part in (street, locality, region, postal) if part]
        if not parts:
            continue
        values.append({
            "address": ", ".join(parts), "postal_code": postal.upper().replace("-", " "),
            "precision": "street address" if street else "postal code" if postal else "city",
            "confidence": 98 if street else 90 if postal else 70,
            "evidence": ", ".join(parts), "evidence_source": evidence_source,
            "extraction_method": "json_ld", "assignment_status": "confirmed",
        })
    return values


def _has_standalone_facility_context(text: str, match: re.Match[str], context_hint: str = "") -> bool:
    """Allow facility-nearby address evidence, without broad guessing.

    Some provider descriptions preserve a daycare's title/header and address
    but omit labels such as ``Location:``.  A standalone address line paired
    with an early-childhood facility title, or an inline ``daycare ... at
    <address>`` sentence, is useful evidence.  Conversational contact text,
    corporate offices and mailing addresses remain excluded.
    """
    nearby = text[max(0, match.start() - 180):min(len(text), match.end() + 100)]
    if NON_WORKPLACE_CUE.search(nearby) or re.search(r"\b(?:contact|call|email)\b", nearby, re.I):
        return False
    line_start = max(text.rfind("\n", 0, match.start()) + 1, text.rfind("|", 0, match.start()) + 1)
    line_end_candidates = [value for value in (text.find("\n", match.end()), text.find("|", match.end())) if value >= 0]
    line_end = min(line_end_candidates) if line_end_candidates else len(text)
    line = text[line_start:line_end].strip(" -•;:")
    standalone_address = line.startswith(match.group(0)) and len(line) <= 180
    facility_context = bool(EARLY_CHILDHOOD_FACILITY_CUE.search(context_hint) or EARLY_CHILDHOOD_FACILITY_CUE.search(nearby))
    inline_workplace_phrase = bool(re.search(r"\b(?:at|located\s+at|based\s+at|work(?:s|site)?\s+(?:at|from))\b", nearby, re.I))
    return bool(facility_context and (standalone_address or inline_workplace_phrase))


def _text_workplace_values(text: str, evidence_source: str = "description advertised workplace", context_hint: str = "") -> list[dict[str, Any]]:
    """Extract labelled street/postal worksite evidence from plain text."""
    text = _plain_location_text(text)
    candidates: list[dict[str, Any]] = []
    street_matches = list(STREET_PATTERN.finditer(text))
    for index, match in enumerate(street_matches):
        nearby = text[max(0, match.start() - 260):min(len(text), match.end() + 160)]
        if NON_WORKPLACE_CUE.search(nearby):
            continue
        label_match = WORKPLACE_LABEL_CUE.search(text[max(0, match.start() - 220):match.start()])
        facility_context = _has_standalone_facility_context(text, match, context_hint)
        if not label_match and not WORKPLACE_CUE.search(text[max(0, match.start() - 220):match.start()]) and not facility_context:
            continue
        address, evidence = _address_evidence(text, match, street_matches[index + 1].start() if index + 1 < len(street_matches) else None)
        postal = re.search(POSTAL_PATTERN, text[match.end():min(len(text), match.end() + 100)], re.I)
        if postal and postal.group(0).upper().replace("-", " ") not in address.upper():
            address = f"{address}, {postal.group(0).upper().replace('-', ' ')}"
            evidence = clean(text[max(0, match.start() - 120):postal.end()])
        if any(clean(item.get("address")).lower() == address.lower() for item in candidates):
            continue
        candidates.append({
            "address": address, "postal_code": postal.group(0).upper().replace("-", " ") if postal else "",
            "precision": "street address", "confidence": 95 if label_match else 82,
            "evidence": evidence, "evidence_source": evidence_source,
            "extraction_method": "labelled_text",
            "assignment_status": "candidate_requires_owner_confirmation" if facility_context and not label_match else "confirmed",
        })
    for match in re.finditer(POSTAL_PATTERN, text, re.I):
        context = text[max(0, match.start() - 180):min(len(text), match.end() + 100)]
        if not WORKPLACE_LABEL_CUE.search(context) or NON_WORKPLACE_CUE.search(context):
            continue
        postal = match.group(0).upper().replace("-", " ")
        if any(clean(item.get("postal_code")).upper() == postal for item in candidates):
            continue
        candidates.append({
            "address": postal, "postal_code": postal, "precision": "postal code", "confidence": 88,
            "evidence": clean(context), "evidence_source": evidence_source,
            "extraction_method": "labelled_text", "assignment_status": "confirmed",
        })
    return candidates


def _structured_workplace_values(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Read explicit JobPosting-style locations, never employer metadata."""
    fields = ("job_location", "job_posting_location", "structured_location", "workplace_location", "locations")
    values: list[dict[str, Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        if not isinstance(value, dict):
            return
        address = value.get("address") if isinstance(value.get("address"), dict) else value
        street = clean(address.get("streetAddress") or address.get("street_address") or address.get("street"))
        locality = clean(address.get("addressLocality") or address.get("city") or address.get("locality"))
        region = clean(address.get("addressRegion") or address.get("state") or address.get("province"))
        postal = clean(address.get("postalCode") or address.get("postal_code") or address.get("zipCode"))
        country = clean(address.get("addressCountry") or address.get("country"))
        if isinstance(country, dict):
            country = clean(country.get("name") or country.get("value"))
        parts = [part for part in (street, locality, region, postal) if part]
        if parts:
            values.append({
                "address": ", ".join(parts),
                "postal_code": postal.upper().replace("-", " "),
                "precision": "street address" if street else "postal code" if postal else "city",
                "confidence": 98 if street else 90 if postal else 70,
                "evidence": ", ".join(parts),
                "evidence_source": "provider structured JobPosting location",
                "assignment_status": "confirmed",
            })

    for field in fields:
        visit(row.get(field))
    # JobSpy/provider adapters sometimes retain JSON-LD or nested raw
    # metadata under provider_raw_json/raw. Inspect only those structured
    # containers; employer/company metadata is intentionally ignored.
    for field in ("raw", "provider_raw_json", "metadata", "structured_data", "jsonld"):
        for item in _json_location_values(row.get(field)):
            if item not in values:
                values.append(item)
    return values


def _address_evidence(description: str, match: re.Match[str], next_start: int | None = None) -> tuple[str, str]:
    end_limit = min(len(description), next_start if next_start is not None else match.end() + 120)
    tail = description[match.end():end_limit]
    postal = re.search(POSTAL_PATTERN, tail, re.I)
    end = match.end() + postal.end() if postal else match.end()
    start = match.start()
    line_start = max(description.rfind("\n", 0, start) + 1, description.rfind("|", 0, start) + 1)
    line_end_candidates = [value for value in (description.find("\n", end), description.find("|", end)) if value >= 0]
    line_end = min(line_end_candidates) if line_end_candidates else end
    evidence = clean(description[line_start:max(end, line_end)]).strip(" -•;|")
    if len(evidence) > 260:
        evidence = clean(description[max(line_start, start - 80):end])
    address = clean(description[start:end]).strip(" ,;-")
    return address, evidence or address


def _workplace_address_parts(address: str) -> tuple[str, str]:
    """Return a street/unit identity while ignoring appended city text."""
    raw = clean(address)
    match = STREET_PATTERN.search(raw)
    if match:
        value = match.group(0)
        first_street_type = STREET_TYPE_PATTERN.search(value)
        if first_street_type:
            value = value[:first_street_type.end()]
        trailing = raw[match.end():]
        # Preserve unit/suite identity; it can distinguish genuinely
        # different workplaces in the same building.
        unit = re.search(r"\b(?:suite|unit|apt\.?|apartment|#)\s*[A-Za-z0-9-]+", trailing, re.I)
        if unit:
            value = f"{value} {unit.group(0)}"
    else:
        value = raw
    value = re.sub(r"[^a-z0-9#]+", " ", value.casefold()).strip()
    replacements = {
        "street": "st", "avenue": "ave", "road": "rd", "drive": "dr",
        "boulevard": "blvd", "place": "pl", "court": "ct", "lane": "ln",
        "west": "w", "east": "e", "north": "n", "south": "s",
    }
    value = " ".join(replacements.get(part, part) for part in value.split())
    postal = re.search(POSTAL_PATTERN, raw, re.I)
    normalized_postal = re.sub(r"[^a-z0-9]", "", postal.group(0).casefold()) if postal else ""
    return (value, normalized_postal) if match else ("", normalized_postal)


def _same_workplace_address(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_street, left_postal = _workplace_address_parts(clean(left.get("address")))
    right_street, right_postal = _workplace_address_parts(clean(right.get("address")))
    left_postal = left_postal or re.sub(r"[^a-z0-9]", "", clean(left.get("postal_code")).casefold())
    right_postal = right_postal or re.sub(r"[^a-z0-9]", "", clean(right.get("postal_code")).casefold())
    if left_street and right_street:
        return left_street == right_street and not (left_postal and right_postal and left_postal != right_postal)
    return bool(left_postal and right_postal and left_postal == right_postal)


def _merge_workplace_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate equivalent extraction results without choosing branches."""
    merged: list[dict[str, Any]] = []
    for candidate in candidates:
        match = next((item for item in merged if _same_workplace_address(item, candidate)), None)
        if match is None:
            merged.append(dict(candidate))
            continue
        candidate_postal = clean(candidate.get("postal_code"))
        match_postal = clean(match.get("postal_code"))
        if candidate_postal and not match_postal:
            match["postal_code"] = candidate_postal
        if len(clean(candidate.get("address"))) > len(clean(match.get("address"))):
            match["address"] = candidate.get("address")
        if int(candidate.get("confidence") or 0) > int(match.get("confidence") or 0):
            match["confidence"] = candidate.get("confidence")
        evidence_candidates = [match, candidate]
        strongest = max(evidence_candidates, key=lambda item: (int(item.get("confidence") or 0), len(clean(item.get("evidence")))))
        for key in ("evidence", "evidence_source", "extraction_method"):
            if clean(strongest.get(key)):
                match[key] = strongest.get(key)
        statuses = {clean(match.get("assignment_status")), clean(candidate.get("assignment_status"))}
        if "candidate_requires_owner_confirmation" in statuses:
            match["assignment_status"] = "candidate_requires_owner_confirmation"
        elif "advertised_alternative" in statuses:
            match["assignment_status"] = "advertised_alternative"
    return merged


def extract_workplace_alternatives(row: dict[str, Any], description: str, provider_location: str = "") -> list[dict[str, Any]]:
    """Return every explicit advertised workplace without choosing an assigned site."""
    provider_location = clean(provider_location or row.get("location") or row.get("provider_location"))
    supplied = row.get("workplace_alternatives")
    if isinstance(supplied, list):
        candidates = [dict(item) for item in supplied if isinstance(item, dict) and clean(item.get("address") or item.get("postal_code"))]
    else:
        candidates = []
    structured = _structured_workplace_values(row)
    for item in structured:
        if not any(clean(existing.get("address")).lower() == clean(item.get("address")).lower() for existing in candidates):
            candidates.append(item)
    raw_fields = [(key, clean(row.get(key))) for key in ("workplace_address", "address", "street_address", "office_address", "office_location", "location", "location_header", "title_header")]
    field_key, field_value = next(
        ((key, value) for key, value in raw_fields if value and (key != "location" or STREET_PATTERN.search(value) or re.search(POSTAL_PATTERN, value, re.I))),
        ("", ""),
    )
    if field_value:
        postal_match = re.search(POSTAL_PATTERN, field_value, re.I)
        provider_candidate = {
            "address": field_value,
            "postal_code": postal_match.group(0).upper() if postal_match else clean(row.get("postal_code") or row.get("zip_code")),
            "precision": "street address" if STREET_PATTERN.search(field_value) else "postal code" if postal_match else "city",
            "confidence": 95 if STREET_PATTERN.search(field_value) else 88 if postal_match else 65,
            "evidence": field_value,
            "evidence_source": "provider location" if field_key == "location" else "provider field",
            "assignment_status": "confirmed",
        }
        if not any(clean(item.get("address")).lower() == field_value.lower() for item in candidates):
            candidates.append(provider_candidate)
    plain_description = _plain_location_text(description or "")
    context_hint = " ".join(clean(row.get(key)) for key in ("title", "provider_title", "title_header") if clean(row.get(key)))
    text_candidates = _text_workplace_values(plain_description, context_hint=context_hint)
    # Keep both extraction passes until the shared merge below so a richer
    # second pass can supply the postal code/evidence for the same site.
    candidates.extend(text_candidates)
    matches = list(STREET_PATTERN.finditer(plain_description))
    for index, match in enumerate(matches):
        context = plain_description[max(0, match.start() - 180):match.start()]
        # Provider/PDF descriptions often flatten a workplace list onto one
        # line.  Evaluate each address against its nearby evidence instead of
        # allowing an unrelated cue elsewhere in the posting to authorize all
        # street-shaped numbers.
        nearby_context = plain_description[max(0, match.start() - 240):min(len(plain_description), match.end() + 80)]
        if NON_WORKPLACE_CUE.search(nearby_context[-150:]):
            continue
        facility_context = _has_standalone_facility_context(plain_description, match, context_hint)
        if not WORKPLACE_CUE.search(context) and not facility_context:
            continue
        address, evidence = _address_evidence(plain_description, match, matches[index + 1].start() if index + 1 < len(matches) else None)
        postal_match = re.search(POSTAL_PATTERN, address, re.I)
        candidate = {
            "address": address,
            "postal_code": postal_match.group(0).upper() if postal_match else "",
            "precision": "street address",
            "confidence": 95,
            "evidence": evidence,
            "evidence_source": "description advertised workplace",
            "assignment_status": "candidate_requires_owner_confirmation" if facility_context else "confirmed",
        }
        candidates.append(candidate)
    candidates = _merge_workplace_candidates(candidates)
    if len(candidates) > 1:
        for item in candidates:
            item["assignment_status"] = "advertised_alternative"
    # Preserve the legacy display contract for a description-only postal code:
    # keep the provider's city/region alongside the postal evidence, without
    # fabricating a street address.
    for item in candidates:
        if clean(item.get("precision")).lower() == "postal code" and clean(item.get("address")) == clean(item.get("postal_code")) and provider_location:
            item["address"] = provider_location if clean(item.get("postal_code")).lower() in provider_location.lower() else f"{provider_location}, {item.get('postal_code')}"
    return candidates


def extract_workplace_location(row: dict[str, Any], description: str, provider_location: str) -> dict[str, Any]:
    """Preserve alternatives and populate legacy fields only for one confirmed site."""
    alternatives = extract_workplace_alternatives(row, description, provider_location)
    if len(alternatives) > 1:
        return {
            "display_location": provider_location or f"{len(alternatives)} advertised workplace alternatives",
            "address": "", "postal_code": "", "evidence": "", "evidence_source": "",
            "precision": "multiple alternatives", "confidence": 95, "alternatives": alternatives,
        }
    if alternatives:
        item = alternatives[0]
        legacy_address_match = STREET_PATTERN.search(clean(item.get("address")))
        explicitly_labelled = bool(re.match(r"\s*(?:work\s+)?location\s*:", clean(item.get("evidence")), re.I))
        preserve_provider_value = clean(item.get("evidence_source")) == "provider location"
        legacy_address = clean(item.get("address")) if explicitly_labelled or preserve_provider_value else clean(legacy_address_match.group(0)) if legacy_address_match else clean(item.get("address"))
        return {
            "display_location": clean(item.get("address")) or provider_location,
            "address": legacy_address, "postal_code": clean(item.get("postal_code")),
            "evidence": clean(item.get("evidence")), "evidence_source": clean(item.get("evidence_source")),
            "precision": clean(item.get("precision")), "confidence": int(item.get("confidence") or 0),
            "alternatives": alternatives,
        }
    postal_match = re.search(POSTAL_PATTERN, description or "", re.I)
    if postal_match:
        context_start = max(0, postal_match.start() - 180)
        context = clean((description or "")[context_start:postal_match.end()])
        if re.search(r"\b(?:work\s+location|location|commute|relocate|hybrid(?:\s+remote)?\s+in|based\s+in|located\s+in)\b", context, re.I):
            postal = postal_match.group(0).upper().replace("-", " ")
            evidence_start = max(0, description.rfind("\n", context_start, postal_match.start()) + 1)
            evidence = clean(description[evidence_start:postal_match.end()]).strip(" -•;|")
            display = provider_location
            if postal.lower() not in display.lower():
                display = f"{display}, {postal}" if display else postal
            return {
                "display_location": display, "address": display, "postal_code": postal,
                "evidence": evidence or context, "evidence_source": "description advertised postal code",
                "precision": "postal code", "confidence": 88, "alternatives": [],
            }
    postal = clean(row.get("postal_code") or row.get("zip_code") or row.get("workplace_postal_code"))
    if not postal:
        provider_postal = re.search(POSTAL_PATTERN, provider_location or "", re.I)
        postal = provider_postal.group(0).upper().replace("-", " ") if provider_postal else ""
    return {
        "display_location": provider_location, "address": "", "postal_code": postal,
        "evidence": "", "evidence_source": "", "precision": "postal code" if postal else ("city" if provider_location else "unknown"),
        "confidence": 88 if postal else (65 if provider_location else 0), "alternatives": [],
    }


SECTION_HEADINGS = [
    ("required", r"what\s+you\s+need\s+to\s+succeed|what\s+we(?:'re|\s+are|’re)\s+looking\s+for|"
                 r"required\s+qualifications?|minimum\s+qualifications?|requirements?|what\s+you\s+bring|"
                 r"who\s+you\s+are|your\s+background|core\s+skills(?:\s+and\s+experience)?|"
                 r"skills\s*(?:,\s*|and\s+)?experience\s*(?:&|and)\s*requirements?"),
    ("preferred", r"preferred\s+qualifications?|preferred|nice\s+to\s+have|bonus|assets?"),
    ("unclassified", r"technologies\s+that\s+we\s+use(?:\s*\([^)]*\))?|our\s+core\s+stack\s+includes|"
                     r"why\s+join\s+us|perks?\s*(?:&|and)\s*benefits?|about\s+(?:us|the\s+company)|"
                     r"equal\s+employment\s+opportunity|additional\s+notes"),
]


def _section_markers(description: str) -> list[tuple[int, str, str]]:
    markers = []
    for importance, pattern in SECTION_HEADINGS:
        # ATS HTML frequently drops both heading tags and the colon, leaving
        # strings such as "What you need to succeed - Git" or
        # "Preferred qualifications Kubernetes".  Require a sentence/line
        # boundary before a heading so ordinary prose is not promoted, while
        # accepting colon, bullet, line, and flattened title-to-value joins.
        heading_pattern = (
            rf"(?im)(?:^|(?<=[.!?]))\s*(?P<heading>{pattern})\b\s*:??"
            rf"(?=$|[\n:•*-]|\s+[A-Z0-9])"
        )
        for match in re.finditer(heading_pattern, description or ""):
            heading = clean(match.group("heading"))
            markers.append((match.start("heading"), importance, heading))
    return sorted(markers)


def requirement_phrase_evidence(description: str, phrases: tuple[str, ...]) -> tuple[str, str]:
    """Classify all phrase occurrences; explicit required evidence wins."""
    markers = _section_markers(description)
    observations: list[tuple[str, str]] = []
    for phrase in phrases:
        pattern = r"(?<![a-z0-9])" + r"\s+".join(re.escape(part) for part in phrase.split()) + r"(?![a-z0-9])"
        for match in re.finditer(pattern, description or "", re.I):
            preceding = [item for item in markers if item[0] < match.start()]
            importance = preceding[-1][1] if preceding else "unclassified"
            context = clean((description or "")[max(0, match.start() - 170):min(len(description), match.end() + 170)])
            # Provider HTML is often flattened.  Keep wording overrides inside
            # the current section so an earlier "you'll be exposed to" stack
            # cannot leak across a later required-section heading.
            section_start = preceding[-1][0] if preceding else 0
            before = clean((description or "")[max(section_start, match.start() - 170):match.start()]).lower()
            if re.search(r"\b(?:preferred|nice\s+to\s+have|bonus|asset)\b", before):
                importance = "preferred"
            elif re.search(r"\b(?:not\s+required|you\s+will\s+be\s+exposed\s+to|technologies\s+that\s+we\s+use)\b", before):
                importance = "unclassified"
            elif re.search(r"\b(?:must|required|proficien(?:t|cy)|strong\s+[^.]{0,70}\s+skills?|hands-on\s+experience|experience\s+(?:with|using)|you\s+build\s+with)\b", before):
                importance = "required"
            observations.append((importance, context))
    for wanted in ("required", "preferred", "unclassified"):
        evidence = next((snippet for importance, snippet in observations if importance == wanted), "")
        if evidence:
            return wanted, evidence
    return "unclassified", ""


KEYWORD_CAPABILITIES = [
    ("full-stack development", ("full-stack development", "full stack development")),
    ("python", ("python",)), ("react", ("react",)), ("redux", ("redux",)),
    ("postgresql", ("postgresql", "postgres")), ("aws", ("aws",)),
    ("ai api/model experience", ("ai apis/models", "ai apis", "ai models")),
    ("agentic coding tools", ("ai coding agents", "agentic coding tool", "claude code", "cursor")),
    ("agile project management tools", ("agile project management tools",)),
    ("git", ("git",)), ("typescript", ("typescript",)), ("nodejs", ("nodejs", "node.js")),
    ("nestjs", ("nestjs",)), ("javascript", ("javascript",)), ("java", ("java",)),
    ("go", ("golang",)), ("c++", ("c++",)), ("c#", ("c#",)),
    ("kubernetes", ("kubernetes",)), ("docker", ("docker",)), ("sql", ("sql",)),
    ("api", ("apis", "api")),
]


def extract_keyword_requirements(description: str) -> tuple[str, str]:
    required, preferred = [], []
    for canonical, phrases in KEYWORD_CAPABILITIES:
        importance, evidence = requirement_phrase_evidence(description, phrases)
        if not evidence:
            continue
        target = required if importance == "required" else preferred if importance == "preferred" else None
        if target is not None and canonical not in target:
            target.append(canonical)
    # An explicit AI-API capability is not also a generic API requirement.
    if "ai api/model experience" in required and "api" in required:
        required.remove("api")
    if "ai api/model experience" in preferred and "api" in preferred:
        preferred.remove("api")
    return ", ".join(required), ", ".join(preferred)


def _evidence_records(description: str, patterns: list[tuple[str, str]]) -> list[dict[str, Any]]:
    records = []
    for category, pattern in patterns:
        for match in re.finditer(pattern, description or "", re.I):
            value = clean(match.group(0)).strip(" .;•-")
            if value and value.lower() not in {clean(item["value"]).lower() for item in records}:
                records.append({"value": value, "category": category, "evidence": value, "confidence": 90})
    return records


def extract_explicit_credentials(description: str) -> list[dict[str, Any]]:
    return _evidence_records(description, [
        ("education", r"\b(?:bachelor(?:’|')?s?|master(?:’|')?s?)\s+degree\b[^.;\n]{0,110}"),
        ("education", r"\b(?:diploma|degree)\s+in\s+early\s+childhood\s+education\b[^.;\n]{0,90}"),
        ("registration", r"\b(?:registered|registration|good\s+standing)\s+with\s+(?:the\s+)?(?:Ontario\s+)?College\s+of\s+(?:Early\s+Childhood\s+Educators|ECE)\b[^.;\n]{0,90}"),
        ("safety", r"\b(?:standard\s+)?first\s+aid(?:\s+and|/|\s*,\s*)\s*CPR(?:\s+(?:level\s+)?[A-C])?\b"),
    ])


def extract_explicit_benefits(description: str) -> list[dict[str, Any]]:
    """Extract only employee perks, retaining a nearby source excerpt.

    A bare word such as ``dental`` is not a benefit: employer marketing can
    discuss dental-insurance products or technology.  Each candidate therefore
    needs an employment-perk context (or a benefit heading immediately before
    it) before it becomes structured data.
    """
    patterns = [
        ("time off", r"\b(?:generous\s+)?PTO(?:\s*[-:]\s*\d+\s+vacation\s+days)?\b"),
        ("time off", r"\bpaid\s+time\s+off\b"),
        ("time off", r"\b(?:\d+|one|two|three|four|five|six)\s+weeks?\s+of\s+vacation\b"),
        ("time off", r"\b(?:winter|company|office|paid)\s+holidays?\s+(?:office\s+)?closure\b"),
        ("health", r"\bdental\s+(?:and\s+)?vision\s+(?:benefits?|coverage|plan)\b|\bvision\s+(?:and\s+)?dental\s+(?:benefits?|coverage|plan)\b|\b(?:health\s+and\s+)?dental\s+(?:benefits?|coverage|plan)\b|\bextended\s+health(?:\s+benefits?)?\b"),
        ("health", r"\bdental\b|\bvision\b"),
        ("development", r"\btuition\s+reimbursement\b|\btuition\s+assistance\b"),
        ("family", r"\bon[- ]site\s+(?:childcare|child\s+care)\b|\bon[- ]site\s+daycare\b"),
        ("health", r"\bcomprehensive\s+benefits(?:\s+plan|\s+program)?\b[^.;\n]{0,100}"),
        ("health", r"\bhealth\s+care\s+spending\s+account\b"),
        ("family", r"\bparental\s+leave\s+top-up\b"),
        ("equity", r"\bstock\s+options?(?:\s+plan)?\b"),
        ("development", r"\b(?:learning\s+and\s+development|L&D|professional\s+development)\s+budget\b"),
        ("development", r"\bAI\s+tooling\s+budget\b"),
        ("equipment", r"\bMacBook\b[^.;\n]{0,90}\bequipment\b"),
        ("time off", r"\b\d+\s+personal\s+days\b"),
    ]
    records: list[dict[str, Any]] = []
    for category, pattern in patterns:
        for match in re.finditer(pattern, description or "", re.I):
            excerpt = benefit_source_excerpt(description, match.start(), match.end())
            if not excerpt:
                continue
            value = clean(match.group(0)).strip(" .;•-")
            existing_values = [clean(item["value"]).lower() for item in records]
            if value and not any(value.lower() == existing or value.lower() in existing for existing in existing_values):
                records.append({"value": value, "category": category, "evidence": excerpt, "confidence": 90})
    return records


def benefit_source_excerpt(description: str, start: int, end: int) -> str:
    """Return a bounded employee-benefit sentence or an empty string."""
    text_value = description or ""
    sentence_start = max(text_value.rfind(".", 0, start), text_value.rfind("\n", 0, start), text_value.rfind(";", 0, start)) + 1
    sentence_end_candidates = [index for index in (text_value.find(".", end), text_value.find("\n", end), text_value.find(";", end)) if index >= 0]
    sentence_end = min(sentence_end_candidates) if sentence_end_candidates else min(len(text_value), end + 180)
    sentence = clean(text_value[sentence_start:sentence_end]).strip(" •-:")
    nearby_heading = clean(text_value[max(0, start - 240):start])
    context = f"{nearby_heading} {sentence}".lower()
    product_context = re.search(r"\b(?:our|the)\s+(?:product|product suite|platform|technology|service)s?\b|\binsurance\s+(?:product|policy|solution)\b", sentence, re.I)
    benefit_context = re.search(
        r"\b(?:benefits?|perks?|why\s+join|we\s+(?:offer|provide|cover)|employees?|team members?|vacation|pto|parental|stock\s+option|spending\s+account|personal\s+days|holiday\s+closure|budget|equipment)\b",
        context,
    )
    if product_context and not re.search(r"\b(?:employee|employment|perks?|benefits?\s+(?:plan|program|include))\b", context):
        return ""
    if not benefit_context:
        return ""
    return sentence[:240]


def arrangement_evidence(row: dict[str, Any], description: str, remote_type: str, alternatives: list[dict[str, Any]]) -> str:
    explicit = clean(row.get("remote_type") or row.get("work_arrangement"))
    if explicit:
        return f"Provider arrangement: {explicit}"
    patterns = {
        "Hybrid": r"\bhybrid\b[^.;\n]{0,150}",
        "Remote": r"\b(?:fully|100%)?\s*remote\b[^.;\n]{0,150}|\bwork\s+from\s+home\b[^.;\n]{0,120}",
        "On-site": r"\b(?:on[- ]site|in[- ]person|work\s+at\s+(?:the|our|these)|float\s+(?:between|across|among))\b[^.;\n]{0,150}",
    }
    match = re.search(patterns.get(remote_type, r"$^"), description or "", re.I)
    if match:
        return clean(match.group(0))
    if remote_type == "On-site" and alternatives:
        return "Posting explicitly advertises physical workplace alternatives."
    return ""


def extract_experience_requirement(description: str) -> str:
    # Reuse the evidence-aware parser so company-history prose such as
    # "For 30 years, we've..." cannot become a job requirement. Prefer a
    # classified required range, then preferred, then explicitly ambiguous
    # wording while preserving the original matched phrase.
    from seniority import extract_experience_ranges

    required, preferred, ambiguous = extract_experience_ranges(description or "")
    # Ambiguous numeric prose (for example, children's age ranges) must not be
    # surfaced as a job requirement.  Downstream seniority analysis retains
    # that evidence separately for review.
    candidates = required or preferred
    if not candidates:
        return ""
    strongest = max(candidates, key=lambda item: (item.minimum or 0, item.maximum or item.minimum or 0))
    return strongest.text


def extract_keyword_text(description: str) -> str:
    keywords = ["python", "javascript", "flask", "react", "sql", "aws", "azure", "cloud", "api", "dashboard", "automation"]
    lowered = (description or "").lower()
    return ", ".join([keyword for keyword in keywords if keyword in lowered])
