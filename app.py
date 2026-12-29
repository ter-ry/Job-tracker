from __future__ import annotations

import csv
import copy
import ipaddress
from collections import Counter
import difflib
import hashlib
import html
import importlib.metadata
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import socket
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import zipfile
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.etree import ElementTree
import platform
import warnings

from docx import Document
from docx.oxml.ns import qn
from flask import Flask, Response, current_app, g, has_app_context, jsonify, render_template, request, send_file

from grounding import (
    PDF_CORRUPTION_MESSAGE,
    TECHNICAL_TERMS,
    build_candidate_evidence,
    classify_supported_skills,
    classify_keyword_dump_reason,
    contains_contact_details,
    contains_resume_section_heading,
    build_keywords_score_report,
    build_tailoring_coverage_report,
    apply_tailoring_requirement_overrides,
    evidence_has_generation_source,
    is_corrupted_text,
    job_keywords,
    normalize_keyword,
    normalize_tailoring_requirement,
    rank_resume_bullets_for_requirement,
    stable_hash as grounding_hash,
    supporting_snippets,
    validate_cover_letter_output,
    validate_generated_content,
)
from semantic_matching import MODEL_DOWNLOAD_SIZE, MODEL_NAME, analyze_resume_match, extract_resume_evidence
from seniority import DETECTED_LEVELS, SENIORITY_LEVELS, analyze_job_seniority, explicit_professional_years, score_seniority_fit
from ollama_client import OllamaConfig, build_ollama_health_report, ollama_profile_defaults, request_json_completion
from sources.jobspy_source import (
    arrangement_evidence,
    extract_explicit_benefits,
    extract_explicit_credentials,
    extract_keyword_requirements,
    extract_workplace_alternatives,
    extract_workplace_location,
    fetch_jobspy_jobs,
    requirement_phrase_evidence,
    normalize_indeed_source_id,
)
from sources.ats_source import fetch_employer_direct_jobs
from sources.provider_runtime import ProviderCircuitBreaker
from tailoring import generate_tailored_resume_draft
from tailoring_pipeline import (
    build_cover_letter_paragraphs,
    build_tailoring_plan,
    classify_phrase,
    minimal_resume_substitution,
    rank_job_requirements,
    short_join,
    validate_minimal_substitution,
)
from werkzeug.utils import secure_filename
from db.migrations import run_migrations
from profile_store import CandidateProfileStore
from services.document_generation import DocumentGenerationService
from resume_layout import compare_docx_layout, export_docx_to_pdf
from version import APP_NAME, APP_VERSION, GITHUB_REPOSITORY, normalize_semver, semver_key


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("JOB_TRACKER_DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "jobs.sqlite"
SQLITE_BUSY_TIMEOUT_MS = 30_000
ECE_WORKFLOW_ENVIRONMENT_VARIABLE = "JOB_TRACKER_ECE_ENABLED"
_DATABASE_INIT_LOCK = threading.RLock()
_INITIALIZED_DATABASE_PATH: Path | None = None


def ece_workflow_enabled() -> bool:
    """Return whether the reversible multi-applicant ECE workflow is enabled.

    The default is deliberately SWE-only.  Installations can reactivate the
    preserved ECE implementation with ``JOB_TRACKER_ECE_ENABLED=1`` before
    starting Flask or the discovery worker.
    """
    return text(os.environ.get(ECE_WORKFLOW_ENVIRONMENT_VARIABLE)).lower() in {"1", "true", "yes", "on"}
_LAST_MIGRATION_BACKUP: Path | None = None
_ACTIVE_DISCOVERY_SEARCHES: set[str] = set()
_ACTIVE_DISCOVERY_SEARCHES_LOCK = threading.Lock()
_ASYNC_DISCOVERY_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="discovery-search")
_ASYNC_DISCOVERY_LOCK = threading.Lock()
MAX_FETCH_BYTES = 1_200_000
MAX_AUTOMATIC_INDEED_WORKPLACE_FETCHES = 5
# Google remains a backend compatibility key for historical diagnostics, but
# is intentionally not exposed as a selectable source in the UI.
DISCOVERY_SOURCES = ["linkedin", "indeed", "zip_recruiter", "glassdoor", "employer_direct"]
# These are the provider controls exposed by the current Discover workflow.
# Keep progress state explicit for selected and unselected providers alike.
DISCOVERY_PROGRESS_SOURCES = ["indeed", "glassdoor", "employer_direct"]
GENERATED_APPLICATIONS_DIRNAME = "generated_applications"
SEMANTIC_CACHE_DIRNAME = "semantic_cache"
RESTORABLE_SHORTLIST_STATUSES = {"Archived", "Rejected", "Saved", "Drafting"}
PREPARATION_STATUSES = {"queued", "preparing", "ready_for_review", "approved", "skipped", "failed"}
PREPARATION_LEASE_MINUTES = 10
PREPARATION_LEASE_RENEW_SECONDS = 30

TAILORING_AI_JOBS: dict[str, dict[str, Any]] = {}
TAILORING_AI_JOBS_LOCK = threading.Lock()
TAILORING_AI_INFERENCE_SLOT = threading.BoundedSemaphore(1)
TAILORING_AI_JOB_RETENTION_SECONDS = 600

# Discovery list endpoints are read far more often than individual job details.
# Keep derived résumé matching in a bounded process-local cache.  The key includes
# all job/profile inputs that affect the result, so edits or profile changes cannot
# reuse stale qualification evidence after a restart or within a running process.
QUALIFICATION_CACHE_VERSION = "discovery-qualification-v3"
QUALIFICATION_CACHE_LIMIT = 512
_QUALIFICATION_CACHE: dict[str, dict[str, Any]] = {}
_RESUME_EVIDENCE_CACHE: dict[str, list[dict[str, Any]]] = {}
_QUALIFICATION_TERMS_CACHE: dict[str, list[dict[str, Any]]] = {}
_EVIDENCE_MATCH_CACHE: dict[str, tuple[str, str, int]] = {}

DISCOVERY_SCORE_WEIGHTS = {
    "skill_match": 35,
    "role_fit": 20,
    "seniority_fit": 10,
    "salary": 10,
    "distance_work_arrangement": 10,
    "recency": 10,
    "source_quality": 5,
}

DISCOVERY_REMOTE_DISTANCE_RULES = {"remote_first", "remote_after_local", "remote_zero"}

DISCOVERY_DATE_WINDOWS = {
    "24h": 1,
    "3d": 3,
    "7d": 7,
    "14d": 14,
    "30d": 30,
    "any": 0,
}

# Keep the public diagnostics field stable for existing API clients.  The
# database itself is now tracked independently by the migration runner.
APP_SCHEMA_VERSION = 1
CURRENT_DB_SCHEMA_VERSION = 14
DEFAULT_ACTIVE_VACANCY_DAYS = 14
# Retention remains an opt-in migration because the owner requires complete
# historical Inbox visibility until the reversible policy is approved.
DISCOVERY_RETENTION_ENABLED = False
DISCOVERY_DEBUG_SNAPSHOT_LIMIT = 25
GEOCODING_FAILURE_CACHE_SECONDS = 15 * 60
DISCOVERY_TASK_NAME = "Job Tracker Discovery"
# Discovery is interactive.  These are wall-clock budgets, not promises that
# an uncooperative upstream scraper can be force-stopped.
DISCOVERY_PROVIDER_TIMEOUT_SECONDS = 20
DISCOVERY_OVERALL_TIMEOUT_SECONDS = 75
DISCOVERY_MIN_PROVIDER_BUDGET_SECONDS = 3
TESTED_DEPENDENCY_VERSIONS = {
    "python-jobspy": "1.4.1",
    "pandas": "2.3.3",
    "numpy": "1.26.3",
}

CANADIAN_POSTAL_CODE_RE = re.compile(r"^[ABCEGHJ-NPRSTV-Z]\d[ABCEGHJ-NPRSTV-Z][ ]?\d[ABCEGHJ-NPRSTV-Z]\d$", re.I)
CANADIAN_POSTAL_CODE_EXTRACT_RE = re.compile(r"\b([ABCEGHJ-NPRSTV-Z]\d[ABCEGHJ-NPRSTV-Z][ ]?\d[ABCEGHJ-NPRSTV-Z]\d)\b", re.I)
PROVINCE_LOOKUP = {
    "ontario": "Ontario",
    "on": "Ontario",
    "quebec": "Quebec",
    "qc": "Quebec",
    "british columbia": "British Columbia",
    "bc": "British Columbia",
    "alberta": "Alberta",
    "ab": "Alberta",
    "manitoba": "Manitoba",
    "mb": "Manitoba",
    "saskatchewan": "Saskatchewan",
    "sk": "Saskatchewan",
    "nova scotia": "Nova Scotia",
    "ns": "Nova Scotia",
    "new brunswick": "New Brunswick",
    "nb": "New Brunswick",
    "newfoundland and labrador": "Newfoundland and Labrador",
    "nl": "Newfoundland and Labrador",
    "pei": "Prince Edward Island",
    "prince edward island": "Prince Edward Island",
    "pe": "Prince Edward Island",
    "yukon": "Yukon",
    "yt": "Yukon",
    "northwest territories": "Northwest Territories",
    "nt": "Northwest Territories",
    "nunavut": "Nunavut",
    "nu": "Nunavut",
}
PROVINCE_CODE_BY_NAME = {
    province.lower(): code.upper()
    for code, province in PROVINCE_LOOKUP.items()
    if len(code) <= 3
}

DISCOVERY_SEARCH_DEPTHS = {
    "quick": {"per_source_cap": 25, "total_cap": 50, "days": 3},
    "standard": {"per_source_cap": 100, "total_cap": 200, "days": 14},
    "thorough": {"per_source_cap": 250, "total_cap": 500, "days": 30},
}

STATUSES = ["Discovered", "Saved", "shortlisted", "Drafting", "Applied", "Interview", "Offer", "Rejected", "Archived"]

ROLE_TYPES = [
    "full-stack developer",
    "software developer",
    "cloud support",
    "technical support engineer",
    "implementation specialist",
    "analyst",
    "intern",
    "new grad",
    "other",
]
ACTIONABLE_DISCOVERY_ROLE_FAMILIES = {"software developer", "full-stack developer", "new grad"}


def get_package_version(package_name: str) -> str:
    try:
        return importlib.metadata.version(package_name)
    except Exception:
        return ""


def get_git_commit() -> str:
    git_exe = shutil.which("git") or shutil.which("git.exe")
    if not git_exe:
        return ""
    try:
        completed = subprocess.run([git_exe, "-C", str(BASE_DIR), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    except Exception:
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def collect_environment_diagnostics() -> dict[str, Any]:
    git_commit = get_git_commit()
    cwd = os.getcwd()
    return {
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
        "repository": GITHUB_REPOSITORY,
        "git_commit": git_commit,
        "active_git_commit": git_commit,
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "os": platform.platform(),
        "jobspy_version": get_package_version("python-jobspy"),
        "pandas_version": get_package_version("pandas"),
        "numpy_version": get_package_version("numpy"),
        "sqlite_db_path": str(DB_PATH),
        "schema_version": APP_SCHEMA_VERSION,
        "active_database_schema_version": CURRENT_DB_SCHEMA_VERSION,
        "cwd": cwd,
        "working_directory": cwd,
        "discovery_cache_path": str(DB_PATH),
        "discovery_debug_path": str(DATA_DIR / "discovery_debug"),
    }


def warn_on_dependency_mismatch() -> None:
    current = collect_environment_diagnostics()
    mismatches = []
    current_key_map = {
        "python-jobspy": "jobspy_version",
        "pandas": "pandas_version",
        "numpy": "numpy_version",
    }
    for package, tested in TESTED_DEPENDENCY_VERSIONS.items():
        installed = current.get(current_key_map.get(package, f"{package.replace('-', '_')}_version"), "")
        if installed and installed != tested:
            mismatches.append(f"{package}={installed} (tested {tested})")
    if mismatches:
        warnings.warn("Dependency version mismatch: " + ", ".join(mismatches), RuntimeWarning, stacklevel=2)

SCORING_WEIGHTS = {
    "skills": 30,
    "responsibilities": 20,
    "location": 15,
    "salary": 10,
    "seniority": 15,
    "role": 10,
}

REWARD_KEYWORDS = [
    "python",
    "javascript",
    "flask",
    "react",
    "sql",
    "cloud",
    "aws",
    "azure",
    "dashboards",
    "dashboard",
    "automation",
    "scraping",
    "apis",
    "api",
    "internal tools",
    "reporting",
    "business systems",
    "technical support engineer",
    "implementation specialist",
    "full-stack developer",
    "full stack developer",
    "cloud support",
    "analyst",
]

ROLE_KEYWORDS = [
    "junior",
    "intern",
    "internship",
    "new grad",
    "entry level",
    "full-stack",
    "full stack",
    "cloud support",
    "technical support engineer",
    "implementation specialist",
    "analyst",
    "software developer",
    "software engineer",
    "developer",
]

LOCATION_KEYWORDS = ["toronto", "remote", "hybrid", "gta", "ontario", "canada"]

# Search vocabulary is intentionally occupation-oriented rather than tied to a
# résumé or one provider's keyword expansion.  The advertised title is the
# source of truth for an exact title match; description text alone never makes
# a posting an exact match.
OCCUPATION_TITLE_SYNONYMS = {
    "software developer": [
        "software developer", "software engineer", "full stack developer",
        "full-stack developer", "full stack engineer", "full-stack engineer",
        "frontend developer", "front-end developer", "frontend engineer", "front-end engineer",
        "backend developer", "back-end developer", "backend engineer", "back-end engineer",
        "web developer", "web engineer", "application developer", "application engineer",
        "python developer", "javascript developer",
    ],
    "early childhood educator": [
        "registered early childhood educator", "registered early childhood education",
        "early childhood educator", "early childhood education", "ece", "rece",
        "childcare educator", "child care educator", "preschool teacher",
        "daycare educator", "early years educator",
    ],
}

PENALTY_KEYWORDS = [
    "senior",
    "5+ years",
    "6+ years",
    "7+ years",
    "advanced algorithms",
    "competitive programming",
    "distributed systems at scale",
    "data structures and algorithms",
    "unpaid",
    "commission only",
    "commission-only",
]

CODING_RISK_KEYWORDS = [
    "leetcode",
    "hackerrank",
    "codility",
    "advanced algorithms",
    "competitive programming",
    "data structures",
    "whiteboard",
]

EFFORT_KEYWORDS = ["portfolio", "take-home", "cover letter required", "assessment", "work sample"]

COMMON_QUESTIONS = [
    "Why are you interested in this role?",
    "Why this company?",
    "Tell us about your relevant experience.",
    "Are you legally authorized to work in Canada?",
    "What are your salary expectations?",
    "When can you start?",
    "Anything else you want us to know?",
]

JOB_COLUMNS = {
    "company": "TEXT NOT NULL DEFAULT ''",
    "title": "TEXT NOT NULL DEFAULT ''",
    "location": "TEXT NOT NULL DEFAULT ''",
    "url": "TEXT NOT NULL DEFAULT ''",
    "source": "TEXT NOT NULL DEFAULT ''",
    "salary": "TEXT NOT NULL DEFAULT ''",
    "salary_original_text": "TEXT NOT NULL DEFAULT ''",
    "salary_midpoint": "INTEGER NOT NULL DEFAULT 0",
    "salary_listed": "INTEGER NOT NULL DEFAULT 0",
    "deadline": "TEXT NOT NULL DEFAULT ''",
    "fit_score": "INTEGER NOT NULL DEFAULT 0",
    "overall_score": "INTEGER NOT NULL DEFAULT 0",
    "status": "TEXT NOT NULL DEFAULT 'Saved'",
    "notes": "TEXT NOT NULL DEFAULT ''",
    "date_added": "TEXT NOT NULL DEFAULT ''",
    "date_applied": "TEXT NOT NULL DEFAULT ''",
    "job_description": "TEXT NOT NULL DEFAULT ''",
    "remote_type": "TEXT NOT NULL DEFAULT ''",
    "role_type": "TEXT NOT NULL DEFAULT ''",
    "seniority_level": "TEXT NOT NULL DEFAULT ''",
    "distance_km": "INTEGER NOT NULL DEFAULT 0",
    "distance_confidence": "INTEGER NOT NULL DEFAULT 0",
    "distance_radius_status": "TEXT NOT NULL DEFAULT ''",
    "distance_origin_label": "TEXT NOT NULL DEFAULT ''",
    "distance_origin_precision": "TEXT NOT NULL DEFAULT ''",
    "distance_origin_status": "TEXT NOT NULL DEFAULT ''",
    "required_skills": "TEXT NOT NULL DEFAULT ''",
    "preferred_skills": "TEXT NOT NULL DEFAULT ''",
    "responsibilities": "TEXT NOT NULL DEFAULT ''",
    "application_url": "TEXT NOT NULL DEFAULT ''",
    "source_links_json": "TEXT NOT NULL DEFAULT '[]'",
    "skills_match_score": "INTEGER NOT NULL DEFAULT 0",
    "role_match_score": "INTEGER NOT NULL DEFAULT 0",
    "location_score": "INTEGER NOT NULL DEFAULT 0",
    "remote_score": "INTEGER NOT NULL DEFAULT 0",
    "salary_score": "INTEGER NOT NULL DEFAULT 0",
    "seniority_score": "INTEGER NOT NULL DEFAULT 0",
    "coding_risk_score": "INTEGER NOT NULL DEFAULT 0",
    "application_effort_score": "INTEGER NOT NULL DEFAULT 0",
    "score_breakdown": "TEXT NOT NULL DEFAULT '{}'",
    "salary_min": "INTEGER NOT NULL DEFAULT 0",
    "salary_max": "INTEGER NOT NULL DEFAULT 0",
    "salary_interval": "TEXT NOT NULL DEFAULT ''",
    "salary_advertised_min": "REAL NOT NULL DEFAULT 0",
    "salary_advertised_max": "REAL NOT NULL DEFAULT 0",
    "salary_advertised_midpoint": "REAL NOT NULL DEFAULT 0",
    "salary_annual_min": "INTEGER NOT NULL DEFAULT 0",
    "salary_annual_max": "INTEGER NOT NULL DEFAULT 0",
    "salary_annual_midpoint": "INTEGER NOT NULL DEFAULT 0",
    "salary_currency": "TEXT NOT NULL DEFAULT 'CAD'",
    "salary_source": "TEXT NOT NULL DEFAULT 'missing'",
    "salary_confidence": "INTEGER NOT NULL DEFAULT 0",
    "source_job_id": "TEXT NOT NULL DEFAULT ''",
    "provider_company": "TEXT NOT NULL DEFAULT ''",
    "provider_location": "TEXT NOT NULL DEFAULT ''",
    "workplace_address": "TEXT NOT NULL DEFAULT ''",
    "workplace_postal_code": "TEXT NOT NULL DEFAULT ''",
    "workplace_evidence": "TEXT NOT NULL DEFAULT ''",
    "workplace_evidence_source": "TEXT NOT NULL DEFAULT ''",
    "workplace_precision": "TEXT NOT NULL DEFAULT ''",
    "workplace_confidence": "INTEGER NOT NULL DEFAULT 0",
    "workplace_alternatives_json": "TEXT NOT NULL DEFAULT '[]'",
    "credentials_json": "TEXT NOT NULL DEFAULT '[]'",
    "benefits_json": "TEXT NOT NULL DEFAULT '[]'",
    "arrangement_evidence": "TEXT NOT NULL DEFAULT ''",
    "remote_classification_conflict": "TEXT NOT NULL DEFAULT ''",
    "provider_raw_json": "TEXT NOT NULL DEFAULT '{}'",
    "provider_title": "TEXT NOT NULL DEFAULT ''",
    "data_quality_flags": "TEXT NOT NULL DEFAULT '[]'",
    "posted_date": "TEXT NOT NULL DEFAULT ''",
    "date_shortlisted": "TEXT NOT NULL DEFAULT ''",
    "resume_docx_path": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_docx_path": "TEXT NOT NULL DEFAULT ''",
    "resume_generation_status": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_generation_status": "TEXT NOT NULL DEFAULT ''",
    "resume_generation_error": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_generation_error": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_generation_warning": "TEXT NOT NULL DEFAULT ''",
    "generation_error": "TEXT NOT NULL DEFAULT ''",
    "generated_at": "TEXT NOT NULL DEFAULT ''",
    "profile_updated_at": "TEXT NOT NULL DEFAULT ''",
    "discovery_first_seen_at": "TEXT NOT NULL DEFAULT ''",
    "discovery_last_seen_at": "TEXT NOT NULL DEFAULT ''",
    "discovery_archived_at": "TEXT NOT NULL DEFAULT ''",
    "discovery_archive_reason": "TEXT NOT NULL DEFAULT ''",
    "discovery_seen_count": "INTEGER NOT NULL DEFAULT 0",
    "discovery_state": "TEXT NOT NULL DEFAULT ''",
    "discovery_last_search_id": "INTEGER NOT NULL DEFAULT 0",
    "remote_eligibility": "TEXT NOT NULL DEFAULT 'unknown'",
    "remote_eligibility_explanation": "TEXT NOT NULL DEFAULT ''",
    "discovery_salary_filter_status": "TEXT NOT NULL DEFAULT ''",
    "qualification_match_score": "INTEGER NOT NULL DEFAULT 0",
    "application_priority_score": "INTEGER NOT NULL DEFAULT 0",
    "opportunity_score": "INTEGER NOT NULL DEFAULT 0",
    "opportunity_score_reasons": "TEXT NOT NULL DEFAULT '[]'",
    "posting_availability": "TEXT NOT NULL DEFAULT 'unverified'",
    "description_source": "TEXT NOT NULL DEFAULT ''",
    "description_fetched_at": "TEXT NOT NULL DEFAULT ''",
    "last_verified_at": "TEXT NOT NULL DEFAULT ''",
    "discovery_remote_preference": "TEXT NOT NULL DEFAULT ''",
    "discovery_location_scope": "TEXT NOT NULL DEFAULT ''",
    "remote_search_eligible": "TEXT NOT NULL DEFAULT ''",
    "discovery_occupation": "TEXT NOT NULL DEFAULT ''",
    "discovery_search_keywords": "TEXT NOT NULL DEFAULT ''",
    "discovery_distance_origin_input": "TEXT NOT NULL DEFAULT ''",
    "discovery_resolved_origin": "TEXT NOT NULL DEFAULT ''",
    "discovery_geographic_match_mode": "TEXT NOT NULL DEFAULT ''",
    "discovery_distance": "INTEGER NOT NULL DEFAULT 0",
    "discovery_employment_status": "TEXT NOT NULL DEFAULT ''",
    "discovery_employment_evidence": "TEXT NOT NULL DEFAULT ''",
    "discovery_profile_independent": "INTEGER NOT NULL DEFAULT 0",
    "candidate_profile_id": "INTEGER NOT NULL DEFAULT 0",
    "discovery_search_mode": "TEXT NOT NULL DEFAULT ''",
    "title_match_mode": "TEXT NOT NULL DEFAULT 'related'",
    "occupation_match_type": "TEXT NOT NULL DEFAULT 'uncertain'",
    "title_match_score": "INTEGER NOT NULL DEFAULT 0",
    # Discovery assessments are versioned by each search and refreshed on a
    # repeat source identity. They are additive columns so schema version 14
    # and its rollback-compatible migration contract remain unchanged.
    "discovery_result_category": "TEXT NOT NULL DEFAULT ''",
    "discovery_result_reason": "TEXT NOT NULL DEFAULT ''",
    "recommendation_eligible": "INTEGER NOT NULL DEFAULT 0",
    "qualification_fit_seniority": "TEXT NOT NULL DEFAULT '{}'",
    "experience_requirements": "TEXT NOT NULL DEFAULT '{}'",
    "technical_compatibility": "TEXT NOT NULL DEFAULT '{}'",
    "qualification_fit_label": "TEXT NOT NULL DEFAULT ''",
    "qualification_fit_score": "INTEGER NOT NULL DEFAULT 0",
    "qualification_fit_reasons": "TEXT NOT NULL DEFAULT '[]'",
    "application_priority_reasons": "TEXT NOT NULL DEFAULT '[]'",
    "qualification_fit_matched_requirements": "TEXT NOT NULL DEFAULT '[]'",
    "qualification_fit_missing_requirements": "TEXT NOT NULL DEFAULT '[]'",
    "qualification_fit_partial_requirements": "TEXT NOT NULL DEFAULT '[]'",
    "qualification_evidence_profile_id": "TEXT NOT NULL DEFAULT ''",
    "qualification_evidence_profile_name": "TEXT NOT NULL DEFAULT ''",
    "qualification_evidence_source": "TEXT NOT NULL DEFAULT ''",
    "warnings": "TEXT NOT NULL DEFAULT '[]'",
    "salary_evidence_text": "TEXT NOT NULL DEFAULT ''",
    "salary_ambiguity": "TEXT NOT NULL DEFAULT ''",
    "distance_type": "TEXT NOT NULL DEFAULT 'unknown'",
    "commute_status": "TEXT NOT NULL DEFAULT 'unavailable'",
    "commute_source": "TEXT NOT NULL DEFAULT ''",
    "commute_distance_km": "REAL NOT NULL DEFAULT 0",
    "commute_duration_minutes": "REAL NOT NULL DEFAULT 0",
    "commute_calculated_at": "TEXT NOT NULL DEFAULT ''",
    "commute_assumption": "TEXT NOT NULL DEFAULT ''",
    "possible_duplicate": "INTEGER NOT NULL DEFAULT 0",
    "possible_duplicate_job_id": "INTEGER NOT NULL DEFAULT 0",
    "canonical_job_id": "INTEGER NOT NULL DEFAULT 0",
    "canonical_reconciliation_id": "TEXT NOT NULL DEFAULT ''",
}

PROFILE_COLUMNS = {
    "name": "TEXT NOT NULL DEFAULT ''",
    "email": "TEXT NOT NULL DEFAULT ''",
    "phone": "TEXT NOT NULL DEFAULT ''",
    "location": "TEXT NOT NULL DEFAULT ''",
    "home_location_original": "TEXT NOT NULL DEFAULT ''",
    "home_location_normalized": "TEXT NOT NULL DEFAULT ''",
    "home_location_query": "TEXT NOT NULL DEFAULT ''",
    "home_location_latitude": "TEXT NOT NULL DEFAULT ''",
    "home_location_longitude": "TEXT NOT NULL DEFAULT ''",
    "home_location_provider": "TEXT NOT NULL DEFAULT ''",
    "home_location_confidence": "TEXT NOT NULL DEFAULT ''",
    "home_location_precision": "TEXT NOT NULL DEFAULT ''",
    "home_location_geocoded_at": "TEXT NOT NULL DEFAULT ''",
    "home_location_status": "TEXT NOT NULL DEFAULT ''",
    "home_location_error": "TEXT NOT NULL DEFAULT ''",
    "preferred_roles": "TEXT NOT NULL DEFAULT ''",
    "preferred_locations": "TEXT NOT NULL DEFAULT ''",
    "work_authorization": "TEXT NOT NULL DEFAULT ''",
    "key_skills": "TEXT NOT NULL DEFAULT ''",
    "projects": "TEXT NOT NULL DEFAULT ''",
    "education": "TEXT NOT NULL DEFAULT ''",
    "work_experience": "TEXT NOT NULL DEFAULT ''",
    "resume_text": "TEXT NOT NULL DEFAULT ''",
    "resume_docx_template_path": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_template": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_docx_template_path": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_template_status": "TEXT NOT NULL DEFAULT ''",
    "cover_letter_no_dashes": "TEXT NOT NULL DEFAULT 'true'",
    "ollama_enabled": "TEXT NOT NULL DEFAULT 'false'",
    "ollama_base_url": "TEXT NOT NULL DEFAULT 'http://127.0.0.1:11434'",
    "ollama_model": "TEXT NOT NULL DEFAULT 'qwen3:4b'",
    "ollama_timeout_seconds": "TEXT NOT NULL DEFAULT '120'",
    "ollama_max_output_tokens": "TEXT NOT NULL DEFAULT '1200'",
    "ollama_max_prompt_chars": "TEXT NOT NULL DEFAULT '24000'",
    "target_seniority_levels": "TEXT NOT NULL DEFAULT 'entry_level,junior,intermediate'",
    "maximum_required_years": "TEXT NOT NULL DEFAULT '3'",
    "willing_to_apply_to_stretch_roles": "TEXT NOT NULL DEFAULT 'true'",
    "management_roles_allowed": "TEXT NOT NULL DEFAULT 'false'",
}

EVIDENCE_COLUMNS = {
    "source_kind": "TEXT NOT NULL DEFAULT 'profile'",
    "source_field": "TEXT NOT NULL DEFAULT ''",
    "source_label": "TEXT NOT NULL DEFAULT ''",
    "content": "TEXT NOT NULL DEFAULT ''",
    "content_hash": "TEXT NOT NULL DEFAULT ''",
    "approved": "INTEGER NOT NULL DEFAULT 1",
    "review_notes": "TEXT NOT NULL DEFAULT ''",
    "job_id": "INTEGER NOT NULL DEFAULT 0",
}

RESUME_VARIANT_COLUMNS = {
    "job_id": "INTEGER NOT NULL DEFAULT 0",
    "section": "TEXT NOT NULL DEFAULT ''",
    "source_text": "TEXT NOT NULL DEFAULT ''",
    "proposed_text": "TEXT NOT NULL DEFAULT ''",
    "job_requirement": "TEXT NOT NULL DEFAULT ''",
    "confidence": "INTEGER NOT NULL DEFAULT 0",
    "approved": "INTEGER NOT NULL DEFAULT 0",
    "review_notes": "TEXT NOT NULL DEFAULT ''",
}


def create_app() -> Flask:
    app = Flask(__name__)
    warn_on_dependency_mismatch()

    @app.before_request
    def ensure_database() -> None:
        # Bootstrap is guarded and happens once per database path.  Schema
        # checks and migrations must not run on every ordinary request: they
        # include DDL and the user_version write, both of which can contend
        # with a discovery persistence transaction.
        global _INITIALIZED_DATABASE_PATH
        database_path = DB_PATH.resolve()
        if _INITIALIZED_DATABASE_PATH != database_path:
            with _DATABASE_INIT_LOCK:
                if _INITIALIZED_DATABASE_PATH != database_path:
                    init_db()
                    _INITIALIZED_DATABASE_PATH = database_path

    @app.teardown_appcontext
    def close_connection(_: Exception | None = None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.after_request
    def release_discovery_search_lock(response: Response) -> Response:
        search_key = g.pop("discovery_search_lock_key", None)
        if search_key:
            with _ACTIVE_DISCOVERY_SEARCHES_LOCK:
                _ACTIVE_DISCOVERY_SEARCHES.discard(search_key)
        return response

    @app.get("/")
    def index() -> str:
        return render_template(
            "index.html", statuses=STATUSES, role_types=ROLE_TYPES, app_name=APP_NAME,
            app_version=APP_VERSION, exit_token=os.environ.get("JOB_TRACKER_EXIT_TOKEN", ""),
            ece_enabled=ece_workflow_enabled(),
        )

    @app.get("/api/qa/status")
    def qa_status() -> Response:
        active = os.environ.get("JOB_TRACKER_QA_MODE") == "1"
        port = int(os.environ.get("JOB_TRACKER_PORT") or (5001 if active else 5000))
        mode = "fresh_qa" if os.environ.get("JOB_TRACKER_FRESH_QA_MODE") == "1" else "qa" if active else "production"
        return jsonify({
            "active": active,
            "mode": mode,
            "port": port,
            "data_dir": str(DATA_DIR),
            "database_path": str(DB_PATH),
            "message": "Fresh disposable QA workspace active; production and regular QA data are isolated." if mode == "fresh_qa" else "Disposable QA mode active; production data is isolated." if active else "Production data mode active.",
        })

    @app.post("/api/qa/reset")
    def qa_reset() -> Response:
        if os.environ.get("JOB_TRACKER_QA_MODE") != "1":
            return jsonify({"error": "QA reset is available only in an explicit disposable QA session."}), 403
        appdata = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
        production_root = (Path(appdata) / "Job Tracker").resolve() if appdata else None
        if production_root and DATA_DIR.resolve() == production_root:
            return jsonify({"error": "QA reset refused: the configured data directory is not an isolated disposable workspace."}), 409
        global _INITIALIZED_DATABASE_PATH, _LAST_MIGRATION_BACKUP
        active = get_db().execute("SELECT COUNT(*) FROM discovery_async_searches WHERE status IN ('queued', 'running')").fetchone()[0]
        if active:
            return jsonify({"error": "QA reset is blocked while discovery searches are active.", "active_searches": int(active)}), 409
        db = g.pop("db", None)
        if db is not None:
            db.close()
        # Remove the complete disposable state (profiles, documents, caches
        # and history), but retain the live instance lock held by the launcher.
        for child in list(DATA_DIR.iterdir()) if DATA_DIR.exists() else []:
            if child.name == "instance.lock":
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _INITIALIZED_DATABASE_PATH = None
        _LAST_MIGRATION_BACKUP = None
        return jsonify({"ok": True, "message": "Disposable QA database reset; production data was not touched."})

    @app.post("/api/app/exit")
    def exit_app() -> Response:
        """Stop a packaged local instance after same-origin/token validation."""
        expected = os.environ.get("JOB_TRACKER_EXIT_TOKEN", "")
        supplied = request.headers.get("X-Job-Tracker-Exit-Token", "")
        origin = text(request.headers.get("Origin"))
        local_origin = not origin or origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost")
        if not expected or supplied != expected or request.remote_addr not in {"127.0.0.1", "::1"} or not local_origin:
            return jsonify({"error": "Local application exit is not authorized."}), 403
        with _ACTIVE_DISCOVERY_SEARCHES_LOCK:
            if _ACTIVE_DISCOVERY_SEARCHES:
                return jsonify({"error": "Discovery is still active; wait for it to finish before exiting."}), 409
        callback = current_app.config.get("JOB_TRACKER_SHUTDOWN")
        if not callable(callback):
            return jsonify({"error": "Application shutdown is unavailable in this runtime."}), 503
        threading.Thread(target=callback, name="job-tracker-shutdown", daemon=True).start()
        return jsonify({"status": "shutting_down"})

    @app.get("/api/version")
    def version_info() -> Response:
        return jsonify({"name": APP_NAME, "version": APP_VERSION, "repository": GITHUB_REPOSITORY})

    @app.get("/api/updates")
    def check_for_updates() -> Response:
        """Read-only release check; downloading/installing is a future opt-in flow."""
        url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases/latest"
        try:
            request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": APP_NAME})
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            tag = normalize_semver(text(payload.get("tag_name")))
            current_key = semver_key(APP_VERSION)
            latest_key = semver_key(tag)
            update_available = bool(current_key and latest_key and latest_key > current_key)
            return jsonify({"current_version": normalize_semver(APP_VERSION) or APP_VERSION, "latest_version": tag, "url": text(payload.get("html_url")), "update_available": update_available})
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            return jsonify({"current_version": APP_VERSION, "update_available": False, "status": "unavailable", "error": str(exc)}), 502

    @app.get("/api/profile")
    def get_profile() -> Response:
        return jsonify(load_profile())

    @app.get("/api/candidate-profiles")
    def candidate_profiles() -> Response:
        profiles = CandidateProfileStore(get_db()).list_profiles()
        if not ece_workflow_enabled():
            profiles = [profile for profile in profiles if text(profile.get("workflow")).lower() != "ece"]
        return jsonify(profiles)

    @app.post("/api/candidate-profiles")
    def create_candidate_profile() -> Response:
        payload = request.get_json(force=True) or {}
        name = text(payload.get("name"))
        if not name:
            return jsonify({"error": "Profile name is required"}), 400
        profile_id = CandidateProfileStore(get_db()).create_profile(
            name,
            text(payload.get("description")),
            identity_mode=text(payload.get("identity_mode")) or ("distinct" if text(payload.get("applicant_name")) else "shared"),
            applicant_name=text(payload.get("applicant_name")),
            applicant_email=text(payload.get("applicant_email")),
            applicant_phone=text(payload.get("applicant_phone")),
            applicant_location=text(payload.get("applicant_location")),
            workflow=(text(payload.get("workflow")) or ("ece" if re.search(r"\bece\b|early childhood", name, re.I) else "software")),
        )
        return jsonify({"id": profile_id}), 201

    @app.patch("/api/candidate-profiles/<int:profile_id>")
    def update_candidate_profile(profile_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        try:
            profile = CandidateProfileStore(get_db()).update_profile(
                profile_id,
                identity_mode=text(payload.get("identity_mode")) or None,
                applicant_name=text(payload.get("applicant_name")) if "applicant_name" in payload else None,
                applicant_email=text(payload.get("applicant_email")) if "applicant_email" in payload else None,
                applicant_phone=text(payload.get("applicant_phone")) if "applicant_phone" in payload else None,
                applicant_location=text(payload.get("applicant_location")) if "applicant_location" in payload else None,
                workflow=text(payload.get("workflow")) if "workflow" in payload else None,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(profile)

    @app.post("/api/candidate-profiles/<int:profile_id>/commute-origin")
    def update_candidate_commute_origin(profile_id: int) -> Response:
        """Resolve and persist this applicant's commute origin.

        Failed lookups are stored as unresolved evidence; they never fall
        back to the search region or a different applicant's home location.
        """
        payload = request.get_json(silent=True) or {}
        origin_input = normalize_space(text(payload.get("origin") or payload.get("commute_origin_input")))
        if not origin_input:
            return jsonify({"error": "Commute From is required."}), 400
        row = get_db().execute("SELECT id FROM candidate_profiles WHERE id = ?", (profile_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Candidate profile was not found."}), 404
        lookup = geocode_location_value(
            origin_input, lookup_type="commute_origin", profile=load_profile(),
            provider=get_geocoding_provider(), use_cache=not as_bool(payload.get("bypass_cache")),
        )
        resolved = bool(lookup.get("ok"))
        status = text(lookup.get("status")) or ("saved" if resolved else "unresolved")
        get_db().execute(
            """UPDATE candidate_profiles SET commute_origin_input = ?, commute_origin_normalized = ?,
               commute_origin_latitude = ?, commute_origin_longitude = ?, commute_origin_provider = ?,
               commute_origin_confidence = ?, commute_origin_precision = ?, commute_origin_geocoded_at = ?,
               commute_origin_status = ?, commute_origin_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
            [origin_input, text(lookup.get("normalized_query")) or origin_input,
             text(lookup.get("latitude")) if resolved else "", text(lookup.get("longitude")) if resolved else "",
             text(lookup.get("provider")), clamp_int(lookup.get("confidence"), 0, 100),
             text(lookup.get("precision")) if resolved else "unknown", text(lookup.get("geocoded_at")),
             status, text(lookup.get("error")) if not resolved else "", profile_id],
        )
        get_db().commit()
        result = dict(get_db().execute("SELECT * FROM candidate_profiles WHERE id = ?", (profile_id,)).fetchone())
        result["commute_origin_resolved"] = resolved
        result["commute_origin_failure_reasons"] = lookup.get("failure_reasons", [])
        if not resolved:
            return jsonify(result), 422
        return jsonify(result)

    @app.get("/api/candidate-profiles/<int:profile_id>/documents")
    def candidate_profile_documents(profile_id: int) -> Response:
        return jsonify(CandidateProfileStore(get_db()).documents_for(profile_id))

    @app.post("/api/candidate-profiles/<int:profile_id>/resumes")
    def create_base_resume(profile_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        if not text(payload.get("name")):
            return jsonify({"error": "Resume name is required"}), 400
        resume_id = CandidateProfileStore(get_db()).add_resume(
            profile_id, text(payload.get("name")), text(payload.get("content")), text(payload.get("docx_path")), bool(payload.get("is_default"))
        )
        return jsonify({"id": resume_id}), 201

    @app.post("/api/candidate-profiles/<int:profile_id>/cover-letter-templates")
    def create_cover_letter_template(profile_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        if not text(payload.get("name")):
            return jsonify({"error": "Template name is required"}), 400
        template_id = CandidateProfileStore(get_db()).add_cover_letter_template(
            profile_id, text(payload.get("name")), text(payload.get("content")), text(payload.get("docx_path")), bool(payload.get("is_default"))
        )
        return jsonify({"id": template_id}), 201

    @app.post("/api/candidate-profiles/<int:profile_id>/resumes/upload")
    def upload_candidate_resume(profile_id: int) -> Response:
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return jsonify({"error": "Choose a DOCX résumé first"}), 400
        if Path(uploaded.filename).suffix.lower() != ".docx":
            return jsonify({"error": "Candidate résumés must be DOCX files"}), 400
        content = uploaded.read()
        if not content:
            return jsonify({"error": "The résumé file is empty"}), 400
        try:
            Document(io.BytesIO(content))
        except (ValueError, zipfile.BadZipFile, KeyError):
            return jsonify({"error": "The résumé is not a readable DOCX file"}), 400
        extracted = extract_uploaded_text(uploaded.filename, content)
        folder = DATA_DIR / "candidate_profiles" / str(profile_id) / "resumes"
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{safe_filename(Path(uploaded.filename).stem) or 'resume'}_{uuid.uuid4().hex[:10]}.docx"
        path = folder / filename
        path.write_bytes(content)
        name = text(request.form.get("name")) or Path(uploaded.filename).stem
        document_id = CandidateProfileStore(get_db()).add_resume(profile_id, name, extracted, str(path), request.form.get("is_default") == "true")
        return jsonify({"id": document_id, "name": name, "path": str(path)}), 201

    @app.post("/api/candidate-profiles/<int:profile_id>/cover-letter-templates/upload")
    def upload_candidate_cover_letter_template(profile_id: int) -> Response:
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            return jsonify({"error": "Choose a DOCX cover letter template first"}), 400
        if Path(uploaded.filename).suffix.lower() != ".docx":
            return jsonify({"error": "Cover letter templates must be DOCX files"}), 400
        content = uploaded.read()
        if not content:
            return jsonify({"error": "The cover letter file is empty"}), 400
        try:
            Document(io.BytesIO(content))
        except (ValueError, zipfile.BadZipFile, KeyError):
            return jsonify({"error": "The cover letter is not a readable DOCX file"}), 400
        extracted = extract_uploaded_text(uploaded.filename, content)
        folder = DATA_DIR / "candidate_profiles" / str(profile_id) / "cover-letter-templates"
        folder.mkdir(parents=True, exist_ok=True)
        filename = f"{safe_filename(Path(uploaded.filename).stem) or 'cover_letter'}_{uuid.uuid4().hex[:10]}.docx"
        path = folder / filename
        path.write_bytes(content)
        name = text(request.form.get("name")) or Path(uploaded.filename).stem
        document_id = CandidateProfileStore(get_db()).add_cover_letter_template(profile_id, name, extracted, str(path), request.form.get("is_default") == "true")
        return jsonify({"id": document_id, "name": name, "path": str(path)}), 201

    @app.post("/api/candidate-profiles/<int:profile_id>/resumes/<int:document_id>/default")
    def set_candidate_resume_default(profile_id: int, document_id: int) -> Response:
        try:
            return jsonify(CandidateProfileStore(get_db()).set_default(profile_id, "resume", document_id))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/candidate-profiles/<int:profile_id>/cover-letter-templates/<int:document_id>/default")
    def set_candidate_cover_default(profile_id: int, document_id: int) -> Response:
        try:
            return jsonify(CandidateProfileStore(get_db()).set_default(profile_id, "cover_letter_template", document_id))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.get("/api/tailoring/<int:job_id>/workspace")
    def tailoring_workspace(job_id: int) -> Response:
        workspace_started = time.perf_counter()
        db_started = time.perf_counter()
        row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        initial_db_ms = round((time.perf_counter() - db_started) * 1000, 2)
        if row is None:
            return jsonify({"error": "Job not found"}), 404
        payload = {key: request.args.get(key) for key in ("candidate_profile_id", "resume_id")}
        try:
            selection = resolve_tailoring_resume_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        job = job_to_dict(row)
        source_text = extract_docx_text(selection["resume_path"].read_bytes())
        draft_row = current_tailoring_draft(job_id, int(selection["profile_row"]["id"]), int(selection["resume"]["id"]))
        if draft_row is None:
            cursor = get_db().execute(
                "INSERT INTO tailoring_drafts(job_id, candidate_profile_id, resume_id, source_path, draft_path, revision_number) VALUES (?, ?, ?, ?, '', 1)",
                [job_id, int(selection["profile_row"]["id"]), int(selection["resume"]["id"]), str(selection["resume_path"])],
            )
            get_db().commit()
            draft_row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [cursor.lastrowid], one=True)
        draft = tailoring_draft_to_dict(draft_row)
        draft["versions"] = tailoring_draft_versions(job_id, int(selection["profile_row"]["id"]), int(selection["resume"]["id"]))
        draft_text = source_text
        draft_path = safe_local_path(text(draft.get("draft_path")))
        if draft_path and draft_path.is_file():
            draft_text = extract_docx_text(draft_path.read_bytes())
            draft["draft_version"] = tailoring_draft_version(draft_path)
        draft_docx = draft_path if draft_path and draft_path.is_file() else selection["resume_path"]
        current_bullets = tailoring_paragraphs(draft_docx)
        memory_rows = query_db("SELECT * FROM keyword_memory WHERE candidate_profile_id = ? ORDER BY normalized_keyword", [int(selection["profile_row"]["id"])])
        memory = {item["normalized_keyword"]: dict(item) for item in memory_rows}
        for item in memory.values():
            item["source_matches"] = False
            item["matching_paragraph_index"] = None
            if item.get("status") == "yes" and int(item.get("resume_id") or 0) == int(selection["resume"]["id"]) and text(item.get("source_fingerprint")):
                match = next((bullet for bullet in current_bullets if bullet.get("editable") and grounding_hash(normalize_space(bullet.get("text"))) == text(item["source_fingerprint"])), None)
                if match:
                    item["source_matches"] = True
                    item["matching_paragraph_index"] = int(match["paragraph_index"])
        original_report = score_tailoring_text(job, selection["profile"], source_text)
        report = score_tailoring_text(job, selection["profile"], draft_text)
        override_rows = query_db("SELECT normalized_requirement, override FROM tailoring_requirement_overrides WHERE job_id = ?", [job_id])
        overrides = {text(item["normalized_requirement"]): text(item["override"]) for item in override_rows}
        report = apply_tailoring_requirement_overrides(report, overrides)
        report["coverage_improvement_count"] = int(report.get("original_matched_count", report.get("matched_count", 0))) - int(original_report.get("matched_count", 0))
        skill_rows = query_db(
            "SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND confirmation_source = 'skill_confirmation' ORDER BY normalized_keyword",
            [int(selection["profile_row"]["id"])],
        )
        skill_memory = {row["normalized_keyword"]: dict(row) for row in skill_rows}
        for group in ("matched", "related", "missing"):
            for item in report.get(group, []):
                saved = memory.get(item["normalized"])
                if saved is None:
                    saved = next(
                        (memory.get(normalize_keyword(alias)) for alias in item.get("alternative_terms", ())
                         if memory.get(normalize_keyword(alias))),
                        None,
                    )
                item["memory"] = saved or {}
                item["skill_memory"] = {
                    alias: skill_memory[normalize_keyword(alias)]
                    for alias in item.get("alternative_terms", ())
                    if normalize_keyword(alias) in skill_memory
                }
        skill_inventory = []
        stop_words = {"and", "or", "with", "for", "the", "of", "to", "in", "experience", "using", "such", "as"}
        for group_name in ("matched", "related", "missing"):
            for item in report.get(group_name, []):
                alternatives = list(item.get("alternative_terms") or [item.get("keyword")])
                found_as = normalize_keyword(item.get("found_as"))
                for term in alternatives:
                    term = text(term)
                    term_normalized = normalize_keyword(term)
                    term_match = item.get("match_type", "missing") if found_as and term_normalized == found_as else "missing"
                    term_memory = (item.get("skill_memory") or {}).get(term, {})
                    term_words = [word for word in re.findall(r"[a-z0-9+#.]+", term.lower()) if len(word) > 2 and word not in stop_words]
                    suggestions = rank_resume_bullets_for_requirement(term, current_bullets) if term_match in {"missing", "partial"} else []
                    skill_inventory.append({
                        "keyword": term,
                        "normalized": term_normalized,
                        "parent_keyword": item.get("keyword", term),
                        "parent_normalized": item.get("normalized", term_normalized),
                        "semantic_group": item.get("keyword", term),
                        "alternative_terms": alternatives,
                        "requirement_type": item.get("requirement_type", "unclassified"),
                        "match_type": term_match,
                        "parent_match_type": item.get("match_type", "missing"),
                        "found_as": item.get("found_as", "") if term_match != "missing" else "",
                        "source_evidence": item.get("source_evidence", []),
                        "source_sections": item.get("source_sections", []),
                        "evidence": item.get("evidence", "") if term_match != "missing" else "",
                        "source_section": item.get("source_section", "Résumé") if term_match != "missing" else "",
                        "skill_memory": term_memory,
                        "suggested_bullets": suggestions,
                        "suggestion_summary": "A stronger existing résumé bullet is available for review." if suggestions else "No safe existing résumé bullet was found; AI Improve may correctly leave the wording unchanged.",
                    })
        report["skill_inventory"] = skill_inventory
        response = {
            "job": job,
            "candidate_profile": selection["profile_row"],
            "resume": selection["resume"],
            "draft": draft,
            "bullets": current_bullets,
            "keywords": report,
            "original_keywords": original_report,
            "preview": {"text": draft_text, "layout": draft.get("layout", {}), "approximate": not bool(draft.get("layout", {}).get("available"))},
        }
        response["timings_ms"] = {
            "sqlite_initial_read": initial_db_ms,
            "workspace_total": round((time.perf_counter() - workspace_started) * 1000, 2),
        }
        return jsonify(response)

    @app.post("/api/tailoring/<int:job_id>/requirement-overrides")
    def save_tailoring_requirement_override(job_id: int) -> Response:
        payload = request.get_json(silent=True) or {}
        normalized = normalize_tailoring_requirement(text(payload.get("normalized_requirement") or payload.get("keyword")))
        override = text(payload.get("override"))
        if not normalized or override not in {"yes", "no", "not_a_requirement", "unknown"}:
            return jsonify({"error": "A requirement and a valid override are required."}), 400
        if query_db("SELECT id FROM jobs WHERE id = ?", [job_id], one=True) is None:
            return jsonify({"error": "Job not found"}), 404
        get_db().execute(
            "INSERT INTO tailoring_requirement_overrides(job_id, normalized_requirement, override) VALUES (?, ?, ?) ON CONFLICT(job_id, normalized_requirement) DO UPDATE SET override = excluded.override, updated_at = CURRENT_TIMESTAMP",
            [job_id, normalized, override],
        )
        get_db().commit()
        return jsonify({"job_id": job_id, "normalized_requirement": normalized, "override": override})

    @app.delete("/api/tailoring/<int:job_id>/requirement-overrides/<path:normalized_requirement>")
    def delete_tailoring_requirement_override(job_id: int, normalized_requirement: str) -> Response:
        normalized = normalize_tailoring_requirement(normalized_requirement)
        get_db().execute("DELETE FROM tailoring_requirement_overrides WHERE job_id = ? AND normalized_requirement = ?", [job_id, normalized])
        get_db().commit()
        return jsonify({"job_id": job_id, "normalized_requirement": normalized, "override": ""})

    @app.post("/api/tailoring/<int:job_id>/draft")
    def create_tailoring_draft(job_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        row = query_db("SELECT id FROM jobs WHERE id = ?", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Job not found"}), 404
        try:
            selection = resolve_tailoring_resume_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        existing = current_tailoring_draft(job_id, int(selection["profile_row"]["id"]), int(selection["resume"]["id"]))
        if existing is None:
            cursor = get_db().execute("INSERT INTO tailoring_drafts(job_id, candidate_profile_id, resume_id, source_path, revision_number) VALUES (?, ?, ?, ?, 1)", [job_id, int(selection["profile_row"]["id"]), int(selection["resume"]["id"]), str(selection["resume_path"])])
            get_db().commit()
            existing = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [cursor.lastrowid], one=True)
        return jsonify(tailoring_draft_to_dict(existing)), 201 if existing and int(existing["id"]) == int(cursor.lastrowid if 'cursor' in locals() else -1) else 200

    @app.post("/api/tailoring/drafts/<int:draft_id>/new-revision")
    def create_tailoring_revision(draft_id: int) -> Response:
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        if text(row["status"]) != "approved":
            return jsonify({"error": "Create a new revision only from an approved résumé draft."}), 409
        existing = editable_tailoring_draft(int(row["job_id"]), int(row["candidate_profile_id"]), int(row["resume_id"]))
        if existing is not None:
            return jsonify({"created": False, "draft": tailoring_draft_to_dict(existing), "message": "An editable revision already exists."}), 200
        approved_path = safe_local_path(text(row["approved_tailored_resume_path"]))
        if approved_path is None or not approved_path.is_file():
            return jsonify({"error": "The approved résumé artifact is unavailable; no new revision was created."}), 409
        next_revision = int(query_db(
            "SELECT COALESCE(MAX(revision_number), 0) + 1 AS next_revision FROM tailoring_drafts WHERE job_id = ? AND candidate_profile_id = ? AND resume_id = ?",
            [row["job_id"], row["candidate_profile_id"], row["resume_id"]], one=True,
        )["next_revision"])
        db = get_db()
        cursor = db.execute(
            "INSERT INTO tailoring_drafts(job_id, candidate_profile_id, resume_id, source_path, draft_path, parent_draft_id, revision_number) VALUES (?, ?, ?, ?, '', ?, ?)",
            [row["job_id"], row["candidate_profile_id"], row["resume_id"], str(approved_path), int(row["id"]), next_revision],
        )
        new_id = int(cursor.lastrowid)
        target = tailoring_draft_path(new_id)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(approved_path, target)
            db.execute("UPDATE tailoring_drafts SET draft_path = ?, layout_json = ? WHERE id = ?", [str(target), dumps_json(pending_tailoring_layout(tailoring_draft_version(target))), new_id])
            db.execute("UPDATE tailoring_drafts SET superseded_by_draft_id = ? WHERE id = ?", [new_id, int(row["id"])])
            db.commit()
        except OSError as exc:
            db.rollback()
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return jsonify({"error": f"The new résumé revision could not be created: {exc}"}), 409
        created = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [new_id], one=True)
        return jsonify({"created": True, "draft": tailoring_draft_to_dict(created), "message": f"Version {next_revision} is ready for editing."}), 201

    @app.get("/api/tailoring/drafts/<int:draft_id>/download")
    def download_tailoring_draft(draft_id: int) -> Response:
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        path = safe_local_path(text(row["draft_path"]))
        if path is None or not path.is_file():
            return jsonify({"error": "The copied résumé DOCX is not available until an edit has been applied."}), 404
        return send_file(path, as_attachment=True, download_name=tailoring_resume_filename(row, draft=True), mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    @app.post("/api/tailoring/drafts/<int:draft_id>/apply")
    def apply_tailoring_draft_change(draft_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        if text(row["status"]) == "approved":
            return jsonify({"error": "This résumé draft is approved and locked for its application package. Create a new draft to make further changes."}), 409
        changes = parse_json_array(row["changes_json"])
        operation = text(payload.get("operation")) or "replace"
        paragraph_index = int(payload.get("paragraph_index", -1))
        history = parse_json_object(row["revision_history_json"] if "revision_history_json" in row.keys() else "{}")
        key = str(paragraph_index)
        revisions = list(history.get(key) or [])
        if operation in {"leave_unchanged", "revert_original"}:
            prior = next((item for item in changes if int(item.get("paragraph_index", -1)) == paragraph_index), None)
            if operation == "leave_unchanged" and revisions:
                revisions.pop()
                history[key] = revisions
                if revisions and prior:
                    prior["proposed_text"] = text(revisions[-1].get("proposed_text"))
                    changes = [prior if int(item.get("paragraph_index", -1)) == paragraph_index else item for item in changes]
                else:
                    changes = [item for item in changes if int(item.get("paragraph_index", -1)) != paragraph_index]
            else:
                history.pop(key, None)
                changes = [item for item in changes if int(item.get("paragraph_index", -1)) != paragraph_index]
        else:
            try:
                paragraph_index = int(payload.get("paragraph_index"))
            except (TypeError, ValueError) as exc:
                return jsonify({"error": "Select an existing résumé bullet first"}), 400
            original = text(payload.get("original_text"))
            proposed = text(payload.get("proposed_text"))
            if not original or not proposed:
                return jsonify({"error": "Original and proposed bullet text are required"}), 400
            if operation not in {"edit", "replace"}:
                return jsonify({"error": "This first studio release supports edit, replace or leave unchanged"}), 400
            prior = next((item for item in changes if int(item.get("paragraph_index", -1)) == paragraph_index), None)
            source_section = "Résumé"
            source_path = safe_local_path(text(row["source_path"]))
            if source_path and source_path.is_file():
                source_bullet = next((item for item in tailoring_paragraphs(source_path) if int(item["paragraph_index"]) == paragraph_index), None)
                source_section = text(source_bullet.get("section")) if source_bullet else source_section
            change = {"paragraph_index": paragraph_index, "source_section": source_section, "keyword": normalize_keyword(text(payload.get("keyword")) or text(prior.get("keyword") if prior else "")), "original_text": text(prior.get("original_text")) if prior else original, "proposed_text": proposed, "operation": operation}
            if not revisions or text(revisions[-1].get("proposed_text")) != proposed:
                revisions.append({"proposed_text": proposed, "keyword": change["keyword"], "saved_at": datetime.now().isoformat(timespec="seconds")})
            history[key] = revisions
            changes = [item for item in changes if int(item.get("paragraph_index", -1)) != paragraph_index]
            changes.append(change)
        try:
            result = rebuild_tailoring_draft(draft_id, changes, revision_history=history, draft_row=row)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"draft_id": draft_id, "changes": changes, "revision_history": history, **result})

    @app.post("/api/tailoring/drafts/<int:draft_id>/approve")
    def approve_tailoring_draft(draft_id: int) -> Response:
        payload = request.get_json(silent=True) or {}
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        if text(row["status"]) == "approved":
            return jsonify({"error": "This résumé draft is already approved and locked. Create a new revision before making changes."}), 409
        if text(row["status"]) != "draft":
            return jsonify({"error": "Only an editable draft can be approved."}), 409
        draft_path = safe_local_path(text(row["draft_path"]))
        if draft_path is None or not draft_path.is_file():
            return jsonify({"error": "Apply at least one valid edit before approving this résumé draft"}), 409
        package_id = int(payload.get("preparation_id") or 0)
        package = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [package_id], one=True) if package_id else query_db(
            "SELECT * FROM application_preparation_queue WHERE job_id = ? AND candidate_profile_id = ? AND resume_id = ? ORDER BY id DESC LIMIT 1",
            [row["job_id"], row["candidate_profile_id"], row["resume_id"]], one=True,
        )
        if package is None:
            return jsonify({"error": "Queue this job with the same candidate profile and résumé before approving the tailored résumé."}), 409
        if int(package["job_id"]) != int(row["job_id"]) or int(package["candidate_profile_id"]) != int(row["candidate_profile_id"]) or int(package["resume_id"]) != int(row["resume_id"]):
            return jsonify({"error": "This tailoring draft does not belong to the selected application package."}), 409
        if package["status"] == "approved":
            return jsonify({"error": "Approved application packages cannot be changed."}), 409
        change_error = validate_tailoring_draft_changes(draft_path, parse_json_array(row["changes_json"]))
        if change_error:
            return jsonify({"error": change_error}), 409
        layout = validate_tailoring_draft_layout(draft_id, expected_version=tailoring_draft_version(draft_path))
        if not layout.get("available") or not layout.get("verified"):
            return jsonify({"error": layout.get("reason") or "Word layout validation did not pass; the résumé draft cannot be approved yet.", "layout": layout}), 409
        target = DATA_DIR / "application_preparations" / str(package["id"]) / f"tailored_resume_draft_{draft_id}.docx"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(draft_path, target)
        now = datetime.now().isoformat(timespec="seconds")
        for change in parse_json_array(row["changes_json"]):
            normalized = normalize_keyword(text(change.get("keyword")))
            if not normalized:
                continue
            get_db().execute(
                """INSERT INTO keyword_memory(candidate_profile_id, normalized_keyword, keyword, status, project_employer, supporting_bullet, source_fingerprint, approved_replacement, resume_id, source_paragraph_index)
                   VALUES (?, ?, ?, 'yes', '', ?, ?, ?, ?, ?)
                   ON CONFLICT(candidate_profile_id, normalized_keyword) DO UPDATE SET keyword=excluded.keyword, status='yes', supporting_bullet=excluded.supporting_bullet, source_fingerprint=excluded.source_fingerprint, approved_replacement=excluded.approved_replacement, resume_id=excluded.resume_id, source_paragraph_index=excluded.source_paragraph_index, updated_at=CURRENT_TIMESTAMP""",
                [row["candidate_profile_id"], normalized, text(change.get("keyword")), text(change.get("original_text")), grounding_hash(normalize_space(text(change.get("original_text")))), text(change.get("proposed_text")), row["resume_id"], int(change.get("paragraph_index") or -1)],
            )
        get_db().execute("UPDATE tailoring_drafts SET status = 'approved', approved_at = ?, approved_tailoring_draft_id = ?, approved_tailored_resume_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [now, draft_id, str(target), draft_id])
        get_db().execute("UPDATE application_preparation_queue SET approved_tailoring_draft_id = ?, approved_tailored_resume_path = ?, prepared_resume_path = CASE WHEN status = 'ready_for_review' THEN ? ELSE prepared_resume_path END, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [draft_id, str(target), str(target), int(package["id"])])
        get_db().commit()
        return jsonify({"approved": True, "draft": tailoring_draft_to_dict(query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)), "preparation": preparation_queue_to_dict(query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [package["id"]], one=True))})

    @app.post("/api/tailoring/drafts/<int:draft_id>/apply-memory")
    def apply_tailoring_memory(draft_id: int) -> Response:
        payload = request.get_json(silent=True) or {}
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        requested_keyword = text(payload.get("keyword"))
        keyword = normalize_keyword(requested_keyword)
        memory = query_db("SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?", [row["candidate_profile_id"] if row else 0, keyword], one=True)
        if memory is None and row is not None:
            job_row = query_db("SELECT * FROM jobs WHERE id = ?", [row["job_id"]], one=True)
            requirement = next(
                (item for item in extract_tailoring_requirements(job_to_dict(job_row))
                 if item["normalized"] == keyword or any(normalize_keyword(alias) == keyword for alias in item.get("alternative_terms", ()))),
                None,
            )
            if requirement:
                for alias in requirement.get("alternative_terms", ()):
                    memory = query_db(
                        "SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?",
                        [row["candidate_profile_id"], normalize_keyword(alias)], one=True,
                    )
                    if memory is not None:
                        keyword = text(memory["normalized_keyword"])
                        break
        if row is None or memory is None:
            return jsonify({"error": "No saved approved suggestion exists for this profile and keyword."}), 404
        if memory["status"] != "yes" or not text(memory["approved_replacement"]):
            return jsonify({"error": "This keyword does not have an approved replacement."}), 409
        try:
            paragraph_index = int(payload.get("paragraph_index"))
        except (TypeError, ValueError):
            return jsonify({"error": "Select the résumé bullet that the saved suggestion should replace."}), 400
        draft_path = safe_local_path(text(row["draft_path"])) or safe_local_path(text(row["source_path"]))
        if draft_path is None or not draft_path.is_file():
            return jsonify({"error": "The selected résumé draft is unavailable."}), 409
        paragraphs = list(Document(draft_path).paragraphs)
        if paragraph_index < 0 or paragraph_index >= len(paragraphs):
            return jsonify({"error": "The saved suggestion could not be matched safely to this résumé."}), 409
        current = normalize_space(paragraphs[paragraph_index].text)
        if text(memory["source_fingerprint"]) and text(memory["source_fingerprint"]) != grounding_hash(current):
            return jsonify({"error": "The saved suggestion does not match this résumé bullet; choose a bullet manually."}), 409
        changes = parse_json_array(row["changes_json"])
        prior = next((item for item in changes if int(item.get("paragraph_index", -1)) == paragraph_index), None)
        change = {"paragraph_index": paragraph_index, "keyword": keyword, "original_text": text(prior.get("original_text")) if prior else current, "proposed_text": text(memory["approved_replacement"]), "operation": "edit"}
        history = parse_json_object(row["revision_history_json"] if "revision_history_json" in row.keys() else "{}")
        history_key = str(paragraph_index)
        revisions = list(history.get(history_key) or [])
        if not revisions or text(revisions[-1].get("proposed_text")) != change["proposed_text"]:
            revisions.append({"proposed_text": change["proposed_text"], "keyword": keyword, "saved_at": datetime.now().isoformat(timespec="seconds")})
        history[history_key] = revisions
        changes = [item for item in changes if int(item.get("paragraph_index", -1)) != paragraph_index]
        changes.append(change)
        try:
            result = rebuild_tailoring_draft(draft_id, changes, revision_history=history, draft_row=row)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"draft_id": draft_id, "changes": changes, "memory_applied": True, **result})

    @app.post("/api/tailoring/drafts/<int:draft_id>/improve")
    def improve_tailoring_draft_change(draft_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None: return jsonify({"error": "Tailoring draft was not found", "status": "unavailable"}), 404
        job_row = query_db("SELECT * FROM jobs WHERE id = ?", [row["job_id"]], one=True)
        try: selection = resolve_tailoring_resume_profile({"candidate_profile_id": row["candidate_profile_id"], "resume_id": row["resume_id"]})
        except ValueError as exc: return jsonify({"error": str(exc), "status": "unavailable"}), 409
        original = text(payload.get("original_text"))
        if not original: return jsonify({"error": "Select an existing résumé bullet before requesting an improvement", "status": "unavailable"}), 400
        config = tailoring_ai_config(OllamaConfig.from_mapping(load_profile()))
        if not config.enabled: return jsonify({"error": "AI improvement is unavailable because the local model is disabled.", "status": "unavailable"}), 503
        cleanup_tailoring_ai_jobs()
        if not TAILORING_AI_INFERENCE_SLOT.acquire(blocking=False):
            return jsonify({"error": "Another AI improvement is already running. Please wait for it to finish.", "status": "busy"}), 429
        source_context = next((item for item in tailoring_paragraphs(selection["resume_path"]) if normalize_space(item.get("text")) == normalize_space(original)), None)
        keyword = text(payload.get("keyword"))
        prompt = json.dumps({"task": "Improve one résumé bullet only", "job": {"title": text(job_row["title"]), "description": text(job_row["job_description"])[:4000]}, "keyword": keyword, "source_location": source_context.get("section") if source_context else "Selected résumé bullet", "verified_candidate_evidence": original, "target_length_characters": max(80, round(len(original) * 1.05)), "rules": ["Return JSON with proposed_bullet string only", "Preserve every fact, number, percentage, range, technology, security fact, employer, project and responsibility", "Do not combine facts from other bullets or employers", "Reorganize supported wording only when it materially improves the selected requirement", "Prefer the same length or shorter", "Return the original unchanged if no meaningful improvement is safe"]})
        job_id = uuid.uuid4().hex
        started = time.monotonic()
        deadline = started + config.timeout_seconds
        with TAILORING_AI_JOBS_LOCK:
            TAILORING_AI_JOBS[job_id] = {"status": "running", "started_at": started, "deadline": deadline, "started_at_iso": datetime.now().isoformat(timespec="seconds"), "cancel_event": threading.Event(), "original_text": original}
        thread = threading.Thread(target=run_tailoring_ai_job, args=(job_id, config, prompt, original, deadline), name=f"tailoring-ai-{job_id[:8]}", daemon=True)
        thread.start()
        return jsonify({"job_id": job_id, "status": "running", "message": "AI improvement started.", "timeout_seconds": config.timeout_seconds, "max_output_tokens": config.max_output_tokens}), 202

    @app.get("/api/tailoring/improve-jobs/<job_id>")
    def tailoring_ai_job_status(job_id: str) -> Response:
        cleanup_tailoring_ai_jobs()
        with TAILORING_AI_JOBS_LOCK: job = dict(TAILORING_AI_JOBS.get(job_id) or {})
        if not job: return jsonify({"error": "AI improvement job was not found", "status": "unavailable"}), 404
        job.pop("cancel_event", None)
        if job.get("status") == "running":
            job["elapsed_seconds"] = round(time.monotonic() - float(job.get("started_at", time.monotonic())), 2)
            return jsonify(job), 202
        job.pop("started_at", None)
        return jsonify(job), 422 if job.get("status") == "rejected" else 503 if job.get("status") in {"unavailable", "cancelled"} else 200

    @app.post("/api/tailoring/improve-jobs/<job_id>/cancel")
    def cancel_tailoring_ai_job(job_id: str) -> Response:
        cleanup_tailoring_ai_jobs()
        with TAILORING_AI_JOBS_LOCK:
            job = TAILORING_AI_JOBS.get(job_id)
            if not job: return jsonify({"error": "AI improvement job was not found or has expired."}), 404
            if job.get("status") != "running": return jsonify({"status": job.get("status"), "message": "The AI improvement is already complete."}), 409
            job["cancel_event"].set()
            job["cancel_requested"] = True
        return jsonify({"job_id": job_id, "status": "cancelling", "message": "Cancellation requested; the model connection will be closed at the next response boundary."}), 202
    @app.get("/api/tailoring/drafts/<int:draft_id>/preview")
    def preview_tailoring_draft(draft_id: int) -> Response:
        preview_started = time.perf_counter()
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        draft_path = safe_local_path(text(row["draft_path"])) or safe_local_path(text(row["source_path"])) or tailoring_draft_path(draft_id)
        if draft_path is None or not draft_path.is_file():
            return jsonify({"error": "The current résumé draft DOCX is unavailable."}), 409
        preview_pdf = DATA_DIR / "tailoring_drafts" / str(draft_id) / "preview.pdf"
        preview_meta = preview_pdf.with_suffix(".meta.json")
        preview_pdf.parent.mkdir(parents=True, exist_ok=True)
        draft_version = tailoring_draft_version(draft_path)
        layout = validate_tailoring_draft_layout(draft_id, expected_version=draft_version)
        pdf = {"available": False, "reason": layout.get("reason") or "Word layout validation is unavailable."}
        pdf_cached = False
        pdf_generation_ms = 0.0
        if layout.get("available") and layout.get("verified"):
            cached_version = ""
            if preview_meta.is_file():
                try:
                    cached_version = text(json.loads(preview_meta.read_text(encoding="utf-8")).get("draft_version"))
                except (OSError, ValueError, TypeError):
                    cached_version = ""
            if preview_pdf.is_file() and cached_version == draft_version:
                pdf = {"available": True, "path": str(preview_pdf), "cached": True}
                pdf_cached = True
            else:
                export_started = time.perf_counter()
                pdf = export_docx_to_pdf(draft_path, preview_pdf)
                pdf_generation_ms = round((time.perf_counter() - export_started) * 1000, 2)
                pdf.setdefault("timings_ms", {})["pdf_generation"] = pdf_generation_ms
                if pdf.get("available") and tailoring_draft_version(draft_path) == draft_version:
                    try:
                        preview_meta.write_text(json.dumps({"draft_version": draft_version}), encoding="utf-8")
                    except OSError:
                        pass
                elif pdf.get("available"):
                    pdf = {"available": False, "reason": "The résumé draft changed while the PDF preview was generated. Refresh and try again."}
        text_started = time.perf_counter()
        preview_text = extract_docx_text(draft_path.read_bytes())
        text_ms = round((time.perf_counter() - text_started) * 1000, 2)
        timings = dict(layout.get("timings_ms") or {})
        timings["pdf_generation"] = pdf_generation_ms
        timings["preview_text_extraction"] = text_ms
        timings["preview_total"] = round((time.perf_counter() - preview_started) * 1000, 2)
        return jsonify({
            "draft_id": draft_id,
            "text": preview_text,
            "layout": layout,
            "pdf_available": bool(pdf.get("available")),
            "pdf_url": f"/api/tailoring/drafts/{draft_id}/preview.pdf" if pdf.get("available") else "",
            "pdf_reason": text(pdf.get("reason")),
            "cached": pdf_cached,
            "timings_ms": timings,
        })

    @app.get("/api/tailoring/drafts/<int:draft_id>/preview.pdf")
    def download_tailoring_preview_pdf(draft_id: int) -> Response:
        row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
        if row is None:
            return jsonify({"error": "Tailoring draft was not found"}), 404
        draft_path = safe_local_path(text(row["draft_path"])) or safe_local_path(text(row["source_path"])) or tailoring_draft_path(draft_id)
        preview_pdf = DATA_DIR / "tailoring_drafts" / str(draft_id) / "preview.pdf" if draft_path else None
        preview_meta = preview_pdf.with_suffix(".meta.json") if preview_pdf else None
        draft_version = tailoring_draft_version(draft_path) if draft_path and draft_path.is_file() else ""
        cached_version = ""
        if preview_meta and preview_meta.is_file():
            try:
                cached_version = text(json.loads(preview_meta.read_text(encoding="utf-8")).get("draft_version"))
            except (OSError, ValueError, TypeError):
                cached_version = ""
        if preview_pdf is None or not preview_pdf.is_file() or not draft_version or cached_version != draft_version:
            return jsonify({"error": "An accurate PDF preview is unavailable. Download the current DOCX instead."}), 404
        return send_file(preview_pdf, mimetype="application/pdf", as_attachment=False, download_name=f"tailoring-draft-{draft_id}.pdf")

    @app.get("/api/candidate-profiles/<int:profile_id>/keyword-memory")
    def list_keyword_memory(profile_id: int) -> Response:
        return jsonify([dict(row) for row in query_db("SELECT * FROM keyword_memory WHERE candidate_profile_id = ? ORDER BY normalized_keyword", [profile_id])])

    @app.post("/api/candidate-profiles/<int:profile_id>/keyword-memory")
    def save_keyword_memory(profile_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        keyword = text(payload.get("keyword"))
        normalized = normalize_keyword(keyword)
        status = text(payload.get("status")) or "unknown"
        if not normalized or status not in {"yes", "no", "unknown"}:
            return jsonify({"error": "Keyword and status (yes, no or unknown) are required"}), 400
        profile = query_db("SELECT id FROM candidate_profiles WHERE id = ?", [profile_id], one=True)
        if profile is None:
            return jsonify({"error": "Candidate profile was not found"}), 404
        existing = query_db("SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?", [profile_id, normalized], one=True)
        values = {
            "keyword": keyword,
            "status": status,
            "project_employer": text(payload.get("project_employer")) or text(existing["project_employer"] if existing else ""),
            "supporting_bullet": text(payload.get("supporting_bullet")) or text(existing["supporting_bullet"] if existing else ""),
            "source_fingerprint": text(payload.get("source_fingerprint")) or text(existing["source_fingerprint"] if existing else ""),
            "approved_replacement": text(payload.get("approved_replacement")) or text(existing["approved_replacement"] if existing else ""),
            "resume_id": int(payload.get("resume_id") or (existing["resume_id"] if existing and "resume_id" in existing.keys() else 0)),
            "source_paragraph_index": int(payload.get("source_paragraph_index") if payload.get("source_paragraph_index") is not None else (existing["source_paragraph_index"] if existing and "source_paragraph_index" in existing.keys() else -1)),
        }
        get_db().execute(
            """INSERT INTO keyword_memory(candidate_profile_id, normalized_keyword, keyword, status, project_employer, supporting_bullet, source_fingerprint, approved_replacement, resume_id, source_paragraph_index)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(candidate_profile_id, normalized_keyword) DO UPDATE SET keyword=excluded.keyword, status=excluded.status, project_employer=excluded.project_employer, supporting_bullet=excluded.supporting_bullet, source_fingerprint=excluded.source_fingerprint, approved_replacement=excluded.approved_replacement, resume_id=excluded.resume_id, source_paragraph_index=excluded.source_paragraph_index, updated_at=CURRENT_TIMESTAMP""",
            [profile_id, normalized, values["keyword"], values["status"], values["project_employer"], values["supporting_bullet"], values["source_fingerprint"], values["approved_replacement"], values["resume_id"], values["source_paragraph_index"]],
        )
        get_db().commit()
        return jsonify(dict(query_db("SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?", [profile_id, normalized], one=True)))

    @app.delete("/api/candidate-profiles/<int:profile_id>/keyword-memory/<path:normalized_keyword>")
    def delete_keyword_memory(profile_id: int, normalized_keyword: str) -> Response:
        get_db().execute("DELETE FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?", [profile_id, normalized_keyword])
        get_db().commit()
        return jsonify({"ok": True})

    @app.get("/api/candidate-profiles/<int:profile_id>/skill-memory")
    def list_skill_memory(profile_id: int) -> Response:
        return jsonify([dict(row) for row in query_db(
            "SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND confirmation_source = 'skill_confirmation' ORDER BY normalized_keyword",
            [profile_id],
        )])

    @app.post("/api/candidate-profiles/<int:profile_id>/skill-memory")
    def save_skill_memory(profile_id: int) -> Response:
        payload = request.get_json(force=True) or {}
        keyword = text(payload.get("keyword"))
        normalized = normalize_keyword(keyword)
        status = text(payload.get("status")) or "unknown"
        if not normalized or status not in {"yes", "no", "unknown"}:
            return jsonify({"error": "Keyword and status (yes, no or unknown) are required"}), 400
        if query_db("SELECT id FROM candidate_profiles WHERE id = ?", [profile_id], one=True) is None:
            return jsonify({"error": "Candidate profile was not found"}), 404
        now = datetime.now().isoformat(timespec="seconds")
        get_db().execute(
            """INSERT INTO keyword_memory(candidate_profile_id, normalized_keyword, keyword, status, project_employer, supporting_bullet, source_fingerprint, approved_replacement, resume_id, source_paragraph_index, confirmation_source, confirmed_at, notes)
               VALUES (?, ?, ?, ?, '', '', '', '', 0, -1, 'skill_confirmation', ?, ?)
               ON CONFLICT(candidate_profile_id, normalized_keyword) DO UPDATE SET keyword=excluded.keyword, status=excluded.status, confirmation_source='skill_confirmation', confirmed_at=excluded.confirmed_at, notes=excluded.notes, updated_at=CURRENT_TIMESTAMP""",
            [profile_id, normalized, keyword, status, now, text(payload.get("notes"))],
        )
        get_db().commit()
        return jsonify(dict(query_db(
            "SELECT * FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ?",
            [profile_id, normalized], one=True,
        )))

    @app.delete("/api/candidate-profiles/<int:profile_id>/skill-memory/<path:normalized_skill>")
    def delete_skill_memory(profile_id: int, normalized_skill: str) -> Response:
        normalized = normalize_keyword(normalized_skill)
        get_db().execute(
            "DELETE FROM keyword_memory WHERE candidate_profile_id = ? AND normalized_keyword = ? AND confirmation_source = 'skill_confirmation'",
            [profile_id, normalized],
        )
        get_db().commit()
        return jsonify({"ok": True})

    @app.get("/api/ollama/health")
    def ollama_health() -> Response:
        profile = load_profile()
        config = OllamaConfig.from_mapping(profile)
        return jsonify(build_ollama_health_report(config))

    @app.get("/api/health")
    def health() -> Response:
        diagnostics = collect_environment_diagnostics()
        diagnostics["database_path"] = str(DB_PATH)
        diagnostics["discovery_cache_path"] = str(DB_PATH)
        diagnostics["discovery_debug_path"] = str(DATA_DIR / "discovery_debug")
        diagnostics["profile_loaded"] = bool(load_profile())
        return jsonify(diagnostics)

    @app.post("/api/ollama/suggest")
    def ollama_suggest() -> Response:
        payload = request.get_json(force=True)
        profile = load_profile()
        config = OllamaConfig.from_mapping(profile)
        kind = text(payload.get("kind")) or "cover_letter"
        job = payload.get("job") or {}
        evidence = payload.get("evidence") or build_candidate_evidence(profile)
        prompt = build_ollama_prompt(kind, job, evidence, payload)
        response = request_json_completion(config, prompt, system="Return strict JSON only.")
        if not response.get("ok"):
            fallback = build_local_ollama_fallback(kind, job, evidence)
            return jsonify({"ok": False, "error": response.get("error", ""), "suggestion": fallback, "raw": response.get("raw", "")})
        suggestion = validate_ollama_suggestion(kind, response["data"], job, evidence)
        if suggestion["ok"]:
            return jsonify({"ok": True, "suggestion": suggestion["suggestion"], "raw": response.get("raw", "")})
        return jsonify({"ok": False, "error": suggestion["error"], "suggestion": build_local_ollama_fallback(kind, job, evidence), "raw": response.get("raw", "")})

    @app.get("/api/evidence")
    def list_evidence() -> Response:
        return jsonify(list_evidence_library())

    @app.post("/api/evidence/<int:evidence_id>/review")
    def review_evidence(evidence_id: int) -> Response:
        payload = request.get_json(force=True)
        updated = update_evidence_review(
            evidence_id,
            approved=payload.get("approved"),
            review_notes=text(payload.get("review_notes")),
        )
        if updated is None:
            return jsonify({"error": "Evidence item not found"}), 404
        return jsonify(updated)

    @app.get("/api/jobs/<int:job_id>/analysis")
    def job_evidence_analysis(job_id: int) -> Response:
        job = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if job is None:
            return jsonify({"error": "Job not found"}), 404
        return jsonify(build_job_evidence_analysis(job_to_dict(job), load_profile()))

    @app.get("/api/jobs/<int:job_id>/resume-variants")
    def job_resume_variants(job_id: int) -> Response:
        job = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if job is None:
            return jsonify({"error": "Job not found"}), 404
        return jsonify(list_resume_variants(job_id))

    @app.post("/api/resume-variants/<int:variant_id>/review")
    def review_resume_variant(variant_id: int) -> Response:
        payload = request.get_json(force=True)
        updated = update_resume_variant_review(
            variant_id,
            approved=payload.get("approved"),
            review_notes=text(payload.get("review_notes")),
        )
        if updated is None:
            return jsonify({"error": "Variant not found"}), 404
        return jsonify(updated)

    @app.post("/api/profile")
    def save_profile() -> Response:
        payload = request.get_json(force=True)
        profile = normalize_profile_payload(payload, load_profile())
        try:
            profile, location_result = geocode_profile_home_location(profile)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        upsert_profile(profile)
        sync_evidence_library(profile)
        saved = load_profile()
        saved["location_result"] = location_result
        return jsonify(saved)

    @app.post("/api/profile/upload")
    def upload_profile_file() -> Response:
        uploaded = request.files.get("file")
        if not uploaded:
            return jsonify({"error": "No file uploaded"}), 400
        filename = uploaded.filename or "resume.txt"
        template_kind = text(request.form.get("template_kind")).lower()
        suffix = Path(filename).suffix.lower()
        try:
            content = uploaded.read()
            extracted = extract_uploaded_text(filename, content)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        profile = load_profile()
        warning = ""
        status_message = ""
        if template_kind == "cover_letter":
            if suffix != ".docx":
                return jsonify({"error": "Upload a DOCX cover-letter template."}), 400
            template_path = save_master_cover_letter_template(filename, content)
            profile["cover_letter_template"] = extracted
            profile["cover_letter_docx_template_path"] = str(template_path)
            profile["cover_letter_template_status"] = "DOCX template uploaded"
            status_message = "DOCX template uploaded — formatting-preserving generation available"
        else:
            profile["resume_text"] = extracted
            if suffix == ".docx":
                template_path = save_master_resume_template(filename, content)
                profile["resume_docx_template_path"] = str(template_path)
            else:
                profile["resume_docx_template_path"] = ""
                warning = "Upload a DOCX resume to generate a format-preserving tailored resume."
        upsert_profile(profile)
        sync_evidence_library(profile)
        response: dict[str, Any] = {}
        if warning:
            response["warning"] = warning
        else:
            if template_kind == "cover_letter":
                response["cover_letter_template"] = extracted
                response["cover_letter_docx_template_path"] = profile["cover_letter_docx_template_path"]
                response["cover_letter_template_status"] = profile["cover_letter_template_status"]
                response["status_message"] = status_message
            else:
                response["resume_text"] = extracted
                response["resume_docx_template_path"] = profile["resume_docx_template_path"]
        if template_kind != "cover_letter" and "resume_text" not in response:
            response["resume_text"] = extracted
        return jsonify(response)

    @app.get("/api/jobs")
    def list_jobs() -> Response:
        selected_applicant_id = applicant_profile_id(request.args)
        application_history = as_bool(request.args.get("application_history"))
        lightweight = as_bool(request.args.get("lightweight"))
        history_category = text(request.args.get("history_category")).lower()
        history_query = normalize_space(text(request.args.get("history_q")))
        history_sort = text(request.args.get("history_sort") or "date").lower()
        if application_history and not selected_applicant_id:
            return jsonify({"error": "candidate_profile_id is required for application history."}), 400
        # Canonical children remain available through audit/reconciliation
        # views, but ordinary user-facing job/application lists show one
        # vacancy identity only.
        history_where = ""
        history_args: list[Any] = []
        if application_history:
            category_states = {
                "applied": ("applied",),
                "saved": ("saved",),
                "skipped": ("skipped", "ignored"),
            }
            states = category_states.get(history_category, ("applied", "saved", "skipped", "ignored"))
            placeholders = ",".join("?" for _ in states)
            history_where = f" AND EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ? AND s.state IN ({placeholders}))"
            history_args.extend([selected_applicant_id, *states])
            if history_query:
                pattern = f"%{history_query}%"
                history_where += " AND (jobs.company LIKE ? OR jobs.title LIKE ? OR jobs.location LIKE ? OR jobs.notes LIKE ? OR jobs.required_skills LIKE ?)"
                history_args.extend([pattern] * 5)
        base_query = "SELECT * FROM jobs WHERE canonical_job_id IN (0, '')" + history_where
        if application_history:
            total = query_db("SELECT COUNT(*) AS total FROM jobs WHERE canonical_job_id IN (0, '')" + history_where, history_args, one=True)
            page_size = clamp_int_default(request.args.get("page_size"), 50, 1, 100)
            page = clamp_int_default(request.args.get("page"), 0, 0, 100000)
            sort_columns = {
                "date": "updated_at DESC, id DESC",
                "salary": "salary DESC, updated_at DESC, id DESC",
                "location": "location COLLATE NOCASE ASC, updated_at DESC, id DESC",
                "company": "company COLLATE NOCASE ASC, title COLLATE NOCASE ASC, id DESC",
                "title": "title COLLATE NOCASE ASC, company COLLATE NOCASE ASC, id DESC",
            }
            order_by = sort_columns.get(history_sort, sort_columns["date"])
            rows = query_db(base_query + f" ORDER BY {order_by} LIMIT ? OFFSET ?", [*history_args, page_size, page * page_size])
        else:
            total = None
            page_size = page = None
            rows = query_db(base_query + " ORDER BY date_added DESC, id DESC")
        evidence_profile = None
        if request.args.get("candidate_profile_id") and not lightweight:
            try:
                selected = resolve_tailoring_resume_profile({"candidate_profile_id": request.args.get("candidate_profile_id"), "resume_id": request.args.get("resume_id")})
                evidence_profile = selected["profile"]
            except ValueError as exc:
                # Inbox/history remains usable without a résumé.  ECE is
                # explicitly résumé-independent, and SWE users may inspect
                # stored jobs before uploading a document.
                if "no base" not in str(exc).lower() and "resume" not in str(exc).lower() and "résumé" not in str(exc).lower():
                    return jsonify({"error": str(exc)}), 400
        statuses = _preparation_statuses([int(row["id"]) for row in rows])
        result = []
        for row in rows:
            item = job_to_dict(row, evidence_profile, include_qualification=not lightweight, include_legacy_details=False, preparation_status=statuses.get(int(row["id"])))
            if selected_applicant_id:
                apply_applicant_lifecycle_to_job(item, selected_applicant_id)
            result.append(item)
        response = jsonify(result)
        if application_history:
            response.headers["X-Job-Tracker-Total"] = str(int(total["total"] or 0) if total else 0)
            response.headers["X-Job-Tracker-Page"] = str(page)
            response.headers["X-Job-Tracker-Page-Size"] = str(page_size)
        return response

    @app.post("/api/jobs/<int:job_id>/applied")
    def mark_job_applied(job_id: int) -> Response:
        """Record a manual external application without changing job identity."""
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        payload = request.get_json(silent=True) or {}
        selected_applicant_id = applicant_profile_id(payload)
        if selected_applicant_id or text(existing["discovery_first_seen_at"]):
            try:
                validate_discovery_action_owner(existing, payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        applied_date = text(payload.get("date_applied")) or text(existing["date_applied"]) or date.today().isoformat()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", applied_date):
            return jsonify({"error": "date_applied must use YYYY-MM-DD"}), 400
        if selected_applicant_id:
            set_applicant_discovery_state(job_id, selected_applicant_id, "applied", applied_date)
        else:
            get_db().execute(
                """UPDATE jobs SET status = 'Applied', date_applied = ?,
                   discovery_state = CASE WHEN discovery_first_seen_at <> '' THEN 'applied' ELSE discovery_state END,
                   updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                [applied_date, job_id],
            )
        get_db().commit()
        result = job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True), include_legacy_details=False)
        if selected_applicant_id:
            apply_applicant_lifecycle_to_job(result, selected_applicant_id)
        return jsonify(result)

    @app.post("/api/jobs/<int:job_id>/save")
    def save_job_for_later(job_id: int) -> Response:
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        payload = request.get_json(silent=True) or {}
        selected_applicant_id = applicant_profile_id(payload)
        if selected_applicant_id or text(existing["discovery_first_seen_at"]):
            try:
                validate_discovery_action_owner(existing, payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if selected_applicant_id:
            set_applicant_discovery_state(job_id, selected_applicant_id, "saved")
        else:
            get_db().execute(
                """UPDATE jobs SET status = 'Saved',
                   discovery_state = CASE WHEN discovery_first_seen_at <> '' THEN 'saved' ELSE discovery_state END,
                   updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                [job_id],
            )
        get_db().commit()
        result = job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True), include_legacy_details=False)
        if selected_applicant_id:
            apply_applicant_lifecycle_to_job(result, selected_applicant_id)
        return jsonify(result)

    @app.post("/api/jobs/<int:job_id>/skip")
    def skip_job(job_id: int) -> Response:
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        payload = request.get_json(silent=True) or {}
        requested_profile = clamp_int(payload.get("candidate_profile_id"), 0, 10**9)
        if requested_profile or text(existing["discovery_first_seen_at"]):
            try:
                validate_discovery_action_owner(existing, payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        stored_profile = clamp_int(existing["candidate_profile_id"], 0, 10**9)
        if stored_profile and requested_profile != stored_profile:
            return jsonify({"error": "This discovery result belongs to a different applicant profile."}), 409
        if requested_profile:
            set_applicant_discovery_state(job_id, requested_profile, "ignored")
        else:
            get_db().execute("UPDATE jobs SET discovery_state = 'ignored', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        return jsonify({"ok": True, "candidate_profile_id": stored_profile or requested_profile})

    @app.post("/api/jobs/<int:job_id>/workplace")
    def confirm_job_workplace(job_id: int) -> Response:
        """Save an applicant-specific owner-confirmed workplace."""
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        if not profile_id:
            return jsonify({"error": "Select an applicant before confirming a workplace."}), 400
        stored_profile = clamp_int(existing["candidate_profile_id"], 0, 10**9)
        if stored_profile and stored_profile != profile_id:
            return jsonify({"error": "This workplace belongs to a different applicant profile."}), 409
        address = normalize_space(text(payload.get("address")))
        postal = normalize_canadian_postal_code(extract_canadian_postal_code(text(payload.get("postal_code") or address)))
        if not address and not postal:
            return jsonify({"error": "Enter a workplace address or Canadian postal code."}), 400
        get_db().execute(
            """INSERT INTO discovery_applicant_workplaces(job_id, applicant_profile_id, workplace_address, workplace_postal_code)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(job_id, applicant_profile_id) DO UPDATE SET workplace_address = excluded.workplace_address,
                 workplace_postal_code = excluded.workplace_postal_code, confirmed_at = CURRENT_TIMESTAMP""",
            [job_id, profile_id, address, postal],
        )
        get_db().commit()
        return jsonify({"ok": True, "job_id": job_id, "candidate_profile_id": profile_id, "workplace_address": address, "workplace_postal_code": postal, "confidence": "confirmed_by_owner"})

    @app.post("/api/jobs")
    def create_job() -> Response:
        payload = request.get_json(force=True)
        clean = normalize_job_payload(payload)
        db = get_db()
        cursor = db.execute(
            f"""
            INSERT INTO jobs ({', '.join(JOB_COLUMNS.keys())})
            VALUES ({', '.join(['?'] * len(JOB_COLUMNS))})
            """,
            tuple(clean[column] for column in JOB_COLUMNS),
        )
        db.commit()
        job = query_db("SELECT * FROM jobs WHERE id = ?", [cursor.lastrowid], one=True)
        return jsonify(job_to_dict(job)), 201

    @app.put("/api/jobs/<int:job_id>")
    def update_job(job_id: int) -> Response:
        payload = request.get_json(force=True)
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        merged = job_to_dict(existing)
        merged.update(payload)
        clean = normalize_job_payload(merged)
        selected_applicant_id = applicant_profile_id(payload)
        if selected_applicant_id:
            try:
                validate_discovery_action_owner(existing, payload)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        applicant_applied_date = text(payload.get("date_applied")) or date.today().isoformat()
        if selected_applicant_id and text(payload.get("status")) == "Applied":
            set_applicant_discovery_state(job_id, selected_applicant_id, "applied", applicant_applied_date)
            clean["status"] = text(existing["status"])
            clean["date_applied"] = text(existing["date_applied"])
        assignments = ", ".join([f"{column} = ?" for column in JOB_COLUMNS])
        get_db().execute(
            f"UPDATE jobs SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (*[clean[column] for column in JOB_COLUMNS], job_id),
        )
        get_db().commit()
        job = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        result = job_to_dict(job)
        if selected_applicant_id:
            apply_applicant_lifecycle_to_job(result, selected_applicant_id)
        return jsonify(result)

    @app.delete("/api/jobs/<int:job_id>")
    def delete_job(job_id: int) -> Response:
        get_db().execute("DELETE FROM jobs WHERE id = ?", [job_id])
        get_db().commit()
        return jsonify({"ok": True})

    @app.get("/api/shortlist")
    def list_shortlist() -> Response:
        rows = query_db(
            """
            SELECT * FROM jobs
            WHERE status = 'shortlisted'
            ORDER BY date_shortlisted DESC, date_added DESC, id DESC
            """
        )
        return jsonify([job_to_dict(row) for row in rows])

    @app.post("/api/shortlist")
    def create_shortlist_item() -> Response:
        payload = request.get_json(force=True)
        try:
            generation_profile = resolve_generation_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        clean = normalize_job_payload({**payload, "status": "shortlisted"})
        existing = find_existing_shortlist_match(clean)
        if existing is not None:
            existing_dict = job_to_dict(existing)
            if text(existing_dict.get("status")) == "shortlisted":
                return jsonify({**existing_dict, "duplicate": True, "restored": False})
            restore_shortlist_item(existing_dict["id"])
            generation = generate_and_store_shortlist_documents(existing_dict["id"], profile_override=generation_profile)
            job = query_db("SELECT * FROM jobs WHERE id = ?", [existing_dict["id"]], one=True)
            return jsonify({**job_to_dict(job), "generation": generation, "duplicate": False, "restored": True}), 200

        today = date.today().isoformat()
        clean["status"] = "shortlisted"
        clean["date_shortlisted"] = text(clean.get("date_shortlisted")) or today
        clean["date_added"] = text(clean.get("date_added")) or today
        clean["resume_generation_status"] = "pending"
        clean["cover_letter_generation_status"] = "pending"
        clean["resume_generation_error"] = ""
        clean["cover_letter_generation_error"] = ""
        clean["cover_letter_generation_warning"] = ""
        clean["generation_error"] = ""
        db = get_db()
        cursor = db.execute(
            f"""
            INSERT INTO jobs ({', '.join(JOB_COLUMNS.keys())})
            VALUES ({', '.join(['?'] * len(JOB_COLUMNS))})
            """,
            tuple(clean[column] for column in JOB_COLUMNS),
        )
        db.commit()
        job_id = int(cursor.lastrowid)
        generation = generate_and_store_shortlist_documents(job_id, profile_override=generation_profile)
        job = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        return jsonify({**job_to_dict(job), "generation": generation, "duplicate": False, "restored": False}), 201

    @app.post("/api/shortlist/<int:job_id>/regenerate")
    def regenerate_shortlist_documents(job_id: int) -> Response:
        job = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if job is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            generation_profile = resolve_generation_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        generation = generate_and_store_shortlist_documents(job_id, profile_override=generation_profile)
        refreshed = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        return jsonify({**job_to_dict(refreshed), "generation": generation})

    @app.post("/api/shortlist/<int:job_id>/keyword-score")
    def shortlist_keyword_score(job_id: int) -> Response:
        """Score the selected base résumé without generating or changing documents."""
        row = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            selected_profile = resolve_generation_profile(payload)
            profile = selected_profile if selected_profile is not None else load_profile()
            if selected_profile is not None and not text(profile.get("resume_text")):
                raise ValueError("Selected base résumé has no readable text to score")
            if selected_profile is None and not profile_has_generation_source(profile):
                raise ValueError("Complete the Profile page with resume, project, or work-experience details before reviewing Keywords Score")
            job = job_to_dict(row)
            score = build_keywords_score_report(job, profile)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(
            {
                "keywords_score": score,
                "candidate_profile_id": profile.get("_candidate_profile_id", ""),
                "resume_id": payload.get("resume_id", ""),
                "generated": False,
            }
        )

    @app.post("/api/shortlist/<int:job_id>/regenerate-resume")
    def regenerate_shortlist_resume(job_id: int) -> Response:
        job = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if job is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            generation_profile = resolve_generation_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        generation = generate_and_store_shortlist_documents(job_id, {"resume"}, generation_profile)
        refreshed = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        return jsonify({**job_to_dict(refreshed), "generation": generation})

    @app.post("/api/shortlist/<int:job_id>/regenerate-cover-letter")
    def regenerate_shortlist_cover_letter(job_id: int) -> Response:
        job = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if job is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            generation_profile = resolve_generation_profile(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        generation = generate_and_store_shortlist_documents(job_id, {"cover_letter"}, generation_profile)
        refreshed = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        return jsonify({**job_to_dict(refreshed), "generation": generation})

    @app.delete("/api/shortlist/<int:job_id>")
    def remove_shortlist_item(job_id: int) -> Response:
        existing = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        get_db().execute(
            """
            UPDATE jobs
            SET status = 'Saved',
                resume_generation_status = '',
                cover_letter_generation_status = '',
                resume_generation_error = '',
                cover_letter_generation_error = '',
                cover_letter_generation_warning = '',
                generation_error = '',
                resume_docx_path = '',
                cover_letter_docx_path = '',
                generated_at = '',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [job_id],
        )
        get_db().commit()
        return jsonify({"ok": True, "restored_to_saved": True})

    @app.post("/api/shortlist/<int:job_id>/applied")
    def mark_shortlist_applied(job_id: int) -> Response:
        existing = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if existing is None:
            return jsonify({"error": "Job not found"}), 404
        get_db().execute(
            """UPDATE jobs
               SET status = 'Applied', date_applied = ?,
                   discovery_state = CASE WHEN discovery_first_seen_at <> '' THEN 'applied' ELSE discovery_state END,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            [date.today().isoformat(), job_id],
        )
        get_db().commit()
        return jsonify(job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)))

    @app.get("/api/shortlist/<int:job_id>/resume")
    def download_shortlist_resume(job_id: int) -> Response:
        return download_shortlist_document(job_id, "resume")

    @app.get("/api/shortlist/<int:job_id>/cover-letter")
    def download_shortlist_cover_letter(job_id: int) -> Response:
        return download_shortlist_document(job_id, "cover_letter")

    @app.get("/api/shortlist/<int:job_id>/preview")
    def preview_shortlist_documents(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND status = 'shortlisted'", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Shortlisted job not found"}), 404
        folder = generated_applications_dir() / str(job_id)

        def read_draft(name: str) -> str:
            path = folder / name
            if not path.is_file():
                return ""
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                return ""

        def read_docx(field: str) -> tuple[str, bool]:
            path = safe_generated_path(row[field])
            if path is None or not path.is_file():
                return "", False
            try:
                document = Document(io.BytesIO(path.read_bytes()))
                value = "\n".join(paragraph.text for paragraph in iter_document_paragraphs(document) if paragraph.text.strip())
                return value, True
            except (OSError, ValueError, zipfile.BadZipFile):
                return "", False

        resume_preview, resume_available = read_docx("resume_docx_path")
        cover_preview, cover_available = read_docx("cover_letter_docx_path")

        return jsonify({
            "resume": resume_preview,
            "cover_letter": cover_preview,
            "resume_draft": read_draft("resume.txt"),
            "cover_letter_draft": read_draft("cover_letter.txt"),
            "resume_source": "successful_docx" if resume_available else "unavailable",
            "cover_letter_source": "successful_docx" if cover_available else "unavailable",
            "resume_status": text(row["resume_generation_status"]),
            "cover_letter_status": text(row["cover_letter_generation_status"]),
            "generation_debug": load_generation_debug(job_id),
        })

    @app.post("/api/jobs/from-description")
    def job_from_description() -> Response:
        payload = request.get_json(force=True)
        description = text(payload.get("job_description"))
        details = extract_job_details(description, text(payload.get("source")) or "Pasted description")
        details["job_description"] = description
        return jsonify(details)

    @app.post("/api/jobs/from-url")
    def job_from_url() -> Response:
        payload = request.get_json(force=True)
        url = text(payload.get("url"))
        if not url:
            return jsonify({"error": "URL is required"}), 400
        try:
            page_text = fetch_public_page_text(url)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        details = extract_job_details(page_text, source_from_url(url))
        details["url"] = url
        details["application_url"] = url
        details["job_description"] = page_text[:20000]
        return jsonify(details)

    @app.post("/api/jobs/import-csv")
    def import_jobs_csv() -> Response:
        uploaded = request.files.get("file")
        if not uploaded:
            return jsonify({"error": "No CSV file uploaded"}), 400
        content = uploaded.read().decode("utf-8-sig", errors="replace")
        imported = import_csv_jobs(content)
        return jsonify({"imported": imported})

    @app.post("/api/applications/import-history")
    def import_historical_applications() -> Response:
        """Preview or record applications made before Job Tracker.

        This endpoint deliberately defaults to preview.  Exact URL/source
        identity reconciles an existing vacancy; title/company similarity is
        reported as a possible duplicate and never creates an automatic
        merge.  Applicant state is additive and never overwrites an existing
        Applied decision or date.
        """
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        if not profile_id:
            return jsonify({"error": "candidate_profile_id is required for application history import."}), 400
        profile = query_db("SELECT id, workflow FROM candidate_profiles WHERE id = ?", [profile_id], one=True)
        if profile is None:
            return jsonify({"error": "The selected applicant profile was not found."}), 400
        workflow = text(payload.get("workflow")).lower() or text(profile["workflow"]).lower() or "software"
        try:
            validate_discovery_applicant({"candidate_profile_id": profile_id, "workflow": workflow}, workflow)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        records = payload.get("records")
        if not isinstance(records, list):
            records = []
        csv_text = text(payload.get("csv"))
        if csv_text:
            try:
                parsed = list(csv.DictReader(io.StringIO(csv_text)))
            except (csv.Error, UnicodeError) as exc:
                return jsonify({"error": f"CSV could not be read: {exc}"}), 400
            records.extend(parsed)
        if not records:
            return jsonify({"error": "Provide at least one application record or CSV."}), 400

        def field(record: dict[str, Any], *names: str) -> str:
            lowered = {str(key).strip().lower().replace(" ", "_"): value for key, value in record.items()}
            for name in names:
                value = text(lowered.get(name))
                if value:
                    return value
            return ""

        outcomes: list[dict[str, Any]] = []
        for raw in records[:1000]:
            if not isinstance(raw, dict):
                outcomes.append({"outcome": "invalid", "reason": "Record is not an object."})
                continue
            url = field(raw, "url", "posting_url", "job_url", "link")
            company = field(raw, "company", "employer")
            title = field(raw, "title", "job_title", "position")
            applied_date = field(raw, "date_applied", "application_date", "date", "applied")
            source = field(raw, "source", "provider") or "historical_import"
            source_id = field(raw, "source_job_id", "requisition_id", "req_id")
            location = field(raw, "location")
            try:
                parsed_date = datetime.fromisoformat(applied_date.replace("Z", "+00:00")).date().isoformat()
            except (TypeError, ValueError):
                parsed_date = ""
            if not (re.match(r"^https?://", url, re.I) and company and title and parsed_date):
                outcomes.append({"outcome": "invalid", "url": url, "company": company, "title": title, "reason": "URL, company, title and a valid application date are required."})
                continue
            candidate = normalize_job_payload({
                "source": source, "source_job_id": source_id, "title": title,
                "company": company, "location": location, "job_url": url,
                "url": url, "application_url": url,
                "description": f"Historical application record for {title} at {company}.",
                "candidate_profile_id": 0,
            })
            existing = find_existing_job_match(candidate)
            possible = None if existing is not None else query_db(
                """SELECT * FROM jobs WHERE lower(company) = lower(?) AND lower(title) = lower(?)
                   ORDER BY id LIMIT 1""", [company, title], one=True,
            )
            if existing is not None:
                outcomes.append({"outcome": "matched_existing", "job_id": int(existing["id"]), "url": url, "company": company, "title": title, "date_applied": parsed_date})
            elif possible is not None:
                outcomes.append({"outcome": "possible_duplicate", "possible_job_id": int(possible["id"]), "url": url, "company": company, "title": title, "date_applied": parsed_date, "source": source, "source_job_id": source_id, "location": location, "candidate": candidate, "reason": "Same company and title, but no verified identity match."})
            else:
                outcomes.append({"outcome": "new_imported", "url": url, "company": company, "title": title, "date_applied": parsed_date, "candidate": candidate})

        preview = not (payload.get("confirm_apply") is True and payload.get("preview") is False)
        if not preview:
            db = get_db()
            for outcome in outcomes:
                if outcome["outcome"] == "matched_existing":
                    job_id = int(outcome["job_id"])
                    current = query_db("SELECT state, date_applied FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [job_id, profile_id], one=True)
                    if not current or text(current["state"]) != "applied":
                        set_applicant_discovery_state(job_id, profile_id, "applied", outcome["date_applied"])
                elif outcome["outcome"] == "new_imported":
                    candidate = dict(outcome.pop("candidate"))
                    inserted = persist_discovery_jobs([candidate], None, None)
                    if not inserted["new_job_ids"]:
                        outcome["outcome"] = "matched_existing"
                        outcome["job_id"] = int(candidate.get("id") or 0)
                    else:
                        job_id = int(inserted["new_job_ids"][0])
                        outcome["job_id"] = job_id
                    set_applicant_discovery_state(job_id, profile_id, "applied", outcome["date_applied"])
                elif outcome["outcome"] == "possible_duplicate":
                    candidate = dict(outcome.pop("candidate"))
                    candidate.update({
                        "possible_duplicate": 1,
                        "possible_duplicate_job_id": int(outcome["possible_job_id"]),
                        "discovery_occupation": "early childhood educator" if workflow == "ece" else "software developer",
                        "discovery_result_category": "review_required",
                        "discovery_result_reason": "Possible duplicate requires owner review; no verified requisition or URL identity was available.",
                    })
                    inserted = persist_discovery_jobs([candidate], None, None)
                    if inserted["new_job_ids"]:
                        imported_job_id = int(inserted["new_job_ids"][0])
                        outcome["job_id"] = imported_job_id
                        evidence = {"url": outcome["url"], "company": outcome["company"], "title": outcome["title"], "source": outcome.get("source", "historical_import"), "source_job_id": outcome.get("source_job_id", ""), "location": outcome.get("location", "")}
                        match = db.execute(
                            """INSERT INTO discovery_applicant_duplicate_matches
                               (imported_job_id, existing_job_id, applicant_profile_id, application_date, evidence_json)
                               VALUES (?, ?, ?, ?, ?)
                               ON CONFLICT(imported_job_id, applicant_profile_id) DO UPDATE SET
                                 existing_job_id = excluded.existing_job_id,
                                 application_date = excluded.application_date,
                                 evidence_json = excluded.evidence_json,
                                 status = CASE WHEN discovery_applicant_duplicate_matches.status = 'pending' THEN 'pending' ELSE discovery_applicant_duplicate_matches.status END,
                                 updated_at = CURRENT_TIMESTAMP""",
                            [imported_job_id, int(outcome["possible_job_id"]), profile_id, outcome["date_applied"], dumps_json(evidence, sort_keys=True)],
                        )
                        outcome["pending_match_id"] = int(match.lastrowid or db.execute("SELECT id FROM discovery_applicant_duplicate_matches WHERE imported_job_id = ? AND applicant_profile_id = ?", [imported_job_id, profile_id]).fetchone()[0])
                    else:
                        held = find_existing_job_match(candidate)
                        if held is not None:
                            outcome["job_id"] = int(held["id"])
            db.commit()
        for outcome in outcomes:
            outcome.pop("candidate", None)
        counts = dict(Counter(item["outcome"] for item in outcomes))
        return jsonify({"preview": preview, "outcomes": outcomes, "counts": counts, "message": "Preview only; no application history changed." if preview else "Application history recorded without overwriting existing Applied decisions."})

    @app.get("/api/applications/duplicate-matches")
    def list_historical_duplicate_matches() -> Response:
        profile_id = applicant_profile_id(request.args)
        if not profile_id:
            return jsonify({"error": "candidate_profile_id is required for duplicate-match review."}), 400
        rows = query_db(
            """SELECT m.*, imported.title AS imported_title, imported.company AS imported_company,
                      imported.url AS imported_url, existing.title AS existing_title,
                      existing.company AS existing_company, existing.url AS existing_url
               FROM discovery_applicant_duplicate_matches m
               JOIN jobs imported ON imported.id = m.imported_job_id
               JOIN jobs existing ON existing.id = m.existing_job_id
               WHERE m.applicant_profile_id = ? AND m.status = 'pending'
               ORDER BY m.created_at, m.id""",
            [profile_id],
        )
        return jsonify([
            {
                "id": int(row["id"]), "status": text(row["status"]),
                "applicant_profile_id": int(row["applicant_profile_id"]), "application_date": text(row["application_date"]),
                "evidence": parse_json_object(row["evidence_json"]),
                "imported": {"job_id": int(row["imported_job_id"]), "title": text(row["imported_title"]), "company": text(row["imported_company"]), "url": text(row["imported_url"])},
                "existing": {"job_id": int(row["existing_job_id"]), "title": text(row["existing_title"]), "company": text(row["existing_company"]), "url": text(row["existing_url"])},
            }
            for row in rows
        ])

    @app.post("/api/applications/duplicate-matches/<int:match_id>/resolve")
    def resolve_historical_duplicate_match(match_id: int) -> Response:
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        if not profile_id:
            return jsonify({"error": "candidate_profile_id is required to resolve a duplicate match."}), 400
        resolution = normalize_space(text(payload.get("resolution"))).lower()
        if resolution not in {"same_vacancy", "different_vacancy"}:
            return jsonify({"error": "resolution must be same_vacancy or different_vacancy."}), 400
        match = query_db("SELECT * FROM discovery_applicant_duplicate_matches WHERE id = ? AND applicant_profile_id = ? AND status = 'pending'", [match_id, profile_id], one=True)
        if match is None:
            return jsonify({"error": "Pending duplicate match not found for this applicant."}), 404
        db = get_db()
        applied_date = text(match["application_date"])
        # The imported historical row is itself an application record in both
        # decisions.  Different-vacancy only releases the existing actionable
        # requisition; it must not make the imported application disappear.
        imported_current = query_db("SELECT state FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [int(match["imported_job_id"]), profile_id], one=True)
        if not imported_current or text(imported_current["state"]) != "applied":
            set_applicant_discovery_state(int(match["imported_job_id"]), profile_id, "applied", applied_date)
        if resolution == "same_vacancy":
            current = query_db("SELECT state, date_applied FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [int(match["existing_job_id"]), profile_id], one=True)
            if not current or text(current["state"]) != "applied":
                set_applicant_discovery_state(int(match["existing_job_id"]), profile_id, "applied", applied_date)
            elif not text(current["date_applied"]) and applied_date:
                db.execute("UPDATE discovery_applicant_states SET date_applied = ?, updated_at = CURRENT_TIMESTAMP WHERE job_id = ? AND applicant_profile_id = ?", [applied_date, int(match["existing_job_id"]), profile_id])
        db.execute("UPDATE discovery_applicant_duplicate_matches SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND applicant_profile_id = ?", ["resolved_same" if resolution == "same_vacancy" else "resolved_different", match_id, profile_id])
        db.commit()
        return jsonify({"ok": True, "id": match_id, "resolution": resolution, "application_date": text(match["application_date"]), "original_job_id": int(match["existing_job_id"]), "imported_job_id": int(match["imported_job_id"])})

    @app.get("/api/discovery/reconciliation/preview")
    def preview_discovery_reconciliation() -> Response:
        applicant_id = applicant_profile_id(request.args)
        candidates = reconciliation_candidate_groups(applicant_id)
        reconciliation_id = uuid.uuid4().hex
        token = hashlib.sha256(dumps_json(candidates, sort_keys=True).encode("utf-8")).hexdigest()
        all_ids = [job_id for candidate in candidates for job_id in candidate["job_ids"]]
        fingerprint = reconciliation_state_fingerprint(all_ids)
        get_db().execute(
            "INSERT INTO discovery_reconciliation_runs(reconciliation_id, applicant_profile_id, status, candidate_json, state_fingerprint) VALUES (?, ?, 'preview', ?, ?)",
            [reconciliation_id, applicant_id, dumps_json(candidates, sort_keys=True), fingerprint],
        )
        get_db().executemany(
            "INSERT INTO discovery_reconciliation_conflicts(reconciliation_id, conflict_key, applicant_profile_id, job_ids_json, decisions_json) VALUES (?, ?, ?, ?, ?)",
            [(reconciliation_id, conflict["conflict_key"], conflict["applicant_profile_id"], dumps_json(conflict["job_ids"]), dumps_json(conflict["decisions"])) for candidate in candidates for conflict in candidate.get("decision_conflicts", [])],
        )
        get_db().commit()
        return jsonify({"preview": True, "reconciliation_id": reconciliation_id, "confirmation_token": token, "state_fingerprint": fingerprint, "candidate_count": len(candidates), "candidate_generation": dict(_LAST_RECONCILIATION_STATS), "candidates": candidates, "before_counts": {"groups": len(candidates), "jobs": len(all_ids)}, "mutated": False})

    @app.post("/api/discovery/reconciliation/<reconciliation_id>/apply")
    def apply_discovery_reconciliation(reconciliation_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        row = query_db("SELECT * FROM discovery_reconciliation_runs WHERE reconciliation_id = ?", [reconciliation_id], one=True)
        if row is None:
            return jsonify({"error": "Reconciliation preview was not found."}), 404
        all_candidates = parse_json_array(row["candidate_json"])
        token = hashlib.sha256(dumps_json(all_candidates, sort_keys=True).encode("utf-8")).hexdigest()
        if payload.get("confirmation_token") != token or payload.get("confirm") is not True:
            return jsonify({"error": "Explicit confirmation token and confirm=true are required; no records changed."}), 409
        if text(row["status"]) == "applied":
            return jsonify({"ok": True, "idempotent": True, "reconciliation_id": reconciliation_id, "status": "applied"})
        current_fingerprint = reconciliation_state_fingerprint([job_id for candidate in all_candidates for job_id in candidate.get("job_ids", [])])
        if current_fingerprint != text(row["state_fingerprint"]):
            return jsonify({"error": "This reconciliation preview is stale because a vacancy or applicant decision changed. Create a new preview.", "stale": True}), 409
        resolutions = payload.get("resolutions") if isinstance(payload.get("resolutions"), dict) else {}
        selection_mode = text(payload.get("selection_mode")).lower()
        selected_group_keys = payload.get("group_keys")
        explicit_selection = selection_mode == "strong_only" or selected_group_keys is not None
        if selected_group_keys is not None and not isinstance(selected_group_keys, list):
            return jsonify({"error": "group_keys must be an array of preview group keys."}), 400
        candidate_by_key = {
            "group:" + ",".join(map(str, candidate.get("job_ids", []))): candidate
            for candidate in all_candidates
        }
        if selection_mode not in {"", "strong_only"} and selected_group_keys is None:
            return jsonify({"error": "selection_mode must be strong_only or omitted."}), 400
        if selection_mode == "strong_only":
            selected_group_keys = [
                key for key, candidate in candidate_by_key.items()
                if candidate.get("identity_status") == "strong"
                and not candidate.get("requires_review")
                and not candidate.get("decision_conflicts")
            ]
        elif selected_group_keys is None:
            selected_group_keys = list(candidate_by_key)
        unknown_groups = [key for key in selected_group_keys if key not in candidate_by_key]
        if unknown_groups:
            return jsonify({"error": "One or more selected reconciliation groups are not in this preview.", "unknown_groups": unknown_groups}), 409
        selected_candidates = [candidate_by_key[key] for key in selected_group_keys]
        selected_job_ids = [int(job_id) for candidate in selected_candidates for job_id in candidate.get("job_ids", [])]
        if len(selected_job_ids) != len(set(selected_job_ids)):
            return jsonify({"error": "Selected reconciliation groups overlap; no records changed."}), 409
        if explicit_selection:
            unsafe_groups = [
                key for key in selected_group_keys
                if candidate_by_key[key].get("identity_status") != "strong"
                or candidate_by_key[key].get("requires_review")
                or candidate_by_key[key].get("decision_conflicts")
            ]
            if unsafe_groups:
                return jsonify({"error": "Only strong, conflict-free reconciliation groups may be selected.", "unsafe_groups": unsafe_groups}), 409
        if not selected_candidates:
            return jsonify({"error": "No strong, conflict-free reconciliation groups were selected; no records changed."}), 409
        candidates = selected_candidates
        unresolved = []
        for candidate in candidates:
            group_key = "group:" + ",".join(map(str, candidate.get("job_ids", [])))
            if candidate.get("identity_status") == "contradictory":
                unresolved.append(group_key)
            if candidate.get("requires_review") and resolutions.get(group_key) != "merge":
                unresolved.append(group_key)
            for conflict in candidate.get("decision_conflicts", []):
                resolution = resolutions.get(conflict["conflict_key"])
                if resolution not in {"saved", "skipped", "applied", "reviewed", "ignored"} or (any(item.get("state") == "applied" for item in conflict.get("decisions", [])) and resolution != "applied"):
                    unresolved.append(conflict["conflict_key"])
        if unresolved:
            return jsonify({"error": "Reconciliation requires explicit review resolution before any records change.", "requires_review": unresolved}), 409
        db = get_db()
        backups = []
        try:
            db.execute("BEGIN IMMEDIATE")
            current_fingerprint = reconciliation_state_fingerprint([job_id for candidate in all_candidates for job_id in candidate.get("job_ids", [])])
            if current_fingerprint != text(row["state_fingerprint"]):
                db.rollback()
                return jsonify({"error": "This reconciliation preview is stale because a vacancy or applicant decision changed. Create a new preview.", "stale": True}), 409
            for candidate in candidates:
                for conflict in candidate.get("decision_conflicts", []):
                    db.execute("UPDATE discovery_reconciliation_conflicts SET resolution = ?, resolved_at = CURRENT_TIMESTAMP WHERE reconciliation_id = ? AND conflict_key = ?", [resolutions[conflict["conflict_key"]], reconciliation_id, conflict["conflict_key"]])
            for candidate in candidates:
                ids = [clamp_int(item, 1, 10**12) for item in candidate.get("job_ids", [])]
                if len(ids) < 2:
                    continue
                canonical_id = clamp_int(candidate.get("canonical_job_id"), 1, 10**12)
                canonical = db.execute("SELECT id, source_links_json, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [canonical_id]).fetchone()
                if canonical is None:
                    raise ValueError("The previewed canonical vacancy no longer exists.")
                links = parse_json_values(canonical["source_links_json"])
                for duplicate_id in ids:
                    if duplicate_id == canonical_id:
                        continue
                    duplicate = db.execute("SELECT id, source, source_job_id, url, application_url, source_links_json, canonical_job_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [duplicate_id]).fetchone()
                    if duplicate is None:
                        raise ValueError("A previewed duplicate vacancy no longer exists.")
                    if int(duplicate["canonical_job_id"] or 0) not in {0, canonical_id}:
                        raise ValueError("A previewed vacancy is already linked to another canonical vacancy.")
                    duplicate_states = [dict(item) for item in db.execute("SELECT applicant_profile_id, state, date_applied, decision_revision FROM discovery_applicant_states WHERE job_id = ?", [duplicate_id]).fetchall()]
                    canonical_states = [dict(item) for item in db.execute("SELECT applicant_profile_id, state, date_applied, decision_revision FROM discovery_applicant_states WHERE job_id = ?", [canonical_id]).fetchall()]
                    backups.append({"duplicate": dict(duplicate), "canonical": dict(canonical), "duplicate_states": duplicate_states, "canonical_states": canonical_states, "copied_memberships": [], "copied_presentations": [], "applied_states": []})
                    links.extend(parse_json_values(duplicate["source_links_json"]))
                    for key in ("url", "application_url"):
                        if text(duplicate[key]):
                            links.append({"url": text(duplicate[key]), "source": text(duplicate["source"]), "source_job_id": text(duplicate["source_job_id"])})
                    db.execute("UPDATE jobs SET canonical_job_id = ?, canonical_reconciliation_id = ?, discovery_result_category = 'excluded', discovery_result_reason = 'Reconciled to canonical vacancy; original source history retained.', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [canonical_id, reconciliation_id, duplicate_id])
                    db.execute("INSERT OR REPLACE INTO discovery_reconciliation_changes(reconciliation_id, duplicate_job_id, canonical_job_id, previous_json) VALUES (?, ?, ?, ?)", [reconciliation_id, duplicate_id, canonical_id, dumps_json({"duplicate": dict(duplicate), "canonical": dict(canonical)}, sort_keys=True)])
                    # Preserve search history while making all future Inbox and
                    # Fast Apply reads resolve through the canonical vacancy.
                    memberships = db.execute("SELECT search_execution_id, applicant_profile_id, category, reason, evidence_json, criteria_json FROM discovery_search_memberships WHERE job_id = ?", [duplicate_id]).fetchall()
                    for membership in memberships:
                        cursor = db.execute("INSERT OR IGNORE INTO discovery_search_memberships(search_execution_id, job_id, applicant_profile_id, category, reason, evidence_json, criteria_json) VALUES (?, ?, ?, ?, ?, ?, ?)", [membership["search_execution_id"], canonical_id, membership["applicant_profile_id"], membership["category"], membership["reason"], membership["evidence_json"], membership["criteria_json"]])
                        if cursor.rowcount:
                            backups[-1]["copied_memberships"].append({"search_execution_id": membership["search_execution_id"], "applicant_profile_id": membership["applicant_profile_id"]})
                    decision_rows = db.execute("SELECT applicant_profile_id, state, date_applied FROM discovery_applicant_states WHERE job_id = ?", [duplicate_id]).fetchall()
                    for decision in decision_rows:
                        existing_decision = db.execute("SELECT state, date_applied FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [canonical_id, decision["applicant_profile_id"]]).fetchone()
                        if existing_decision is None:
                            db.execute("INSERT INTO discovery_applicant_states(job_id, applicant_profile_id, state, date_applied) VALUES (?, ?, ?, ?)", [canonical_id, decision["applicant_profile_id"], decision["state"], decision["date_applied"]])
                        elif text(existing_decision["state"]) != text(decision["state"]):
                            resolution = text(resolutions.get(f"{decision['applicant_profile_id']}:{','.join(map(str, ids))}"))
                            if resolution in {"applied", "saved", "skipped", "ignored", "reviewed"} and text(existing_decision["state"]) != "applied":
                                db.execute("UPDATE discovery_applicant_states SET state = ?, date_applied = ?, decision_revision = decision_revision + 1, updated_at = CURRENT_TIMESTAMP WHERE job_id = ? AND applicant_profile_id = ?", [resolution, decision["date_applied"], canonical_id, decision["applicant_profile_id"]])
                        current_decision = db.execute("SELECT applicant_profile_id, state, date_applied, decision_revision FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [canonical_id, decision["applicant_profile_id"]]).fetchone()
                        if current_decision:
                            backups[-1]["applied_states"].append(dict(current_decision))
                    presented = db.execute("SELECT applicant_profile_id FROM discovery_applicant_presentations WHERE job_id = ?", [duplicate_id]).fetchall()
                    for presentation in presented:
                        cursor = db.execute("INSERT OR IGNORE INTO discovery_applicant_presentations(job_id, applicant_profile_id) VALUES (?, ?)", [canonical_id, presentation["applicant_profile_id"]])
                        if cursor.rowcount:
                            created = db.execute("SELECT presented_at FROM discovery_applicant_presentations WHERE job_id = ? AND applicant_profile_id = ?", [canonical_id, presentation["applicant_profile_id"]]).fetchone()
                            backups[-1]["copied_presentations"].append({"applicant_profile_id": int(presentation["applicant_profile_id"]), "presented_at": text(created["presented_at"]) if created else ""})
                    if text(duplicate["discovery_result_category"]) == "actionable" and text(canonical["discovery_result_category"]) == "excluded":
                        db.execute("UPDATE jobs SET discovery_result_category = 'actionable', discovery_result_reason = ? WHERE id = ?", ["Canonical source retained an actionable equivalent posting.", canonical_id])
                unique_links = {dumps_json(value, sort_keys=True): value for value in links if value}
                db.execute("UPDATE jobs SET source_links_json = ?, canonical_reconciliation_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [dumps_json(list(unique_links.values()), sort_keys=True), reconciliation_id, canonical_id])
            for backup in backups:
                duplicate_now = db.execute("SELECT canonical_job_id, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [backup["duplicate"]["id"]]).fetchone()
                canonical_now = db.execute("SELECT source_links_json, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [backup["canonical"]["id"]]).fetchone()
                backup["applied_duplicate"] = dict(duplicate_now) if duplicate_now else {}
                backup["applied_canonical"] = dict(canonical_now) if canonical_now else {}
            db.execute("UPDATE discovery_reconciliation_runs SET status = 'applied', backup_json = ?, applied_at = CURRENT_TIMESTAMP WHERE reconciliation_id = ?", [dumps_json(backups, sort_keys=True), reconciliation_id])
            db.commit()
        except Exception:
            db.rollback()
            return jsonify({"error": "Reconciliation was not applied.", "detail": str(sys.exc_info()[1])}), 409
        return jsonify({"ok": True, "reconciliation_id": reconciliation_id, "status": "applied", "changed": len(backups), "selected_groups": selected_group_keys, "backup_available": bool(backups)})

    @app.post("/api/discovery/reconciliation/<reconciliation_id>/rollback")
    def rollback_discovery_reconciliation(reconciliation_id: str) -> Response:
        row = query_db("SELECT * FROM discovery_reconciliation_runs WHERE reconciliation_id = ? AND status = 'applied'", [reconciliation_id], one=True)
        if row is None:
            return jsonify({"error": "An applied reconciliation backup was not found."}), 404
        db = get_db()
        backups = parse_json_array(row["backup_json"])
        # Rollback is all-or-nothing.  A conditional best-effort rollback can
        # otherwise report success while leaving relationships, evidence, or
        # applicant decisions only partially restored.  Require every backed
        # up row and decision to still match the exact applied snapshot before
        # opening the write transaction.
        conflicts: list[dict[str, Any]] = []
        for backup in backups:
            duplicate = backup.get("duplicate") or {}
            canonical = backup.get("canonical") or {}
            applied_duplicate = backup.get("applied_duplicate") or {}
            applied_canonical = backup.get("applied_canonical") or {}
            current_duplicate = db.execute("SELECT canonical_job_id, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [duplicate.get("id")]).fetchone()
            current_canonical = db.execute("SELECT source_links_json, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [canonical.get("id")]).fetchone()
            if current_duplicate is None or dict(current_duplicate) != applied_duplicate:
                conflicts.append({"job_id": duplicate.get("id"), "kind": "duplicate"})
            if current_canonical is None or dict(current_canonical) != applied_canonical:
                conflicts.append({"job_id": canonical.get("id"), "kind": "canonical"})
            prior_states = {int(item["applicant_profile_id"]): item for item in backup.get("canonical_states", [])}
            copied_states = {int(item["applicant_profile_id"]): item for item in backup.get("duplicate_states", [])}
            applied_states = {int(item["applicant_profile_id"]): item for item in backup.get("applied_states", [])}
            for profile_id in set(prior_states) | set(copied_states) | set(applied_states):
                current = db.execute("SELECT state, date_applied, decision_revision FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [canonical.get("id"), profile_id]).fetchone()
                applied = applied_states.get(profile_id)
                if applied is None:
                    if current is not None:
                        conflicts.append({"job_id": canonical.get("id"), "kind": "decision", "applicant_profile_id": profile_id})
                elif current is None or text(current["state"]) != text(applied.get("state")) or text(current["date_applied"]) != text(applied.get("date_applied")) or int(current["decision_revision"] or 0) != int(applied.get("decision_revision") or 0):
                    conflicts.append({"job_id": canonical.get("id"), "kind": "decision", "applicant_profile_id": profile_id})
        if conflicts:
            return jsonify({"error": "Rollback was rejected because subsequent relationship, evidence, or applicant-decision changes prevent a consistent atomic restoration.", "rollback_rejected": True, "conflicts": conflicts}), 409
        try:
            db.execute("BEGIN IMMEDIATE")
            for backup in backups:
                duplicate = backup.get("duplicate") or {}
                canonical = backup.get("canonical") or {}
                applied_duplicate = backup.get("applied_duplicate") or {}
                applied_canonical = backup.get("applied_canonical") or {}
                current_duplicate = db.execute("SELECT canonical_job_id, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [duplicate.get("id")]).fetchone()
                if current_duplicate and dict(current_duplicate) == applied_duplicate:
                    db.execute("UPDATE jobs SET canonical_job_id = ?, canonical_reconciliation_id = '', discovery_result_category = ?, discovery_result_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [duplicate.get("canonical_job_id", 0), duplicate.get("discovery_result_category", ""), duplicate.get("discovery_result_reason", ""), duplicate.get("id")])
                current_canonical = db.execute("SELECT source_links_json, canonical_reconciliation_id, discovery_result_category, discovery_result_reason FROM jobs WHERE id = ?", [canonical.get("id")]).fetchone()
                if current_canonical and dict(current_canonical) == applied_canonical:
                    db.execute("UPDATE jobs SET source_links_json = ?, canonical_reconciliation_id = '', discovery_result_category = ?, discovery_result_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [canonical.get("source_links_json", "[]"), canonical.get("discovery_result_category", ""), canonical.get("discovery_result_reason", ""), canonical.get("id")])
                prior_states = {int(item["applicant_profile_id"]): item for item in backup.get("canonical_states", [])}
                copied_states = {int(item["applicant_profile_id"]): item for item in backup.get("duplicate_states", [])}
                applied_states = {int(item["applicant_profile_id"]): item for item in backup.get("applied_states", [])}
                for profile_id, copied in copied_states.items():
                    current = db.execute("SELECT state, date_applied, decision_revision FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [canonical.get("id"), profile_id]).fetchone()
                    if current is None:
                        continue
                    applied = applied_states.get(profile_id)
                    if not applied or (text(current["state"]) != text(applied.get("state")) or text(current["date_applied"]) != text(applied.get("date_applied")) or int(current["decision_revision"] or 0) != int(applied.get("decision_revision") or 0)):
                        continue  # A later applicant decision must win.
                    previous = prior_states.get(profile_id)
                    if previous is None:
                        db.execute("DELETE FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [canonical.get("id"), profile_id])
                    else:
                        db.execute("UPDATE discovery_applicant_states SET state = ?, date_applied = ?, decision_revision = decision_revision + 1, updated_at = CURRENT_TIMESTAMP WHERE job_id = ? AND applicant_profile_id = ?", [previous.get("state", ""), previous.get("date_applied", ""), canonical.get("id"), profile_id])
                for membership in backup.get("copied_memberships", []):
                    db.execute("DELETE FROM discovery_search_memberships WHERE search_execution_id = ? AND job_id = ? AND applicant_profile_id = ?", [membership["search_execution_id"], canonical.get("id"), membership["applicant_profile_id"]])
                for presentation in backup.get("copied_presentations", []):
                    db.execute("DELETE FROM discovery_applicant_presentations WHERE job_id = ? AND applicant_profile_id = ? AND presented_at = ?", [canonical.get("id"), presentation["applicant_profile_id"], presentation["presented_at"]])
            db.execute("UPDATE discovery_reconciliation_runs SET status = 'rolled_back', rolled_back_at = CURRENT_TIMESTAMP WHERE reconciliation_id = ?", [reconciliation_id])
            db.commit()
        except Exception:
            db.rollback()
            raise
        return jsonify({"ok": True, "reconciliation_id": reconciliation_id, "status": "rolled_back", "restored": len(backups)})

    @app.post("/api/discovery/search")
    def discovery_search() -> Response:
        payload = request.get_json(force=True)
        keywords = text(payload.get("keywords"))
        location = text(payload.get("location"))
        rows = query_db(
            """
            SELECT * FROM jobs
            WHERE (? = '' OR lower(title || ' ' || company || ' ' || job_description) LIKE ?)
            AND (? = '' OR lower(location) LIKE ?)
            ORDER BY fit_score DESC, date_added DESC
            """,
            [keywords, f"%{keywords.lower()}%", location, f"%{location.lower()}%"],
        )
        return jsonify(
            {
                "message": "Local saved-job search is active. Public ATS connectors can be added here later.",
                "results": [job_to_dict(row) for row in rows],
            }
        )

    @app.get("/api/discovery/preferences")
    def discovery_preferences_get() -> Response:
        search_key = text(request.args.get("search_key"))
        applicant_profile_id = clamp_int(request.args.get("candidate_profile_id"), 0, 10**9)
        workflow = normalize_choice(request.args.get("workflow"), {"software", "ece"})
        if not search_key and applicant_profile_id:
            search_key = discovery_applicant_preferences_key(applicant_profile_id, workflow)
        return jsonify({"search_key": search_key, "preferences": load_discovery_preferences(search_key)})

    @app.post("/api/discovery/preferences")
    def discovery_preferences_set() -> Response:
        payload = request.get_json(force=True)
        applicant_profile_id = clamp_int(payload.get("candidate_profile_id") or payload.get("applicant_profile_id"), 0, 10**9)
        workflow = normalize_choice(payload.get("workflow"), {"software", "ece"})
        search_key = text(payload.get("search_key")) or (
            discovery_applicant_preferences_key(applicant_profile_id, workflow) if applicant_profile_id else discovery_search_signature(payload)
        )
        preferences = discovery_preferences_payload(payload.get("preferences") if isinstance(payload.get("preferences"), dict) else payload)
        save_discovery_preferences(search_key, preferences)
        return jsonify({"search_key": search_key, "preferences": preferences})

    @app.get("/api/discovery/searches")
    def saved_discovery_searches() -> Response:
        rows = query_db("SELECT * FROM saved_search_profiles ORDER BY enabled DESC, name COLLATE NOCASE")
        searches = [saved_search_to_dict(row) for row in rows]
        if not ece_workflow_enabled():
            searches = [search for search in searches if not payload_uses_ece_workflow(saved_search_to_discovery_payload(search))]
        return jsonify(searches)

    @app.post("/api/discovery/searches")
    def create_saved_discovery_search() -> Response:
        request_payload = request.get_json(force=True) or {}
        disabled_ece = reject_disabled_ece(request_payload)
        if disabled_ece is not None:
            return disabled_ece
        # An unnamed discovery request is the asynchronous search API. Named
        # payloads retain the saved-search CRUD contract used by existing
        # clients and the scheduler.
        if not normalize_space(text(request_payload.get("name"))) and text(request_payload.get("keywords")):
            try:
                return jsonify(enqueue_async_discovery_search(request_payload)), 202
            except (ValueError, sqlite3.Error) as exc:
                return jsonify({"error": str(exc)}), 400
        try:
            search = normalize_saved_search_payload(request_payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            cursor = get_db().execute(
                """INSERT INTO saved_search_profiles
                   (name, keywords, location, remote_preference, seniority, minimum_salary,
                    enabled_sources_json, date_window, search_depth, distance, per_source_cap, new_matching_target, total_cap, interval_minutes, enabled,
                    search_mode, title_match_mode, include_internships,
                    auto_prepare_enabled, auto_prepare_min_priority, auto_prepare_require_canadian,
                    auto_prepare_candidate_profile_id, auto_prepare_resume_id, auto_prepare_cover_letter_template_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [search["name"], search["keywords"], search["location"], search["remote_preference"], search["seniority"], search["minimum_salary"], dumps_json(search["enabled_sources"]), search["date_window"], search["search_depth"], search["distance"], search["per_source_cap"], search["new_matching_target"], search["total_cap"], search["interval_minutes"], search["enabled"], search["search_mode"], search["title_match_mode"], search["include_internships"], search["auto_prepare_enabled"], search["auto_prepare_min_priority"], search["auto_prepare_require_canadian"], search["auto_prepare_candidate_profile_id"], search["auto_prepare_resume_id"], search["auto_prepare_cover_letter_template_id"]],
            )
            get_db().commit()
        except sqlite3.IntegrityError:
            return jsonify({"error": "A saved search with that name already exists"}), 409
        return jsonify(saved_search_to_dict(query_db("SELECT * FROM saved_search_profiles WHERE id = ?", [cursor.lastrowid], one=True))), 201

    @app.get("/api/discovery/searches/<search_id>")
    def async_discovery_search_status(search_id: str) -> Response:
        row = _async_discovery_row(search_id)
        if row is None:
            return jsonify({"error": "Async discovery search not found"}), 404
        try:
            after = max(0, int(request.args.get("after", 0)))
        except (TypeError, ValueError):
            return jsonify({"error": "after must be a non-negative integer"}), 400
        progress = parse_json_object(row.get("progress_json"))
        results = parse_json_array(row.get("results_json"))
        # Provider-normalized rows are immutable cursor events. A later
        # qualified event replaces the same vacancy, so clients never render a
        # duplicate when they first poll after completion or resume polling.
        latest_by_identity: dict[str, dict[str, Any]] = {}
        for item in results:
            if not isinstance(item, dict):
                continue
            identity = text(item.get("result_identity")) or _async_discovery_result_identity(item)
            previous = latest_by_identity.get(identity)
            if previous is None or int(item.get("result_sequence") or 0) >= int(previous.get("result_sequence") or 0):
                latest_by_identity[identity] = item
        # An exclusion event is a durable tombstone for an older actionable
        # event. Keep it in history/diagnostics, but never expose it as an
        # inbox result after the vacancy becomes hard-ineligible.
        visible = [
            item for item in latest_by_identity.values()
            if int(item.get("result_sequence") or 0) >= after
            and text(item.get("result_stage")) != "excluded"
        ]
        visible.sort(key=lambda item: int(item.get("result_sequence") or 0))
        removed_identities = sorted(
            _async_discovery_client_identity(item)
            for item in latest_by_identity.values()
            if int(item.get("result_sequence") or 0) >= after
            and text(item.get("result_stage")) == "excluded"
        )
        return jsonify({
            "search_id": search_id,
            "status": text(row.get("status")) or "queued",
            "progress": progress,
            "diagnostics": progress.get("diagnostics") if isinstance(progress.get("diagnostics"), dict) else {},
            # Keep the durable progress payload compact while also exposing
            # the live provider view at the documented top level.  Polling
            # clients should never have to infer a provider state from an
            # absent result list.
            "provider_states": progress.get("provider_states") if isinstance(progress.get("provider_states"), dict) else {},
            "jobs": visible,
            "removed_identities": removed_identities,
            "next_sequence": int(row.get("next_sequence") or 0),
            "continuation_available": bool(row.get("continuation_available")),
            "termination_reason": text(row.get("termination_reason")),
            "timings": parse_json_object(row.get("timings_json")),
            "error": parse_json_object(row.get("error_json")),
            "errors": parse_json_object(row.get("error_json")),
        })

    @app.post("/api/discovery/searches/<search_id>/cancel")
    def cancel_async_discovery_search(search_id: str) -> Response:
        row = _async_discovery_row(search_id)
        if row is None:
            return jsonify({"error": "Async discovery search not found"}), 404
        if text(row.get("status")) in {"completed", "completed_with_errors", "cancelled", "failed"}:
            return jsonify({"search_id": search_id, "status": text(row.get("status"))})
        _update_async_discovery(search_id, status="cancelled", cancel_requested=1, termination_reason="cancelled_by_user")
        return jsonify({"search_id": search_id, "status": "cancelled"})

    @app.post("/api/discovery/searches/<search_id>/delivered")
    def acknowledge_async_discovery_delivery(search_id: str) -> Response:
        """Mark only browser-rendered final rows as presented for this applicant."""
        row = _async_discovery_row(search_id)
        if row is None:
            return jsonify({"error": "Async discovery search not found"}), 404
        payload = request.get_json(silent=True) or {}
        search_payload = parse_json_object(row.get("search_json"))
        stored_profile_id = int(row.get("applicant_profile_id") or 0)
        supplied_profile_id = applicant_profile_id(payload)
        legacy_profileless_store = stored_profile_id and query_db("SELECT 1 FROM candidate_profiles LIMIT 1", one=True) is None
        if stored_profile_id and supplied_profile_id and supplied_profile_id != stored_profile_id:
            return jsonify({"error": "Delivery acknowledgement belongs to a different applicant profile."}), 403
        if stored_profile_id and not supplied_profile_id and not legacy_profileless_store:
            return jsonify({"error": "Applicant profile is required to acknowledge Seen results for an applicant-specific search."}), 400
        if legacy_profileless_store and not supplied_profile_id:
            validated_profile_id = stored_profile_id
        else:
            effective_payload = payload if supplied_profile_id or text(payload.get("workflow")) else search_payload
            try:
                validated_profile_id = validate_discovery_applicant(effective_payload, discovery_workflow(effective_payload, discovery_search_config(search_payload)))
            except (ValueError, TypeError) as exc:
                return jsonify({"error": str(exc)}), 400
        if validated_profile_id != stored_profile_id:
            return jsonify({"error": "Delivery acknowledgement belongs to a different applicant profile."}), 403
        job_ids = payload.get("job_ids") if isinstance(payload.get("job_ids"), list) else []
        profile_id = validated_profile_id
        # A browser may only acknowledge the final, actionable rows emitted by
        # this search.  Do not let a stale tab (or a forged request) suppress
        # unrelated vacancies from a later New Opportunities queue.
        final_ids = {
            clamp_int(item.get("id"), 0, 10**9)
            for item in parse_json_array(row.get("results_json"))
            if isinstance(item, dict)
            and text(item.get("result_stage")) == "qualified"
            and text(item.get("discovery_result_category")) == "actionable"
        }
        ids = sorted({clamp_int(value, 0, 10**9) for value in job_ids} & final_ids)
        mark_discovery_jobs_presented(ids, profile_id)
        return jsonify({"search_id": search_id, "acknowledged": len(ids), "applicant_profile_id": profile_id})

    @app.post("/api/discovery/searches/<search_id>/continue")
    def continue_async_discovery_search(search_id: str) -> Response:
        row = _async_discovery_row(search_id)
        if row is None:
            return jsonify({"error": "Async discovery search not found"}), 404
        if text(row.get("status")) in {"queued", "running"}:
            return jsonify({"error": "Search is already active"}), 409
        if not bool(row.get("continuation_available")):
            return jsonify({"error": "No continuation is currently available", "search_id": search_id}), 409
        payload = parse_json_object(row.get("search_json"))
        disabled_ece = reject_disabled_ece(payload)
        if disabled_ece is not None:
            return disabled_ece
        payload["continue_search"] = True
        _update_async_discovery(search_id, status="queued", cancel_requested=0, termination_reason="", error_json={})
        _ASYNC_DISCOVERY_EXECUTOR.submit(_run_async_discovery_search, search_id, payload)
        return jsonify({"search_id": search_id, "status": "queued"}), 202

    @app.put("/api/discovery/searches/<int:search_id>")
    def update_saved_discovery_search(search_id: int) -> Response:
        row = query_db("SELECT * FROM saved_search_profiles WHERE id = ?", [search_id], one=True)
        if row is None:
            return jsonify({"error": "Saved search not found"}), 404
        try:
            search = normalize_saved_search_payload(request.get_json(force=True) or {}, saved_search_to_dict(row))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            get_db().execute(
                """UPDATE saved_search_profiles SET name = ?, keywords = ?, location = ?, remote_preference = ?,
                   seniority = ?, minimum_salary = ?, enabled_sources_json = ?, date_window = ?, search_depth = ?, distance = ?,
                   per_source_cap = ?, new_matching_target = ?, total_cap = ?, interval_minutes = ?, enabled = ?, auto_prepare_enabled = ?, auto_prepare_min_priority = ?,
                   search_mode = ?, title_match_mode = ?, include_internships = ?,
                   auto_prepare_require_canadian = ?, auto_prepare_candidate_profile_id = ?, auto_prepare_resume_id = ?,
                   auto_prepare_cover_letter_template_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                [search["name"], search["keywords"], search["location"], search["remote_preference"], search["seniority"], search["minimum_salary"], dumps_json(search["enabled_sources"]), search["date_window"], search["search_depth"], search["distance"], search["per_source_cap"], search["new_matching_target"], search["total_cap"], search["interval_minutes"], search["enabled"], search["auto_prepare_enabled"], search["auto_prepare_min_priority"], search["search_mode"], search["title_match_mode"], search["include_internships"], search["auto_prepare_require_canadian"], search["auto_prepare_candidate_profile_id"], search["auto_prepare_resume_id"], search["auto_prepare_cover_letter_template_id"], search_id],
            )
            get_db().commit()
        except sqlite3.IntegrityError:
            return jsonify({"error": "A saved search with that name already exists"}), 409
        return jsonify(saved_search_to_dict(query_db("SELECT * FROM saved_search_profiles WHERE id = ?", [search_id], one=True)))

    @app.delete("/api/discovery/searches/<int:search_id>")
    def delete_saved_discovery_search(search_id: int) -> Response:
        get_db().execute("DELETE FROM saved_search_profiles WHERE id = ?", [search_id])
        get_db().commit()
        return jsonify({"ok": True})

    @app.post("/api/discovery/re-evaluate")
    def re_evaluate_discovery_history() -> Response:
        """Preview or apply evidence-backed history reclassification.

        Preview is the default safety boundary.  Applying never edits search
        memberships or applicant decisions; it only updates a current
        canonical classification when the stored title/source evidence is
        sufficient and records a requalification marker where appropriate.
        """
        payload = request.get_json(silent=True) or {}
        workflow = discovery_workflow(payload)
        # Preview is the safety default. Applying requires both an explicit
        # confirmation and the token returned by the immediately preceding
        # targeted preview.
        preview = not (payload.get("confirm_apply") is True and payload.get("preview") is False)
        try:
            applicant_id = validate_discovery_applicant(payload, workflow)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        requested_occupation = "early childhood educator" if workflow == "ece" else "software developer"
        rows = query_db(
            """SELECT DISTINCT j.* FROM jobs j
               LEFT JOIN discovery_applicant_states s ON s.job_id = j.id AND s.applicant_profile_id = ?
               LEFT JOIN discovery_applicant_presentations p ON p.job_id = j.id AND p.applicant_profile_id = ?
               WHERE j.discovery_first_seen_at <> ''
                 AND (j.candidate_profile_id = 0 OR j.candidate_profile_id = ? OR s.job_id IS NOT NULL OR p.job_id IS NOT NULL)
                 AND (j.discovery_occupation = ? OR j.discovery_occupation = '' OR j.discovery_occupation IS NULL)""",
            [applicant_id, applicant_id, applicant_id, requested_occupation],
        )
        historical_seed = {}
        if rows:
            seed_membership = query_db(
                """SELECT criteria_json FROM discovery_search_memberships
                   WHERE job_id = ? AND applicant_profile_id IN (0, ?)
                   ORDER BY created_at DESC, search_execution_id DESC LIMIT 1""",
                [int(rows[0]["id"]), applicant_id], one=True,
            )
            historical_seed = parse_json_object(seed_membership["criteria_json"]) if seed_membership else {}
        try:
            reassessment_policy = resolve_reassessment_policy(payload, historical_seed, workflow)
        except ValueError as exc:
            return jsonify({"error": str(exc), "policy_required": True}), 400
        evidence_payload = {
            **payload,
            "candidate_profile_id": applicant_id,
            "applicant_profile_id": applicant_id,
            "workflow": workflow,
            "search_mode": reassessment_policy["search_mode"],
        }
        try:
            evidence_profile = resolve_discovery_evidence_profile(evidence_payload)
        except (ValueError, TypeError):
            # A missing résumé is evidence unavailable, not permission to use
            # another applicant's résumé or the global profile.
            evidence_profile = {}
        changed = []
        category_counts: dict[str, int] = {}
        for row in rows:
            item = job_to_dict(row, include_legacy_details=False)
            membership = query_db(
                """SELECT criteria_json FROM discovery_search_memberships
                   WHERE job_id = ? AND applicant_profile_id IN (0, ?)
                   ORDER BY created_at DESC, search_execution_id DESC LIMIT 1""",
                [int(row["id"]), applicant_id], one=True,
            )
            criteria = parse_json_object(membership["criteria_json"]) if membership else {}
            # Preserve the immutable historical criteria for diagnostics, but
            # classify using the explicitly authorized effective policy.
            item["discovery_occupation"] = reassessment_policy["occupation"]
            item["discovery_search_mode"] = reassessment_policy["search_mode"]
            item["discovery_match_policy"] = reassessment_policy["match_policy"]
            item["discovery_seniority"] = reassessment_policy["seniority"]
            item["discovery_maximum_required_years"] = reassessment_policy["maximum_required_years"]
            item["discovery_include_internships"] = reassessment_policy["include_internships"]
            item["discovery_remote_preference"] = reassessment_policy["remote_preference"]
            item["discovery_location_scope"] = reassessment_policy["location"]
            item["discovery_geographic_match_mode"] = reassessment_policy["geographic_match_mode"]
            item["discovery_distance"] = reassessment_policy["distance"]
            if evidence_profile:
                qualification = build_qualification_fit(item, evidence_profile)
                item.update(qualification)
            elif workflow != "ece":
                item["qualification_fit_seniority"] = analyze_job_seniority(item)
                item["experience_requirements"] = {
                    "required": item["qualification_fit_seniority"].get("required_experience"),
                    "preferred": item["qualification_fit_seniority"].get("preferred_experience"),
                }
            # Recompute geographic status from stored evidence. A historical
            # strict flag with no verified distance cannot override a newly
            # selected provisional policy.
            item["location_search_eligible"] = None
            if reassessment_policy["distance"] and "remote" not in text(item.get("remote_type")).lower():
                confidence = clamp_int(item.get("distance_confidence"), 0, 100)
                distance_km = clamp_int(item.get("distance_km"), 0, 9999)
                if confidence <= 0 or distance_km >= 9999:
                    item["distance_km"] = 9999
                    item["distance_confidence"] = 0
                    item["distance_radius_status"] = "unknown"
            apply_discovery_search_constraints(
                item,
                reassessment_policy["remote_preference"],
                reassessment_policy["location"],
                reassessment_policy["distance"],
                reassessment_policy["geographic_match_mode"],
            )
            # Stored employment classification is historical evidence for the
            # original search.  Reassessment must classify the current posting
            # under the newly authorized policy rather than letting the
            # durable-status fast path mask changed evidence.
            item["discovery_employment_status"] = ""
            item["discovery_employment_evidence"] = ""
            category, reason = discovery_result_category(item, text(item.get("discovery_remote_preference")))
            description = text(item.get("job_description"))
            grounded = bool(len(description) >= 80 and text(item.get("url")))
            category_counts[category] = category_counts.get(category, 0) + 1
            # Materialize the exact category/reason selected by this effective
            # policy before serializing `after`.  Otherwise preview could show
            # one result while confirmation persisted a stale row category.
            item["discovery_result_category"] = category
            item["discovery_result_reason"] = reason
            derived_columns = (
                "discovery_result_category", "discovery_result_reason", "discovery_employment_status",
                "discovery_employment_evidence", "qualification_fit_seniority", "experience_requirements",
                "application_priority_score", "application_priority_reasons", "qualification_fit_label",
                "qualification_fit_score", "qualification_match_score", "technical_compatibility",
                "qualification_fit_reasons", "qualification_fit_missing_requirements", "qualification_fit_matched_requirements",
                "qualification_evidence_profile_name", "qualification_evidence_source", "distance_radius_status",
                "location_search_eligible", "geographic_eligibility",
            )
            after = {column: item.get(column) for column in derived_columns if column in JOB_COLUMNS or column in {"qualification_fit_seniority", "experience_requirements", "technical_compatibility", "application_priority_reasons", "qualification_fit_reasons", "qualification_fit_missing_requirements", "qualification_fit_matched_requirements"}}
            before = {column: job_to_dict(row, include_legacy_details=False).get(column) for column in after}
            changed_fields = [column for column in after if before.get(column) != after.get(column)]
            preview_item = {"id": int(row["id"]), "title": text(item.get("title")), "company": text(item.get("company")), "current_category": text(row["discovery_result_category"]), "proposed_category": category, "reason": reason, "evidence_sufficient": grounded, "changed_fields": changed_fields, "source": text(item.get("source")), "url": text(item.get("url")), "search_criteria": criteria, "effective_policy": reassessment_policy, "before": before, "after": after}
            changed.append(preview_item)
        # Reassessment is about durable derived truth, not only category
        # transitions.  A record can remain actionable while its seniority,
        # experience, employment, geography, or ranking evidence changes.
        targeted = [item for item in changed if item["evidence_sufficient"] and item.get("changed_fields")]
        preview_token = hashlib.sha256(json.dumps({"policy": reassessment_policy, "targeted": targeted}, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        if not preview:
            if text(payload.get("preview_token")) != preview_token:
                return jsonify({"error": "A matching reassessment preview token is required before applying changes."}), 409
            db = get_db()
            for item in targeted:
                updates = {**(item.get("after") or {}), "discovery_result_category": item["proposed_category"], "discovery_result_reason": item["reason"]}
                assignments = []
                values = []
                for column, value in updates.items():
                    if column not in JOB_COLUMNS:
                        continue
                    if isinstance(value, (dict, list, tuple)):
                        value = dumps_json(value, sort_keys=True)
                    assignments.append(f"{column} = ?")
                    values.append(value)
                assignments.append("updated_at = CURRENT_TIMESTAMP")
                db.execute(f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ?", [*values, item["id"]])
                if item["proposed_category"] == "actionable":
                    db.execute(
                        """INSERT OR REPLACE INTO discovery_requalifications(job_id, applicant_profile_id, reason)
                           VALUES (?, ?, ?)""",
                        [item["id"], applicant_id, f"Requalified by current matching rules: {item['reason'] or item['proposed_category']}"],
                    )
            db.commit()
        explicit_policy = {key: payload[key] for key in ("match_policy", "geographic_match_mode", "distance", "seniority", "maximum_required_years", "include_internships", "remote_preference", "search_mode", "location") if key in payload}
        return jsonify({
            "preview": preview,
            "count": len(changed),
            "targeted_count": len(targeted),
            "preview_token": preview_token,
            "category_counts": category_counts,
            "original_historical_criteria": historical_seed,
            "explicit_reassessment_policy": explicit_policy,
            "effective_policy": reassessment_policy,
            "jobs": changed,
            "message": "Preview only; no records or applicant decisions changed." if preview else "Targeted history classifications updated; search evidence and applicant decisions were preserved.",
        })

    @app.get("/api/discovery/inbox/audit")
    def discovery_inbox_audit() -> Response:
        """Return a non-mutating audit of the complete applicant history."""
        applicant_id = applicant_profile_id(request.args)
        if not applicant_id:
            return jsonify({"error": "candidate_profile_id is required for history audit."}), 400
        rows = query_db(
            """SELECT DISTINCT j.* FROM jobs j
               LEFT JOIN discovery_applicant_states s ON s.job_id = j.id AND s.applicant_profile_id = ?
               LEFT JOIN discovery_applicant_presentations p ON p.job_id = j.id AND p.applicant_profile_id = ?
               WHERE j.discovery_first_seen_at <> ''
                 AND (j.candidate_profile_id IN ('', 0) OR j.candidate_profile_id = ? OR s.job_id IS NOT NULL OR p.job_id IS NOT NULL)
               ORDER BY j.id""",
            [applicant_id, applicant_id, applicant_id],
        )
        category_counts: dict[str, int] = {}
        evidence_gaps: dict[str, int] = {}
        exclusion_reasons: dict[str, int] = {}
        examples: dict[str, list[dict[str, Any]]] = {"non_software_title": [], "experience_anomaly": [], "geography": []}
        for row in rows:
            item = job_to_dict(row, include_legacy_details=False)
            membership = query_db(
                """SELECT criteria_json FROM discovery_search_memberships
                   WHERE job_id = ? AND applicant_profile_id IN (0, ?)
                   ORDER BY created_at DESC, search_execution_id DESC LIMIT 1""",
                [int(row["id"]), applicant_id], one=True,
            )
            criteria = parse_json_object(membership["criteria_json"]) if membership else {}
            apply_discovery_criteria_to_item(item, criteria)
            category, reason = discovery_result_category(item, text(item.get("discovery_remote_preference")))
            category_counts[category] = category_counts.get(category, 0) + 1
            evidence = text(item.get("job_description") or item.get("qualification_evidence_source") or item.get("workplace_evidence"))
            if not evidence:
                evidence_gaps["missing_source_evidence"] = evidence_gaps.get("missing_source_evidence", 0) + 1
            if category == "excluded":
                bucket = discovery_exclusion_reason_bucket({**item, "discovery_result_reason": reason})
                exclusion_reasons[bucket] = exclusion_reasons.get(bucket, 0) + 1
            title = normalize_space(text(item.get("title"))).lower()
            if not plausible_software_role(item) and len(examples["non_software_title"]) < 20:
                examples["non_software_title"].append({"id": int(row["id"]), "title": text(item.get("title")), "current_category": category, "reason": reason, "url": text(item.get("url"))})
            if re.search(r"\b(?:3[0-9]|[4-9][0-9]|[1-9][0-9]{2,})\s*\+?\s*years?\b", text(item.get("job_description")) + " " + text(item.get("qualification_fit_seniority"))):
                evidence_gaps["suspicious_experience_range"] = evidence_gaps.get("suspicious_experience_range", 0) + 1
                if len(examples["experience_anomaly"]) < 20:
                    examples["experience_anomaly"].append({"id": int(row["id"]), "title": text(item.get("title")), "reason": reason, "url": text(item.get("url"))})
            if re.search(r"\b(?:Concord,?\s*CA|California|USA|United States)\b", text(item.get("location")), re.I):
                evidence_gaps["possible_geographic_mismatch"] = evidence_gaps.get("possible_geographic_mismatch", 0) + 1
                if len(examples["geography"]) < 20:
                    examples["geography"].append({"id": int(row["id"]), "title": text(item.get("title")), "location": text(item.get("location")), "url": text(item.get("url"))})
        return jsonify({"total": len(rows), "category_counts": category_counts, "exclusion_reason_counts": exclusion_reasons, "evidence_gaps": evidence_gaps, "examples": examples, "mutated": False})

    @app.get("/api/discovery/inbox/audit/export")
    def discovery_inbox_audit_export() -> Response:
        """Download a read-only, résumé-free audit of an applicant history.

        This is intentionally a posting diagnostics export, not a database
        backup.  It excludes résumé/profile fields and redacts contact-like
        text in the small source excerpt retained for manual review.
        """
        applicant_id = applicant_profile_id(request.args)
        if not applicant_id:
            return jsonify({"error": "candidate_profile_id is required for history audit export."}), 400
        rows = query_db(
            """SELECT DISTINCT j.* FROM jobs j
               LEFT JOIN discovery_applicant_states s ON s.job_id = j.id AND s.applicant_profile_id = ?
               LEFT JOIN discovery_applicant_presentations p ON p.job_id = j.id AND p.applicant_profile_id = ?
               WHERE j.discovery_first_seen_at <> ''
                 AND (j.candidate_profile_id IN ('', 0) OR j.candidate_profile_id = ? OR s.job_id IS NOT NULL OR p.job_id IS NOT NULL)
               ORDER BY j.id""",
            [applicant_id, applicant_id, applicant_id],
        )

        def safe_excerpt(value: Any) -> str:
            excerpt = normalize_space(text(value))[:500]
            excerpt = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[redacted-email]", excerpt)
            excerpt = re.sub(r"(?:\+?\d[\d ().-]{7,}\d)", "[redacted-phone]", excerpt)
            return excerpt

        records = []
        for row in rows:
            item = job_to_dict(row, include_legacy_details=False)
            membership = query_db(
                """SELECT criteria_json FROM discovery_search_memberships
                   WHERE job_id = ? AND applicant_profile_id IN (0, ?)
                   ORDER BY created_at DESC, search_execution_id DESC LIMIT 1""",
                [int(row["id"]), applicant_id], one=True,
            )
            criteria = parse_json_object(membership["criteria_json"]) if membership else {}
            apply_discovery_criteria_to_item(item, criteria)
            category, reason = discovery_result_category(item, text(item.get("discovery_remote_preference")))
            memberships = query_db(
                "SELECT search_execution_id, category, reason, evidence_json, criteria_json, created_at FROM discovery_search_memberships WHERE job_id = ? AND applicant_profile_id IN (0, ?) ORDER BY created_at",
                [int(row["id"]), applicant_id],
            )
            records.append({
                "id": int(row["id"]),
                "title": text(item.get("title")),
                "company": text(item.get("company")),
                "source": text(item.get("source")),
                "source_job_id": text(item.get("source_job_id")),
                "url": text(item.get("url")),
                "application_url": text(item.get("application_url")),
                "source_links": item.get("source_links") or [],
                "location": text(item.get("location")),
                "category": category,
                "reason": reason,
                "stored_category": text(row["discovery_result_category"]),
                "role_type": text(item.get("role_type")),
                "seniority": item.get("qualification_fit_seniority") or {},
                "experience_requirements": item.get("experience_requirements") or {},
                "geographic_eligibility": text(item.get("geographic_eligibility")),
                "distance_radius_status": text(item.get("distance_radius_status")),
                "distance_precision": text(item.get("distance_precision")),
                "qualification_evidence_source": text(item.get("qualification_evidence_source")),
                "qualification_evidence_confidence": text(item.get("qualification_evidence_confidence")),
                "search_memberships": [
                    {"search_id": text(m["search_execution_id"]), "category": text(m["category"]), "reason": text(m["reason"]), "evidence": parse_json_object(m["evidence_json"]), "criteria": parse_json_object(m["criteria_json"]), "created_at": text(m["created_at"])}
                    for m in memberships
                ],
                "source_excerpt": safe_excerpt(item.get("job_description")),
            })
        payload = {"schema_version": 1, "mutated": False, "total": len(records), "records": records}
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": "attachment; filename=job-tracker-qa-diagnostics.json", "Cache-Control": "no-store"},
        )

    def _discovery_lifecycle_predicate(alias: str = "") -> tuple[str, list[Any]]:
        """Return the shared active-vacancy predicate used by Inbox reads.

        Unknown posting dates remain active.  A dated vacancy is eligible for
        the active views only during the configured window unless it has a
        durable applicant decision; those decisions keep history accessible.
        Explicitly archived rows are never active.
        """
        if not DISCOVERY_RETENTION_ENABLED:
            return "1 = 1", []
        prefix = f"{alias}." if alias else ""
        date_expr = f"date(COALESCE(NULLIF({prefix}posted_date, ''), NULLIF({prefix}discovery_first_seen_at, '')))"
        predicate = (
            f"COALESCE({prefix}discovery_archived_at, '') = '' AND "
            f"({date_expr} = '' OR {date_expr} IS NULL OR {date_expr} >= date('now', '-{DEFAULT_ACTIVE_VACANCY_DAYS} days'))"
        )
        return predicate, []

    @app.get("/api/discovery/inbox")
    def discovery_inbox() -> Response:
        include_history = as_bool(request.args.get("include_history"))
        # Inbox cards use persisted classification/evidence. Detailed résumé
        # qualification is an explicit opt-in for a detail request.
        lightweight = as_bool(request.args.get("lightweight", "1"))
        requested_category = text(request.args.get("category")).lower()
        search_query = normalize_space(text(request.args.get("q")))
        reason_filter = normalize_space(text(request.args.get("reason")))
        source_filter = normalize_space(text(request.args.get("source")))
        applicant_id = applicant_profile_id(request.args)
        requested_search_id = text(request.args.get("search_id"))
        if requested_search_id:
            # Async execution IDs are opaque hexadecimal values.  A search
            # scoped request must name its membership category explicitly;
            # never silently downgrade a malformed/incomplete request to the
            # cumulative Inbox.
            if not re.fullmatch(r"[0-9a-fA-F]{16,64}", requested_search_id):
                return jsonify({"error": "Invalid discovery search ID."}), 400
            if requested_category not in {"review", "review_required", "new", "new_actionable", "ready_to_apply", "excluded", "all_relevant"}:
                return jsonify({"error": "A supported discovery Inbox category is required with search_id."}), 400
        if requested_category == "presented" and not applicant_id:
            return jsonify({"error": "candidate_profile_id is required for Presented / Seen history."}), 400
        query = "SELECT * FROM jobs WHERE discovery_first_seen_at <> '' AND (canonical_job_id = 0 OR canonical_job_id = '')"
        query_args: list[Any] = []
        active_categories = {"new", "new_actionable", "ready_to_apply", "all_relevant", "all_discovered"}
        lifecycle_sql, lifecycle_args = _discovery_lifecycle_predicate()
        if requested_category in active_categories:
            query += f" AND {lifecycle_sql}"
            query_args.extend(lifecycle_args)
        if requested_category == "requalified":
            query = """SELECT j.* FROM jobs j
                       JOIN discovery_requalifications r ON r.job_id = j.id AND r.applicant_profile_id = ?
                       WHERE j.discovery_first_seen_at <> '' AND (j.canonical_job_id = 0 OR j.canonical_job_id = '')"""
            query_args.append(applicant_id)
        elif requested_category == "all_relevant":
            query += " AND (discovery_result_category IN ('actionable', 'review_required')"
            if applicant_id:
                query += " OR EXISTS (SELECT 1 FROM discovery_requalifications r WHERE r.job_id = jobs.id AND r.applicant_profile_id = ?)"
                query_args.append(applicant_id)
                query += " OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ? AND s.state IN ('saved', 'applied', 'reviewed'))"
                query_args.append(applicant_id)
                query += " OR (discovery_result_category IN ('actionable', 'review_required') AND EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = jobs.id AND p.applicant_profile_id = ?))"
                query_args.append(applicant_id)
            query += ")"
        if requested_category in {"new", "new_actionable"}:
            query += " AND discovery_result_category = 'actionable'"
            query += " AND status NOT IN ('Applied', 'shortlisted')"
            if applicant_id:
                query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = jobs.id AND p.applicant_profile_id = ?)"
                query_args.append(applicant_id)
                query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ?)"
                query_args.append(applicant_id)
                query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_duplicate_matches d WHERE d.existing_job_id = jobs.id AND d.applicant_profile_id = ? AND d.status = 'pending')"
                query_args.append(applicant_id)
        elif requested_category == "ready_to_apply":
            if not applicant_id:
                return jsonify({"error": "candidate_profile_id is required for Ready to Apply."}), 400
            # Historical requalification is audit evidence only. Current
            # classification is the sole eligibility source for the active
            # queue; otherwise a later exclusion can be resurrected here.
            query += " AND discovery_result_category = 'actionable'"
            query += " AND status NOT IN ('Applied', 'shortlisted')"
            query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ? AND s.state IN ('saved', 'applied', 'skipped', 'ignored'))"
            query_args.append(applicant_id)
            query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_duplicate_matches d WHERE d.existing_job_id = jobs.id AND d.applicant_profile_id = ? AND d.status = 'pending')"
            query_args.append(applicant_id)
        elif requested_category in {"review", "review_required"}:
            query += " AND (discovery_result_category = 'review_required'"
            if applicant_id:
                query += " OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ? AND s.state = 'reviewed')"
                query_args.append(applicant_id)
            query += ")"
        elif requested_category == "excluded":
            query += " AND discovery_result_category = 'excluded'"
        elif requested_category == "archived":
            query += " AND COALESCE(discovery_archived_at, '') <> ''"
        elif requested_category == "presented":
            query += " AND EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = jobs.id AND p.applicant_profile_id = ?)"
            query_args.append(applicant_id)
        elif requested_category in {"saved", "applied", "skipped"}:
            if not applicant_id:
                return jsonify({"error": "candidate_profile_id is required for applicant history."}), 400
            states = {"saved": ("saved",), "applied": ("applied",), "skipped": ("skipped", "ignored")}[requested_category]
            placeholders = ",".join("?" for _ in states)
            query += f" AND EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.applicant_profile_id = ? AND s.state IN ({placeholders}))"
            query_args.extend([applicant_id, *states])
        if applicant_id:
            # History is applicant-scoped. Include source rows owned by this
            # applicant plus explicit presentation/state records, never another
            # applicant's discoveries merely because they share a title or URL.
            table_alias = "j." if requested_category == "requalified" else ""
            query += f" AND ({table_alias}candidate_profile_id IN ('', 0) OR {table_alias}candidate_profile_id = ? OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = {table_alias}id AND p.applicant_profile_id = ?) OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = {table_alias}id AND s.applicant_profile_id = ?))"
            query_args.extend([applicant_id, applicant_id, applicant_id])
        if not include_history and not applicant_id:
            query += " AND discovery_state NOT IN ('ignored', 'saved', 'applied') AND status NOT IN ('Applied', 'shortlisted')"
        membership_search = bool(requested_search_id and requested_category in {"review", "review_required", "new", "new_actionable", "excluded", "all_relevant"})
        if membership_search:
            query = """SELECT j.*, m.category AS search_membership_category,
                              m.reason AS search_membership_reason,
                              m.evidence_json AS search_membership_evidence,
                              m.criteria_json AS search_membership_criteria
                       FROM jobs j
                       JOIN discovery_search_memberships m ON m.job_id = j.id
                       WHERE j.discovery_first_seen_at <> ''
                         AND m.search_execution_id = ? AND (j.canonical_job_id = 0 OR j.canonical_job_id = '')"""
            query_args = [requested_search_id]
            if requested_category in active_categories:
                membership_lifecycle_sql, membership_lifecycle_args = _discovery_lifecycle_predicate("j")
                query += f" AND {membership_lifecycle_sql}"
                query_args.extend(membership_lifecycle_args)
            if applicant_id:
                query += " AND (j.candidate_profile_id IN ('', 0) OR j.candidate_profile_id = ? OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = j.id AND p.applicant_profile_id = ?) OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ?))"
                query_args.extend([applicant_id, applicant_id, applicant_id])
            if requested_category in {"review", "review_required"}:
                query += " AND m.category = 'review_required'"
            elif requested_category in {"new", "new_actionable"}:
                query += " AND m.category = 'actionable'"
                if applicant_id:
                    query += " AND NOT EXISTS (SELECT 1 FROM discovery_applicant_duplicate_matches d WHERE d.existing_job_id = j.id AND d.applicant_profile_id = ? AND d.status = 'pending')"
                    query_args.append(applicant_id)
            elif requested_category == "excluded":
                query += " AND m.category = 'excluded'"
            elif requested_category == "all_relevant":
                query += " AND m.category IN ('actionable', 'review_required')"
        filter_alias = "j." if membership_search or requested_category == "requalified" else ""
        if search_query:
            pattern = f"%{search_query}%"
            query += f" AND ({filter_alias}title LIKE ? OR {filter_alias}company LIKE ?)"
            query_args.extend([pattern, pattern])
        if reason_filter:
            reason_pattern = f"%{reason_filter}%"
            if membership_search:
                query += " AND (j.discovery_result_reason LIKE ? OR m.reason LIKE ?)"
                query_args.extend([reason_pattern, reason_pattern])
            else:
                query += f" AND {filter_alias}discovery_result_reason LIKE ?"
                query_args.append(reason_pattern)
        if source_filter:
            query += f" AND {filter_alias}source LIKE ?"
            query_args.append(f"%{source_filter}%")
        # Count the exact filtered relation before pagination.  The browser
        # uses this authoritative total for every Inbox category, including
        # search-run membership views, instead of inferring counts from a
        # short page or appending an unbounded Load more stream.
        total_row = query_db(
            f"SELECT COUNT(*) AS total FROM ({query}) AS discovery_inbox_total",
            query_args,
            one=True,
        )
        total_count = int(total_row["total"] or 0) if total_row else 0
        page_size = clamp_int_default(request.args.get("page_size"), 20, 1, 500)
        page = clamp_int_default(request.args.get("page"), 0, 0, 100000)
        if membership_search:
            query += " ORDER BY j.discovery_last_seen_at DESC, j.id DESC LIMIT ? OFFSET ?"
        else:
            # This is the SQL equivalent of application_priority_sort_key for
            # persisted ranking fields.  It keeps page boundaries stable while
            # avoiding full-table hydration and Python sorting on every read.
            query += """ ORDER BY
                CASE WHEN lower(discovery_occupation) = 'early childhood educator' THEN
                    CASE lower(discovery_employment_status)
                        WHEN 'permanent_full_time' THEN 0
                        WHEN 'temporary_full_time' THEN 1
                        WHEN 'full_time_unspecified_term' THEN 2
                        WHEN 'provisional' THEN 3
                        WHEN 'supply_or_casual' THEN 4
                        ELSE 3 END
                    ELSE 100 + CASE lower(COALESCE(CASE WHEN json_valid(qualification_fit_seniority) THEN json_extract(qualification_fit_seniority, '$.detected_level') ELSE '' END, seniority_level))
                        WHEN 'entry_level' THEN 0 WHEN 'junior' THEN 0 WHEN 'internship' THEN 0
                        WHEN 'intermediate' THEN 1 WHEN 'unknown' THEN 1 WHEN '' THEN 1 ELSE 2 END
                END,
                application_priority_score DESC, id DESC
                LIMIT ? OFFSET ?"""
        query_args.extend([page_size, page * page_size])
        rows = query_db(query, query_args)
        evidence_profile = None
        if request.args.get("candidate_profile_id") and not lightweight:
            try:
                selected = resolve_tailoring_resume_profile({"candidate_profile_id": request.args.get("candidate_profile_id"), "resume_id": request.args.get("resume_id")})
                evidence_profile = selected["profile"]
            except ValueError as exc:
                message = str(exc).lower()
                if "no base" not in message and "resume" not in message and "résumé" not in message:
                    return jsonify({"error": str(exc)}), 400
        statuses = _preparation_statuses([int(row["id"]) for row in rows])
        jobs = []
        for row in rows:
            item = job_to_dict(row, evidence_profile, include_qualification=not lightweight, include_legacy_details=False, preparation_status=statuses.get(int(row["id"])))
            if lightweight:
                # Source descriptions and provider payloads are fetched only
                # by the evidence dialog endpoint. Keep the list response
                # bounded even when a provider supplied a very large posting.
                for field in ("job_description", "provider_raw_json", "qualification_evidence_excerpt", "source_excerpt"):
                    item.pop(field, None)
            state = applicant_discovery_state(int(row["id"]), applicant_id)
            if state:
                item["discovery_state"] = state
                item["applicant_discovery_state"] = state
            if applicant_id and not include_history and state in {"skipped", "saved", "applied"}:
                continue
            requalified = query_db(
                "SELECT reason FROM discovery_requalifications WHERE job_id = ? AND applicant_profile_id = ?",
                [int(row["id"]), applicant_id], one=True,
            ) if applicant_id else None
            membership_category = text(row["search_membership_category"]) if "search_membership_category" in row.keys() else ""
            membership_reason = text(row["search_membership_reason"]) if "search_membership_reason" in row.keys() else ""
            if not membership_category and applicant_id:
                latest_membership = query_db(
                    """SELECT category, reason, evidence_json, criteria_json
                       FROM discovery_search_memberships
                       WHERE job_id = ? AND applicant_profile_id IN (0, ?)
                       ORDER BY created_at DESC, search_execution_id DESC LIMIT 1""",
                    [int(row["id"]), applicant_id], one=True,
                )
                if latest_membership:
                    membership_category = text(latest_membership["category"])
                    membership_reason = text(latest_membership["reason"])
                    row_evidence = latest_membership["evidence_json"]
                    row_criteria = latest_membership["criteria_json"]
                else:
                    row_evidence = "{}"
                    row_criteria = "{}"
            else:
                row_evidence = row["search_membership_evidence"] if "search_membership_evidence" in row.keys() else "{}"
                row_criteria = row["search_membership_criteria"] if "search_membership_criteria" in row.keys() else "{}"
            # Scoped search-run views are immutable snapshots and therefore
            # use membership as their category.  Cumulative views use the
            # current canonical job classification; membership is evidence
            # only, otherwise a later run could make a row contradict the
            # category and counts of the current view.
            if membership_category and membership_search:
                item["discovery_result_category"] = membership_category
                item["discovery_result_reason"] = membership_reason
                item["search_membership_evidence"] = parse_json_object(row_evidence)
                item["search_membership_criteria"] = parse_json_object(row_criteria)
            elif membership_category:
                item["search_membership_evidence"] = parse_json_object(row_evidence)
                item["search_membership_criteria"] = parse_json_object(row_criteria)
                item["latest_search_membership_category"] = membership_category
                item["latest_search_membership_reason"] = membership_reason
            if applicant_id:
                reassessment = query_db(
                    "SELECT status, note, created_at, updated_at FROM discovery_reassessment_flags WHERE job_id = ? AND applicant_profile_id = ?",
                    [int(row["id"]), applicant_id], one=True,
                )
                item["reassessment_flag"] = dict(reassessment) if reassessment else None
            presentation = query_db(
                "SELECT presented_at FROM discovery_applicant_presentations WHERE job_id = ? AND applicant_profile_id = ?",
                [int(row["id"]), applicant_id], one=True,
            ) if applicant_id else None
            item["presented_to_applicant"] = bool(presentation)
            item["presented_at"] = text(presentation["presented_at"]) if presentation else ""
            item["applicant_lifecycle_state"] = text(applicant_discovery_state(int(row["id"]), applicant_id)) if applicant_id else text(item.get("discovery_state"))
            if requested_category == "ready_to_apply":
                category = "ready_to_apply"
            elif requested_category in {"saved", "applied", "skipped"}:
                category = requested_category
            elif requested_category == "presented" and presentation:
                category = "presented"
            elif requested_category == "requalified" and requalified:
                category = "requalified"
                item["requalified_reason"] = text(requalified["reason"])
            elif text(item.get("discovery_archived_at")):
                category = "archived"
            elif state == "applied" or text(item.get("status")) == "Applied" or text(item.get("discovery_state")) == "applied":
                category = "applied"
            elif state in {"ignored", "skipped"} or text(item.get("discovery_state")) in {"ignored", "skipped"}:
                category = "skipped"
            elif state == "saved" or text(item.get("discovery_state")) == "saved":
                category = "saved"
            elif state == "reviewed" or text(item.get("discovery_state")) == "reviewed":
                category = "review_required"
            elif presentation and text(item.get("discovery_result_category")) in {"actionable", "review_required"}:
                # Seen is a lifecycle state, not a loss of eligibility.  It
                # belongs in History while New remains genuinely unseen.
                category = "presented"
            elif requalified:
                category = "requalified"
                item["requalified_reason"] = text(requalified["reason"])
            elif text(item.get("discovery_result_category")) == "excluded":
                category = "excluded"
            elif text(item.get("discovery_result_category")) == "review_required":
                category = "review_required"
            elif text(item.get("discovery_result_category")) == "actionable":
                category = "new_actionable"
            elif text(item.get("discovery_result_category")) == "archived_low_priority":
                category = "archived_low_priority"
            else:
                # Missing or stale categories are historical records, not
                # recommendations. They must be re-evaluated explicitly
                # before entering New or Needs Review.
                category = "archived_unclassified"
            item["discovery_inbox_category"] = category
            jobs.append(item)
        if not membership_search:
            jobs = sort_discovery_jobs(jobs, "application_priority_score", "desc")
        else:
            jobs.sort(key=lambda item: (text(item.get("discovery_last_seen_at")), int(item.get("id") or 0)), reverse=True)
        # SQL already applied the page window.  Keep this final sort only for
        # deterministic presentation of the bounded page.
        response = jsonify(jobs)
        response.headers["X-Job-Tracker-Total"] = str(total_count)
        response.headers["X-Job-Tracker-Page"] = str(page)
        response.headers["X-Job-Tracker-Page-Size"] = str(page_size)
        return response

    @app.get("/api/discovery/inbox/<int:job_id>/evidence")
    def discovery_inbox_evidence(job_id: int) -> Response:
        row = query_db("SELECT id, title, company, source, url, job_description, discovery_result_category, discovery_result_reason, qualification_evidence_source, qualification_evidence_confidence FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        description = normalize_space(text(row["job_description"]))
        return jsonify({
            "id": job_id,
            "title": text(row["title"]),
            "company": text(row["company"]),
            "source": text(row["source"]),
            "url": text(row["url"]),
            "category": text(row["discovery_result_category"]),
            "reason": text(row["discovery_result_reason"]),
            "evidence_source": text(row["qualification_evidence_source"]),
            "evidence_confidence": text(row["qualification_evidence_confidence"]),
            "excerpt": description[:4000] if description else "No readable source excerpt is stored.",
        })

    @app.get("/api/discovery/inbox/counts")
    def discovery_inbox_counts() -> Response:
        applicant_id = applicant_profile_id(request.args)
        if not applicant_id:
            return jsonify({"error": "candidate_profile_id is required for applicant-specific Inbox counts."}), 400
        lifecycle_sql, lifecycle_args = _discovery_lifecycle_predicate("j")
        base = "j.discovery_first_seen_at <> '' AND (j.canonical_job_id = 0 OR j.canonical_job_id = '') AND (j.candidate_profile_id IN ('', 0) OR j.candidate_profile_id = ? OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = j.id AND p.applicant_profile_id = ?) OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ?))"
        rows = query_db(
            f"""WITH scoped AS (
                SELECT j.id, j.status, j.discovery_result_category,
                       EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = j.id AND p.applicant_profile_id = ?) AS presented,
                       COALESCE((SELECT state FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ?), '') AS applicant_state,
                       EXISTS (SELECT 1 FROM discovery_applicant_duplicate_matches d WHERE d.existing_job_id = j.id AND d.applicant_profile_id = ? AND d.status = 'pending') AS pending_duplicate
                FROM jobs j WHERE {base} AND ({lifecycle_sql} OR EXISTS (
                    SELECT 1 FROM discovery_applicant_states hs
                    WHERE hs.job_id = j.id AND hs.applicant_profile_id = ?
                      AND hs.state IN ('saved', 'applied', 'skipped', 'ignored')
                ))
            )
            SELECT COUNT(*) AS all_discovered,
                   COALESCE(SUM(presented), 0) AS presented,
                   COALESCE(SUM(discovery_result_category = 'actionable' AND presented AND applicant_state = '' AND status NOT IN ('Applied', 'shortlisted') AND NOT pending_duplicate), 0) AS presented_actionable,
                   COALESCE(SUM(applicant_state = 'saved'), 0) AS saved,
                   COALESCE(SUM(applicant_state = 'applied'), 0) AS applied,
                   COALESCE(SUM(applicant_state IN ('skipped', 'ignored')), 0) AS skipped,
                   COALESCE(SUM(discovery_result_category IN ('actionable', 'review_required') OR applicant_state IN ('saved', 'applied', 'reviewed')), 0) AS all_relevant,
                   COALESCE(SUM(discovery_result_category = 'actionable' AND status NOT IN ('Applied', 'shortlisted') AND NOT presented AND applicant_state = '' AND NOT pending_duplicate), 0) AS new_actionable,
                   COALESCE(SUM(discovery_result_category = 'actionable' AND status NOT IN ('Applied', 'shortlisted') AND applicant_state NOT IN ('saved', 'applied', 'skipped', 'ignored') AND NOT pending_duplicate), 0) AS ready_to_apply,
                   COALESCE(SUM(discovery_result_category = 'review_required' OR applicant_state = 'reviewed'), 0) AS review_required,
                   COALESCE(SUM(discovery_result_category = 'excluded'), 0) AS excluded,
                   COALESCE(SUM(pending_duplicate), 0) AS pending_duplicate
            FROM scoped""",
            [applicant_id, applicant_id, applicant_id, applicant_id, applicant_id, applicant_id, applicant_id, *lifecycle_args],
            one=True,
        )
        counts = {"all_discovered": 0, "all_relevant": 0, "new_actionable": 0, "ready_to_apply": 0, "review_required": 0, "excluded": 0, "presented": 0, "presented_actionable": 0, "saved": 0, "applied": 0, "skipped": 0, "pending_duplicate": 0}
        if rows:
            for key in counts:
                counts[key] = int(rows[key] or 0)
        # These derived values make the two intentionally different queues
        # auditable: New is unpresented, while Ready also includes eligible
        # vacancies that were already shown in a prior discovery response.
        counts["unique_actionable"] = int(query_db(
            f"SELECT COUNT(*) AS total FROM jobs j WHERE {base} AND ({lifecycle_sql} OR EXISTS (SELECT 1 FROM discovery_applicant_states hs WHERE hs.job_id = j.id AND hs.applicant_profile_id = ? AND hs.state IN ('saved', 'applied', 'skipped', 'ignored'))) AND j.discovery_result_category = 'actionable'",
            [applicant_id, applicant_id, applicant_id, applicant_id, *lifecycle_args],
            one=True,
        )["total"] or 0)
        fast_apply_row = query_db(
            f"""SELECT COUNT(*) AS total FROM jobs j
                WHERE {base} AND ({lifecycle_sql} OR EXISTS (
                    SELECT 1 FROM discovery_applicant_states hs
                    WHERE hs.job_id = j.id AND hs.applicant_profile_id = ?
                      AND hs.state IN ('saved', 'applied', 'skipped', 'ignored')
                ))
                AND j.discovery_result_category = 'actionable'
                AND j.status NOT IN ('Applied', 'shortlisted')
                AND NOT EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ? AND s.state IN ('saved', 'applied', 'skipped', 'ignored'))
                AND NOT EXISTS (SELECT 1 FROM discovery_applicant_duplicate_matches d WHERE d.existing_job_id = j.id AND d.applicant_profile_id = ? AND d.status = 'pending')""",
            [applicant_id, applicant_id, applicant_id, applicant_id, applicant_id, applicant_id, *lifecycle_args],
            one=True,
        )
        counts["ready_not_new"] = max(0, counts["ready_to_apply"] - counts["new_actionable"])
        counts["fast_apply_eligible"] = int(fast_apply_row["total"] or 0)
        return jsonify(counts)

    @app.get("/api/discovery/inbox/search-runs")
    def discovery_inbox_search_runs() -> Response:
        """List durable search executions available for Inbox audit views."""
        applicant_id = applicant_profile_id(request.args)
        if not applicant_id:
            return jsonify({"error": "candidate_profile_id is required for search-run history."}), 400
        rows = query_db(
            """SELECT m.search_execution_id, MAX(m.created_at) AS created_at,
                      SUM(CASE WHEN m.category = 'actionable' THEN 1 ELSE 0 END) AS actionable_count,
                      SUM(CASE WHEN m.category = 'review_required' THEN 1 ELSE 0 END) AS review_count,
                      SUM(CASE WHEN m.category = 'excluded' THEN 1 ELSE 0 END) AS excluded_count,
                      COUNT(*) AS membership_count,
                      MAX(m.criteria_json) AS criteria_json,
                      MAX(CASE WHEN m.applicant_profile_id = ? THEN m.applicant_profile_id ELSE 0 END) AS selected_applicant_id,
                      SUM(CASE WHEN m.category = 'actionable' AND COALESCE(j.workplace_address, '') = '' AND COALESCE(j.workplace_postal_code, '') = '' THEN 1 ELSE 0 END) AS needs_workplace_enrichment,
                      SUM(CASE WHEN m.category = 'actionable' AND (COALESCE(j.workplace_address, '') <> '' OR COALESCE(j.workplace_postal_code, '') <> '') THEN 1 ELSE 0 END) AS precise_workplace_count
               FROM discovery_search_memberships m
               JOIN jobs j ON j.id = m.job_id
               WHERE m.applicant_profile_id IN (0, ?)
                 AND (j.candidate_profile_id IN ('', 0) OR j.candidate_profile_id = ?
                      OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p
                                 WHERE p.job_id = j.id AND p.applicant_profile_id = ?)
                      OR EXISTS (SELECT 1 FROM discovery_applicant_states s
                                 WHERE s.job_id = j.id AND s.applicant_profile_id = ?))
               GROUP BY m.search_execution_id
               ORDER BY created_at DESC, m.search_execution_id DESC""",
            [applicant_id, applicant_id, applicant_id, applicant_id, applicant_id],
        )
        result = []
        for row in rows:
            criteria = parse_json_object(row["criteria_json"])
            selected_applicant_id = int(row["selected_applicant_id"] or 0)
            profile = query_db("SELECT name, applicant_name, workflow FROM candidate_profiles WHERE id = ?", [selected_applicant_id], one=True) if selected_applicant_id else None
            actionable_job_ids = [int(item["job_id"]) for item in query_db(
                "SELECT job_id FROM discovery_search_memberships WHERE search_execution_id = ? AND applicant_profile_id IN (0, ?) AND category = 'actionable' ORDER BY job_id",
                [text(row["search_execution_id"]), applicant_id],
            )]
            result.append({
                "search_id": text(row["search_execution_id"]),
                "created_at": text(row["created_at"]),
                "actionable_count": int(row["actionable_count"] or 0),
                "review_count": int(row["review_count"] or 0),
                "excluded_count": int(row["excluded_count"] or 0),
                "membership_count": int(row["membership_count"] or 0),
                "needs_workplace_enrichment": int(row["needs_workplace_enrichment"] or 0),
                "precise_workplace_count": int(row["precise_workplace_count"] or 0),
                "keywords": text(criteria.get("keywords") or criteria.get("search_keywords")),
                "location": text(criteria.get("location") or criteria.get("location_scope")),
                "occupation": text(criteria.get("occupation")),
                "applicant_profile_id": selected_applicant_id or applicant_id,
                "applicant_name": text((profile["applicant_name"] if profile else "") or (profile["name"] if profile else "")) or f"Applicant {selected_applicant_id or applicant_id}",
                "workflow": text(profile["workflow"] if profile else "") or ("ece" if "ece" in text(criteria.get("occupation")).lower() else "software"),
                "actionable_job_ids": actionable_job_ids,
            })
        return jsonify(result)

    @app.post("/api/discovery/inbox/<int:job_id>/flag-reassessment")
    def flag_discovery_reassessment(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        profile_id = applicant_profile_id(payload)
        if not profile_id:
            return jsonify({"error": "Applicant profile is required to flag a discovery for reassessment."}), 400
        note = normalize_space(text(payload.get("note"))) or "Owner requested evidence reassessment."
        get_db().execute(
            "INSERT INTO discovery_reassessment_flags(job_id, applicant_profile_id, note, status) VALUES (?, ?, ?, 'open') ON CONFLICT(job_id, applicant_profile_id) DO UPDATE SET note = excluded.note, status = 'open', updated_at = CURRENT_TIMESTAMP",
            [job_id, profile_id, note],
        )
        get_db().commit()
        return jsonify({"ok": True, "job_id": job_id, "applicant_profile_id": profile_id, "status": "open", "note": note})

    @app.post("/api/discovery/inbox/<int:job_id>/reassess")
    def reassess_discovery_job(job_id: int) -> Response:
        """Run the current evidence-based classifier without changing history."""
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        profile_id = applicant_profile_id(payload)
        if not profile_id:
            return jsonify({"error": "Applicant profile is required to reassess a discovery."}), 400
        item = job_to_dict(row, include_legacy_details=False)
        category, reason = discovery_result_category(item, text(item.get("discovery_remote_preference")))
        description = text(item.get("job_description"))
        evidence_source = text(item.get("qualification_evidence_source"))
        evidence_confidence = text(item.get("qualification_evidence_confidence")).lower()
        grounded = bool(description and len(description) >= 80 and evidence_source and evidence_confidence not in {"", "unknown", "unverified", "low"})
        status = "requalified" if category == "actionable" and grounded else "reviewed"
        db = get_db()
        if status == "requalified":
            db.execute(
                "INSERT OR REPLACE INTO discovery_requalifications(job_id, applicant_profile_id, reason) VALUES (?, ?, ?)",
                [job_id, profile_id, f"Requalified by explicit evidence reassessment: {reason or category}"],
            )
        db.execute(
            "UPDATE discovery_reassessment_flags SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE job_id = ? AND applicant_profile_id = ?",
            [status, job_id, profile_id],
        )
        db.commit()
        return jsonify({"ok": True, "job_id": job_id, "applicant_profile_id": profile_id, "status": status, "category": category if grounded else "review_required", "reason": reason, "evidence_grounded": grounded})

    @app.post("/api/discovery/inbox/<int:job_id>/review")
    def review_discovery_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        profile_id = applicant_profile_id(payload)
        if profile_id:
            set_applicant_discovery_state(job_id, profile_id, "reviewed")
        else:
            get_db().execute("UPDATE jobs SET discovery_state = 'reviewed', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        result = job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True))
        if profile_id:
            result["applicant_discovery_state"] = applicant_discovery_state(job_id, profile_id)
        return jsonify(result)

    @app.post("/api/discovery/inbox/<int:job_id>/ignore")
    def ignore_discovery_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if profile_id:
            set_applicant_discovery_state(job_id, profile_id, "skipped")
        else:
            get_db().execute("UPDATE jobs SET discovery_state = 'ignored', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        return jsonify({"ok": True, "applicant_profile_id": profile_id})

    @app.post("/api/discovery/inbox/<int:job_id>/archive")
    def archive_discovery_job(job_id: int) -> Response:
        """Archive a vacancy without deleting its source or applicant history."""
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        reason = normalize_space(text(payload.get("reason"))) or "Outside the active vacancy retention window."
        get_db().execute(
            "UPDATE jobs SET discovery_archived_at = CURRENT_TIMESTAMP, discovery_archive_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [reason, job_id],
        )
        get_db().commit()
        return jsonify({"ok": True, "job_id": job_id, "archived": True, "reason": reason})

    @app.post("/api/discovery/inbox/archive-expired")
    def archive_expired_discovery_jobs() -> Response:
        """Explicitly archive stale, unprocessed vacancies; never delete data."""
        if not DISCOVERY_RETENTION_ENABLED:
            return jsonify({"error": "Vacancy retention is disabled; no vacancies were changed.", "archived_count": 0}), 409
        payload = request.get_json(silent=True) or {}
        if not as_bool(payload.get("confirm_archive")):
            return jsonify({"error": "Explicit confirm_archive=true is required; no vacancies were changed."}), 400
        lifecycle_sql = """COALESCE(discovery_archived_at, '') = ''
            AND date(COALESCE(NULLIF(posted_date, ''), NULLIF(discovery_first_seen_at, ''))) < date('now', '-14 days')
            AND status NOT IN ('Applied', 'shortlisted')
            AND NOT EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = jobs.id AND s.state IN ('saved', 'applied', 'skipped', 'ignored'))"""
        db = get_db()
        rows = db.execute(f"SELECT id FROM jobs WHERE discovery_first_seen_at <> '' AND {lifecycle_sql}").fetchall()
        if rows:
            db.execute(
                f"UPDATE jobs SET discovery_archived_at = CURRENT_TIMESTAMP, discovery_archive_reason = ?, updated_at = CURRENT_TIMESTAMP WHERE discovery_first_seen_at <> '' AND {lifecycle_sql}",
                ["Outside the active 14-day vacancy retention window."],
            )
            db.commit()
        return jsonify({"ok": True, "archived_count": len(rows), "destructive_cleanup": False})

    @app.post("/api/discovery/inbox/cleanup-archived-payloads")
    def cleanup_archived_discovery_payloads() -> Response:
        """Optional, explicit 90-day payload cleanup; durable rows stay intact."""
        if not DISCOVERY_RETENTION_ENABLED:
            return jsonify({"error": "Archived-payload cleanup is disabled; no data was changed.", "cleaned_count": 0}), 409
        payload = request.get_json(silent=True) or {}
        if not as_bool(payload.get("confirm_cleanup")):
            return jsonify({"error": "Cleanup is disabled until explicit confirm_cleanup=true.", "cleaned_count": 0}), 400
        retention_days = clamp_int_default(payload.get("retention_days"), 90, 90, 3650)
        db = get_db()
        rows = db.execute(
            """SELECT id FROM jobs
               WHERE COALESCE(discovery_archived_at, '') <> ''
                 AND date(discovery_archived_at) <= date('now', ?)
            """,
            [f"-{retention_days} days"],
        ).fetchall()
        if rows:
            db.execute(
                """UPDATE jobs SET job_description = '', provider_raw_json = '{}',
                   responsibilities = '', required_skills = '', preferred_skills = '',
                   description_source = '', description_fetched_at = '', updated_at = CURRENT_TIMESTAMP
                   WHERE COALESCE(discovery_archived_at, '') <> ''
                     AND date(discovery_archived_at) <= date('now', ?)""",
                [f"-{retention_days} days"],
            )
            db.commit()
        return jsonify({"ok": True, "cleaned_count": len(rows), "retention_days": retention_days, "durable_identity_preserved": True})

    @app.post("/api/discovery/inbox/<int:job_id>/restore-archive")
    def restore_discovery_archive(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        get_db().execute("UPDATE jobs SET discovery_archived_at = '', discovery_archive_reason = '', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        return jsonify({"ok": True, "job_id": job_id, "archived": False})

    @app.post("/api/discovery/inbox/<int:job_id>/restore")
    def restore_discovery_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if profile_id:
            get_db().execute("DELETE FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [job_id, profile_id])
            # Explicit restore/resurface is the only route that permits a
            # previously presented vacancy to return to this applicant's New
            # Opportunities queue.
            get_db().execute("DELETE FROM discovery_applicant_presentations WHERE job_id = ? AND applicant_profile_id = ?", [job_id, profile_id])
        else:
            get_db().execute("UPDATE jobs SET discovery_state = 'new', status = CASE WHEN status IN ('Saved', 'Discovered') THEN 'Discovered' ELSE status END, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        return jsonify(job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True), include_legacy_details=False))

    @app.post("/api/discovery/inbox/<int:job_id>/save")
    def save_discovery_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        profile_id = applicant_profile_id(request.get_json(silent=True) or {})
        payload = request.get_json(silent=True) or {}
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if profile_id:
            set_applicant_discovery_state(job_id, profile_id, "saved")
        else:
            get_db().execute("UPDATE jobs SET status = 'Saved', discovery_state = 'saved', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [job_id])
        get_db().commit()
        result = job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True))
        if profile_id:
            result["applicant_discovery_state"] = applicant_discovery_state(job_id, profile_id)
        return jsonify(result)

    @app.post("/api/discovery/inbox/<int:job_id>/applied")
    def apply_discovery_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ? AND discovery_first_seen_at <> ''", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Discovered job not found"}), 404
        payload = request.get_json(silent=True) or {}
        profile_id = applicant_profile_id(payload)
        try:
            validate_discovery_action_owner(row, payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        applied_date = text(payload.get("date_applied")) or date.today().isoformat()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", applied_date):
            return jsonify({"error": "date_applied must use YYYY-MM-DD"}), 400
        if profile_id:
            set_applicant_discovery_state(job_id, profile_id, "applied", applied_date)
        else:
            get_db().execute("UPDATE jobs SET status = 'Applied', date_applied = ?, discovery_state = 'applied', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [applied_date, job_id])
        get_db().commit()
        result = job_to_dict(query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True))
        if profile_id:
            result["applicant_discovery_state"] = applicant_discovery_state(job_id, profile_id)
        return jsonify(result)

    @app.get("/api/preparation/queue")
    def preparation_queue() -> Response:
        status = normalize_space(text(request.args.get("status")))
        if status and status not in PREPARATION_STATUSES:
            return jsonify({"error": "Unknown preparation status"}), 400
        query = "SELECT * FROM application_preparation_queue"
        args: list[Any] = []
        if status:
            query += " WHERE status = ?"
            args.append(status)
        query += " ORDER BY CASE status WHEN 'ready_for_review' THEN 0 WHEN 'preparing' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END, updated_at DESC, id DESC LIMIT 250"
        return jsonify([preparation_queue_to_dict(row) for row in query_db(query, args)])

    @app.post("/api/preparation/queue")
    def queue_preparation() -> Response:
        payload = request.get_json(force=True) or {}
        try:
            item, duplicate = enqueue_application_preparation(int(payload.get("job_id") or 0), payload=payload)
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({**item, "duplicate": duplicate}), 200 if duplicate else 201

    @app.post("/api/preparation/<int:item_id>/prepare")
    def prepare_queue_item(item_id: int) -> Response:
        try:
            return jsonify(prepare_application_queue_item(item_id, owner=f"manual:{uuid.uuid4()}"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/preparation/<int:item_id>/regenerate")
    def regenerate_queue_item(item_id: int) -> Response:
        row = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if row is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        try:
            return jsonify(prepare_application_queue_item(item_id, owner=f"manual:{uuid.uuid4()}", allow_regenerate=True))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/preparation/<int:item_id>/review")
    def review_preparation_item(item_id: int) -> Response:
        action = text((request.get_json(silent=True) or {}).get("action")).lower()
        transitions = {"approve": ("approved", "approved"), "skip": ("skipped", "skipped"), "reject": ("skipped", "rejected")}
        if action not in transitions:
            return jsonify({"error": "Action must be approve, reject or skip"}), 400
        row = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if row is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        status, review_status = transitions[action]
        if action == "approve":
            if row["status"] != "ready_for_review":
                return jsonify({"error": "Only a package in ready_for_review status can be approved"}), 409
            if row["resume_status"] != "generated" or row["cover_letter_status"] != "generated":
                return jsonify({"error": "Both résumé and cover letter must be generated before approval"}), 409
            if not text(row["prepared_resume_path"]) or not text(row["prepared_cover_letter_path"]):
                return jsonify({"error": "This package has no recorded generated documents"}), 409
            if not all(safe_preparation_artifact_path(row[field]) and safe_preparation_artifact_path(row[field]).is_file() for field in ("prepared_resume_path", "prepared_cover_letter_path")):
                return jsonify({"error": "A generated document for this package is no longer available"}), 409
        return jsonify(_update_preparation_item(item_id, status=status, review_status=review_status))

    @app.post("/api/preparation/<int:item_id>/eligibility-review")
    def review_preparation_eligibility(item_id: int) -> Response:
        payload = request.get_json(silent=True) or {}
        row = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if row is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        if row["review_status"] != "manual_eligibility":
            return jsonify({"error": "This package does not require an eligibility review"}), 409
        confirmed = as_bool(payload.get("confirmed"))
        if not confirmed:
            return jsonify(_update_preparation_item(item_id, status="skipped", review_status="rejected", eligibility_review_status="rejected", eligibility_note="Canadian eligibility was not confirmed by the user."))
        return jsonify(_update_preparation_item(item_id, status="queued", review_status="pending", eligibility_review_status="confirmed", eligibility_note="Canadian eligibility was manually confirmed; preparation is ready to start."))

    @app.get("/api/preparation/<int:item_id>/preview")
    def preparation_preview(item_id: int) -> Response:
        item = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if item is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        job = query_db("SELECT * FROM jobs WHERE id = ?", [item["job_id"]], one=True)
        if job is None:
            return jsonify({"error": "Job not found"}), 404
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        documents: dict[str, dict[str, Any]] = {}
        for kind, package_field in (("resume", "prepared_resume_path"), ("cover_letter", "prepared_cover_letter_path")):
            raw_path = text(item[package_field])
            path = safe_preparation_artifact_path(raw_path)
            values[kind] = ""
            if not raw_path:
                errors[kind] = f"Prepared {kind.replace('_', ' ')} file is not recorded for this package."
                documents[kind] = {"available": False, "text": "", "reason": errors[kind], "content_hash": "", "pdf_url": ""}
            elif path is None:
                errors[kind] = f"Prepared {kind.replace('_', ' ')} file is outside the active application package directory."
                documents[kind] = {"available": False, "text": "", "reason": errors[kind], "content_hash": "", "pdf_url": ""}
            elif not path.is_file():
                errors[kind] = f"Prepared {kind.replace('_', ' ')} file is missing from this application environment."
                documents[kind] = {"available": False, "text": "", "reason": errors[kind], "content_hash": "", "pdf_url": ""}
            else:
                try:
                    content = path.read_bytes()
                    values[kind] = "\n".join(paragraph.text for paragraph in iter_document_paragraphs(Document(io.BytesIO(content))) if paragraph.text.strip())
                    pdf_preview = build_preparation_pdf_preview(item_id, kind, path, content)
                    documents[kind] = {"available": bool(pdf_preview.get("available")), "text": values[kind], "reason": text(pdf_preview.get("reason")), "content_hash": text(pdf_preview.get("content_hash")), "pdf_url": f"/api/preparation/{item_id}/preview/{kind}.pdf?hash={pdf_preview.get('content_hash')}" if pdf_preview.get("available") else "", "cached": bool(pdf_preview.get("cached"))}
                    if not pdf_preview.get("available"):
                        documents[kind]["fallback"] = "text"
                except (OSError, ValueError, zipfile.BadZipFile):
                    errors[kind] = f"Prepared {kind.replace('_', ' ')} DOCX could not be read."
                    documents[kind] = {"available": False, "text": "", "reason": errors[kind], "content_hash": "", "pdf_url": ""}
        return jsonify({"resume": values["resume"], "cover_letter": values["cover_letter"], "documents": documents, "errors": errors, "status": item["status"], "job_id": item["job_id"], "company": text(job["company"]), "title": text(job["title"])})

    @app.get("/api/preparation/<int:item_id>/preview/<kind>.pdf")
    def preparation_preview_pdf(item_id: int, kind: str) -> Response:
        if kind not in {"resume", "cover_letter"}:
            return jsonify({"error": "Document kind must be resume or cover_letter"}), 400
        item = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if item is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        field = "prepared_resume_path" if kind == "resume" else "prepared_cover_letter_path"
        path = safe_preparation_artifact_path(item[field])
        if path is None or not path.is_file():
            return jsonify({"error": "The package document is unavailable for PDF preview."}), 404
        content = path.read_bytes()
        content_hash = hashlib.sha256(content).hexdigest()
        if text(request.args.get("hash")) != content_hash:
            return jsonify({"error": "This preview is stale because the package document changed. Refresh the package preview."}), 409
        pdf_preview = build_preparation_pdf_preview(item_id, kind, path, content)
        if not pdf_preview.get("available"):
            return jsonify({"error": pdf_preview.get("reason") or "Accurate Word PDF preview is unavailable."}), 503
        return send_file(pdf_preview["path"], as_attachment=False, download_name=f"package-{item_id}-{kind}.pdf", mimetype="application/pdf")

    @app.get("/api/preparation/<int:item_id>/download/<kind>")
    def download_preparation_document(item_id: int, kind: str) -> Response:
        if kind not in {"resume", "cover-letter"}:
            return jsonify({"error": "Document kind must be resume or cover-letter"}), 400
        item = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        if item is None:
            return jsonify({"error": "Preparation queue item was not found"}), 404
        field = "prepared_resume_path" if kind == "resume" else "prepared_cover_letter_path"
        path = safe_preparation_artifact_path(item[field])
        if path is None or not path.is_file():
            return jsonify({"error": "The generated document for this package is unavailable"}), 404
        profile = query_db("SELECT applicant_name, name FROM candidate_profiles WHERE id = ?", [item["candidate_profile_id"]], one=True)
        job = query_db("SELECT title FROM jobs WHERE id = ?", [item["job_id"]], one=True)
        applicant = text(profile["applicant_name"] if profile and text(profile["applicant_name"]) else profile["name"] if profile else "Applicant")
        role = text(job["title"] if job else "Application")
        document_label = "Resume" if kind == "resume" else "Cover_Letter"
        download_name = f"{safe_filename(applicant)}_{document_label}_{safe_filename(role)}.docx"
        return send_file(path, as_attachment=True, download_name=download_name, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    @app.get("/api/discovery/runs")
    def discovery_runs() -> Response:
        rows = query_db("SELECT * FROM discovery_run_history ORDER BY id DESC LIMIT 100")
        return jsonify([dict(row) | {"source_outcomes": parse_json_object(row["source_outcomes_json"])} for row in rows])

    @app.post("/api/discovery/searches/<int:search_id>/run")
    def run_saved_discovery_search(search_id: int) -> Response:
        row = query_db("SELECT * FROM saved_search_profiles WHERE id = ?", [search_id], one=True)
        if row is None:
            return jsonify({"error": "Saved search not found"}), 404
        search = saved_search_to_dict(row)
        disabled_ece = reject_disabled_ece(saved_search_to_discovery_payload(search))
        if disabled_ece is not None:
            return disabled_ece
        try:
            saved_payload = saved_search_to_discovery_payload(search)
            discovery_search_config(saved_payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        owner = f"manual:{uuid.uuid4()}"
        if not acquire_discovery_search_lease(search_id, owner):
            return jsonify({"error": "This saved search is already running; try again when the active run completes."}), 409
        heartbeat_stop, heartbeat_thread = start_discovery_search_lease_heartbeat(search_id, owner)
        run_id = create_discovery_run(search_id, "manual")
        try:
            result = run_discovery_pipeline(saved_payload, search_id=search_id, run_id=run_id)
            finish_discovery_run(run_id, status="completed", fetched=result["total"], new_count=result["persisted"]["new"], duplicate_count=result["persisted"]["duplicate"], errors=len(result["errors"]), outcomes=result["source_diagnostics"])
            now = datetime.now().isoformat(timespec="seconds")
            next_run = (datetime.now() + timedelta(minutes=int(search["interval_minutes"]))).isoformat(timespec="seconds")
            get_db().execute("UPDATE saved_search_profiles SET last_run_at = ?, next_run_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [now, next_run, search_id])
            get_db().commit()
            return jsonify({**result, "run_id": run_id, "search": saved_search_to_dict(query_db("SELECT * FROM saved_search_profiles WHERE id = ?", [search_id], one=True))})
        except Exception as exc:
            finish_discovery_run(run_id, status="failed", fetched=0, new_count=0, duplicate_count=0, errors=1, outcomes={}, error=str(exc))
            return jsonify({"error": f"Discovery run failed: {exc}", "run_id": run_id}), 502
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
            release_discovery_search_lease(search_id, owner)

    @app.get("/api/discovery/scheduler")
    def discovery_scheduler_get() -> Response:
        row = query_db("SELECT value FROM app_settings WHERE key = 'discovery_scheduler_enabled'", one=True)
        return jsonify({"enabled": bool(row and as_bool(row["value"]))})

    @app.put("/api/discovery/scheduler")
    def discovery_scheduler_set() -> Response:
        enabled = as_bool((request.get_json(silent=True) or {}).get("enabled"))
        get_db().execute("INSERT INTO app_settings (key, value) VALUES ('discovery_scheduler_enabled', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", ["1" if enabled else "0"])
        get_db().commit()
        return jsonify({"enabled": enabled})

    @app.get("/api/discovery/task-status")
    def discovery_task_status() -> Response:
        """Report the optional Windows Task Scheduler registration without changing it."""
        if os.name != "nt":
            return jsonify({"supported": False, "installed": False, "task_name": DISCOVERY_TASK_NAME, "message": "Windows Task Scheduler is available only on Windows."})
        try:
            result = subprocess.run(
                ["schtasks.exe", "/Query", "/TN", DISCOVERY_TASK_NAME, "/FO", "LIST", "/V"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            installed = result.returncode == 0
            output = result.stdout if installed else ""
            return jsonify({"supported": True, "installed": installed, "task_name": DISCOVERY_TASK_NAME, "details": output, "message": "Installed" if installed else "Not installed. Run scripts\\install_discovery_task.ps1 once to opt in."})
        except (OSError, subprocess.TimeoutExpired) as exc:
            return jsonify({"supported": True, "installed": False, "task_name": DISCOVERY_TASK_NAME, "message": f"Task status unavailable: {exc}"})

    @app.get("/api/discovery/results")
    def discovery_results_get() -> Response:
        search_key = text(request.args.get("search_key"))
        run = load_discovery_search_run(search_key)
        if not run:
            return jsonify({"error": "Discovery search not found"}), 404
        return jsonify(run)

    @app.get("/api/discovery/results/latest")
    def discovery_results_latest_get() -> Response:
        run = load_latest_discovery_search_run()
        if not run:
            return jsonify({"found": False, "jobs": []})
        return jsonify({"found": True, **run})

    @app.get("/api/discovery/debug/latest")
    def discovery_debug_latest() -> Response:
        latest = load_latest_discovery_debug_run()
        if not latest:
            return jsonify({"error": "No discovery debug runs found"}), 404
        return jsonify(latest)

    @app.post("/api/discovery/jobspy")
    def discovery_jobspy() -> Response:
        payload = request.get_json(force=True)
        disabled_ece = reject_disabled_ece(payload)
        if disabled_ece is not None:
            return disabled_ece
        keywords = text(payload.get("keywords"))
        if not keywords:
            return jsonify({"error": "Keywords are required"}), 400
        bypass_cache = as_bool(payload.get("bypass_cache"))

        try:
            search = discovery_search_config(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            validate_discovery_applicant(payload, discovery_workflow(payload, search))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if search["search_mode"] == "shortlist" and not text(payload.get("candidate_profile_id")):
            return jsonify({"error": "Select a candidate résumé profile for the technical shortlist."}), 400
        search["progressive_acquisition"] = True
        search["continuation_index"] = clamp_int(payload.get("continuation_index"), 0, 1000)
        search_key = discovery_search_signature(payload)
        prior_run = load_discovery_search_run(search_key) if as_bool(payload.get("continue_search")) else {}
        with _ACTIVE_DISCOVERY_SEARCHES_LOCK:
            if search_key in _ACTIVE_DISCOVERY_SEARCHES:
                return jsonify({
                    "error": "An identical discovery search is already running; wait for it to finish before starting another."
                }), 409
            _ACTIVE_DISCOVERY_SEARCHES.add(search_key)
        g.discovery_search_lock_key = search_key
        stored_preferences = load_discovery_preferences(search_key)
        preferences = stored_preferences or discovery_preferences_payload({})
        profile = load_profile()
        evidence_profile = resolve_discovery_evidence_profile(payload)
        provider = get_geocoding_provider()
        applicant_id = clamp_int(payload.get("applicant_profile_id"), 0, 10**9)
        candidate_row = get_db().execute("SELECT * FROM candidate_profiles WHERE id = ?", (applicant_id,)).fetchone() if applicant_id else None
        candidate = dict(candidate_row) if candidate_row else {}
        default_origin = text(candidate.get("commute_origin_input"))
        # Legacy/profileless callers retain the historical postal-origin
        # behavior. Applicant-scoped searches use the explicit commute field.
        requested_origin = normalize_space(search.get("distance_origin_input")) or (default_origin if applicant_id else "")
        origin = {
            "input": default_origin,
            "normalized": text(candidate.get("commute_origin_normalized")) or default_origin,
            "latitude": candidate.get("commute_origin_latitude"),
            "longitude": candidate.get("commute_origin_longitude"),
            "provider": text(candidate.get("commute_origin_provider")),
            "confidence": clamp_int(candidate.get("commute_origin_confidence"), 0, 100),
            "precision": text(candidate.get("commute_origin_precision")),
            "status": text(candidate.get("commute_origin_status")) or "missing",
            "error": text(candidate.get("commute_origin_error")),
        }
        if not applicant_id and not requested_origin:
            origin = profile_home_location(profile)
        try:
            location_context = resolve_discovery_location_context(search["location"], profile, provider, use_cache=not bypass_cache, distance_origin_input=requested_origin)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        search["original_location"] = location_context["original_input"]
        search["normalized_location"] = location_context["normalized_input"]
        search["distance_origin"] = location_context["distance_origin"]
        search["discovery_location"] = location_context["discovery_location"]
        search["location_resolution_method"] = location_context["resolution_method"]
        search["location_geocode"] = location_context["lookup"]
        origin = resolve_search_distance_origin(location_context, origin)
        if applicant_id and candidate_row is not None:
            origin_lookup = location_context.get("distance_origin_lookup") or {}
            get_db().execute(
                """UPDATE candidate_profiles SET commute_origin_input = ?, commute_origin_normalized = ?,
                   commute_origin_latitude = ?, commute_origin_longitude = ?, commute_origin_provider = ?,
                   commute_origin_confidence = ?, commute_origin_precision = ?, commute_origin_geocoded_at = ?,
                   commute_origin_status = ?, commute_origin_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                [requested_origin, text(origin.get("normalized")) or requested_origin,
                 text(origin.get("latitude")), text(origin.get("longitude")), text(origin.get("provider")),
                 clamp_int(origin.get("confidence"), 0, 100), text(origin.get("precision")), text(origin.get("geocoded_at")),
                 text(origin.get("status")) or ("saved" if origin_lookup.get("ok") else "unresolved"),
                 text(origin.get("error")), applicant_id],
            )
            get_db().commit()

        search["keywords"] = keywords
        prior_metadata = prior_run.get("metadata") if isinstance(prior_run.get("metadata"), dict) else {}
        # Only successfully completed provider batches are durable progress.
        # A blocked or timed-out batch must remain pending so Continue Search
        # can retry it rather than silently treating it as exhausted.
        search["completed_query_batches"] = prior_metadata.get("completed_query_batches", []) if prior_run else []
        search["progressive_acquisition"] = True
        probe_seen: list[dict[str, Any]] = []
        probe_count = 0

        def acquisition_probe(raw_job: dict[str, Any]) -> bool:
            """Cheap target gate used only to stop provider acquisition early.

            The full normalization/geocoding/scoring pass below remains the
            source of truth. This conservative probe prevents clearly unrelated
            or senior titles from causing needless provider calls.
            """
            nonlocal probe_count
            candidate = normalize_job_payload(jobspy_result_to_job_payload(raw_job))
            candidate["discovery_occupation"] = search["occupation"]
            if any(dedupe_match(candidate, seen) for seen in probe_seen):
                return False
            title = text(candidate.get("title"))
            occupation = search["occupation"]
            match_type, _ = classify_title_match(title, keywords, search["title_match_mode"])
            lowered = normalize_space(title).lower()
            if match_type == "uncertain" or re.search(r"\b(?:senior|sr\.?|lead|principal|staff|director|manager|vice president|vp)\b", lowered):
                return False
            if occupation == "early childhood educator" and re.search(r"\b(?:accounts? receivable|finance|accounting|sales)\b", lowered):
                return False
            if occupation == "early childhood educator":
                ece_category, _ = ece_result_category(candidate)
                if ece_category != "actionable" or not discovery_target_eligible(candidate, search):
                    return False
            existing = find_existing_job_match(candidate)
            if existing is not None:
                state = applicant_discovery_state(int(existing["id"]), applicant_profile_id(payload))
                if text(existing["status"]) in {"Saved", "Applied", "shortlisted"} or text(existing["discovery_state"]) in {"saved", "applied", "ignored"} or state in {"saved", "applied", "skipped"}:
                    return False
            probe_seen.append(candidate)
            probe_count += 1
            return True

        fetched = fetch_discovery_jobs_for_search(
            search,
            country_indeed=text(payload.get("country_indeed")) or "Canada",
            qualification_probe=acquisition_probe,
            stop_when_target=False,
        )
        fetched["probe_qualifying_count"] = probe_count

        raw_jobs = fetched.get("jobs", [])
        seen_jobs: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []
        duplicates_in_search = 0
        already_saved_matches = 0
        excluded_count = 0
        geocoding_success = 0
        geocoding_cached = 0
        geocoding_unknown = 0
        geocoding_errors: list[str] = []
        for raw_job in raw_jobs:
            payload_job = jobspy_result_to_job_payload(raw_job)
            clean = normalize_job_payload(payload_job)
            clean["candidate_profile_id"] = clamp_int(payload.get("applicant_profile_id") or payload.get("candidate_profile_id"), 0, 10**9)
            clean["benefits"] = parse_json_array(clean.get("benefits_json"))
            clean["discovery_occupation"] = search["occupation"]
            clean["discovery_profile_independent"] = int(search["profile_independent"])
            clean["discovery_search_mode"] = search["search_mode"]
            clean["discovery_match_policy"] = search["match_policy"]
            clean["discovery_search_keywords"] = search.get("keywords", "")
            clean["discovery_distance_origin_input"] = search.get("distance_origin_input", "")
            clean["discovery_resolved_origin"] = search.get("distance_origin", "")
            clean["discovery_geographic_match_mode"] = search.get("geographic_match_mode", "provisional")
            clean["discovery_distance"] = search.get("distance", 0)
            clean["discovery_maximum_required_years"] = search.get("maximum_required_years")
            clean["discovery_seniority"] = search.get("seniority")
            clean["title_match_mode"] = search["title_match_mode"]
            if search["search_mode"] == "title":
                clean["occupation_match_type"], clean["title_match_score"] = classify_title_match(
                    text(clean.get("title")), keywords, search["title_match_mode"]
                )
            else:
                clean["occupation_match_type"] = "adjacent_opportunity"
                clean["title_match_score"] = 50
            clean, geocode_result = geocode_discovery_job(clean, profile, origin, provider, use_cache=not bypass_cache)
            if geocode_result.get("ok"):
                geocoding_success += 1
            if geocode_result.get("cached"):
                geocoding_cached += 1
            if not geocode_result.get("ok"):
                geocoding_errors.append(text(geocode_result.get("error")))
            if clean.get("distance_label") == "unknown":
                geocoding_unknown += 1
            clean["remote_eligibility"], clean["remote_eligibility_explanation"] = discovery_remote_eligibility(clean)
            clean = enrich_discovery_job(clean, profile, {"weights": preferences.get("weights", {}), "remote_rule": preferences.get("sort", {}).get("remote_rule"), "distance_origin": origin}, evidence_profile=evidence_profile)
            clean = apply_discovery_search_constraints(clean, search["remote_preference"], search["discovery_location"], search["distance"], search["geographic_match_mode"])
            clean["discovery_remote_preference"] = search["remote_preference"]
            clean["discovery_location_scope"] = search["discovery_location"]
            clean["remote_search_eligible"] = "true" if clean.get("remote_search_eligible") is True else "false" if clean.get("remote_search_eligible") is False else "unknown"
            clean["discovery_result_category"], clean["discovery_result_reason"] = discovery_result_category(clean, search["remote_preference"])
            clean["recommendation_eligible"] = clean["discovery_result_category"] == "actionable"
            clean["source_job_id"] = text(raw_job.get("source_job_id"))
            clean["posted_date"] = text(raw_job.get("posted_date"))
            clean["description_available"] = bool(clean.get("job_description"))
            clean["description_source"] = "jobspy" if clean.get("job_description") else "missing"
            clean["description_fetched_at"] = datetime.now().isoformat(timespec="seconds") if clean.get("job_description") else ""
            clean["posting_availability"] = text(clean.get("posting_availability")) or "unverified"
            clean["score_breakdown"] = parse_json_object(clean.get("score_breakdown"))
            clean["warnings"] = discovery_warning_reasons(clean, keywords, search["location"])
            clean["already_saved"] = False
            clean["duplicate_in_search"] = False
            if any(dedupe_match(clean, seen) for seen in seen_jobs):
                clean["duplicate_in_search"] = True
                duplicates_in_search += 1
                continue
            duplicate = assess_discovery_duplicate(clean)
            existing_match = duplicate["row"] if duplicate["kind"] == "existing" else None
            if existing_match is not None:
                clean["already_saved"] = True
                already_saved_matches += 1
                clean["saved_job_id"] = int(existing_match["id"])
                clean["saved_job_status"] = text(existing_match["status"])
            elif duplicate["kind"] == "possible":
                possible = duplicate["row"]
                clean["possible_duplicate"] = True
                clean["possible_duplicate_job_id"] = int(possible["id"])
                warnings = list(clean.get("warnings") or [])
                warnings.append("Possible duplicate: same employer, title and location as another posting, but source identity or URL could not prove it is the same vacancy.")
                clean["warnings"] = warnings
                if clean.get("discovery_result_category") == "actionable":
                    clean["discovery_result_category"] = "review_required"
                    clean["discovery_result_reason"] = "Possible duplicate requires review; distinct requisitions are never merged automatically."
            seen_jobs.append(clean)
            jobs.append(clean)

        source_counts = {source: 0 for source in DISCOVERY_SOURCES}
        source_counts.update({source: int(count or 0) for source, count in fetched.get("source_counts", {}).items()})
        if not fetched.get("source_counts"):
            for job in jobs:
                source = text(job.get("source")).lower()
                if source in source_counts:
                    source_counts[source] += 1

        category_counts = {"actionable": 0, "review_required": 0, "excluded": 0}
        for item in jobs:
            category = item.get("discovery_result_category") or "review_required"
            category_counts[category] = category_counts.get(category, 0) + 1
        exclusion_reason_counts: dict[str, int] = {}
        for item in jobs:
            if item.get("discovery_result_category") == "excluded":
                bucket = discovery_exclusion_reason_bucket(item)
                exclusion_reason_counts[bucket] = exclusion_reason_counts.get(bucket, 0) + 1
        excluded_count = category_counts.get("excluded", 0)
        outside_radius_count = sum(1 for item in jobs if text(item.get("distance_radius_status")) == "outside_radius")
        unknown_distance_count = sum(1 for item in jobs if text(item.get("distance_radius_status")) == "unknown")
        capped_count = max(0, len(jobs) - search["total_cap"])
        diagnostics = {
            "bypass_cache": bypass_cache,
            "cache_hit": False,
            "cache_created_at": "",
            "cached_raw_result_count": 0,
            "search_criteria": search,
            "saved_origin": {
                "input": redact_location_input(text(origin.get("input"))),
                "normalized": redact_location_input(text(origin.get("normalized"))),
                "provider": text(origin.get("provider")),
                "status": text(origin.get("status")),
                "precision": text(origin.get("precision")),
                "cached": bool(origin.get("cached")),
            },
            "original_location": search.get("original_location"),
            "normalized_location": search.get("normalized_location"),
            "distance_origin": search.get("distance_origin"),
            "discovery_location": search.get("discovery_location"),
            "location_resolution_method": search.get("location_resolution_method"),
            "origin_geocode_status": origin.get("status"),
            "origin_geocode_error": text(origin.get("error")),
            "origin_geocode_failure_reasons": location_context.get("distance_origin_lookup", {}).get("failure_reasons", []),
            "origin_geocode_provider": text(origin.get("provider")),
            "origin_input_redacted": redact_location_input(text(search.get("distance_origin_input"))),
            "origin_precision": origin.get("precision"),
            "origin_available": discovery_origin_available(profile),
            "jobs_geocoded_successfully": geocoding_success,
            "jobs_using_cached_coordinates": geocoding_cached,
            "jobs_with_unknown_distance": geocoding_unknown,
            "jobs_excluded_by_radius": outside_radius_count,
            "outside_radius_count": outside_radius_count,
            "unknown_distance_count": unknown_distance_count,
            "source_counts": source_counts,
            "source_errors": fetched.get("errors", {}),
            "source_diagnostics": fetched.get("source_diagnostics", {}),
            "countrywide_region_queries": fetched.get("countrywide_region_queries", []),
            "duplicates_removed": duplicates_in_search,
            "duplicates_in_search": duplicates_in_search,
            "already_saved_matches": already_saved_matches,
            "excluded_count": excluded_count,
            "capped_count": capped_count,
            "visible_count": min(len(jobs), search["total_cap"]),
            "raw_jobs_returned": len(raw_jobs),
            "displayed_jobs": min(len(jobs), search["total_cap"]),
            "cap_reached": capped_count > 0,
            "geocoding_errors": geocoding_errors,
            "discovery_location": search["discovery_location"],
            "distance_origin": search["distance_origin"],
            "location_resolution_method": search["location_resolution_method"],
            "remote_result_groups": category_counts,
            "exclusion_reason_counts": exclusion_reason_counts,
        }
        if jobs:
            jobs = sort_discovery_jobs(
                jobs,
                preferences.get("sort", {}).get("field") or "application_priority_score",
                preferences.get("sort", {}).get("direction") or "desc",
                preferences.get("sort", {}).get("secondary_field") or "",
                preferences.get("sort", {}).get("secondary_direction") or "asc",
                preferences.get("sort", {}).get("remote_rule") or "remote_after_local",
                preferences.get("sort", {}).get("unknown_salary_position") or "last",
            )
        jobs = jobs[: search["total_cap"]]
        manual_run_id = create_discovery_run(None, "manual")
        selected_applicant_id = applicant_profile_id(payload)
        for item in jobs:
            hydrate_discovery_identity(item)
            applicant_state = applicant_discovery_state(int(item.get("id") or 0), selected_applicant_id)
            if applicant_state:
                item["applicant_discovery_state"] = applicant_state
                item["discovery_state"] = applicant_state
                item["processed_discovery"] = applicant_state in {"skipped", "saved", "applied"}
        processed_items = [item for item in jobs if item.get("processed_discovery")]
        processed_count = len(processed_items)
        skipped_count = sum(1 for item in processed_items if text(item.get("discovery_state")) in {"ignored", "skipped"})
        jobs = [item for item in jobs if not item.get("processed_discovery")]
        rank = {"Strong technical match": 0, "Possible / stretch": 1, "Possible / stretch — evidence incomplete": 2, "Significant gaps": 3}
        # `jobs` is already ordered by the user's saved sort preferences.
        # Preserve that order while applying the target and seniority gates.
        ordered = list(jobs)
        if as_bool(payload.get("strict_technical")):
            ordered = [item for item in ordered if not (item.get("technical_compatibility") or {}).get("required_no_experience")]
        requested_target = int(search.get("requested_target") or 50)
        target_review_jobs = [item for item in ordered if item.get("discovery_result_category") == "actionable" and not discovery_target_eligible(item, search)]
        for item in ordered:
            if item.get("discovery_result_category") == "actionable":
                item["discovery_match_status"], item["discovery_match_explanation"] = discovery_target_assessment(item, search)
        # Target eligibility is an acquisition/accounting concept.  For ECE,
        # genuine provisional and supply/casual roles remain actionable in the
        # normal queue (after geographic eligibility), with their employment
        # uncertainty expressed by status/evidence and ranking.  They simply
        # cannot satisfy the full-time target.
        if search.get("workflow") != "ece":
            for item in target_review_jobs:
                item["discovery_result_category"] = "review_required"
                item["discovery_result_reason"] = discovery_target_ineligibility_reason(item, search)
        for item in ordered:
            item["recommendation_eligible"] = item.get("discovery_result_category") == "actionable"
        matching_jobs = [item for item in ordered if item.get("discovery_result_category") == "actionable"]
        review_required_jobs = [item for item in ordered if item.get("discovery_result_category") == "review_required"]
        # Persist only after the final hard and target gates have run. This
        # prevents stale actionable rows from surviving a stricter recheck.
        persisted = persist_discovery_jobs(ordered, None, manual_run_id)
        search_execution_id = uuid.uuid4().hex
        persist_discovery_search_memberships(search_execution_id, ordered, selected_applicant_id, search)
        target_matching_jobs = [item for item in matching_jobs if discovery_target_eligible(item, search)]
        if search.get("workflow") == "ece":
            # Full-time roles fill the requested acquisition target first;
            # provisional and supply/casual actionable roles remain visible in
            # the same application queue and rank below them.
            new_matching_jobs = target_matching_jobs[:requested_target] + [
                item for item in matching_jobs if not discovery_target_eligible(item, search)
            ]
        else:
            new_matching_jobs = matching_jobs[:requested_target]
        # The response is unified: actionable new matches first, followed by a
        # separately labelled review queue. Excluded jobs never enter it.
        jobs = new_matching_jobs + review_required_jobs
        finish_discovery_run(
            manual_run_id,
            status="completed" if not fetched.get("errors") else "completed_with_errors",
            fetched=len(raw_jobs),
            new_count=int(persisted.get("new") or 0),
            duplicate_count=int(persisted.get("duplicate") or 0),
            errors=len(fetched.get("errors") or {}),
            outcomes={"source_counts": source_counts, "processed_count": processed_count},
        )
        diagnostics["processed_count"] = processed_count
        diagnostics["skipped_count"] = skipped_count
        diagnostics["newly_acquired_count"] = int(persisted.get("new") or 0)
        diagnostics["new_source_attachment_count"] = int(persisted.get("new_source_attachments") or 0)
        diagnostics["reclassified_count"] = int(persisted.get("reclassified") or 0)
        diagnostics["previously_acquired_unseen_count"] = sum(
            1 for item in matching_jobs
            if item.get("_acquisition_outcome") == "previously_acquired" and not item.get("presented_to_applicant")
        )
        diagnostics["previously_presented_count"] = sum(1 for item in ordered if item.get("presented_to_applicant"))
        diagnostics["previously_processed_count"] = processed_count
        diagnostics["newly_presented_count"] = len(jobs)
        diagnostics["previously_acquired_newly_presented_count"] = sum(
            1 for item in jobs if item.get("_acquisition_outcome") in {"previously_acquired", "new_source_attachment"}
        )
        diagnostics["requested_target"] = requested_target
        diagnostics["new_matching_count"] = len(new_matching_jobs)
        diagnostics["target_eligible_count"] = len(target_matching_jobs)
        diagnostics["application_queue_count"] = len(new_matching_jobs)
        diagnostics["review_required_count"] = len(review_required_jobs)
        diagnostics["unique_jobs_found"] = len(seen_jobs)
        diagnostics["raw_jobs_inspected"] = len(raw_jobs)
        diagnostics["search_complete"] = not bool(fetched.get("errors") or fetched.get("continuation_available") or fetched.get("pending_work_items"))
        diagnostics["attempted_query_batches"] = fetched.get("attempted_query_batches", [])
        diagnostics["completed_query_batches"] = fetched.get("completed_query_batches", [])
        diagnostics["pending_query_batches"] = fetched.get("pending_query_batches", [])
        diagnostics["target_reached"] = len(target_matching_jobs) >= requested_target
        diagnostics["continuation_available"] = bool(fetched.get("errors") or fetched.get("pending_query_batches") or fetched.get("pending_work_items"))
        timeout_error = any("timeout" in text(error).lower() or "timed out" in text(error).lower() for error in (fetched.get("errors") or {}).values())
        diagnostics["search_termination_reason"] = (
            "target_achieved_more_work_available" if diagnostics["target_reached"] and diagnostics["continuation_available"] else
            "target_reached" if diagnostics["target_reached"] else
            "timed_out" if timeout_error else
            "provider_blocked_or_unavailable" if fetched.get("errors") else
            "request_budget_reached_resumable" if fetched.get("pending_query_batches") else
            "planned_queries_completed"
        )
        diagnostics["target_unmet_reason"] = "" if diagnostics["target_reached"] else ("Provider failures, timeouts, or rate limits interrupted the search; continuation is resumable." if fetched.get("errors") else ("All distinct planned query batches completed; this does not establish total provider exhaustion." if not fetched.get("pending_query_batches") else "The acquisition budget ended before the target; continue search to inspect pending distinct batches."))
        diagnostics["work_state"] = {
            "target_achieved": bool(diagnostics["target_reached"]),
            "batch_complete": not bool(fetched.get("errors")),
            "all_planned_queries_completed": bool(fetched.get("planned_queries_completed")),
            "additional_work_available": bool(diagnostics["continuation_available"]),
            "provider_exhausted": bool(fetched.get("providers_exhausted")),
            "provider_blocked": bool(fetched.get("errors")),
            "provider_interrupted": bool(fetched.get("pending_budget")),
        }
        diagnostics["persisted"] = persisted
        diagnostics["jobs_returned_to_frontend"] = len(jobs)
        diagnostics["post_processing_row_count"] = len(jobs)
        diagnostics["display_jobs"] = jobs
        save_discovery_search_run(search_key, search, diagnostics, jobs)
        save_discovery_debug_run(
            search_key,
            {"keywords": keywords, **search, "bypass_cache": bypass_cache},
            diagnostics,
            fetched.get("source_snapshots", {}),
        )
        return jsonify(
            {
                "jobs": jobs,
                "technical_shortlist": new_matching_jobs,
                "matching_jobs": new_matching_jobs,
                "review_required_jobs": review_required_jobs,
                "search_progress": {
                    "raw_jobs_inspected": len(raw_jobs),
                    "unique_jobs_found": len(seen_jobs),
                    "previously_processed": processed_count,
                    "skipped": skipped_count,
                    "disqualified": excluded_count,
                    "review_required": len(review_required_jobs),
                    "new_matching_jobs": len(new_matching_jobs),
                    "requested_target": requested_target,
                    "target_unmet_reason": diagnostics["target_unmet_reason"],
                    "termination_reason": diagnostics["search_termination_reason"],
                    "continuation_available": diagnostics["continuation_available"],
                    "continuation_index": fetched.get("continuation_index", search.get("continuation_index", 0)),
                    "attempted_query_batches": fetched.get("attempted_query_batches", []),
                    "incomplete": bool(fetched.get("errors")),
                },
                "errors": fetched.get("errors", {}),
                "source_counts": source_counts,
                "total": len(raw_jobs),
                "visible_total": len(jobs),
                "duplicates": duplicates_in_search,
                "duplicates_in_search": duplicates_in_search,
                "already_saved_matches": already_saved_matches,
                "excluded_count": excluded_count,
                "capped_count": capped_count,
                "search_key": search_key,
                "search_id": search_execution_id,
                "search": search,
                "continuation": {"endpoint": "/api/discovery/jobspy", "method": "POST", "body": {**payload, "continue_search": True}} if diagnostics["continuation_available"] else None,
                "raw_jobs_returned": len(raw_jobs),
                "cap_reached": capped_count > 0,
                "preferences": preferences,
                "bypass_cache": bypass_cache,
                "diagnostics": diagnostics,
            }
        )

    @app.post("/api/discovery/jobspy/test-sources")
    def discovery_jobspy_test_sources() -> Response:
        payload = request.get_json(force=True)
        disabled_ece = reject_disabled_ece(payload)
        if disabled_ece is not None:
            return disabled_ece
        enabled_sources = normalize_discovery_sources(payload.get("enabled_sources"))
        keywords = text(payload.get("keywords")) or "software developer"
        location_input = text(payload.get("location")) or "Toronto, ON"
        provider = get_geocoding_provider()
        profile = load_profile()
        bypass_value = payload.get("bypass_cache")
        bypass_cache = True if bypass_value in (None, "") else as_bool(bypass_value)
        try:
            location_context = resolve_discovery_location_context(location_input, profile, provider, use_cache=not bypass_cache)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        started = datetime.now().isoformat()
        jobspy_sources = [source for source in enabled_sources if source != "employer_direct"]
        fetched = fetch_jobspy_jobs(
            keywords=keywords,
            location=location_context["discovery_location"],
            distance=5,
            remote_preference="",
            job_type=None,
            results_wanted=5,
            hours_old=168,
            enabled_sources=jobspy_sources,
            country_indeed="Canada",
            fetch_linkedin_description=False,
        ) if jobspy_sources else {"jobs": [], "errors": {}, "source_counts": {}, "source_diagnostics": {}, "source_snapshots": {}}
        if "employer_direct" in enabled_sources:
            direct = fetch_employer_direct_jobs(max_jobs=50)
            fetched["jobs"].extend(direct.get("jobs", []))
            for key in ("errors", "source_counts", "source_diagnostics", "source_snapshots"):
                fetched[key].update(direct.get(key, {}))
        return jsonify(
            {
                "ok": True,
                "started_at": started,
                "ended_at": datetime.now().isoformat(),
                "keywords": keywords,
                "input_location": location_input,
                "location_context": location_context,
                "enabled_sources": enabled_sources,
                "source_counts": fetched.get("source_counts", {}),
                "source_diagnostics": fetched.get("source_diagnostics", {}),
                "source_snapshots": fetched.get("source_snapshots", {}),
                "errors": fetched.get("errors", {}),
                "total": len(fetched.get("jobs", [])),
            }
        )

    @app.post("/api/discovery/recalculate-distances")
    def recalculate_discovery_distances() -> Response:
        """Recompute cached discovery distances without contacting job boards."""
        payload = request.get_json(silent=True) or {}
        search_key = text(payload.get("search_key")) or text(request.args.get("search_key"))
        cached_run = load_discovery_search_run(search_key) if search_key else load_latest_discovery_search_run()
        if not cached_run:
            return jsonify({"error": "No cached discovery results are available to re-enrich."}), 404
        search = dict(cached_run.get("search") or {})
        profile = load_profile()
        applicant_id = clamp_int(payload.get("applicant_profile_id"), 0, 10**9)
        candidate_row = get_db().execute("SELECT * FROM candidate_profiles WHERE id = ?", (applicant_id,)).fetchone() if applicant_id else None
        candidate_data = dict(candidate_row) if candidate_row else {}
        origin_input = normalize_space(text(payload.get("distance_origin_input") or payload.get("distance_origin")))
        if not origin_input:
            origin_input = text(search.get("distance_origin_input")) or text(candidate_data.get("commute_origin_input"))
        provider = get_geocoding_provider()
        try:
            location_context = resolve_discovery_location_context(
                text(search.get("location")), profile, provider, use_cache=True,
                distance_origin_input=origin_input,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        origin_lookup = location_context.get("distance_origin_lookup") or {}
        if origin_lookup.get("ok"):
            origin = {
                "input": origin_lookup.get("original_input"), "normalized": origin_lookup.get("normalized_query"),
                "latitude": origin_lookup.get("latitude"), "longitude": origin_lookup.get("longitude"),
                "provider": origin_lookup.get("provider"), "confidence": origin_lookup.get("confidence"),
                "precision": origin_lookup.get("precision"), "status": origin_lookup.get("status"),
                "error": origin_lookup.get("error", ""), "cached": origin_lookup.get("cached", False),
            }
        else:
            origin = {"input": origin_input, "normalized": origin_input, "status": "unresolved", "precision": "unknown", "error": origin_lookup.get("error") or "The requested private distance origin could not be resolved.", "failure_reasons": origin_lookup.get("failure_reasons", [])}
        evidence_profile = resolve_discovery_evidence_profile(search)
        refreshed_jobs: list[dict[str, Any]] = []
        updated = 0
        for cached_job in cached_run.get("jobs") or []:
            job = dict(cached_job)
            job, _ = geocode_discovery_job(job, profile, origin, provider, use_cache=True)
            job = enrich_discovery_job(job, profile, {"remote_rule": "remote_after_local", "distance_origin": origin}, evidence_profile=evidence_profile)
            refreshed_jobs.append(job)
            job_id = clamp_int(job.get("id"), 0, 10**9)
            if job_id:
                get_db().execute(
                    """UPDATE jobs SET distance_km = ?, distance_confidence = ?, distance_origin_label = ?,
                       distance_origin_precision = ?, distance_origin_status = ?, distance_type = ?,
                       commute_status = ?, commute_source = ?, commute_distance_km = ?,
                       commute_duration_minutes = ?, commute_calculated_at = ?, commute_assumption = ?,
                       workplace_alternatives_json = ?,
                       updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    [job.get("distance_km", 9999), job.get("distance_confidence", 0), job.get("distance_origin_label", ""),
                     job.get("distance_origin_precision", ""), job.get("distance_origin_status", ""), job.get("distance_type", "unknown"),
                     job.get("commute_status", "unavailable"), job.get("commute_source", ""),
                     job.get("commute_distance_km", 0), job.get("commute_duration_minutes", 0),
                     job.get("commute_calculated_at", ""), job.get("commute_assumption", ""),
                     dumps_json(job.get("workplace_alternatives") or []), job_id],
                )
                updated += 1
        get_db().commit()
        search["distance_origin_input"] = origin_input
        search["distance_origin"] = normalize_canadian_postal_code(extract_canadian_postal_code(origin_input)) if extract_canadian_postal_code(origin_input) else origin_input
        diagnostics = dict(cached_run.get("metadata") or {})
        diagnostics.update({
            "saved_origin": {"input": redact_location_input(origin.get("input", "")), "normalized": redact_location_input(origin.get("normalized", "")), "provider": origin.get("provider", ""), "status": origin.get("status", ""), "precision": origin.get("precision", ""), "cached": bool(origin.get("cached"))},
            "origin_geocode_status": origin.get("status", ""),
            "origin_geocode_error": origin.get("error", ""),
            "origin_geocode_failure_reasons": origin_lookup.get("failure_reasons", []),
            "origin_geocode_provider": origin.get("provider", ""),
            "origin_input_redacted": redact_location_input(origin_input),
            "jobs_with_unknown_distance": sum(1 for job in refreshed_jobs if job.get("distance_km", 9999) >= 9999),
            "jobs_geocoded_successfully": sum(1 for job in refreshed_jobs if text(job.get("location_geocode_status")) in {"saved", "cached"}),
            "jobs_using_cached_coordinates": sum(1 for job in refreshed_jobs if job.get("location_cached")),
            "recalculated_without_scraping": True,
            "recalculated_job_count": len(refreshed_jobs),
        })
        refreshed_search_key = discovery_search_signature(search)
        save_discovery_search_run(refreshed_search_key, search, diagnostics, refreshed_jobs)
        return jsonify({"ok": True, "search_key": refreshed_search_key, "search": search, "jobs": refreshed_jobs, "updated_persisted_jobs": updated, "diagnostics": diagnostics, "scraped": False})

    @app.post("/api/jobs/enrich-workplace-locations")
    def enrich_workplace_locations_route() -> Response:
        payload = request.get_json(silent=True) or {}
        # Preview is the safe default. Applying extracted evidence requires an
        # explicit apply=true and remains limited to missing-precision jobs.
        result = enrich_existing_workplace_locations(
            apply=as_bool(payload.get("apply")),
            limit=clamp_int(payload.get("limit"), 1, 50) or 25,
            offset=clamp_int(payload.get("offset"), 0, 10**9),
            candidate_profile_id=clamp_int(payload.get("candidate_profile_id"), 0, 10**9),
            search_execution_id=text(payload.get("search_id") or payload.get("search_execution_id")),
            job_ids=payload.get("job_ids") if isinstance(payload.get("job_ids"), list) else None,
        )
        return jsonify(result)

    @app.post("/api/generate")
    def generate_materials() -> Response:
        payload = request.get_json(force=True)
        job = normalize_job_payload(payload)
        profile = load_profile()
        try:
            result = generate_application_materials(job, profile)
        except ValueError as exc:
            return jsonify({"error": str(exc), "validation_error": True}), 400
        job_id = clamp_int(payload.get("id") or payload.get("job_id"), 0, 10**9)
        if job_id:
            save_version(job_id, "resume", result["resume_text"], result["candidate_evidence_hash"], result["job_hash"])
            save_version(job_id, "cover_letter", result["cover_letter"], result["candidate_evidence_hash"], result["job_hash"])
            save_version(job_id, "answers", answers_to_text(result["short_answers"]), result["candidate_evidence_hash"], result["job_hash"])
        return jsonify(result)

    @app.post("/api/jobs/analyse-resume-match")
    def analyse_resume_match_for_payload() -> Response:
        payload = request.get_json(force=True)
        job = normalize_job_payload(payload)
        profile = load_profile()
        semantic = analyze_resume_match(job, profile, cache_dir=semantic_cache_dir(), use_semantic=True)
        seniority_analysis = analyze_job_seniority(job)
        seniority_fit = score_seniority_fit(profile, seniority_analysis)
        scoring = score_job(job, profile, semantic)
        return jsonify(
            {
                "semantic_match": semantic,
                "seniority_analysis": seniority_analysis,
                "seniority_fit": seniority_fit,
                "score_breakdown": scoring,
                "fit_score": scoring["fit_score"],
                "model": MODEL_NAME,
                "model_download_size": MODEL_DOWNLOAD_SIZE,
            }
        )

    @app.post("/api/jobs/<int:job_id>/analyse-resume-match")
    def analyse_resume_match_for_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Job not found"}), 404
        return analyse_saved_job(job_to_dict(row))

    @app.post("/api/jobs/<int:job_id>/tailored-draft")
    def tailored_draft_for_job(job_id: int) -> Response:
        row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if row is None:
            return jsonify({"error": "Job not found"}), 404
        job = job_to_dict(row)
        profile = load_profile()
        semantic = analyze_resume_match(job, profile, cache_dir=semantic_cache_dir(), use_semantic=True)
        seniority_fit = score_seniority_fit(profile, analyze_job_seniority(job))
        draft = generate_tailored_resume_draft(job, profile, semantic, seniority_fit)
        save_version(job_id, "resume", draft["text"], semantic.get("profile_resume_hash", ""), semantic.get("job_hash", ""))
        return jsonify({"draft": draft})

    @app.post("/api/jobs/rescore")
    def rescore_jobs() -> Response:
        payload = request.get_json(force=True)
        ids = payload.get("job_ids")
        if ids == "all" or ids is None:
            rows = query_db("SELECT * FROM jobs")
        else:
            clean_ids = [clamp_int(item, 0, 10**9) for item in ids if clamp_int(item, 0, 10**9)]
            if not clean_ids:
                return jsonify({"updated": 0})
            placeholders = ",".join(["?"] * len(clean_ids))
            rows = query_db(f"SELECT * FROM jobs WHERE id IN ({placeholders})", clean_ids)
        updated = 0
        profile = load_profile()
        for row in rows:
            job = job_to_dict(row)
            scoring = score_job(job, profile)
            get_db().execute(
                """
                UPDATE jobs
                SET fit_score = ?, skills_match_score = ?, role_match_score = ?, location_score = ?,
                    remote_score = ?, salary_score = ?, seniority_score = ?, coding_risk_score = ?,
                    application_effort_score = ?, score_breakdown = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                [
                    scoring["fit_score"],
                    scoring["skills_match_score"],
                    scoring["role_match_score"],
                    scoring["location_score"],
                    scoring["remote_score"],
                    scoring["salary_score"],
                    scoring["seniority_score"],
                    scoring["coding_risk_score"],
                    scoring["application_effort_score"],
                    json.dumps(scoring["breakdown"]),
                    job["id"],
                ],
            )
            updated += 1
        get_db().commit()
        return jsonify({"updated": updated})

    @app.post("/api/jobs/<int:job_id>/versions")
    def save_job_version(job_id: int) -> Response:
        payload = request.get_json(force=True)
        kind = text(payload.get("kind")) or "note"
        content = text(payload.get("content"))
        version_id = save_version(job_id, kind, content)
        return jsonify({"id": version_id})

    @app.get("/api/jobs/<int:job_id>/versions")
    def list_job_versions(job_id: int) -> Response:
        rows = query_db(
            "SELECT * FROM generated_versions WHERE job_id = ? ORDER BY created_at DESC, id DESC",
            [job_id],
        )
        job_row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        current_profile_hash = build_candidate_evidence(load_profile())["hash"]
        current_job_hash = generation_job_hash(job_to_dict(job_row)) if job_row else ""
        versions = []
        for row in rows:
            item = dict(row)
            outdated = bool(item.get("profile_hash") and item["profile_hash"] != current_profile_hash)
            outdated = outdated or bool(item.get("job_hash") and current_job_hash and item["job_hash"] != current_job_hash)
            if outdated:
                item["status"] = "Outdated — regenerate using current profile"
            versions.append(item)
        return jsonify(versions)

    @app.post("/api/follow-up")
    def follow_up() -> Response:
        payload = request.get_json(force=True)
        message = generate_follow_up(
            payload.get("company") or "the hiring team",
            payload.get("title") or "the role",
            payload.get("date_applied") or "",
        )
        return jsonify({"message": message})

    @app.get("/api/dashboard")
    def dashboard() -> Response:
        rows = query_db("SELECT * FROM jobs")
        statuses = _preparation_statuses([int(row["id"]) for row in rows])
        selected_applicant_id = applicant_profile_id(request.args)
        jobs = []
        for row in rows:
            item = job_to_dict(row, include_qualification=False, include_legacy_details=False, preparation_status=statuses.get(int(row["id"])))
            if selected_applicant_id:
                apply_applicant_lifecycle_to_job(item, selected_applicant_id)
            jobs.append(item)
        return jsonify(build_dashboard(jobs))

    @app.get("/export.csv")
    def export_csv() -> Response:
        rows = [job_to_dict(row) for row in query_db("SELECT * FROM jobs ORDER BY date_added DESC, id DESC")]
        fields = [
            "company",
            "title",
            "location",
            "remote_type",
            "role_type",
            "url",
            "source",
            "salary",
            "deadline",
            "fit_score",
            "skills_match_score",
            "role_match_score",
            "location_score",
            "remote_score",
            "salary_score",
            "seniority_score",
            "coding_risk_score",
            "application_effort_score",
            "status",
            "notes",
            "date_added",
            "date_applied",
        ]
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
        return download_response(output.getvalue(), "job-applications.csv", "text/csv")

    @app.get("/export/<int:job_id>/<kind>.<fmt>")
    def export_generated(job_id: int, kind: str, fmt: str) -> Response:
        if kind not in {"resume", "cover_letter", "answers"} or fmt not in {"txt", "docx"}:
            return jsonify({"error": "Unsupported export type"}), 400
        row = query_db(
            """
            SELECT * FROM generated_versions
            WHERE job_id = ? AND kind = ?
            ORDER BY created_at DESC, id DESC
            """,
            [job_id, kind],
            one=True,
        )
        if row is None:
            return jsonify({"error": "No saved version found. Generate materials first."}), 404
        job_row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        current_profile = load_profile()
        approved_records = load_approved_evidence_records(job_id)
        selected_records = select_approved_evidence_records(job_to_dict(job_row) if job_row else {}, approved_records, limit=6)
        current_profile_hash = build_candidate_evidence(
            current_profile,
            extra_sections=[
                {
                    "id": record.get("id"),
                    "field": "approved_evidence",
                    "source_kind": text(record.get("source_kind")) or "evidence_library",
                    "source_field": text(record.get("source_field")),
                    "text": text(record.get("content")),
                    "approved": True,
                }
                for record in selected_records
                if text(record.get("content"))
            ],
        )["hash"]
        current_job_hash = generation_job_hash(job_to_dict(job_row)) if job_row else ""
        if row["profile_hash"] and row["profile_hash"] != current_profile_hash:
            return jsonify({"error": "Outdated — regenerate using current profile"}), 409
        if row["job_hash"] and current_job_hash and row["job_hash"] != current_job_hash:
            return jsonify({"error": "Outdated — regenerate using current profile"}), 409
        filename = f"job-{job_id}-{kind}.{fmt}"
        if fmt == "txt":
            return download_response(row["content"], filename, "text/plain")
        return Response(
            make_docx(row["content"]),
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    return app


def normalize_discovery_sources(value: Any) -> list[str]:
    if not isinstance(value, list):
        return ["indeed", "glassdoor", "employer_direct"]
    selected = [text(source).lower() for source in value]
    clean = [source for source in selected if source in DISCOVERY_SOURCES]
    return clean or ["indeed", "glassdoor", "employer_direct"]


def applicant_profile_id(payload: Any = None) -> int:
    """Return the explicitly selected applicant, never the active default profile."""
    payload = payload or {}
    return clamp_int(payload.get("applicant_profile_id") or payload.get("candidate_profile_id"), 0, 10**9)


def discovery_workflow(payload: dict[str, Any] | None = None, search: dict[str, Any] | None = None) -> str:
    payload = payload or {}
    search = search or {}
    explicit = normalize_space(text(payload.get("workflow"))).lower()
    if explicit in {"software", "ece"}:
        return explicit
    occupation = normalize_space(text(search.get("occupation") or search.get("discovery_occupation") or payload.get("occupation") or payload.get("discovery_occupation"))).lower()
    return "ece" if occupation == "early childhood educator" else "software"


def payload_uses_ece_workflow(payload: dict[str, Any] | None = None) -> bool:
    payload = payload or {}
    if normalize_space(text(payload.get("workflow"))).lower() == "ece":
        return True
    profile_id = applicant_profile_id(payload) or clamp_int(payload.get("auto_prepare_candidate_profile_id"), 0, 10**9)
    if profile_id:
        row = query_db("SELECT workflow FROM candidate_profiles WHERE id = ?", [profile_id], one=True)
        return bool(row and text(row["workflow"]).lower() == "ece")
    occupation = normalize_space(text(payload.get("occupation") or payload.get("discovery_occupation"))).lower()
    if occupation == "early childhood educator":
        return True
    keywords = normalize_space(text(payload.get("keywords"))).lower()
    return bool(re.search(r"\b(?:rece|eca|early childhood (?:educator|assistant))\b", keywords))


def reject_disabled_ece(payload: dict[str, Any] | None = None) -> Response | None:
    if not ece_workflow_enabled() and payload_uses_ece_workflow(payload):
        return jsonify({"error": "The ECE workflow is disabled. Set JOB_TRACKER_ECE_ENABLED=1 and restart Job Tracker to reactivate it."}), 409
    return None


def validate_discovery_applicant(payload: dict[str, Any], workflow: str) -> int:
    """Authoritatively validate the selected applicant for every discovery action.

    A missing workflow is accepted only for legacy shared-history actions.  If a
    profile is supplied, its stored workflow is the authority; an explicit
    conflicting workflow is rejected and a missing one is filled from it.
    """
    profile_id = applicant_profile_id(payload)
    if not profile_id:
        if workflow == "ece":
            if query_db("SELECT 1 FROM candidate_profiles LIMIT 1", one=True) is not None:
                raise ValueError("Select an ECE applicant profile before searching or taking ECE actions.")
        return 0
    row = query_db("SELECT id, workflow FROM candidate_profiles WHERE id = ?", [profile_id], one=True)
    if row is None:
        if workflow == "software" and query_db("SELECT 1 FROM candidate_profiles LIMIT 1", one=True) is None:
            # Compatibility for historical profileless presentation IDs. New
            # applicant-aware databases reject unknown identities below.
            return profile_id
        raise ValueError("The selected applicant profile was not found.")
    stored_workflow = text(row["workflow"]).lower() or "software"
    if stored_workflow != workflow:
        raise ValueError(f"The selected applicant is configured for {stored_workflow.upper()} jobs, not {workflow.upper()}.")
    return profile_id


def validate_discovery_action_owner(row: Any, payload: dict[str, Any] | None = None) -> int:
    """Validate an existing-job action against trusted stored discovery metadata."""
    payload = payload or {}
    profile_id = applicant_profile_id(payload)
    explicit_workflow = normalize_space(text(payload.get("workflow"))).lower()
    occupation = normalize_space(text(row["discovery_occupation"] if "discovery_occupation" in row.keys() else "")).lower()
    known_workflow = "ece" if occupation == "early childhood educator" else "software" if occupation else ""
    if known_workflow:
        if explicit_workflow and explicit_workflow != known_workflow:
            raise ValueError(f"This stored discovery is a {known_workflow.upper()} job; the requested workflow is not compatible.")
        if not profile_id:
            raise ValueError("Select the compatible applicant profile before acting on this discovery.")
        validated = validate_discovery_applicant({**payload, "workflow": known_workflow}, known_workflow)
        stored_owner = clamp_int(row["candidate_profile_id"] if "candidate_profile_id" in row.keys() else 0, 0, 10**9)
        owned = stored_owner in {0, validated} or bool(query_db(
            """SELECT 1 FROM discovery_search_memberships
               WHERE job_id = ? AND applicant_profile_id IN (0, ?) LIMIT 1""",
            [int(row["id"]), validated], one=True,
        )) or bool(query_db(
            """SELECT 1 FROM discovery_applicant_presentations
               WHERE job_id = ? AND applicant_profile_id = ? LIMIT 1""",
            [int(row["id"]), validated], one=True,
        )) or bool(query_db(
            """SELECT 1 FROM discovery_applicant_states
               WHERE job_id = ? AND applicant_profile_id = ? LIMIT 1""",
            [int(row["id"]), validated], one=True,
        ))
        if not owned:
            raise ValueError("This discovery is not owned by the selected applicant profile.")
        return validated
    # A blank occupation is retained only for genuinely old profileless rows.
    # Once candidate profiles exist, callers cannot turn an unknown legacy row
    # into an applicant-specific action by omitting ownership fields.
    if not profile_id and not explicit_workflow:
        return 0
    if query_db("SELECT 1 FROM candidate_profiles LIMIT 1", one=True) is not None:
        raise ValueError("This legacy profileless discovery cannot be assigned to a modern applicant without trusted workflow metadata.")
    if explicit_workflow and explicit_workflow != "software":
        raise ValueError("Legacy profileless discoveries support only the software compatibility workflow.")
    return profile_id


def _async_discovery_progress(result: dict[str, Any] | None = None, requested_target: int = 50) -> dict[str, Any]:
    result = result or {}
    progress = result.get("search_progress") if isinstance(result.get("search_progress"), dict) else {}
    jobs = result.get("jobs") if isinstance(result.get("jobs"), list) else []
    statuses = [text(item.get("discovery_match_status")) for item in jobs if isinstance(item, dict)]
    return {
        "requested_target": int(progress.get("requested_target") or requested_target),
        "qualifying_matches": int(progress.get("new_matching_jobs") or len(result.get("matching_jobs") or [])),
        "verified_matches": statuses.count("verified"),
        "provisional_matches": statuses.count("provisional"),
        "review_required": int(progress.get("review_required") or len(result.get("review_required_jobs") or [])),
        "raw_inspected": int(progress.get("raw_jobs_inspected") or result.get("total") or 0),
        "deduplicated": int(result.get("duplicates_in_search") or result.get("duplicates") or 0),
        "skipped": int(progress.get("skipped") or 0),
        "fetched_raw": int(progress.get("fetched_raw") or progress.get("raw_jobs_inspected") or result.get("total") or 0),
        "previously_presented": int(progress.get("previously_presented") or 0),
        "filtered_technical": int(progress.get("filtered_technical") or 0),
        "review_missing_distance": int(progress.get("review_missing_distance") or 0),
        "confirmed_excluded": int(progress.get("confirmed_excluded") or progress.get("disqualified") or 0),
        "no_new_reason": text(progress.get("target_unmet_reason")),
        "provider_states": result.get("source_diagnostics") if isinstance(result.get("source_diagnostics"), dict) else {},
        "source_counts": result.get("source_counts") if isinstance(result.get("source_counts"), dict) else {},
    }


def _async_discovery_row(search_id: str) -> dict[str, Any] | None:
    row = query_db("SELECT * FROM discovery_async_searches WHERE search_id = ?", [search_id], one=True)
    return dict(row) if row else None


def _update_async_discovery(search_id: str, **fields: Any) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = [dumps_json(value, sort_keys=True) if isinstance(value, (dict, list)) else value for value in fields.values()]
    values.extend([datetime.now().isoformat(timespec="seconds"), search_id])
    get_db().execute(f"UPDATE discovery_async_searches SET {assignments}, updated_at = ? WHERE search_id = ?", values)
    get_db().commit()


_ASYNC_DISCOVERY_ACTIVE: set[str] = set()


def _async_discovery_result_identity(job: dict[str, Any]) -> str:
    """Stable identity used for cursor updates without duplicating a vacancy."""
    source = normalize_space(text(job.get("source"))).casefold()
    source_id = normalize_space(text(job.get("source_job_id"))).casefold()
    if source_id:
        return f"id:{source}:{source_id}"
    url = normalize_space(text(job.get("application_url") or job.get("url"))).casefold().rstrip("/")
    if url:
        return f"url:{url}"
    return "row:" + "|".join(normalize_space(text(job.get(name))).casefold() for name in ("company", "title", "location"))


def _async_discovery_client_identity(job: dict[str, Any]) -> str:
    """Identity format shared with the browser's discoveryJobKey()."""
    source = normalize_space(text(job.get("source") or job.get("source_name") or "jobspy")).casefold()
    identity = normalize_space(text(job.get("source_job_id") or job.get("application_url") or job.get("url")))
    if not identity:
        identity = "|".join(normalize_space(text(job.get(name))) for name in ("company", "title", "location"))
    return f"{source}|{identity}".casefold().strip()


def _append_async_discovery_results(search_id: str, jobs: list[dict[str, Any]]) -> int:
    """Append immutable cursor events; GET exposes only each identity's latest event."""
    if not jobs:
        return 0
    row = _async_discovery_row(search_id)
    if not row or int(row.get("cancel_requested") or 0):
        return 0
    results = parse_json_array(row.get("results_json"))
    next_sequence = int(row.get("next_sequence") or 0)
    appended = 0
    for job in jobs:
        if not isinstance(job, dict):
            continue
        event = {**job, "result_sequence": next_sequence, "result_identity": _async_discovery_result_identity(job)}
        results.append(event)
        next_sequence += 1
        appended += 1
    if appended:
        _update_async_discovery(search_id, results_json=results, next_sequence=next_sequence)
    return appended


def _run_async_discovery_search(search_id: str, payload: dict[str, Any]) -> None:
    """Run the existing durable pipeline off the request thread.

    Provider/process cancellation is deliberately not overstated: the cancel
    endpoint marks the durable search cancelled, while this worker observes the
    flag at safe boundaries and never publishes late results over that state.
    """
    with _ASYNC_DISCOVERY_LOCK:
        _ASYNC_DISCOVERY_ACTIVE.add(search_id)
    started = time.perf_counter()
    try:
        with app.app_context():
            row = _async_discovery_row(search_id)
            if not row or int(row.get("cancel_requested") or 0):
                return
            _update_async_discovery(search_id, status="running", started_at=datetime.now().isoformat(timespec="seconds"), progress_json={"requested_target": int(row.get("requested_target") or 50), "qualifying_matches": 0, "verified_matches": 0, "provisional_matches": 0, "review_required": 0, "raw_inspected": 0, "deduplicated": 0, "skipped": 0, "provider_states": {}})

            enabled_sources = normalize_discovery_sources(payload.get("enabled_sources"))
            initial_provider_states = {
                source: {
                    "source": source,
                    "enabled": source in enabled_sources,
                    "state": "pending" if source in enabled_sources else "disabled",
                    "provider_status": "pending" if source in enabled_sources else "disabled",
                    "skipped_reason": "not selected in search configuration" if source not in enabled_sources else "",
                }
                for source in DISCOVERY_PROGRESS_SOURCES
            }
            _update_async_discovery(search_id, progress_json={"requested_target": int(row.get("requested_target") or 50), "qualifying_matches": 0, "verified_matches": 0, "provisional_matches": 0, "review_required": 0, "raw_inspected": 0, "deduplicated": 0, "skipped": 0, "provider_states": initial_provider_states})

            def publish_provider_update(event: dict[str, Any]) -> None:
                """Persist real provider progress without exposing unqualified rows."""
                current = _async_discovery_row(search_id)
                if not current or int(current.get("cancel_requested") or 0):
                    return
                progress = parse_json_object(current.get("progress_json"))
                states = progress.get("provider_states") if isinstance(progress.get("provider_states"), dict) else {}
                event_source = normalize_space(text(event.get("source"))).lower()
                event_diagnostics = event.get("source_diagnostics") if isinstance(event.get("source_diagnostics"), dict) else {}
                # JobSpy serial mode returns a diagnostic entry for every known
                # provider. Merge only the provider that emitted this event so
                # a disabled placeholder cannot overwrite a selected provider's
                # running or completed state.
                if event_source and isinstance(event_diagnostics.get(event_source), dict):
                    states[event_source] = event_diagnostics[event_source]
                elif event_source:
                    states[event_source] = {"source": event_source, "state": "running", "provider_status": "running", "enabled": True}
                raw_count = len(event.get("jobs")) if isinstance(event.get("jobs"), list) else 0
                prior_errors = parse_json_object(current.get("error_json"))
                event_errors = event.get("errors") if isinstance(event.get("errors"), dict) else {}
                _update_async_discovery(
                    search_id,
                    progress_json={**progress, "raw_inspected": int(progress.get("raw_inspected") or 0) + raw_count, "provider_states": states},
                    error_json={**prior_errors, **event_errors},
                )

            try:
                result = run_discovery_pipeline(payload, on_provider_update=publish_provider_update, search_execution_id=search_id)
            except TypeError as exc:
                # Existing extensions and worker tests may provide older
                # pipeline hooks that do not accept the execution identifier.
                if "search_execution_id" not in str(exc) and "on_provider_update" not in str(exc):
                    raise
                try:
                    result = run_discovery_pipeline(payload, on_provider_update=publish_provider_update)
                except TypeError as fallback_exc:
                    if "on_provider_update" not in str(fallback_exc):
                        raise
                    result = run_discovery_pipeline(payload)
            latest = _async_discovery_row(search_id)
            if latest and int(latest.get("cancel_requested") or 0):
                _update_async_discovery(search_id, status="cancelled", termination_reason="cancelled_by_user")
                return
            jobs = result.get("jobs") if isinstance(result.get("jobs"), list) else []
            # Only persisted, final, applicant-unseen rows are actionable.
            # Exclusions are emitted as tombstones so an older actionable
            # cursor event cannot resurrect a vacancy after re-evaluation.
            excluded_jobs = result.get("excluded_jobs") if isinstance(result.get("excluded_jobs"), list) else []
            _append_async_discovery_results(
                search_id,
                ([{**job, "result_stage": "qualified"} for job in jobs]
                 + [{**job, "result_stage": "excluded"} for job in excluded_jobs]),
            )
            progress = _async_discovery_progress(result, int(payload.get("new_matching_target") or payload.get("shortlist_size") or 50))
            diagnostics = result.get("diagnostics") if isinstance(result.get("diagnostics"), dict) else {}
            continuation = bool(diagnostics.get("continuation_available") or (result.get("search_progress") or {}).get("continuation_available"))
            errors = result.get("errors") if isinstance(result.get("errors"), dict) else {}
            termination = text(diagnostics.get("search_termination_reason") or (result.get("search_progress") or {}).get("termination_reason"))
            status = "paused" if continuation and progress["qualifying_matches"] < progress["requested_target"] else "completed_with_errors" if errors else "completed"
            timings = {
                "worker_seconds": round(time.perf_counter() - started, 3),
                "raw_acquisition_seconds": diagnostics.get("acquisition_seconds", 0),
                "postprocessing_seconds": diagnostics.get("postprocessing_seconds", 0),
                "persistence_seconds": diagnostics.get("persistence_seconds", 0),
            }
            _update_async_discovery(search_id, status=status, progress_json={**progress, "continuation_available": continuation, "timings": timings, "diagnostics": diagnostics}, continuation_available=continuation, termination_reason=termination, timings_json=timings, error_json=errors)
    except Exception as exc:
        with app.app_context():
            _update_async_discovery(search_id, status="failed", termination_reason="worker_failure", error_json={"worker": str(exc)})
    finally:
        with _ASYNC_DISCOVERY_LOCK:
            _ASYNC_DISCOVERY_ACTIVE.discard(search_id)


def enqueue_async_discovery_search(payload: dict[str, Any]) -> dict[str, Any]:
    search = discovery_search_config(payload)
    validate_discovery_applicant(payload, discovery_workflow(payload, search))
    search_id = uuid.uuid4().hex
    target = clamp_int_default(payload.get("new_matching_target", payload.get("shortlist_size")), 50, 1, 500)
    db = get_db()
    db.execute(
        """INSERT INTO discovery_async_searches
           (search_id, applicant_profile_id, search_json, requested_target, status, progress_json)
           VALUES (?, ?, ?, ?, 'queued', ?)""",
        [search_id, applicant_profile_id(payload), dumps_json(payload, sort_keys=True), target, dumps_json(_async_discovery_progress(requested_target=target), sort_keys=True)],
    )
    db.commit()
    _ASYNC_DISCOVERY_EXECUTOR.submit(_run_async_discovery_search, search_id, payload)
    return {"search_id": search_id, "status": "queued"}


def applicant_discovery_state(job_id: int, profile_id: int) -> str:
    if not job_id or not profile_id:
        return ""
    row = query_db(
        "SELECT state FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?",
        [job_id, profile_id], one=True,
    )
    return text(row["state"]) if row else ""


def apply_applicant_lifecycle_to_job(item: dict[str, Any], profile_id: int) -> dict[str, Any]:
    """Overlay selected-applicant state without mutating the shared job row."""
    if not profile_id or not item:
        return item
    row = query_db(
        "SELECT state, date_applied FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?",
        [int(item.get("id") or 0), profile_id], one=True,
    )
    if not row:
        workplace = query_db("SELECT workplace_address, workplace_postal_code, evidence_source, confidence FROM discovery_applicant_workplaces WHERE job_id = ? AND applicant_profile_id = ?", [int(item.get("id") or 0), profile_id], one=True)
        if workplace:
            item["workplace_address"] = text(workplace["workplace_address"])
            item["workplace_postal_code"] = text(workplace["workplace_postal_code"])
            item["workplace_evidence_source"] = text(workplace["evidence_source"])
            item["workplace_precision"] = "owner-confirmed"
            item["workplace_confidence"] = 100
        return item
    state = text(row["state"])
    labels = {"applied": "Applied", "saved": "Saved", "skipped": "Skipped", "ignored": "Skipped", "reviewed": "Needs Review"}
    item["applicant_profile_id"] = profile_id
    item["applicant_discovery_state"] = state
    item["applicant_lifecycle_state"] = state
    item["applicant_status"] = labels.get(state, state)
    if state == "applied":
        item["status"] = "Applied"
        item["date_applied"] = text(row["date_applied"]) or text(item.get("date_applied"))
    workplace = query_db("SELECT workplace_address, workplace_postal_code, evidence_source FROM discovery_applicant_workplaces WHERE job_id = ? AND applicant_profile_id = ?", [int(item.get("id") or 0), profile_id], one=True)
    if workplace:
        item["workplace_address"] = text(workplace["workplace_address"])
        item["workplace_postal_code"] = text(workplace["workplace_postal_code"])
        item["workplace_evidence_source"] = text(workplace["evidence_source"])
        item["workplace_precision"] = "owner-confirmed"
        item["workplace_confidence"] = 100
    return item


def set_applicant_discovery_state(job_id: int, profile_id: int, state: str, applied_date: str = "") -> None:
    if not job_id or not profile_id:
        return
    get_db().execute(
        """INSERT INTO discovery_applicant_states (job_id, applicant_profile_id, state, date_applied, decision_revision)
           VALUES (?, ?, ?, ?, 1)
           ON CONFLICT(job_id, applicant_profile_id) DO UPDATE SET
             state = excluded.state, date_applied = excluded.date_applied,
             decision_revision = discovery_applicant_states.decision_revision + 1,
             updated_at = CURRENT_TIMESTAMP""",
        [job_id, profile_id, state, applied_date],
    )


def normalize_saved_search_payload(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    existing = existing or {}
    name = normalize_space(text(payload.get("name", existing.get("name"))))
    keywords = normalize_space(text(payload.get("keywords", existing.get("keywords"))))
    if not name or not keywords:
        raise ValueError("A saved search name and job keywords are required")
    date_window = normalize_choice(payload.get("date_window", existing.get("date_window")), set(DISCOVERY_DATE_WINDOWS)) or "14d"
    search_depth = normalize_choice(payload.get("search_depth", existing.get("search_depth")), set(DISCOVERY_SEARCH_DEPTHS)) or "standard"
    per_source_cap = clamp_int_default(payload.get("per_source_cap", existing.get("per_source_cap")), 100, 1, 1000)
    new_matching_target = clamp_int_default(payload.get("new_matching_target", existing.get("new_matching_target")), 50, 1, 500)
    total_cap = clamp_int_default(payload.get("total_cap", existing.get("total_cap")), max(200, new_matching_target * 4), 1, 5000)
    remote_preference = normalize_choice(payload.get("remote_preference", existing.get("remote_preference")), {"", "remote", "hybrid", "on-site"})
    interval_minutes = clamp_int_default(payload.get("interval_minutes", existing.get("interval_minutes")), 360, 15, 10080)
    minimum_salary = clamp_int_default(payload.get("minimum_salary", existing.get("minimum_salary")), 0, 0, 1000000)
    distance = clamp_int_default(payload.get("distance", existing.get("distance")), 50, 0, 1000)
    search_mode = normalize_choice(payload.get("search_mode", existing.get("search_mode")), {"title", "explore", "shortlist"}) or "title"
    title_match_mode = normalize_choice(payload.get("title_match_mode", existing.get("title_match_mode")), {"strict", "related"}) or "related"
    include_internships = 1 if as_bool(payload.get("include_internships", existing.get("include_internships", False))) else 0
    existing_sources = existing.get("enabled_sources")
    if not isinstance(existing_sources, list):
        try:
            existing_sources = json.loads(existing.get("enabled_sources_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            existing_sources = []
    enabled_sources = normalize_discovery_sources(payload.get("enabled_sources", existing_sources))
    validate_discovery_budget(total_cap, enabled_sources)
    auto_prepare_enabled = 1 if as_bool(payload.get("auto_prepare_enabled", existing.get("auto_prepare_enabled", False))) else 0
    auto_prepare_min_priority = clamp_int_default(payload.get("auto_prepare_min_priority", existing.get("auto_prepare_min_priority")), 75, 0, 100)
    auto_prepare_require_canadian = 1 if as_bool(payload.get("auto_prepare_require_canadian", existing.get("auto_prepare_require_canadian", True))) else 0
    auto_prepare_candidate_profile_id = clamp_int_default(payload.get("auto_prepare_candidate_profile_id", existing.get("auto_prepare_candidate_profile_id")), 0, 0, 10**9)
    auto_prepare_resume_id = clamp_int_default(payload.get("auto_prepare_resume_id", existing.get("auto_prepare_resume_id")), 0, 0, 10**9)
    auto_prepare_cover_letter_template_id = clamp_int_default(payload.get("auto_prepare_cover_letter_template_id", existing.get("auto_prepare_cover_letter_template_id")), 0, 0, 10**9)
    return {
        "name": name,
        "keywords": keywords,
        "location": normalize_space(text(payload.get("location", existing.get("location")))),
        "remote_preference": remote_preference,
        "seniority": normalize_space(text(payload.get("seniority", existing.get("seniority")))),
        "minimum_salary": minimum_salary,
        "enabled_sources": enabled_sources,
        "date_window": date_window,
        "search_depth": search_depth,
        "distance": distance,
        "per_source_cap": per_source_cap,
        "new_matching_target": new_matching_target,
        "total_cap": total_cap,
        "search_mode": search_mode,
        "title_match_mode": title_match_mode,
        "include_internships": include_internships,
        # SWE defaults to breadth; ECE keeps its existing title-only policy.
        "match_policy": normalize_choice(payload.get("match_policy"), {"apply_broadly", "strict_matching"})
        or ("apply_broadly" if search_mode == "shortlist" and occupation_for_keywords(text(payload.get("keywords"))) == "software developer" else "strict_matching"),
        "interval_minutes": interval_minutes,
        "enabled": 1 if as_bool(payload.get("enabled", existing.get("enabled", False))) else 0,
        "auto_prepare_enabled": auto_prepare_enabled,
        "auto_prepare_min_priority": auto_prepare_min_priority,
        "auto_prepare_require_canadian": auto_prepare_require_canadian,
        "auto_prepare_candidate_profile_id": auto_prepare_candidate_profile_id,
        "auto_prepare_resume_id": auto_prepare_resume_id,
        "auto_prepare_cover_letter_template_id": auto_prepare_cover_letter_template_id,
    }


def saved_search_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    provider_evidence = parse_json_object(data.get("provider_raw_json"))
    hiring_organization = provider_evidence.get("hiringOrganization") if isinstance(provider_evidence.get("hiringOrganization"), dict) else {}
    data["provider_evidence_employer"] = (
        text(data.get("provider_company"))
        or text(provider_evidence.get("employer"))
        or text(provider_evidence.get("company"))
        or text(hiring_organization.get("name"))
    )
    data["enabled"] = bool(data.get("enabled"))
    try:
        sources = json.loads(data.get("enabled_sources_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        sources = []
    data["enabled_sources"] = normalize_discovery_sources(sources)
    data.pop("enabled_sources_json", None)
    return data


def saved_search_to_discovery_payload(search: dict[str, Any]) -> dict[str, Any]:
    selected_profile = search.get("auto_prepare_candidate_profile_id") or ""
    return {
        **search,
        # A title search may retain an applicant for saved-job ownership and
        # later preparation without turning that applicant's résumé into
        # qualification evidence.
        "candidate_profile_id": selected_profile if search.get("search_mode") == "shortlist" else "",
        "applicant_profile_id": selected_profile,
        "enabled_sources": search.get("enabled_sources") or ["indeed", "glassdoor", "employer_direct"],
        "include_internships": bool(search.get("include_internships")),
        "search_depth": search.get("search_depth") or "standard",
        "total_cap": int(search.get("total_cap") or 200),
        "new_matching_target": int(search.get("new_matching_target") or 50),
        "per_source_cap": int(search.get("per_source_cap") or 100),
    }


def resolve_discovery_evidence_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve the résumé used for discovery scoring, without mixing profiles."""
    if normalize_space(text(payload.get("workflow"))).lower() == "ece":
        return {}
    search_mode = normalize_choice(payload.get("search_mode"), {"title", "explore", "shortlist"}) or "title"
    # The discovery UI uses applicant_profile_id for the selected workflow.
    # Treat it as evidence ownership for shortlist searches too; otherwise the
    # selected résumé is silently omitted from qualification matching.
    profile_id = (
        payload.get("candidate_profile_id")
        or payload.get("auto_prepare_candidate_profile_id")
        or (payload.get("applicant_profile_id") if search_mode == "shortlist" else None)
    )
    if search_mode == "title" and profile_id in (None, "", 0):
        # Title Search is useful before a résumé exists.  An active SWE résumé
        # must not silently become evidence for an unrelated occupation such as
        # ECE; qualification remains an optional, explicitly selected layer.
        return {}
    if profile_id not in (None, "", 0):
        selected = resolve_tailoring_resume_profile({"candidate_profile_id": profile_id, "resume_id": payload.get("resume_id") or payload.get("auto_prepare_resume_id")})
        profile = selected["profile"]
        profile["_candidate_profile_name"] = text(selected["profile_row"].get("name")) or "Selected candidate profile"
        return profile
    profile = load_profile()
    profile["_candidate_profile_name"] = "Active Profile"
    return profile


def discovery_remote_eligibility(job: dict[str, Any]) -> tuple[str, str]:
    arrangement = normalize_space(text(job.get("remote_type"))).lower()
    location = normalize_space(text(job.get("location"))).lower()
    description = normalize_space(text(job.get("job_description"))).lower()
    content = " ".join([arrangement, location, description])
    restricted = bool(re.search(
        r"(?:canada|canadian)\s+(?:is\s+)?(?:excluded|not\s+eligible|not\s+allowed)|"
        r"(?:us|u\.s\.|united states)\s+only|must\s+be\s+authorized\s+in\s+(?:the\s+)?(?:us|u\.s\.|united states)",
        content,
    ))
    location_tokens = set(re.findall(r"[a-z]+", location))
    canadian_province_phrases = {
        "ontario", "quebec", "alberta", "manitoba", "saskatchewan", "nova scotia", "new brunswick",
        "newfoundland", "newfoundland and labrador", "british columbia", "yukon", "northwest territories", "nunavut",
    }
    canadian_codes = {"on", "qc", "ab", "mb", "sk", "ns", "nb", "nl", "pe", "yt", "nt", "nu"}
    location_confirms_canada = "canada" in location_tokens or any(phrase in location for phrase in canadian_province_phrases) or bool(location_tokens & canadian_codes)
    explicit_canadian_eligibility = bool(re.search(
        r"(?:remote|work|role|position|employees?|candidates?).{0,45}(?:in|from|within|across|eligible\s+in)\s+(?:the\s+)?canada|"
        r"canadian\s+(?:eligible|candidates?|residents?)|eligible\s+to\s+work\s+in\s+canada|"
        r"\bremotely?\s+from\s+anywhere\s+in\s+(?:the\s+)?(?:us|u\.s\.|united states)\s+or\s+canada\b",
        description,
    ))
    if restricted:
        return "restricted", "Posting indicates eligibility is restricted outside Canada."
    if location_confirms_canada or explicit_canadian_eligibility:
        return "canadian_eligible", "Remote posting explicitly mentions Canadian eligibility or a Canadian location."
    if "remote" in arrangement:
        return "unknown", "Remote arrangement is known, but country eligibility is not stated."
    return "unknown", "Canadian eligibility is not confirmed by the posting."


def discovery_ontario_eligibility(job: dict[str, Any]) -> tuple[str, str]:
    """Keep Ontario-specific evidence separate from country-level eligibility."""
    location = normalize_space(text(job.get("location"))).lower()
    description = normalize_space(text(job.get("job_description"))).lower()
    if re.search(r"(?:except|excluding|outside|not available in|not eligible in|excluding applicants in)\s+(?:the\s+)?ontario\b", description):
        return "confirmed_ineligible", "Posting explicitly excludes Ontario."
    if re.search(r"\bremote\s+(?:in\s+)?(?:the\s+)?ontario\b", description) or re.search(r"(?:work|role|position|candidates?|employees?)\s+(?:in|from|within|across|available to)\s+(?:the\s+)?ontario\b", description) or re.search(r"\b(?:toronto|ottawa|hamilton|waterloo|gta),?\s+on(?:tario)?\b", location):
        return "confirmed_eligible", "Posting names Ontario or an Ontario city."
    return "unknown", "The posting confirms Canada, but not Ontario-specific eligibility."


def merge_source_links(*, existing: sqlite3.Row | dict[str, Any] | None, incoming: dict[str, Any]) -> list[str]:
    """Keep every verified provider/application URL for one vacancy."""
    links: set[str] = set()
    existing_data = dict(existing) if existing is not None else {}
    for item in parse_json_values(existing_data.get("source_links_json")):
        value = text(item.get("url")) if isinstance(item, dict) else text(item)
        if value.startswith("http"):
            links.add(value)
    for item in (existing_data.get("url"), existing_data.get("application_url"), incoming.get("url"), incoming.get("application_url")):
        value = text(item)
        if value.startswith("http"):
            links.add(value)
    for item in parse_json_values(incoming.get("source_links_json")):
        value = text(item.get("url")) if isinstance(item, dict) else text(item)
        if value.startswith("http"):
            links.add(value)
    return sorted(links, key=str.casefold)


def persist_discovery_jobs(jobs: list[dict[str, Any]], search_id: int | None, run_id: int | None) -> dict[str, Any]:
    now = datetime.now().isoformat(timespec="seconds")
    counts: dict[str, Any] = {
        "new": 0, "duplicate": 0, "new_job_ids": [],
        "new_source_attachments": 0, "previously_acquired": 0,
        "source_attachment_job_ids": [], "reclassified": 0,
        "reclassified_job_ids": [],
    }
    db = get_db()
    for job in jobs:
        canonical_match = False
        match = find_existing_job_match(job)
        if match is None:
            # Integrate a newly fetched provider row into an already-known
            # strong canonical vacancy.  Search memberships are subsequently
            # written against this durable ID, so rediscovery cannot create a
            # second Fast Apply opportunity.
            match = find_canonical_identity_match(job)
            canonical_match = match is not None
        if match is not None:
            counts["duplicate"] += 1
            previous_category = text(match["discovery_result_category"])
            incoming_category = text(job.get("discovery_result_category"))
            if previous_category and incoming_category and previous_category != incoming_category:
                counts["reclassified"] += 1
                counts["reclassified_job_ids"].append(int(match["id"]))
            if canonical_match:
                job["_acquisition_outcome"] = "new_source_attachment"
                counts["new_source_attachments"] += 1
                counts["source_attachment_job_ids"].append(int(match["id"]))
            else:
                job["_acquisition_outcome"] = "previously_acquired"
                counts["previously_acquired"] += 1
            # Refresh shared, source-owned facts on repeat sightings.  Scores,
            # qualification evidence, categories and profile ids are derived
            # from the selected applicant and must never be overwritten by a
            # second applicant seeing the same vacancy.
            assessment_columns = {
                "overall_score", "score_breakdown", "distance_km", "distance_confidence",
                "distance_radius_status", "distance_origin_label", "distance_origin_precision",
                "distance_origin_status", "distance_type", "commute_status", "commute_source",
                "remote_eligibility", "remote_eligibility_explanation", "remote_search_eligible",
                "posting_availability", "description_source",
                "description_fetched_at", "last_verified_at", "workplace_address", "workplace_postal_code",
                "workplace_evidence", "workplace_evidence_source", "workplace_precision", "workplace_confidence",
                "workplace_alternatives_json", "remote_classification_conflict", "warnings",
                "discovery_result_category", "discovery_result_reason", "recommendation_eligible",
                "discovery_match_status", "discovery_match_explanation", "discovery_employment_status",
                "discovery_employment_evidence",
                "qualification_fit_seniority", "experience_requirements", "technical_compatibility",
                "qualification_fit_label", "qualification_fit_score", "qualification_fit_reasons",
                "application_priority_reasons",
                "source_links_json",
            }
            incoming_profile_id = clamp_int(job.get("candidate_profile_id"), 0, 1_000_000_000)
            existing_profile_id = clamp_int(match["candidate_profile_id"], 0, 1_000_000_000)
            protected_cross_applicant = bool(
                incoming_profile_id and existing_profile_id and incoming_profile_id != existing_profile_id
            )
            if canonical_match or protected_cross_applicant:
                # These values are applicant/search assessments, not shared
                # vacancy facts. Keep the canonical applicant decisions and
                # historical classification intact when a canonical or
                # cross-applicant rediscovery sees the vacancy.
                assessment_columns -= {
                    "overall_score", "score_breakdown", "distance_km", "distance_confidence",
                    "distance_radius_status", "distance_origin_label", "distance_origin_precision",
                    "distance_origin_status", "distance_type", "commute_status", "commute_source",
                    "remote_eligibility", "remote_eligibility_explanation", "remote_search_eligible",
                    "discovery_result_category", "discovery_result_reason", "recommendation_eligible",
                    "discovery_match_status", "discovery_match_explanation", "workplace_address",
                    "workplace_postal_code", "workplace_evidence", "workplace_evidence_source",
                    "workplace_precision", "workplace_confidence", "workplace_alternatives_json",
                    "qualification_fit_seniority", "experience_requirements", "technical_compatibility",
                    "qualification_fit_label", "qualification_fit_score", "qualification_fit_reasons",
                    "application_priority_reasons",
                }
            if canonical_match or protected_cross_applicant:
                # Employment status/evidence is also applicant-scoped: a
                # second workflow must not replace the first workflow's
                # durable classification on a shared job row.
                assessment_columns -= {"discovery_employment_status", "discovery_employment_evidence"}
            updates = {column: job.get(column, "") for column in assessment_columns if column in JOB_COLUMNS}
            if "source_links_json" in JOB_COLUMNS:
                links = merge_source_links(existing=match, incoming=job)
                updates["source_links_json"] = dumps_json(links)
            for column, value in updates.items():
                if isinstance(value, (dict, list, tuple)):
                    updates[column] = dumps_json(value, sort_keys=True)
            if updates:
                assignments = ", ".join(f"{column} = ?" for column in updates)
                db.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", [*updates.values(), int(match["id"])])
            db.execute(
                """UPDATE jobs SET discovery_last_seen_at = ?, discovery_seen_count = discovery_seen_count + 1,
                   discovery_last_search_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                [now, int(search_id or 0), int(match["id"])],
            )
            sync_job_source_aliases(db, int(match["id"]), {
                **dict(match),
                **job,
                "source_links_json": updates.get("source_links_json", dict(match).get("source_links_json", "[]")),
            })
            # Every returned discovery object needs the durable identity that
            # actions use, including a cross-source duplicate discovered in a
            # later run.
            job["id"] = int(match["id"])
            job["saved_job_id"] = int(match["id"])
            job["saved_job_status"] = text(match["status"])
            job["discovery_state"] = text(match["discovery_state"])
            continue
        clean = {column: job.get(column, "") for column in JOB_COLUMNS}
        job["_acquisition_outcome"] = "new"
        # Discovery is not an explicit user save.  Keep the user-facing
        # Saved state reserved for manual saves while preserving all legacy
        # records through the migration runner.
        clean["status"] = "Discovered"
        clean["date_added"] = clean.get("date_added") or date.today().isoformat()
        clean["discovery_first_seen_at"] = now
        clean["discovery_last_seen_at"] = now
        clean["discovery_seen_count"] = 1
        clean["discovery_state"] = "new"
        clean["discovery_last_search_id"] = int(search_id or 0)
        for column, value in list(clean.items()):
            if isinstance(value, (dict, list, tuple)):
                clean[column] = dumps_json(value, sort_keys=True)
        cursor = db.execute(
            f"INSERT INTO jobs ({', '.join(JOB_COLUMNS.keys())}) VALUES ({', '.join(['?'] * len(JOB_COLUMNS))})",
            tuple(clean[column] for column in JOB_COLUMNS),
        )
        job_id = int(cursor.lastrowid)
        job["id"] = job_id
        job["saved_job_id"] = job_id
        job["saved_job_status"] = "Discovered"
        job["discovery_state"] = "new"
        sync_job_source_aliases(db, job_id, clean)
        counts["new"] += 1
        counts["new_job_ids"].append(job_id)
    db.commit()
    return counts


def persist_discovery_search_memberships(
    search_execution_id: str | None, jobs: list[dict[str, Any]], applicant_profile_id: int,
    effective_criteria: dict[str, Any] | None = None,
) -> None:
    """Record immutable per-search classification without changing job history."""
    execution_id = text(search_execution_id)
    if not execution_id:
        return
    db = get_db()
    for job in jobs:
        job_id = clamp_int(job.get("id"), 0, 10**12)
        if not job_id:
            continue
        category = text(job.get("discovery_result_category")) or "unclassified"
        reason = text(job.get("discovery_result_reason"))
        evidence = {
            "rule": discovery_exclusion_reason_bucket(job) if category == "excluded" else discovery_reason_bucket(job),
            "reason": reason,
            "source": text(job.get("source")),
            "source_job_id": text(job.get("source_job_id")),
            "url": text(job.get("url")),
            "application_url": text(job.get("application_url")),
            "required_experience": job.get("experience_requirements") or job.get("qualification_fit_seniority") or {},
            "qualification_evidence_source": text(job.get("qualification_evidence_source")),
            "qualification_evidence_confidence": text(job.get("qualification_evidence_confidence")),
            "source_excerpt": normalize_space(text(job.get("qualification_evidence_excerpt") or job.get("workplace_evidence") or job.get("salary_evidence_text") or job.get("job_description")))[:600],
        }
        criteria = {
            "keywords": text(job.get("discovery_search_keywords")),
            "location": text(job.get("discovery_search_location")),
            "occupation": text(job.get("discovery_occupation")),
            "match_policy": text(job.get("discovery_match_policy")),
            "seniority": text(job.get("discovery_seniority")),
            "maximum_required_years": job.get("discovery_maximum_required_years"),
            "location_scope": text(job.get("discovery_location_scope")),
            "distance": job.get("discovery_distance"),
            "geographic_match_mode": text(job.get("discovery_geographic_match_mode")),
            "remote_preference": text(job.get("discovery_remote_preference")),
            "include_internships": bool(job.get("discovery_include_internships")),
            "search_mode": text(job.get("discovery_search_mode")),
            "workflow": "ece" if text(job.get("discovery_occupation")).lower() == "early childhood educator" else "software",
            "applicant_profile_id": int(applicant_profile_id or 0),
            "distance_origin_input": text(job.get("discovery_distance_origin_input")),
            "resolved_origin": text(job.get("discovery_resolved_origin")),
            "employment_status": text(job.get("discovery_employment_status")),
            "employment_evidence": text(job.get("discovery_employment_evidence")),
        }
        # Search configuration is authoritative at the boundary.  Provider
        # rows do not reliably echo origin/workflow fields, so retain the
        # exact effective criteria alongside per-job evidence.
        if isinstance(effective_criteria, dict):
            for key in ("workflow", "policy_version", "location", "discovery_location", "distance_origin_input", "original_origin", "resolved_origin", "origin_coordinates", "origin_precision", "origin_provenance", "distance", "geographic_match_mode", "remote_preference", "search_mode", "match_policy", "seniority", "maximum_required_years", "include_internships", "enabled_sources", "qualification_evidence_profile_id", "qualification_evidence_profile_name"):
                if key in effective_criteria and effective_criteria[key] not in (None, ""):
                    criteria[key] = effective_criteria[key]
        db.execute(
            """INSERT INTO discovery_search_memberships
               (search_execution_id, job_id, applicant_profile_id, category, reason, evidence_json, criteria_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(search_execution_id, job_id) DO NOTHING""",
            [execution_id, job_id, int(applicant_profile_id or 0), category, reason, dumps_json(evidence), dumps_json(criteria)],
        )
    db.commit()


def hydrate_discovery_identity(job: dict[str, Any]) -> dict[str, Any]:
    """Attach the durable job identity and hide states to a live result."""
    existing = find_existing_job_match(job)
    if existing is None:
        return job
    job["id"] = int(existing["id"])
    job["saved_job_id"] = int(existing["id"])
    job["saved_job_status"] = text(existing["status"])
    job["discovery_state"] = text(existing["discovery_state"])
    job["date_applied"] = text(existing["date_applied"])
    job["already_saved"] = True
    job["processed_discovery"] = (
        text(existing["status"]) in {"Applied", "shortlisted"}
        or text(existing["discovery_state"]) in {"ignored", "saved", "applied"}
    )
    return job


def applicant_presented_discovery_job(job_id: int, profile_id: int) -> bool:
    if not job_id or not profile_id:
        return False
    return query_db(
        "SELECT 1 FROM discovery_applicant_presentations WHERE job_id = ? AND applicant_profile_id = ?",
        [job_id, profile_id], one=True,
    ) is not None


def mark_discovery_jobs_presented(job_ids: list[int], profile_id: int) -> None:
    """Record only jobs actually returned in New Opportunities for one applicant."""
    if not profile_id:
        return
    unique_ids = sorted({int(job_id) for job_id in job_ids if int(job_id or 0) > 0})
    if not unique_ids:
        return
    db = get_db()
    db.executemany(
        """INSERT INTO discovery_applicant_presentations (job_id, applicant_profile_id)
           VALUES (?, ?)
           ON CONFLICT(job_id, applicant_profile_id) DO NOTHING""",
        [(job_id, profile_id) for job_id in unique_ids],
    )
    db.commit()


def create_discovery_run(search_id: int | None, trigger: str) -> int:
    cursor = get_db().execute("INSERT INTO discovery_run_history (search_id, trigger) VALUES (?, ?)", [search_id, trigger])
    get_db().commit()
    return int(cursor.lastrowid)


def finish_discovery_run(run_id: int, *, status: str, fetched: int, new_count: int, duplicate_count: int, errors: int, outcomes: dict[str, Any], error: str = "") -> None:
    get_db().execute(
        """UPDATE discovery_run_history SET ended_at = CURRENT_TIMESTAMP, status = ?, fetched_count = ?,
           new_count = ?, duplicate_count = ?, error_count = ?, source_outcomes_json = ?, error = ? WHERE id = ?""",
        [status, fetched, new_count, duplicate_count, errors, dumps_json(outcomes, sort_keys=True), error, run_id],
    )
    get_db().commit()


DISCOVERY_LEASE_MINUTES = 10
DISCOVERY_LEASE_RENEW_SECONDS = 30


def acquire_discovery_search_lease(search_id: int, owner: str) -> bool:
    now = datetime.now()
    expires = now + timedelta(minutes=DISCOVERY_LEASE_MINUTES)
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT owner, expires_at FROM discovery_search_leases WHERE search_id = ?", [search_id]).fetchone()
    if row and row["owner"] != owner and row["expires_at"] > now.isoformat(timespec="seconds"):
        db.rollback()
        return False
    db.execute(
        """INSERT INTO discovery_search_leases (search_id, owner, acquired_at, expires_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(search_id) DO UPDATE SET owner = excluded.owner, acquired_at = excluded.acquired_at, expires_at = excluded.expires_at""",
        [search_id, owner, now.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")],
    )
    db.commit()
    return True


def release_discovery_search_lease(search_id: int, owner: str) -> None:
    get_db().execute("DELETE FROM discovery_search_leases WHERE search_id = ? AND owner = ?", [search_id, owner])
    get_db().commit()


def start_discovery_search_lease_heartbeat(search_id: int, owner: str) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(DISCOVERY_LEASE_RENEW_SECONDS):
            connection = sqlite3.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            try:
                expires = datetime.now() + timedelta(minutes=DISCOVERY_LEASE_MINUTES)
                connection.execute(
                    "UPDATE discovery_search_leases SET expires_at = ? WHERE search_id = ? AND owner = ?",
                    [expires.isoformat(timespec="seconds"), search_id, owner],
                )
                connection.commit()
            finally:
                connection.close()

    thread = threading.Thread(target=renew, name=f"discovery-lease-{search_id}", daemon=True)
    thread.start()
    return stop, thread


def run_discovery_pipeline(
    payload: dict[str, Any], *, search_id: int | None = None, run_id: int | None = None,
    on_provider_update: Callable[[dict[str, Any]], None] | None = None,
    search_execution_id: str | None = None,
) -> dict[str, Any]:
    """Run the existing JobSpy, enrichment, scoring and dedupe pipeline.

    This is deliberately independent of Flask request handling so the worker can
    invoke the same path while the browser is closed.
    """
    keywords = text(payload.get("keywords"))
    if not keywords:
        raise ValueError("Keywords are required")
    search = discovery_search_config(payload)
    search.update({
        "auto_prepare_enabled": payload.get("auto_prepare_enabled", False),
        "auto_prepare_min_priority": payload.get("auto_prepare_min_priority", 75),
        "auto_prepare_require_canadian": payload.get("auto_prepare_require_canadian", True),
        "auto_prepare_candidate_profile_id": payload.get("auto_prepare_candidate_profile_id", 0),
        "auto_prepare_resume_id": payload.get("auto_prepare_resume_id", 0),
        "auto_prepare_cover_letter_template_id": payload.get("auto_prepare_cover_letter_template_id", 0),
    })
    pipeline_search_key = discovery_search_signature(payload)
    prior_pipeline_run = load_discovery_search_run(pipeline_search_key) if as_bool(payload.get("continue_search")) else {}
    prior_pipeline_metadata = prior_pipeline_run.get("metadata") if isinstance(prior_pipeline_run.get("metadata"), dict) else {}
    search["completed_query_batches"] = prior_pipeline_metadata.get("completed_query_batches", []) if prior_pipeline_run else []
    search["progressive_acquisition"] = True
    profile = load_profile()
    evidence_profile = resolve_discovery_evidence_profile(payload)
    provider = get_geocoding_provider()
    origin = profile_home_location(profile)
    location_context = resolve_discovery_location_context(search["location"], profile, provider, use_cache=True, distance_origin_input=search.get("distance_origin_input", ""))
    search.update({
        "original_location": location_context["original_input"],
        "normalized_location": location_context["normalized_input"],
        "distance_origin": location_context["distance_origin"],
        "discovery_location": location_context["discovery_location"],
        "location_resolution_method": location_context["resolution_method"],
        "location_geocode": location_context["lookup"],
    })
    origin = resolve_search_distance_origin(location_context, origin)
    search["keywords"] = keywords
    fetched = fetch_discovery_jobs_for_search(search, country_indeed="Canada", on_provider_update=on_provider_update)
    seen_jobs: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    duplicates_in_search = 0
    already_saved_matches = 0
    filtered = 0
    early_filter_reasons: dict[str, int] = {}
    automatic_workplace_stats = {"considered": 0, "requested": 0, "succeeded": 0, "precise": 0, "city_only": 0, "failed": 0}
    for raw_job in fetched.get("jobs", []):
        clean = normalize_job_payload(jobspy_result_to_job_payload(raw_job))
        clean["candidate_profile_id"] = clamp_int(payload.get("applicant_profile_id") or payload.get("candidate_profile_id"), 0, 10**9)
        clean["benefits"] = parse_json_array(clean.get("benefits_json"))
        clean["discovery_occupation"] = search["occupation"]
        clean["discovery_search_keywords"] = keywords
        clean["discovery_search_location"] = search.get("location") or search.get("discovery_location")
        clean["discovery_profile_independent"] = int(search["profile_independent"])
        clean["discovery_search_mode"] = search["search_mode"]
        clean["discovery_match_policy"] = search["match_policy"]
        clean["discovery_distance_origin_input"] = search.get("distance_origin_input", "")
        clean["discovery_resolved_origin"] = search.get("distance_origin", "")
        clean["discovery_geographic_match_mode"] = search.get("geographic_match_mode", "provisional")
        clean["discovery_distance"] = search.get("distance", 0)
        clean["discovery_maximum_required_years"] = search.get("maximum_required_years")
        clean["discovery_seniority"] = search.get("seniority")
        clean["title_match_mode"] = search["title_match_mode"]
        clean["discovery_include_internships"] = bool(search.get("include_internships"))
        clean["source_job_id"] = text(raw_job.get("source_job_id"))
        remaining_workplace_budget = max(0, MAX_AUTOMATIC_INDEED_WORKPLACE_FETCHES - automatic_workplace_stats["considered"])
        if remaining_workplace_budget:
            enrichment = _automatically_enrich_indeed_jobs([clean], limit=remaining_workplace_budget)
            for key, value in enrichment.items():
                automatic_workplace_stats[key] += int(value or 0)
        if search["search_mode"] == "title":
            clean["occupation_match_type"], clean["title_match_score"] = classify_title_match(
                text(clean.get("title")), keywords, search["title_match_mode"]
            )
        else:
            clean["occupation_match_type"] = "adjacent_opportunity"
            clean["title_match_score"] = 50
        clean, _ = geocode_discovery_job(clean, profile, origin, provider, use_cache=True)
        clean["remote_eligibility"], clean["remote_eligibility_explanation"] = discovery_remote_eligibility(clean)
        clean = enrich_discovery_job(clean, profile, {"remote_rule": "remote_after_local", "distance_origin": origin}, evidence_profile=evidence_profile)
        clean = apply_discovery_search_constraints(clean, search["remote_preference"], search["discovery_location"], search["distance"], search["geographic_match_mode"])
        clean["discovery_remote_preference"] = search["remote_preference"]
        clean["discovery_location_scope"] = search["discovery_location"]
        clean["remote_search_eligible"] = "true" if clean.get("remote_search_eligible") is True else "false" if clean.get("remote_search_eligible") is False else "unknown"
        clean["discovery_result_category"], clean["discovery_result_reason"] = discovery_result_category(clean, search["remote_preference"])
        clean["recommendation_eligible"] = clean["discovery_result_category"] == "actionable"
        clean["posted_date"] = text(raw_job.get("posted_date"))
        clean["description_available"] = bool(clean.get("job_description"))
        clean["description_source"] = "jobspy" if clean.get("job_description") else "missing"
        clean["description_fetched_at"] = datetime.now().isoformat(timespec="seconds") if clean.get("job_description") else ""
        clean["posting_availability"] = text(clean.get("posting_availability")) or "unverified"
        clean["score_breakdown"] = parse_json_object(clean.get("score_breakdown"))
        clean["warnings"] = discovery_warning_reasons(clean, keywords, search["location"])
        minimum_salary = clamp_int_default(payload.get("minimum_salary"), 0, 0, 1000000)
        salary_source = text(clean.get("salary_source")).lower()
        reliable_salary = salary_source in {"structured", "jobspy_text", "description"} and int(clean.get("salary_listed") or 0) == 1
        clean["discovery_salary_filter_status"] = "not_configured" if not minimum_salary else ("known" if reliable_salary else "unknown")
        if minimum_salary and not reliable_salary:
            clean["warnings"].append("Compensation is missing or estimated; retained for review.")
        if minimum_salary and reliable_salary and int(normalize_salary_snapshot(clean).get("salary_annual_max") or 0) < minimum_salary:
            clean["filtered_reason"] = f"Known salary is below the saved-search minimum of ${minimum_salary:,}."
            filtered += 1
            early_filter_reasons["known_salary_below_minimum"] = early_filter_reasons.get("known_salary_below_minimum", 0) + 1
            continue
        # Do not compare free-text experience such as "2–3 years" against
        # enum preferences like "entry_level,junior".  The authoritative
        # evidence-aware target assessment below handles explicit seniority,
        # maximum required years, and unknown/provisional evidence together.
        if any(dedupe_match(clean, seen) for seen in seen_jobs):
            duplicates_in_search += 1
            continue
        duplicate = assess_discovery_duplicate(clean)
        existing_match = duplicate["row"] if duplicate["kind"] == "existing" else None
        clean["already_saved"] = existing_match is not None
        if existing_match is not None:
            already_saved_matches += 1
            clean["saved_job_id"] = int(existing_match["id"])
            clean["saved_job_status"] = text(existing_match["status"])
        elif duplicate["kind"] == "possible":
            possible = duplicate["row"]
            clean["possible_duplicate"] = True
            clean["possible_duplicate_job_id"] = int(possible["id"])
            clean["warnings"] = list(clean.get("warnings") or []) + [
                "Possible duplicate: same employer, title and location as another posting, but source identity or URL could not prove it is the same vacancy."
            ]
            if clean.get("discovery_result_category") == "actionable":
                clean["discovery_result_category"] = "review_required"
                clean["discovery_result_reason"] = "Possible duplicate requires review; distinct requisitions are never merged automatically."
        seen_jobs.append(clean)
        jobs.append(clean)
    capped_count = 0
    jobs = sort_discovery_jobs(jobs, "application_priority_score", "desc", "", "asc", "remote_after_local", "last")
    requested_target = int(search.get("requested_target") or 50)
    ordered = list(jobs)
    target_review_jobs = [item for item in ordered if item.get("discovery_result_category") == "actionable" and not discovery_target_eligible(item, search)]
    for item in ordered:
        if item.get("discovery_result_category") == "actionable":
            item["discovery_match_status"], item["discovery_match_explanation"] = discovery_target_assessment(item, search)
    if search.get("workflow") != "ece":
        for item in target_review_jobs:
            item["discovery_result_category"] = "review_required"
            item["discovery_result_reason"] = discovery_target_ineligibility_reason(item, search)
    for item in ordered:
        item["recommendation_eligible"] = item.get("discovery_result_category") == "actionable"
    # Persist only after the final hard and target gates have run. This keeps
    # the durable row, async cursor, and inbox category consistent.
    persisted = persist_discovery_jobs(ordered, search_id, run_id)
    selected_applicant_id = applicant_profile_id(payload)
    persist_discovery_search_memberships(search_execution_id, ordered, selected_applicant_id, search)
    eligible_unpresented: list[dict[str, Any]] = []
    previously_presented_count = 0
    already_actioned_count = 0
    for item in ordered:
        hydrate_discovery_identity(item)
        job_id = int(item.get("id") or 0)
        state = applicant_discovery_state(job_id, selected_applicant_id)
        presented = applicant_presented_discovery_job(job_id, selected_applicant_id)
        item["applicant_discovery_state"] = state
        item["presented_to_applicant"] = presented
        if item.get("discovery_result_category") == "actionable" and presented:
            previously_presented_count += 1
        if item.get("discovery_result_category") == "actionable" and state:
            already_actioned_count += 1
        # New-only is a presentation queue, not a mirror of all fetched rows.
        # Saved/Applied/Skipped and previously presented jobs remain available
        # in history but must never consume a new-opportunity slot.
        if item.get("discovery_result_category") == "actionable" and not state and not presented:
            eligible_unpresented.append(item)
    matching_candidates = list(eligible_unpresented)
    target_matching_jobs = [item for item in matching_candidates if discovery_target_eligible(item, search)]
    if search.get("workflow") == "ece":
        matching_jobs = target_matching_jobs[:requested_target] + [
            item for item in matching_candidates if not discovery_target_eligible(item, search)
        ]
    else:
        matching_jobs = matching_candidates[:requested_target]
    # Presentation is acknowledged only after the browser renders final rows;
    # a worker completing while a browser crashes must not silently hide jobs.
    review_required_jobs = [item for item in ordered if item.get("discovery_result_category") == "review_required"]
    excluded_jobs = [item for item in ordered if item.get("discovery_result_category") == "excluded"]
    review_reason_counts: dict[str, int] = {}
    for item in review_required_jobs:
        bucket = discovery_reason_bucket(item)
        review_reason_counts[bucket] = review_reason_counts.get(bucket, 0) + 1
    exclusion_reason_counts: dict[str, int] = {}
    for item in excluded_jobs:
        bucket = discovery_exclusion_reason_bucket(item)
        exclusion_reason_counts[bucket] = exclusion_reason_counts.get(bucket, 0) + 1
    # Find Jobs intentionally exposes only the bounded, qualified new queue.
    # Everything else remains durably discoverable in history/diagnostics.
    jobs = matching_jobs
    auto_preparation_queued = enqueue_auto_preparation(search, persisted.get("new_job_ids", [])) if search_id else 0
    search_key = discovery_search_signature(payload)
    metadata = {
        "search_criteria": search,
        "source_counts": fetched.get("source_counts", {}),
        "source_errors": fetched.get("errors", {}),
        "source_diagnostics": fetched.get("source_diagnostics", {}),
        "attempted_query_batches": fetched.get("attempted_query_batches", []),
        "completed_query_batches": fetched.get("completed_query_batches", []),
        "pending_query_batches": fetched.get("pending_query_batches", []),
        "continuation_available": bool(fetched.get("continuation_available")),
        "work_state": {
            "target_achieved": bool(fetched.get("target_reached") or len(target_matching_jobs) >= requested_target),
            "batch_complete": not bool(fetched.get("errors")),
            "all_planned_queries_completed": bool(fetched.get("planned_queries_completed")),
            "additional_work_available": bool(fetched.get("continuation_available") or fetched.get("pending_work_items")),
            "provider_exhausted": bool(fetched.get("providers_exhausted")),
            "provider_blocked": bool(fetched.get("errors")),
            "provider_interrupted": bool(fetched.get("pending_budget")),
        },
        "continuation_index": int(fetched.get("continuation_index") or 0),
        "pending_work_items": fetched.get("pending_work_items", []),
        "countrywide_region_queries": fetched.get("countrywide_region_queries", []),
        "duplicates_removed": duplicates_in_search,
        "duplicates_in_search": duplicates_in_search,
        "already_saved_matches": already_saved_matches,
        "early_filtered_count": filtered,
        "early_filter_reasons": early_filter_reasons,
        "excluded_count": len(excluded_jobs),
        "capped_count": capped_count,
        "processing_cap": int(search.get("total_cap") or 0),
        "pending_classification_count": 0,
        "visible_count": len(jobs),
        "requested_target": requested_target,
        "raw_jobs_inspected": len(fetched.get("jobs", [])),
        "unique_jobs_found": len(seen_jobs),
        "previously_processed": int(persisted.get("duplicate") or 0),
        "newly_acquired_count": int(persisted.get("new") or 0),
        "new_source_attachment_count": int(persisted.get("new_source_attachments") or 0),
        "reclassified_count": int(persisted.get("reclassified") or 0),
        "previously_acquired_unseen_count": sum(
            1 for item in matching_jobs if item.get("_acquisition_outcome") == "previously_acquired" and not item.get("presented_to_applicant")
        ),
        "previously_presented_count": previously_presented_count,
        "previously_processed_count": int(persisted.get("duplicate") or 0),
        "newly_presented_count": len(jobs),
        "previously_acquired_newly_presented_count": sum(
            1 for item in jobs if item.get("_acquisition_outcome") in {"previously_acquired", "new_source_attachment"}
        ),
        "skipped_count": sum(1 for item in jobs if text(item.get("discovery_state")) == "ignored"),
        "disqualified_count": len(excluded_jobs),
        "review_required_count": len(review_required_jobs),
        "review_reason_counts": review_reason_counts,
        "exclusion_reason_counts": exclusion_reason_counts,
        "new_matching_count": len(matching_jobs),
        "target_eligible_count": len(target_matching_jobs),
        "application_queue_count": len(matching_jobs),
        "eligible_previously_presented_count": previously_presented_count,
        "eligible_already_actioned_count": already_actioned_count,
        "target_unmet_reason": (
            f"No new eligible opportunities remained in attempted batches: {previously_presented_count} eligible jobs were previously presented and {already_actioned_count} already have an applicant action."
            if len(matching_jobs) < requested_target and not fetched.get("errors")
            else "Provider failures, timeouts, or rate limits interrupted the search. Continue search to retry."
            if len(matching_jobs) < requested_target and fetched.get("errors")
            else ""
        ),
        "raw_jobs_returned": len(fetched.get("jobs", [])),
        "displayed_jobs": len(jobs),
        "display_jobs": jobs,
        "excluded_jobs": excluded_jobs,
        # Retained for older clients; this is an early reliable-salary filter,
        # not the final eligibility/exclusion count.
        "filtered_by_saved_search": filtered,
        "persisted": persisted,
        "auto_preparation_queued": auto_preparation_queued,
        "filtered": filtered,
        "distance_origin": search.get("distance_origin"),
        "origin_precision": origin.get("precision"),
        "origin_geocode_status": origin.get("status"),
        "origin_geocode_error": text(origin.get("error")),
        "origin_geocode_failure_reasons": origin.get("failure_reasons", []),
        "origin_geocode_provider": text(origin.get("provider")),
        "origin_input_redacted": redact_location_input(text(search.get("distance_origin_input"))),
        "automatic_workplace_enrichment": automatic_workplace_stats,
    }
    save_discovery_search_run(search_key, search, metadata, jobs)
    save_discovery_debug_run(search_key, {**payload, "search_id": search_id}, metadata, fetched.get("source_snapshots", {}))
    return {
        "jobs": jobs,
        "excluded_jobs": excluded_jobs,
        "matching_jobs": matching_jobs,
        "review_required_jobs": review_required_jobs,
        "search_progress": {
            "raw_jobs_inspected": len(fetched.get("jobs", [])),
            "fetched_raw": len(fetched.get("jobs", [])),
            "unique_jobs_found": len(seen_jobs),
            "previously_processed": int(persisted.get("duplicate") or 0),
            "skipped": sum(1 for item in jobs if text(item.get("discovery_state")) == "ignored"),
            "disqualified": len(excluded_jobs),
            "review_required": len(review_required_jobs),
            "review_reason_counts": review_reason_counts,
            "exclusion_reason_counts": exclusion_reason_counts,
            "new_matching_jobs": len(matching_jobs),
            "target_eligible_count": len(target_matching_jobs),
            "application_queue_count": len(matching_jobs),
            "previously_presented": previously_presented_count,
            "already_actioned": already_actioned_count,
            "early_filtered": filtered,
            "early_filter_reasons": early_filter_reasons,
            "filtered_technical": sum(1 for item in ordered if text(item.get("discovery_result_reason")).lower().find("role family") >= 0),
            "review_missing_distance": sum(1 for item in ordered if text(item.get("distance_radius_status")).lower() == "unknown"),
            "confirmed_excluded": len(excluded_jobs),
            "requested_target": requested_target,
            "target_unmet_reason": metadata["target_unmet_reason"],
            "incomplete": bool(fetched.get("errors") or fetched.get("continuation_available")),
            "continuation_available": bool(fetched.get("continuation_available") or fetched.get("pending_work_items")),
            "continuation_index": int(fetched.get("continuation_index") or 0),
            "pending_query_batches": fetched.get("pending_query_batches", []),
            "automatic_workplace_enrichment": automatic_workplace_stats,
        },
        "errors": fetched.get("errors", {}),
        "source_counts": fetched.get("source_counts", {}),
        "source_diagnostics": fetched.get("source_diagnostics", {}),
        "total": len(fetched.get("jobs", [])),
        "visible_total": len(jobs),
        "duplicates": duplicates_in_search,
        "duplicates_in_search": duplicates_in_search,
        "already_saved_matches": already_saved_matches,
        "excluded_count": len(excluded_jobs),
        "capped_count": capped_count,
        "persisted": persisted,
        "search_key": search_key,
        "search": search,
        "diagnostics": metadata,
    }


def analyse_saved_job(job: dict[str, Any]) -> Response:
    profile = load_profile()
    semantic = analyze_resume_match(job, profile, cache_dir=semantic_cache_dir(), use_semantic=True)
    seniority_analysis = analyze_job_seniority(job)
    seniority_fit = score_seniority_fit(profile, seniority_analysis)
    scoring = score_job(job, profile, semantic)
    return jsonify(
        {
            "semantic_match": semantic,
            "seniority_analysis": seniority_analysis,
            "seniority_fit": seniority_fit,
            "score_breakdown": scoring,
            "fit_score": scoring["fit_score"],
            "model": MODEL_NAME,
            "model_download_size": MODEL_DOWNLOAD_SIZE,
        }
    )


def normalize_choice(value: Any, allowed: set[str]) -> str:
    clean = text(value).lower()
    return clean if clean in allowed else ""


def normalize_seniority_levels(value: Any) -> str:
    raw = value if isinstance(value, list) else re.split(r"[,;\n]+", text(value))
    selected = []
    aliases = {"entry level": "entry_level", "new grad": "entry_level", "intern": "internship", "mid": "intermediate"}
    for item in raw:
        clean = text(item).lower().replace("-", "_")
        clean = aliases.get(clean.replace("_", " "), clean)
        if clean in SENIORITY_LEVELS and clean not in selected:
            selected.append(clean)
    return ",".join(selected or ["entry_level", "junior", "intermediate"])


def normalize_bool_text(value: Any, default: bool) -> str:
    if value in (None, ""):
        return "true" if default else "false"
    if isinstance(value, bool):
        return "true" if value else "false"
    return "true" if text(value).lower() in {"1", "true", "yes", "on", "allowed"} else "false"


def jobspy_result_to_job_payload(job: dict[str, Any]) -> dict[str, Any]:
    source = text(job.get("source"))
    description = text(job.get("description"))
    title = text(job.get("title"))
    role_type = text(job.get("job_type"))
    advertised_role_type = guess_role_type_for_job(title, description)
    employment_role_type = map_jobspy_role_type(role_type)
    # JobSpy's job_type describes employment arrangement (for example,
    # "intern"), not the advertised career family.  Prefer the title-derived
    # family so a finance/strategy internship cannot become a software role
    # merely because Indeed labelled it an internship.
    mapped_role_type = advertised_role_type if advertised_role_type != "other" else employment_role_type or "other"
    if mapped_role_type == "intern" and not re.search(
        r"\b(?:software|developer|engineering|engineer|programmer|frontend|backend|full[- ]?stack)\b",
        title,
        re.I,
    ):
        mapped_role_type = "other"
    salary_text = text(job.get("salary_text") or job.get("salary"))
    salary = determine_salary(
        {
            "title": title,
            "location": text(job.get("location")),
            "role_type": mapped_role_type,
            "seniority_level": text(job.get("experience_requirement")),
            "job_type": role_type,
            "salary_min": job.get("salary_min"),
            "salary_max": job.get("salary_max"),
            "salary_interval": job.get("salary_interval"),
            "salary_currency": job.get("salary_currency"),
            "salary_text": salary_text,
            "job_description": description,
        }
    )
    salary_listed = salary["salary_source"] not in {"estimated", "missing"}
    raw_provider = job.get("raw") if isinstance(job.get("raw"), dict) else {}
    return {
        "company": text(job.get("company")) or "Unknown company",
        "provider_company": text(job.get("company")),
        "provider_location": text(job.get("provider_location") or job.get("location")),
        "workplace_address": text(job.get("workplace_address")),
        "workplace_postal_code": text(job.get("workplace_postal_code")),
        "workplace_evidence": text(job.get("workplace_evidence")),
        "workplace_evidence_source": text(job.get("workplace_evidence_source")),
        "workplace_precision": text(job.get("workplace_precision")),
        "workplace_confidence": clamp_int(job.get("workplace_confidence"), 0, 100),
        "workplace_alternatives_json": dumps_json(job.get("workplace_alternatives") or []),
        "credentials_json": dumps_json(job.get("credentials") or []),
        "benefits_json": dumps_json(job.get("benefits") or []),
        "arrangement_evidence": text(job.get("arrangement_evidence")),
        "remote_classification_conflict": text(job.get("remote_classification_conflict")),
        "provider_raw_json": dumps_json(raw_provider, sort_keys=True, default=str),
        "provider_title": title,
        "title": title or "Untitled role",
        "location": text(job.get("location")) or text(job.get("provider_location")),
        "url": text(job.get("job_url")),
        "application_url": text(job.get("application_url")) or text(job.get("job_url")),
        "source": source.title() if source else "JobSpy",
        "salary": salary["salary_text"],
        "salary_original_text": salary_text or salary["salary_text"],
        "salary_min": salary["salary_min"],
        "salary_max": salary["salary_max"],
        "salary_midpoint": salary.get("salary_midpoint", 0),
        "salary_advertised_min": salary.get("salary_advertised_min", salary.get("salary_min", 0)),
        "salary_advertised_max": salary.get("salary_advertised_max", salary.get("salary_max", 0)),
        "salary_advertised_midpoint": salary.get("salary_advertised_midpoint", salary.get("salary_midpoint", 0)),
        "salary_annual_min": salary.get("salary_annual_min", 0),
        "salary_annual_max": salary.get("salary_annual_max", 0),
        "salary_annual_midpoint": salary.get("salary_annual_midpoint", 0),
        "salary_interval": salary["salary_interval"],
        "salary_currency": salary["salary_currency"],
        "salary_source": salary["salary_source"],
        "salary_confidence": salary["salary_confidence"],
        "salary_evidence_text": salary.get("salary_evidence_text", salary["salary_text"]),
        "salary_ambiguity": salary.get("salary_ambiguity", ""),
        "salary_listed": int(salary_listed),
        "remote_type": text(job.get("remote_type")),
        "role_type": mapped_role_type,
        "seniority_level": text(job.get("experience_requirement")),
        "required_skills": text(job.get("required_skills")),
        "preferred_skills": text(job.get("preferred_skills")),
        "job_description": description,
        "notes": f"Discovered via JobSpy. Posted: {text(job.get('posted_date'))}".strip(),
        "status": "Saved",
        "source_job_id": text(job.get("source_job_id")),
        "posted_date": text(job.get("posted_date")),
        "posting_availability": text(job.get("posting_availability")) or "unverified",
    }


def map_jobspy_role_type(value: str) -> str:
    lowered = value.lower()
    if "intern" in lowered:
        return "intern"
    if "contract" in lowered:
        return "other"
    if "part" in lowered:
        return "other"
    if re.search(r"\bfull[- ]?stack\b", lowered) or "software developer" in lowered or "software engineer" in lowered:
        return "software developer"
    return ""


def discovery_warning_reasons(job: dict[str, Any], keywords: str, requested_location: str) -> list[str]:
    content = " ".join(
        [
            text(job.get("title")),
            text(job.get("company")),
            text(job.get("location")),
            text(job.get("remote_type")),
            text(job.get("salary")),
            text(job.get("job_description")),
        ]
    ).lower()
    query = keywords.lower()
    warnings = []
    senior_terms = ["senior", "staff", "principal", "director", "architect", "lead", "manager"]
    if any(re.search(rf"\b{re.escape(term)}\b", content) for term in senior_terms) and not any(term in query for term in senior_terms):
        warnings.append("Seniority may be above the requested search.")
    if explicit_unpaid_evidence(job):
        warnings.append("Compensation appears unpaid or commission-only.")
    if obvious_unrelated_role(content, query):
        warnings.append("Role appears unrelated to the requested keywords.")
    if requested_location and outside_requested_location(job, requested_location):
        warnings.append("Location may be outside the requested area.")
    return warnings


def explicit_unpaid_evidence(job: dict[str, Any]) -> bool:
    """Require wording that applies unpaid status to the position itself."""
    description = normalize_space(text(job.get("job_description"))).lower()
    return bool(re.search(
        r"\b(?:unpaid|volunteer|no\s+compensation|without\s+pay|commission[- ]only)\b"
        r"[^.\n]{0,80}\b(?:position|role|job|internship|placement|work)\b",
        description,
    ) or re.search(
        r"\b(?:position|role|job|internship|placement|work)\b[^.\n]{0,80}"
        r"\b(?:unpaid|volunteer|no\s+compensation|without\s+pay|commission[- ]only)\b",
        description,
    ))


def obvious_unrelated_role(content: str, query: str) -> bool:
    requested_tech = any(term in query for term in ["developer", "engineer", "software", "python", "javascript", "flask", "react", "analyst", "support"])
    unrelated = ["nurse", "driver", "cook", "warehouse", "cashier", "server", "sales representative", "real estate"]
    return requested_tech and any(term in content for term in unrelated)


def outside_requested_location(job: dict[str, Any], requested_location: str) -> bool:
    remote_type = text(job.get("remote_type")).lower()
    if "remote" in remote_type:
        return False
    # A verified workplace distance is stronger evidence than a city-name
    # mismatch (for example, Toronto versus North York). Radius enforcement
    # is handled separately by apply_discovery_search_constraints().
    distance_km = clamp_int(job.get("distance_km"), 0, 9999)
    distance_confidence = clamp_int(job.get("distance_confidence"), 0, 100)
    if distance_km < 9999 and distance_confidence >= 70 and text(job.get("distance_type")).lower() in {"straight_line", "approximate", ""}:
        return False
    requested_parts = [part for part in re.split(r"[\s,]+", requested_location.lower()) if len(part) >= 4]
    location = text(job.get("location")).lower()
    if not requested_parts or not location:
        return False
    return not any(part in location for part in requested_parts)


def existing_job_dedupe_keys() -> set[str]:
    keys: set[str] = set()
    for row in query_db("SELECT title, company, location, url, application_url, source FROM jobs"):
        keys.update(dedupe_keys(job_to_dict(row), ""))
    return keys


def find_possible_duplicate_match(job: dict[str, Any]) -> sqlite3.Row | None:
    """Find a same-looking vacancy that cannot be safely auto-merged."""
    title = normalize_dedupe_text(job.get("title"))
    company = normalize_dedupe_company(job.get("company"))
    location = normalize_dedupe_location(job.get("location"))
    if not title or not company or not location:
        return None
    # The functional title index avoids the former 100-row ceiling.  The
    # company/location checks remain in Python because provider naming and
    # regional abbreviations are normalized differently.
    rows = query_db("SELECT * FROM jobs WHERE lower(title) = ?", [text(job.get("title")).lower()])
    for row in rows:
        existing = dict(row)
        if normalize_dedupe_company(existing.get("company")) != company:
            continue
        if normalize_dedupe_location(existing.get("location")) != location:
            continue
        if not dedupe_match(job, existing):
            return row
    return None


def assess_discovery_duplicate(job: dict[str, Any]) -> dict[str, Any]:
    """Apply exact and possible-duplicate rules consistently in every pipeline."""
    existing = find_existing_job_match(job)
    if existing is not None:
        return {"kind": "existing", "row": existing}
    possible = find_possible_duplicate_match(job)
    if possible is not None:
        return {"kind": "possible", "row": possible}
    return {"kind": "new", "row": None}


def find_existing_job_match(job: dict[str, Any]) -> sqlite3.Row | None:
    def canonical_row(row: sqlite3.Row | None) -> sqlite3.Row | None:
        seen = set()
        while row is not None and int(row["canonical_job_id"] or 0) and int(row["id"]) not in seen:
            seen.add(int(row["id"]))
            row = query_db("SELECT * FROM jobs WHERE id = ?", [int(row["canonical_job_id"])], one=True)
        return row

    source_id = text(job.get("source_job_id"))
    source = text(job.get("source"))
    if source_id and source:
        row = query_db("SELECT * FROM jobs WHERE source = ? AND source_job_id = ? LIMIT 1", [source, source_id], one=True)
        if row is not None and dedupe_match(job, dict(row)):
            return canonical_row(row)
    # Canonical aliases are persisted separately so a third provider can find
    # a vacancy through a URL that was secondary on the original sighting.
    for alias_type, alias_value, _raw_value in job_source_aliases(job):
        rows = query_db(
            "SELECT j.* FROM job_source_aliases a JOIN jobs j ON j.id = a.job_id "
            "WHERE a.alias_type = ? AND a.alias_value = ? ORDER BY j.id",
            [alias_type, alias_value],
        )
        for row in rows:
            if dedupe_match(job, dict(row)):
                return canonical_row(row)
    urls = [text(job.get("url")), text(job.get("application_url"))]
    for column, value in (("url", urls[0]), ("application_url", urls[1])):
        if value:
            row = query_db(f"SELECT * FROM jobs WHERE {column} = ? LIMIT 1", [value], one=True)
            if row is not None and dedupe_match(job, dict(row)):
                return canonical_row(row)
    title = normalize_dedupe_text(job.get("title"))
    if not title:
        return None
    # Legal suffixes and provider company aliases vary. Fetch the narrow
    # title candidate set only after indexed identity lookups, then let
    # dedupe_match validate the canonical URL or verified source ID.
    rows = query_db("SELECT * FROM jobs WHERE lower(title) = ? LIMIT 100", [text(job.get("title")).lower()])
    shortlist = None
    for row in rows:
        existing = dict(row)
        if dedupe_match(job, existing):
            if text(existing.get("status")) == "shortlisted":
                return canonical_row(row)
            shortlist = shortlist or row
    return canonical_row(shortlist)


def find_canonical_identity_match(job: dict[str, Any]) -> sqlite3.Row | None:
    """Find a strong cross-provider identity for new acquisition rows.

    This is intentionally separate from ``find_existing_job_match``: a
    provider's opaque requisition ID is authoritative within that provider,
    while cross-provider matching requires URL or strong contextual evidence.
    """
    title = text(job.get("title")).lower()
    company = normalize_dedupe_company(job.get("company"))
    location = normalize_dedupe_location(job.get("location"))
    if not title or not company or not location:
        return None
    rows = query_db("SELECT * FROM jobs WHERE lower(title) = ? AND (canonical_job_id = 0 OR canonical_job_id = '')", [title])
    matches = []
    for row in rows:
        candidate = dict(row)
        if int(candidate.get("id") or 0) == int(job.get("id") or 0):
            continue
        if not employer_identity_compatible(candidate.get("company"), job.get("company")) or not geographic_location_compatible(candidate.get("location"), job.get("location")):
            continue
        evidence = vacancy_identity_pair(job, candidate)
        if evidence["identity"] == "strong":
            matches.append((float(evidence["confidence"]), row))
    return max(matches, key=lambda item: item[0])[1] if matches else None


def find_existing_shortlist_match(job: dict[str, Any]) -> sqlite3.Row | None:
    return find_existing_job_match(job)


def restore_shortlist_item(job_id: int) -> None:
    today = date.today().isoformat()
    get_db().execute(
        """
        UPDATE jobs
        SET status = 'shortlisted',
            date_shortlisted = ?,
            resume_generation_status = 'pending',
            cover_letter_generation_status = 'pending',
            resume_generation_error = '',
            cover_letter_generation_error = '',
            cover_letter_generation_warning = '',
            generation_error = '',
            resume_docx_path = '',
            cover_letter_docx_path = '',
            generated_at = '',
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        [today, job_id],
    )
    get_db().commit()


def generated_applications_dir() -> Path:
    return DATA_DIR / GENERATED_APPLICATIONS_DIRNAME


def run_document_generation(kind: str, builder: Any) -> dict[str, Any]:
    try:
        result = DocumentGenerationService().generate(kind, builder)
        if not isinstance(result, dict):
            raise TypeError(f"{kind} builder returned an invalid result")
        if result.get("status") == "failed":
            result.setdefault(
                "change_log",
                {
                    f"master_{kind}_path": "",
                    "output_path": "",
                    "applied": [],
                    "skipped": [{"kind": kind, "original": "", "replacement": "", "reason": result.get("error", "Generation failed.")}],
                },
            )
            return result
        if result.get("status") == "generated":
            output_path = text((result.get("change_log") or {}).get("output_path"))
            if not output_path or not Path(output_path).is_file():
                raise RuntimeError(f"{kind} builder reported success without a readable output file")
        return result
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        return {
            "status": "failed",
            "error": error,
            "warning": "",
            "change_log": {
                f"master_{kind}_path": "",
                "output_path": "",
                "applied": [],
                "skipped": [
                    {
                        "kind": kind,
                        "original": "",
                        "replacement": "",
                        "reason": error,
                    }
                ],
            },
        }


def generate_and_store_shortlist_documents(job_id: int, kinds: set[str] | None = None, profile_override: dict[str, Any] | None = None) -> dict[str, Any]:
    job_row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
    if job_row is None:
        return {"resume": "failed", "cover_letter": "failed", "error": "Job not found"}
    job = job_to_dict(job_row)
    requested_kinds = set(kinds or {"resume", "cover_letter"})
    profile = profile_override or load_profile()
    if not profile_has_generation_source(profile):
        error = "Complete the Profile page with resume, project, or work-experience details before generating documents."
        current_resume_status = text(job.get("resume_generation_status")) or "pending"
        current_cover_status = text(job.get("cover_letter_generation_status")) or "pending"
        resume_status = "failed" if "resume" in requested_kinds else current_resume_status
        cover_status = "failed" if "cover_letter" in requested_kinds else current_cover_status
        resume_error = error if "resume" in requested_kinds else text(job.get("resume_generation_error"))
        cover_error = error if "cover_letter" in requested_kinds else text(job.get("cover_letter_generation_error"))
        update_generation_status(
            job_id,
            resume_status,
            cover_status,
            "" if "resume" in requested_kinds else text(job.get("resume_docx_path")),
            "" if "cover_letter" in requested_kinds else text(job.get("cover_letter_docx_path")),
            error if "resume" in requested_kinds and "cover_letter" in requested_kinds else "; ".join(filter(None, [resume_error, cover_error])),
            resume_error,
            cover_error,
        )
        return {"resume": "failed", "cover_letter": "failed", "error": error}

    output = generate_application_materials(job, profile, raise_on_validation=False)
    sync_resume_variants(job_id, job, profile, output)
    folder = generated_applications_dir() / str(job_id)
    folder.mkdir(parents=True, exist_ok=True)
    base = safe_filename("_".join([profile.get("name") or "Candidate", job.get("company") or "Company", job.get("title") or "Role"]))
    generation_token = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
    resume_name = safe_filename(f"{base}_{generation_token}_Resume.docx")
    cover_name = safe_filename(f"{base}_{generation_token}_Cover_Letter.docx")
    resume_path = folder / resume_name
    cover_path = folder / cover_name

    current_resume_status = text(job.get("resume_generation_status")) or "pending"
    current_cover_status = text(job.get("cover_letter_generation_status")) or "pending"
    current_resume_error = text(job.get("resume_generation_error"))
    current_cover_error = text(job.get("cover_letter_generation_error"))
    current_cover_warning = text(job.get("cover_letter_generation_warning"))
    current_resume_path = text(job.get("resume_docx_path"))
    current_cover_path = text(job.get("cover_letter_docx_path"))
    resume_validation = output.get("resume_validation") or {"ok": True, "conflicting_phrases": []}

    resume_result = {
        "status": current_resume_status,
        "error": current_resume_error,
        "warning": "",
        "change_log": {"master_resume_path": "", "output_path": current_resume_path, "applied": [], "skipped": []},
    }
    cover_result = {
        "status": current_cover_status,
        "error": current_cover_error,
        "warning": current_cover_warning,
        "change_log": {"master_cover_letter_path": "", "output_path": current_cover_path, "applied": [], "skipped": []},
    }

    if "resume" in requested_kinds:
        if resume_validation.get("ok"):
            resume_result = run_document_generation(
                "resume",
                lambda: build_format_preserving_resume(job, profile, output, resume_path),
            )
            if resume_result.get("status") == "failed" and resume_path.exists():
                resume_path.unlink()
        else:
            resume_result = {
                "status": "failed",
                "error": f"Generated resume failed grounding validation. Unsupported or conflicting phrases: {', '.join(resume_validation.get('conflicting_phrases', [])) or 'empty or corrupted candidate evidence'}",
                "warning": "",
                "change_log": {
                    "master_resume_path": text(profile.get("resume_docx_template_path")),
                    "output_path": "",
                    "applied": [],
                    "skipped": [
                        {
                            "kind": "resume_validation",
                            "original": "",
                            "replacement": "",
                            "reason": f"Generated resume failed grounding validation. Unsupported or conflicting phrases: {', '.join(resume_validation.get('conflicting_phrases', [])) or 'empty or corrupted candidate evidence'}",
                        }
                    ],
                },
            }

    if "cover_letter" in requested_kinds:
        cover_result = run_document_generation(
            "cover_letter",
            lambda: build_format_preserving_cover_letter(job, profile, output, cover_path),
        )
        if cover_result.get("status") == "failed" and cover_path.exists():
            cover_path.unlink()

    # The initial report is deliberately based on the uploaded evidence.  Once a
    # résumé has been rendered, refresh the after-state from the actual DOCX so a
    # layout-rejected substitution is never reported as an applied improvement.
    if "resume" in requested_kinds and resume_result.get("status") == "generated" and resume_path.is_file():
        try:
            rendered_resume = Document(resume_path)
            final_resume_text = "\n".join(
                paragraph.text.strip()
                for paragraph in iter_document_paragraphs(rendered_resume)
                if paragraph.text.strip()
            )
            del rendered_resume
            output["keyword_coverage"] = build_keyword_coverage_report(
                job,
                profile,
                output.get("semantic_match") or {},
                output.get("tailoring_plan"),
                final_resume_text=final_resume_text,
            )
            output["keywords_score"] = build_keywords_score_report(job, profile, final_resume_text=final_resume_text)
            output["keyword_coverage"]["keywords_score"] = output["keywords_score"]
        except (OSError, ValueError, zipfile.BadZipFile):
            pass

    generation_debug = build_generation_debug_payload(job_id, job, profile, output, resume_result, cover_result, resume_path, cover_path)

    metadata = {
        "job_id": job_id,
        "company": job.get("company"),
        "title": job.get("title"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "generation_token": generation_token,
        "matched_keywords": output.get("matched_keywords", []),
        "salary_source": job.get("salary_source"),
        "fit_score": job.get("fit_score"),
        "resume_template_path": profile.get("resume_docx_template_path", ""),
        "cover_letter_template_path": profile.get("cover_letter_docx_template_path", ""),
        "job_hash": output.get("job_hash", ""),
        "candidate_evidence_hash": output.get("candidate_evidence_hash", ""),
        "keyword_coverage": output.get("keyword_coverage", {}),
        "generation_debug": generation_debug,
    }
    (folder / "metadata.json").write_text(dumps_json(metadata, indent=2), encoding="utf-8")
    (folder / "generation_debug.json").write_text(dumps_json(generation_debug, indent=2), encoding="utf-8")
    (folder / "resume.txt").write_text(output["resume_text"], encoding="utf-8")
    (folder / "cover_letter.txt").write_text(output["cover_letter"], encoding="utf-8")
    (folder / "resume_change_log.json").write_text(dumps_json(resume_result["change_log"], indent=2), encoding="utf-8")
    (folder / "cover_letter_change_log.json").write_text(dumps_json(cover_result["change_log"], indent=2), encoding="utf-8")
    resume_status = resume_result["status"] if "resume" in requested_kinds else current_resume_status
    cover_status = cover_result["status"] if "cover_letter" in requested_kinds else current_cover_status
    resume_error = resume_result["error"] if "resume" in requested_kinds else current_resume_error
    cover_error = cover_result["error"] if "cover_letter" in requested_kinds else current_cover_error
    resume_warning = text(resume_result.get("warning")) if "resume" in requested_kinds else ""
    cover_warning = text(cover_result.get("warning")) if "cover_letter" in requested_kinds else current_cover_warning
    update_generation_status(
        job_id,
        resume_status,
        cover_status,
        str(resume_path) if "resume" in requested_kinds and resume_result["status"] == "generated" else (current_resume_path if "resume" in requested_kinds else current_resume_path),
        str(cover_path) if "cover_letter" in requested_kinds and cover_result["status"] == "generated" else (current_cover_path if "cover_letter" in requested_kinds else current_cover_path),
        "; ".join(filter(None, [resume_error, cover_error])),
        resume_error,
        cover_error,
        resume_warning,
        cover_warning,
    )
    return {
        "resume": resume_status,
        "cover_letter": cover_status,
        "error": "; ".join(filter(None, [resume_result["error"], cover_result["error"]])),
        "generation_debug": generation_debug,
    }


def profile_has_generation_source(profile: dict[str, str]) -> bool:
    return evidence_has_generation_source(build_candidate_evidence(profile))


def resolve_generation_profile(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Resolve an optional reusable candidate profile and document selections.

    The legacy profile remains the default. A selected candidate profile supplies
    its chosen base resume and cover-letter template without mutating the user's
    saved profile or the original template files.
    """
    payload = payload or {}
    raw_profile_id = payload.get("candidate_profile_id", payload.get("profile_id"))
    if raw_profile_id in (None, "", 0):
        return None
    try:
        profile_id = int(raw_profile_id)
    except (TypeError, ValueError):
        raise ValueError("candidate_profile_id must be an integer")
    store = CandidateProfileStore(get_db())
    profile_row = next((item for item in store.list_profiles() if int(item["id"]) == profile_id), None)
    if profile_row is None:
        raise ValueError("Selected candidate profile was not found")
    documents = store.documents_for(profile_id)

    def select_document(items: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
        raw_id = payload.get(key)
        if raw_id not in (None, "", 0):
            try:
                selected_id = int(raw_id)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer")
            selected = next((item for item in items if int(item["id"]) == selected_id), None)
            if selected is None:
                raise ValueError(f"Selected {key} was not found for this candidate profile")
            return selected
        return next((item for item in items if item.get("is_default")), None) or (items[0] if items else None)

    resume = select_document(documents["resumes"], "resume_id")
    cover = select_document(documents["cover_letter_templates"], "cover_letter_template_id")
    if resume is None:
        raise ValueError("Selected candidate profile has no base résumé. Add a résumé before generating documents")
    if not text(resume.get("docx_path")):
        raise ValueError("Selected base résumé has no usable DOCX template path. Upload a DOCX résumé for this profile")
    if text(profile_row.get("identity_mode")) == "distinct":
        identity = {
            "name": text(profile_row.get("applicant_name")),
            "email": text(profile_row.get("applicant_email")),
            "phone": text(profile_row.get("applicant_phone")),
            "location": text(profile_row.get("applicant_location")),
        }
        if not identity["name"]:
            raise ValueError("Selected candidate profile uses distinct identity but has no applicant name")
    else:
        shared = load_profile()
        identity = {field: text(shared.get(field)) for field in ["name", "email", "phone", "location"]}
        if not identity["name"]:
            raise ValueError("Selected candidate profile uses shared identity but the active profile has no applicant name")
    profile = {field: "" for field in PROFILE_COLUMNS}
    structured_resume = extract_docx_profile_sections(text(resume.get("docx_path"))) if resume and text(resume.get("docx_path")) else {}
    profile.update({
        **identity,
        "resume_text": text(structured_resume.get("resume_text")) or text((resume or {}).get("content")) or text(profile_row.get("description")),
        "work_experience": text(structured_resume.get("work_experience")) or text((resume or {}).get("content")) or text(profile_row.get("description")),
        "key_skills": text(structured_resume.get("key_skills")),
        "projects": text(structured_resume.get("projects")),
        "education": text(structured_resume.get("education")),
        "resume_docx_template_path": text((resume or {}).get("docx_path")),
        "cover_letter_template": text((cover or {}).get("content")),
        "cover_letter_docx_template_path": text((cover or {}).get("docx_path")),
        "_resume_document_id": int((resume or {}).get("id") or 0),
        "_cover_letter_template_id": int((cover or {}).get("id") or 0),
    })
    if structured_resume.get("summary"):
        profile["_source_summary"] = structured_resume["summary"]
    profile["_resume_sections"] = [
        {"label": label, "text": structured_resume.get(field, "")}
        for field, label in (
            ("summary", "Summary"),
            ("work_experience", "Experience"),
            ("key_skills", "Skills, Technologies"),
            ("projects", "Projects"),
            ("education", "Education"),
        )
        if text(structured_resume.get(field))
    ]
    profile["_candidate_profile_id"] = str(profile_id)
    return profile


def resolve_tailoring_resume_profile(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve only the selected candidate profile and résumé for the studio."""
    raw_profile_id = payload.get("candidate_profile_id")
    if raw_profile_id in (None, "", 0):
        raise ValueError("Select a candidate profile before opening the résumé studio.")
    try:
        profile_id = int(raw_profile_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("candidate_profile_id must be an integer") from exc
    store = CandidateProfileStore(get_db())
    profile_row = next((item for item in store.list_profiles() if int(item["id"]) == profile_id), None)
    if profile_row is None:
        raise ValueError("Selected candidate profile was not found")
    documents = store.documents_for(profile_id)
    raw_resume_id = payload.get("resume_id")
    if raw_resume_id not in (None, "", 0):
        try:
            resume_id = int(raw_resume_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("resume_id must be an integer") from exc
        resume = next((item for item in documents["resumes"] if int(item["id"]) == resume_id), None)
    else:
        resume = next((item for item in documents["resumes"] if item.get("is_default")), None) or (documents["resumes"][0] if documents["resumes"] else None)
    if resume is None:
        raise ValueError("Selected candidate profile has no base résumé. Upload a DOCX résumé first.")
    resume_path = safe_local_path(text(resume.get("docx_path")))
    if resume_path is None or not resume_path.is_file():
        raise ValueError("The selected résumé DOCX is unavailable. Choose another uploaded résumé.")
    if text(profile_row.get("identity_mode")) == "distinct":
        identity = {field: text(profile_row.get(f"applicant_{field}")) for field in ["name", "email", "phone", "location"]}
    else:
        shared = load_profile()
        identity = {field: text(shared.get(field)) for field in ["name", "email", "phone", "location"]}
    profile = {field: "" for field in PROFILE_COLUMNS}
    structured = extract_docx_profile_sections(str(resume_path))
    profile.update({
        **identity,
        "resume_text": text(structured.get("resume_text")) or text(resume.get("content")),
        "work_experience": text(structured.get("work_experience")),
        "key_skills": text(structured.get("key_skills")),
        "projects": text(structured.get("projects")),
        "education": text(structured.get("education")),
        "resume_docx_template_path": str(resume_path),
        "_candidate_profile_id": str(profile_id),
        "_resume_document_id": int(resume.get("id") or 0),
        "_resume_sections": [
            {"label": label, "text": structured.get(field, "")}
            for field, label in (("summary", "Summary"), ("work_experience", "Experience"), ("key_skills", "Skills, Technologies"), ("projects", "Projects"), ("education", "Education"))
            if text(structured.get(field))
        ],
    })
    return {"profile": profile, "profile_row": profile_row, "resume": resume, "resume_path": resume_path}


def tailoring_paragraphs(path: Path) -> list[dict[str, Any]]:
    document = Document(path)
    contexts = collect_resume_paragraph_contexts(document)
    return [
        {
            "paragraph_index": index,
            "text": context["text"],
            "section": context["section"] or "Résumé",
            "style": context["style_name"],
            "editable": bool(context["editable"]),
            "is_bullet": bool(context["is_bullet"]),
        }
        for index, context in enumerate(contexts)
        if context["text"]
    ]


def tailoring_draft_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    item = dict(row)
    item["changes"] = parse_json_array(item.get("changes_json"))
    item["revision_history"] = parse_json_object(item.get("revision_history_json"))
    item["layout"] = parse_json_object(item.get("layout_json"))
    item["revision_number"] = int(item.get("revision_number") or 1)
    item["version_label"] = f"Version {item['revision_number']}"
    item["locked"] = text(item.get("status")) == "approved"
    item.pop("changes_json", None)
    item.pop("revision_history_json", None)
    item.pop("layout_json", None)
    return item


def editable_tailoring_draft(job_id: int, profile_id: int, resume_id: int) -> sqlite3.Row | None:
    """Return the one editable revision for a tailoring scope, if any."""
    return query_db(
        """SELECT * FROM tailoring_drafts
           WHERE job_id = ? AND candidate_profile_id = ? AND resume_id = ? AND status = 'draft'
           ORDER BY revision_number DESC, id DESC LIMIT 1""",
        [job_id, profile_id, resume_id], one=True,
    )


def current_tailoring_draft(job_id: int, profile_id: int, resume_id: int) -> sqlite3.Row | None:
    """Prefer an editable revision; otherwise expose the latest approved revision."""
    return editable_tailoring_draft(job_id, profile_id, resume_id) or query_db(
        """SELECT * FROM tailoring_drafts
           WHERE job_id = ? AND candidate_profile_id = ? AND resume_id = ? AND status = 'approved'
           ORDER BY revision_number DESC, id DESC LIMIT 1""",
        [job_id, profile_id, resume_id], one=True,
    )


def tailoring_draft_versions(job_id: int, profile_id: int, resume_id: int) -> list[dict[str, Any]]:
    rows = query_db(
        """SELECT id, status, revision_number, parent_draft_id, superseded_by_draft_id,
                  created_at, updated_at, approved_at
           FROM tailoring_drafts
           WHERE job_id = ? AND candidate_profile_id = ? AND resume_id = ?
           ORDER BY revision_number DESC, id DESC""",
        [job_id, profile_id, resume_id],
    )
    return [
        {
            **dict(row),
            "revision_number": int(row["revision_number"] or 1),
            "version_label": f"Version {int(row['revision_number'] or 1)}",
            "locked": text(row["status"]) == "approved",
        }
        for row in rows
    ]


def tailoring_resume_filename(row: sqlite3.Row | dict[str, Any], *, draft: bool = False) -> str:
    """Build a readable user-facing name without exposing internal IDs."""
    profile = query_db("SELECT applicant_name, name FROM candidate_profiles WHERE id = ?", [row["candidate_profile_id"]], one=True)
    job = query_db("SELECT title FROM jobs WHERE id = ?", [row["job_id"]], one=True)
    applicant = text(profile["applicant_name"] if profile and text(profile["applicant_name"]) else profile["name"] if profile else "Applicant")
    role = text(job["title"] if job else "Resume")
    suffix = "_Draft" if draft else ""
    return f"{safe_filename(applicant)}_Resume_{safe_filename(role)}{suffix}.docx"


def tailoring_draft_path(draft_id: int) -> Path:
    return DATA_DIR / "tailoring_drafts" / str(draft_id) / "resume.docx"


def score_tailoring_text(job: dict[str, Any], profile: dict[str, Any], text_value: str) -> dict[str, Any]:
    return build_tailoring_coverage_report(job, text_value)


def tailoring_draft_version(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pending_tailoring_layout(version: str, reason: str = "Word layout validation is deferred until preview or approval.") -> dict[str, Any]:
    return {"available": False, "verified": False, "pending": True, "draft_version": version, "reason": reason}


def validate_tailoring_draft_layout(draft_id: int, expected_version: str | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    row = query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
    if row is None:
        return {"available": False, "verified": False, "reason": "Tailoring draft was not found."}
    source = safe_local_path(text(row["source_path"]))
    draft = safe_local_path(text(row["draft_path"])) or source
    if source is None or not source.is_file() or draft is None or not draft.is_file():
        return {"available": False, "verified": False, "reason": "The source or current résumé draft DOCX is unavailable."}
    version = tailoring_draft_version(draft)
    if expected_version and version != expected_version:
        return {"available": False, "verified": False, "stale": True, "draft_version": version, "reason": "The résumé draft changed before layout validation completed. Refresh and try again."}
    current_layout = parse_json_object(row["layout_json"])
    if current_layout.get("draft_version") == version and current_layout.get("available") and current_layout.get("verified"):
        current_layout["cached"] = True
        current_layout.setdefault("timings_ms", {})["word_layout_validation"] = 0.0
        return current_layout
    layout = compare_docx_layout(source, draft)
    after_version = tailoring_draft_version(draft)
    if after_version != version:
        return {"available": False, "verified": False, "stale": True, "draft_version": after_version, "reason": "The résumé draft changed during layout validation. Refresh and try again."}
    layout["draft_version"] = version
    layout.setdefault("timings_ms", {})["word_layout_validation"] = round((time.perf_counter() - started) * 1000, 2)
    db = get_db()
    # Keep the race guard, but compare against the path representation stored
    # in SQLite. safe_local_path() may normalize an equivalent path before it
    # reaches this function, which otherwise makes the cache write a no-op.
    db.execute("UPDATE tailoring_drafts SET layout_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND draft_path = ?", [dumps_json(layout), draft_id, text(row["draft_path"])])
    db.commit()
    return layout


def rebuild_tailoring_draft(draft_id: int, changes: list[dict[str, Any]], *, revision_history: dict[str, Any] | None = None, draft_row: sqlite3.Row | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    row = draft_row or query_db("SELECT * FROM tailoring_drafts WHERE id = ?", [draft_id], one=True)
    if row is None:
        raise ValueError("Tailoring draft was not found")
    source = safe_local_path(text(row["source_path"]))
    if source is None or not source.is_file():
        raise ValueError("The source résumé DOCX is no longer available")
    output = tailoring_draft_path(draft_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    pending_output = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.pending.docx")
    copy_started = time.perf_counter()
    shutil.copyfile(source, pending_output)
    document = Document(pending_output)
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    paragraphs = list(document.paragraphs)
    contexts = collect_resume_paragraph_contexts(document)
    for change in changes:
        try:
            index = int(change.get("paragraph_index"))
        except (TypeError, ValueError):
            skipped.append({**change, "reason": "Paragraph index is invalid"})
            continue
        if index < 0 or index >= len(paragraphs):
            skipped.append({**change, "reason": "Paragraph no longer exists"})
            continue
        paragraph = paragraphs[index]
        context = contexts[index] if index < len(contexts) else {}
        original = text(change.get("original_text"))
        proposed = text(change.get("proposed_text"))
        kind = resume_paragraph_edit_kind(context)
        if kind is None or not is_editable_resume_paragraph(paragraph, kind):
            skipped.append({**change, "reason": "This résumé paragraph is protected or not editable in its section"})
            continue
        if normalize_space(paragraph.text) != normalize_space(original):
            skipped.append({**change, "reason": "Source paragraph changed; review the current résumé before applying"})
            continue
        if not proposed:
            skipped.append({**change, "reason": "Replacement text is empty"})
            continue
        replace_paragraph_exact(paragraph, original, proposed)
        applied.append({**change, "applied": True})
    if skipped:
        try:
            pending_output.unlink(missing_ok=True)
        except OSError:
            pass
        reasons = "; ".join(text(item.get("reason")) for item in skipped if text(item.get("reason")))
        raise ValueError(f"The edit was not applied and was not saved: {reasons or 'one or more changes were rejected.'}")
    document.save(pending_output)
    backup_output = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.previous.docx")
    had_previous = output.is_file()
    try:
        if had_previous:
            shutil.copyfile(output, backup_output)
        # Promote only after every requested change has been validated. The
        # rollback preserves the last valid draft if a restricted Windows
        # workspace rejects the promotion write.
        shutil.copyfile(pending_output, output)
    except OSError:
        if had_previous and backup_output.is_file():
            shutil.copyfile(backup_output, output)
        raise
    finally:
        for temporary in (pending_output, backup_output):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    docx_rebuild_ms = round((time.perf_counter() - copy_started) * 1000, 2)
    version = tailoring_draft_version(output)
    layout = pending_tailoring_layout(version)
    extraction_started = time.perf_counter()
    text_value = extract_docx_text(output.read_bytes())
    extraction_ms = round((time.perf_counter() - extraction_started) * 1000, 2)
    db_started = time.perf_counter()
    db = get_db()
    # Any edit, stepwise undo, or explicit revert makes the old Word/PDF
    # preview stale. Remove it eagerly as well as version-checking on read.
    preview_pdf = DATA_DIR / "tailoring_drafts" / str(draft_id) / "preview.pdf"
    preview_meta = preview_pdf.with_suffix(".meta.json")
    for stale_path in (preview_pdf, preview_meta):
        try:
            stale_path.unlink(missing_ok=True)
        except OSError:
            pass
    db.execute("UPDATE tailoring_drafts SET draft_path = ?, changes_json = ?, revision_history_json = ?, layout_json = ?, status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [str(output), dumps_json(changes), dumps_json(revision_history or {}), dumps_json(layout), "draft", draft_id])
    db.commit()
    sqlite_write_ms = round((time.perf_counter() - db_started) * 1000, 2)
    timings = {
        "docx_rebuild": docx_rebuild_ms,
        "text_extraction": extraction_ms,
        "sqlite_write_commit": sqlite_write_ms,
        "rebuild_total": round((time.perf_counter() - started) * 1000, 2),
        "word_layout_validation": 0.0,
        "pdf_generation": 0.0,
    }
    return {"applied": applied, "skipped": skipped, "layout": layout, "draft_path": str(output), "draft_version": version, "text": text_value, "timings_ms": timings}


def resume_paragraph_edit_kind(context: dict[str, Any]) -> str | None:
    """Return the only edit policy allowed for a résumé paragraph context."""
    section = text(context.get("section")).lower()
    if section in {"summary", "skills"}:
        return section
    if section in {"experience", "projects"} and bool(context.get("is_bullet")):
        return "bullet"
    return None


def validate_tailoring_draft_changes(draft_path: Path, changes: list[dict[str, Any]]) -> str:
    """Ensure every approval-summary change is present in the actual DOCX."""
    try:
        document = Document(draft_path)
    except (OSError, ValueError, zipfile.BadZipFile, KeyError):
        return "The current résumé draft DOCX could not be read for approval verification."
    paragraphs = list(document.paragraphs)
    contexts = collect_resume_paragraph_contexts(document)
    if not changes:
        return "No applied résumé changes are available for approval."
    for change in changes:
        if change.get("applied") is False or change.get("skipped") or change.get("skip_reason"):
            return "Approval verification failed because the draft contains a skipped or unapplied change."
        try:
            index = int(change.get("paragraph_index"))
        except (TypeError, ValueError):
            return "Approval verification failed because a saved change has no valid paragraph index."
        if index < 0 or index >= len(paragraphs):
            return f"Approval verification failed because paragraph {index + 1} no longer exists in the current DOCX."
        context = contexts[index] if index < len(contexts) else {}
        kind = resume_paragraph_edit_kind(context)
        if kind is None or not is_editable_resume_paragraph(paragraphs[index], kind):
            return f"Approval verification failed because paragraph {index + 1} is protected or not editable."
        proposed = normalize_space(text(change.get("proposed_text")))
        if not proposed or normalize_space(paragraphs[index].text) != proposed:
            return f"Approval verification failed because paragraph {index + 1} does not contain its saved proposed wording."
    return ""


def preparation_queue_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    data["keywords_score"] = parse_json_object(data.pop("keywords_score_json", "{}"))
    job = query_db("SELECT * FROM jobs WHERE id = ?", [data["job_id"]], one=True)
    data["job"] = job_to_dict(job) if job else {}
    return data


def default_candidate_profile_id() -> int:
    profiles = CandidateProfileStore(get_db()).list_profiles()
    confirmed = [profile for profile in profiles if int(profile.get("is_active") or 0) == 1]
    return int(confirmed[0]["id"]) if len(confirmed) == 1 else 0


def queue_profile_payload(payload: dict[str, Any] | None = None, *, search: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    search = search or {}
    automatic = bool(search)
    profile_id = payload.get("candidate_profile_id") or search.get("auto_prepare_candidate_profile_id")
    if not profile_id and not automatic:
        profile_id = default_candidate_profile_id()
    if not profile_id:
        raise ValueError("Select a candidate profile before preparing an application package; automatic preparation cannot choose one implicitly")
    result = {"candidate_profile_id": int(profile_id)}
    resume_id = payload.get("resume_id") or search.get("auto_prepare_resume_id")
    cover_id = payload.get("cover_letter_template_id") or search.get("auto_prepare_cover_letter_template_id")
    if resume_id:
        result["resume_id"] = int(resume_id)
    if cover_id:
        result["cover_letter_template_id"] = int(cover_id)
    return result


def preparation_eligibility(job: dict[str, Any], search: dict[str, Any]) -> tuple[bool, str, str]:
    priority = int(job.get("overall_score") or job.get("fit_score") or 0)
    minimum = int(search.get("auto_prepare_min_priority") or 75)
    if priority < minimum:
        return False, "priority_below_threshold", f"Job Priority {priority} is below the automatic preparation threshold of {minimum}."
    eligibility = text(job.get("remote_eligibility")).lower() or "unknown"
    if eligibility == "restricted":
        return False, "explicitly_restricted", "Posting is explicitly restricted outside Canada."
    if eligibility == "unknown":
        return False, "manual_eligibility_review", "Canadian eligibility is unknown; review this opportunity manually before preparation."
    if eligibility != "canadian_eligible":
        return False, "eligibility_not_confirmed", "Canadian eligibility is not confirmed."
    return True, "eligible", "Meets the saved search priority and eligibility criteria."


def enqueue_application_preparation(job_id: int, payload: dict[str, Any] | None = None, *, search: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
    job_row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
    if job_row is None:
        raise ValueError("Job not found")
    existing = query_db("SELECT * FROM application_preparation_queue WHERE job_id = ?", [job_id], one=True)
    if existing is not None:
        return preparation_queue_to_dict(existing), True
    selection = queue_profile_payload(payload, search=search)
    profile = resolve_generation_profile(selection)
    if not profile or not safe_local_path(text(profile.get("resume_docx_template_path"))) or not safe_local_path(text(profile.get("resume_docx_template_path"))).is_file():
        raise ValueError("The selected candidate profile résumé template is unavailable")
    if not profile or not safe_local_path(text(profile.get("cover_letter_docx_template_path"))) or not safe_local_path(text(profile.get("cover_letter_docx_template_path"))).is_file():
        raise ValueError("The selected candidate profile cover letter template is unavailable")
    selection["resume_id"] = int(profile.get("_resume_document_id") or selection.get("resume_id") or 0)
    selection["cover_letter_template_id"] = int(profile.get("_cover_letter_template_id") or selection.get("cover_letter_template_id") or 0)
    job = job_to_dict(job_row)
    if search is None:
        eligible, reason, note = preparation_eligibility(job, {"auto_prepare_min_priority": 0})
        if eligible:
            reason, note = "manual", "Queued for manual preparation review."
    else:
        eligible, reason, note = preparation_eligibility(job, search)
    review_status = "manual_eligibility" if reason == "manual_eligibility_review" else "pending"
    keywords = {}
    try:
        keywords = build_keywords_score_report(job, profile)
    except Exception:
        keywords = {}
    cursor = get_db().execute(
        """INSERT INTO application_preparation_queue
           (job_id, status, review_status, eligibility_review_status, candidate_profile_id, resume_id, cover_letter_template_id,
            job_priority, keywords_score_json, eligibility_note)
           VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)""",
        [job_id, review_status, "pending" if reason == "manual_eligibility_review" else "not_required", int(selection["candidate_profile_id"]), int(selection.get("resume_id") or 0), int(selection.get("cover_letter_template_id") or 0), int(job.get("overall_score") or job.get("fit_score") or 0), dumps_json(keywords), note],
    )
    get_db().commit()
    return preparation_queue_to_dict(query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [cursor.lastrowid], one=True)), False


def _update_preparation_item(item_id: int, **fields: Any) -> dict[str, Any]:
    allowed = {"status", "review_status", "eligibility_review_status", "resume_status", "cover_letter_status", "resume_error", "cover_letter_error", "error", "keywords_score_json", "eligibility_note", "lease_owner", "lease_expires_at", "prepared_at", "prepared_resume_path", "prepared_cover_letter_path"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if updates:
        assignments = ", ".join(f"{key} = ?" for key in updates)
        get_db().execute(f"UPDATE application_preparation_queue SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [*updates.values(), item_id])
        get_db().commit()
    return preparation_queue_to_dict(query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True))


def start_preparation_lease_heartbeat(item_id: int, owner: str) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(PREPARATION_LEASE_RENEW_SECONDS):
            connection = sqlite3.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)
            connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            try:
                expires = datetime.now() + timedelta(minutes=PREPARATION_LEASE_MINUTES)
                connection.execute("UPDATE application_preparation_queue SET lease_expires_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'preparing' AND lease_owner = ?", [expires.isoformat(timespec="seconds"), item_id, owner])
                connection.commit()
            finally:
                connection.close()

    thread = threading.Thread(target=renew, name=f"preparation-lease-{item_id}", daemon=True)
    thread.start()
    return stop, thread


def prepare_application_queue_item(item_id: int, *, owner: str = "manual", allow_regenerate: bool = False) -> dict[str, Any]:
    now = datetime.now()
    expires = now + timedelta(minutes=PREPARATION_LEASE_MINUTES)
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id]).fetchone()
    if row is None:
        db.rollback()
        raise ValueError("Preparation queue item was not found")
    if row["status"] == "approved":
        db.rollback()
        raise ValueError("Approved application packages cannot be regenerated")
    if row["review_status"] == "manual_eligibility" or row["eligibility_review_status"] == "pending":
        db.rollback()
        raise ValueError("Confirm Canadian eligibility before preparing this application package")
    allowed_statuses = {"queued", "failed", "ready_for_review", "skipped"} if allow_regenerate else {"queued", "failed"}
    if row["status"] == "preparing" and row["lease_owner"] != owner and row["lease_expires_at"] > now.isoformat(timespec="seconds"):
        db.rollback()
        raise ValueError("This application package is already being prepared")
    if row["status"] != "preparing" and row["status"] not in allowed_statuses:
        db.rollback()
        raise ValueError(f"Cannot prepare an application package in {row['status']} status")
    db.execute("UPDATE application_preparation_queue SET status = 'preparing', lease_owner = ?, lease_expires_at = ?, error = '', updated_at = CURRENT_TIMESTAMP WHERE id = ?", [owner, expires.isoformat(timespec="seconds"), item_id])
    db.commit()
    stop, heartbeat = start_preparation_lease_heartbeat(item_id, owner)
    try:
        row = query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True)
        job = query_db("SELECT * FROM jobs WHERE id = ?", [row["job_id"]], one=True)
        payload = {"candidate_profile_id": row["candidate_profile_id"]}
        if row["resume_id"]:
            payload["resume_id"] = row["resume_id"]
        if row["cover_letter_template_id"]:
            payload["cover_letter_template_id"] = row["cover_letter_template_id"]
        profile = resolve_generation_profile(payload)
        approved_resume = safe_local_path(text(row["approved_tailored_resume_path"])) if "approved_tailored_resume_path" in row.keys() else None
        if text(row["approved_tailored_resume_path"]) and (approved_resume is None or not approved_resume.is_file()):
            raise ValueError("The approved tailored résumé for this package is unavailable; restore it or explicitly clear the tailoring approval before regenerating.")
        has_approved_resume = bool(approved_resume and approved_resume.is_file())
        # An approved tailored résumé is a package artifact, not a new master
        # résumé. Regeneration may refresh the cover letter, but it must not
        # silently replace the approved résumé with the base template.
        generation_kinds = {"cover_letter"} if has_approved_resume else {"resume", "cover_letter"}
        generation = generate_and_store_shortlist_documents(int(row["job_id"]), generation_kinds, profile)
        refreshed_job = query_db("SELECT * FROM jobs WHERE id = ?", [row["job_id"]], one=True)
        resume_status = "generated" if has_approved_resume else (text(generation.get("resume")) or "failed")
        cover_status = text(generation.get("cover_letter")) or "failed"
        error = text(generation.get("error"))
        score_text = extract_docx_text(approved_resume.read_bytes()) if has_approved_resume else ""
        keywords = build_keywords_score_report(job_to_dict(refreshed_job), profile, final_resume_text=score_text or None)
        resume_path = str(approved_resume) if has_approved_resume else text(refreshed_job["resume_docx_path"])
        cover_path = text(refreshed_job["cover_letter_docx_path"])
        status = "ready_for_review" if resume_status == "generated" and cover_status == "generated" and safe_preparation_artifact_path(resume_path) and safe_preparation_artifact_path(resume_path).is_file() and safe_preparation_artifact_path(cover_path) and safe_preparation_artifact_path(cover_path).is_file() else "failed"
        return _finish_preparation_item(item_id, owner, status=status, review_status="pending", resume_status=resume_status, cover_letter_status=cover_status, resume_error=text(generation.get("resume_error")), cover_letter_error=text(generation.get("cover_letter_error")), error=error, keywords_score_json=dumps_json(keywords), prepared_resume_path=resume_path if status == "ready_for_review" else text(row["prepared_resume_path"]), prepared_cover_letter_path=cover_path if status == "ready_for_review" else text(row["prepared_cover_letter_path"]), lease_owner="", lease_expires_at="", prepared_at=datetime.now().isoformat(timespec="seconds"))
    except Exception as exc:
        return _finish_preparation_item(item_id, owner, status="failed", error=f"{type(exc).__name__}: {exc}", lease_owner="", lease_expires_at="")
    finally:
        stop.set()
        heartbeat.join(timeout=2)


def _finish_preparation_item(item_id: int, owner: str, **fields: Any) -> dict[str, Any]:
    allowed = {"status", "review_status", "eligibility_review_status", "resume_status", "cover_letter_status", "resume_error", "cover_letter_error", "error", "keywords_score_json", "eligibility_note", "lease_owner", "lease_expires_at", "prepared_at", "prepared_resume_path", "prepared_cover_letter_path"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    assignments = ", ".join(f"{key} = ?" for key in updates)
    db = get_db()
    cursor = db.execute(f"UPDATE application_preparation_queue SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'preparing' AND lease_owner = ?", [*updates.values(), item_id, owner])
    db.commit()
    if cursor.rowcount == 0:
        raise ValueError("Preparation lease was lost; stale worker output was not applied")
    return preparation_queue_to_dict(query_db("SELECT * FROM application_preparation_queue WHERE id = ?", [item_id], one=True))


def process_preparation_queue(limit: int = 5, *, owner: str = "worker") -> dict[str, int]:
    now = datetime.now().isoformat(timespec="seconds")
    get_db().execute("UPDATE application_preparation_queue SET status = 'queued', lease_owner = '', lease_expires_at = '', updated_at = CURRENT_TIMESTAMP WHERE status = 'preparing' AND lease_expires_at <> '' AND lease_expires_at <= ?", [now])
    get_db().commit()
    rows = query_db("SELECT id FROM application_preparation_queue WHERE status = 'queued' AND review_status = 'pending' ORDER BY id LIMIT ?", [max(1, int(limit))])
    counts = {"processed": 0, "ready": 0, "failed": 0}
    for row in rows:
        result = prepare_application_queue_item(int(row["id"]), owner=f"{owner}:{row['id']}")
        counts["processed"] += 1
        counts["ready" if result.get("status") == "ready_for_review" else "failed"] += 1
    return counts


def enqueue_auto_preparation(search: dict[str, Any], job_ids: list[int]) -> int:
    if not as_bool(search.get("auto_prepare_enabled")):
        return 0
    created = 0
    for job_id in job_ids:
        row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
        if row is None:
            continue
        eligible, reason, note = preparation_eligibility(job_to_dict(row), search)
        if reason == "explicitly_restricted" or reason == "priority_below_threshold":
            continue
        try:
            item, duplicate = enqueue_application_preparation(job_id, search=search)
            if not duplicate:
                _update_preparation_item(item["id"], eligibility_note=note, review_status="pending" if eligible else "manual_eligibility")
                created += 1
        except ValueError as exc:
            existing = query_db("SELECT id FROM application_preparation_queue WHERE job_id = ?", [job_id], one=True)
            if existing is None:
                get_db().execute(
                    """INSERT INTO application_preparation_queue
                       (job_id, status, review_status, job_priority, error, eligibility_note)
                       VALUES (?, 'failed', 'pending', ?, ?, ?)""",
                    [job_id, int(job_to_dict(row).get("overall_score") or job_to_dict(row).get("fit_score") or 0), str(exc), "Automatic preparation could not select a usable candidate profile or document."],
                )
                get_db().commit()
                created += 1
    return created


def build_format_preserving_resume(
    job: dict[str, Any],
    profile: dict[str, str],
    output: dict[str, Any],
    resume_path: Path,
) -> dict[str, Any]:
    template_raw = text(profile.get("resume_docx_template_path"))
    template_path = safe_local_path(template_raw)
    warning = "Upload a DOCX resume to generate a format-preserving tailored resume."
    if template_path is None or not template_path.exists():
        return {
            "status": "failed",
            "error": warning,
            "change_log": {
                "master_resume_path": template_raw,
                "output_path": str(resume_path),
                "applied": [],
                "skipped": [
                    {
                        "kind": "resume_template",
                        "original": "",
                        "replacement": "",
                        "reason": warning,
                    }
                ],
            },
        }

    candidate_path = resume_path.with_name(f"{resume_path.stem}.layout-check.docx")
    shutil.copyfile(template_path, candidate_path)
    document = Document(candidate_path)
    identity_changed = replace_resume_identity(document, text(profile.get("name")), text(profile.get("email")))
    plan = build_resume_change_plan(document, job, profile, output)
    change_log = apply_resume_change_plan(document, plan)
    if identity_changed:
        change_log.setdefault("applied", []).insert(0, {
            "kind": "identity",
            "original": "",
            "replacement": normalize_space(text(profile.get("name"))),
            "reason": "Updated the selected applicant identity.",
            "applied": True,
        })
    document.save(candidate_path)
    layout_validation = compare_docx_layout(template_path, candidate_path)
    change_log["layout_validation"] = layout_validation
    if layout_validation.get("available") and layout_validation.get("verified"):
        shutil.copyfile(candidate_path, resume_path)
    else:
        # Never silently accept edits whose rendered layout cannot be verified.
        shutil.copyfile(template_path, resume_path)
        identity_candidate = resume_path.with_name(f"{resume_path.stem}.identity-check.docx")
        shutil.copyfile(template_path, identity_candidate)
        identity_document = Document(identity_candidate)
        replace_resume_identity(identity_document, text(profile.get("name")), text(profile.get("email")))
        identity_document.save(identity_candidate)
        identity_validation = compare_docx_layout(template_path, identity_candidate)
        if identity_validation.get("available") and identity_validation.get("verified"):
            shutil.copyfile(identity_candidate, resume_path)
        identity_candidate.unlink(missing_ok=True)
        for item in change_log.get("applied", []):
            item["applied"] = False
            item["skip_reason"] = layout_validation.get("reason") or "Rendered layout changed."
            change_log.setdefault("skipped", []).append(item)
        change_log["applied"] = []
        change_log["layout_warning"] = layout_validation.get("reason") or "Rendered layout could not be verified. Original résumé preserved."
    candidate_path.unlink(missing_ok=True)
    reopened_resume = Document(resume_path)
    _ = "\n".join(paragraph.text for paragraph in reopened_resume.paragraphs)
    meaningful_changes = [
        item for item in change_log.get("applied", [])
        if item.get("kind") != "identity" and item.get("applied", True)
    ]
    change_log["meaningful_customization"] = bool(meaningful_changes)
    change_log["tailoring_message"] = (
        "The original résumé was retained because no safe, layout-preserving customization was available."
        if not meaningful_changes
        else "Meaningful, evidence-grounded résumé customization was applied."
    )
    return {
        "status": "generated",
        "error": "",
        "change_log": {
            "master_resume_path": str(template_path),
            "output_path": str(resume_path),
            **change_log,
        },
    }


def replace_resume_identity(document: Document, applicant_name: str, applicant_email: str = "") -> bool:
    """Replace only the leading name line, never unrelated résumé evidence."""
    applicant_name = normalize_space(applicant_name)
    if not applicant_name:
        return False
    changed = False
    for paragraph in document.paragraphs:
        current = normalize_space(paragraph.text)
        if not current:
            continue
        if len(current.split()) <= 6 and not any(char in current for char in "@|:;•"):
            if current != applicant_name:
                changed = replace_paragraph_text(paragraph, paragraph.text, applicant_name) or changed
            break
        break
    if applicant_email:
        for paragraph in iter_document_paragraphs(document):
            if "@" in (paragraph.text or "") and replace_cover_letter_email(paragraph, applicant_email):
                changed = True
    return changed


def remove_dashes_from_document(document: Document) -> bool:
    changed = False
    for paragraph in iter_document_paragraphs(document):
        for run in paragraph.runs:
            updated = re.sub(r"(?<=\d)[-–—](?=\d)", " to ", run.text)
            updated = re.sub(r"[-–—]", " ", updated)
            updated = re.sub(r"\bhands\s+on\s+experience\b", "practical experience", updated, flags=re.I)
            if updated != run.text:
                run.text = re.sub(r"[ \t]+", " ", updated)
                changed = True
    return changed


EMAIL_PATTERN = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)


def replace_cover_letter_email(paragraph: Any, replacement: str) -> bool:
    """Replace a contact email atomically, including hyperlink text and target."""
    replacement = normalize_space(replacement)
    if not replacement:
        return False
    changed = False
    hyperlinks = paragraph._p.xpath(".//w:hyperlink")
    for hyperlink in hyperlinks:
        visible = "".join(node.text or "" for node in hyperlink.xpath(".//w:t"))
        relationship_id = hyperlink.get(qn("r:id"))
        relationship = paragraph.part.rels.get(relationship_id) if relationship_id else None
        target = str(getattr(relationship, "target_ref", "") or "") if relationship else ""
        if not EMAIL_PATTERN.search(visible) and not target.lower().startswith("mailto:"):
            continue
        already_current = visible == replacement and target.lower() == f"mailto:{replacement}".lower()
        if already_current:
            continue
        text_nodes = hyperlink.xpath(".//w:t")
        if text_nodes:
            text_nodes[0].text = replacement
            for node in text_nodes[1:]:
                node.text = ""
        if relationship is not None:
            relationship._target = f"mailto:{replacement}"
        changed = True

    value = paragraph.text or ""
    if EMAIL_PATTERN.search(value):
        updated = EMAIL_PATTERN.sub(replacement, value)
        if updated != value and replace_paragraph_text(paragraph, value, updated):
            changed = True
    return changed


def build_format_preserving_cover_letter(
    job: dict[str, Any],
    profile: dict[str, str],
    output: dict[str, Any],
    cover_path: Path,
) -> dict[str, Any]:
    template_raw = text(profile.get("cover_letter_docx_template_path"))
    template_path = safe_local_path(template_raw)
    if not template_raw:
        write_cover_letter_docx(cover_path, output["cover_letter"])
        return {
            "status": "generated",
            "error": "",
            "change_log": {
                "master_cover_letter_path": "",
                "output_path": str(cover_path),
                "applied": [],
                "skipped": [],
                "template_mode": "standard",
            },
        }
    if template_path is None or not template_path.exists():
        return {
            "status": "failed",
            "error": "The selected DOCX cover letter template is unavailable. Upload or select a readable cover letter template before generating.",
            "change_log": {
                "master_cover_letter_path": template_raw,
                "output_path": str(cover_path),
                "applied": [],
                "skipped": [{"kind": "cover_letter_template", "original": "", "replacement": "", "reason": "Selected DOCX template is unavailable."}],
                "template_mode": "template_unavailable",
            },
        }

    shutil.copyfile(template_path, cover_path)
    document = Document(cover_path)
    template_warning = detect_incompatible_cover_letter_template(document)
    structured_template = _has_structured_cover_letter_template(document)
    if _has_cover_letter_stale_content(document) or (template_warning is not None and not structured_template):
        return {
            "status": "failed",
            "error": template_warning or "The selected DOCX cover letter template was rejected because it contains incompatible or stale application content.",
            "warning": template_warning,
            "change_log": {
                "master_cover_letter_path": str(template_path),
                "output_path": str(cover_path),
                "applied": [],
                "skipped": [{"kind": "cover_letter_template", "original": "", "replacement": "", "reason": template_warning or "Template rejected."}],
                "template_mode": "template_rejected",
            },
        }
    change_log = apply_cover_letter_template(document, job, profile, output)
    if not change_log.get("applied"):
        return {
            "status": "failed",
            "error": "The selected DOCX cover letter template could not be adapted safely. No generic replacement was used.",
            "warning": "",
            "change_log": {
                "master_cover_letter_path": str(template_path),
                "output_path": str(cover_path),
                "applied": [],
                "skipped": change_log.get("skipped", [{"kind": "cover_letter_template", "original": "", "replacement": "", "reason": "No safe template adaptation was applied."}]),
                "template_mode": "template_rejected",
            },
        }
    if str(profile.get("cover_letter_no_dashes", "true")).strip().lower() not in {"0", "false", "no", "off"}:
        remove_dashes_from_document(document)
    document.save(cover_path)
    reopened_cover = Document(cover_path)
    if change_log.get("template_mode") != "structured_template" and any(
        classify_keyword_dump_reason(normalize_space(paragraph.text)) is not None
        for paragraph in reopened_cover.paragraphs
    ):
        return {
            "status": "failed",
            "error": "The selected DOCX cover letter template produced an unsafe keyword-dump paragraph. No generic replacement was used.",
            "change_log": {
                "master_cover_letter_path": str(template_path),
                "output_path": str(cover_path),
                "applied": [],
                "skipped": [{"kind": "template_validation", "original": "", "replacement": "", "reason": "Keyword-dump content detected after adaptation."}],
                "template_mode": "template_rejected",
            },
        }
    residual = find_unreplaced_template_content(
        template_path,
        reopened_cover,
        profile,
        preserved_texts=change_log.get("preserved", []),
    )
    if residual:
        return {
            "status": "failed",
            "error": f"The selected DOCX cover letter template could not be fully adapted: {residual}",
            "warning": f"Standard cover-letter formatting was used because template content remained after replacement: {residual}",
            "change_log": {
                "master_cover_letter_path": str(template_path),
                "output_path": str(cover_path),
                "applied": [],
                "skipped": [{"kind": "template_residual", "original": residual, "reason": "Source template content remained in the generated document."}],
                "template_mode": "template_rejected",
            },
        }
    return {
        "status": "generated",
        "error": "",
        "change_log": {
            "master_cover_letter_path": str(template_path),
            "output_path": str(cover_path),
            **change_log,
        },
    }


def _has_structured_cover_letter_template(document: Document) -> bool:
    visible = [normalize_space(paragraph.text).lower() for paragraph in document.paragraphs if normalize_space(paragraph.text)]
    return (
        any(_looks_like_date_text(value) for value in visible)
        and any(value.startswith("dear ") for value in visible)
        and any(value.startswith(("re:", "subject:")) for value in visible)
        and any(value.startswith(("sincerely", "best regards", "kind regards", "regards")) for value in visible)
    )


def _has_cover_letter_stale_content(document: Document) -> bool:
    stale_markers = (
        "centralsquare",
        "software developer co-op",
        "remote - ontario",
        "remote, ontario",
        "8- or 12-month term",
        "8/12-month",
        "central square's technology initiatives",
        "hochitterry.mak@georgebrown.ca",
    )
    containers = [document.paragraphs]
    for section in document.sections:
        containers.extend([section.header.paragraphs, section.footer.paragraphs])
    return any(
        any(marker in normalize_space(paragraph.text).lower() for marker in stale_markers)
        for container in containers
        for paragraph in container
    )


def find_unreplaced_template_content(
    template_path: Path,
    generated: Document,
    profile: dict[str, str],
    preserved_texts: list[dict[str, Any]] | None = None,
) -> str:
    """Find exact source-template text that survived in body, headers, or footers."""
    try:
        source = Document(template_path)
    except (OSError, ValueError, zipfile.BadZipFile):
        return ""
    generated_text = {
        normalize_space(paragraph.text).lower()
        for paragraph in iter_document_paragraphs(generated)
        if normalize_space(paragraph.text)
    }
    allowed = {
        normalize_space(text(profile.get("name"))).lower(),
        normalize_space(text(profile.get("location"))).lower(),
        "hiring manager",
        "sincerely,",
        "best regards,",
        "kind regards,",
        "regards,",
    }
    preserved = {
        normalize_space(item.get("original", "")).lower()
        for item in (preserved_texts or [])
        if normalize_space(item.get("original", ""))
    }
    source_paragraphs = list(iter_document_paragraphs(source))
    subject_seen = False
    for paragraph in source_paragraphs:
        value = normalize_space(paragraph.text)
        lowered = value.lower()
        if not value or lowered in allowed or len(value) < 4:
            continue
        if lowered.startswith(("re:", "subject:")):
            subject_seen = True
            continue
        if not subject_seen:
            # The applicant contact and recipient address are intentionally
            # preserved source content, not stale body prose.
            continue
        if contains_contact_details(value) or _looks_like_date_text(lowered) or "{{" in value:
            continue
        if lowered in preserved:
            continue
        if lowered in generated_text:
            return value[:160]
    return ""


def build_generation_debug_payload(
    job_id: int,
    job: dict[str, Any],
    profile: dict[str, str],
    output: dict[str, Any],
    resume_result: dict[str, Any],
    cover_result: dict[str, Any],
    resume_path: Path,
    cover_path: Path,
) -> dict[str, Any]:
    tailoring_plan = output.get("tailoring_plan") or {}
    approved_records = output.get("approved_evidence_records") or []
    ranked_records = output.get("ranked_approved_evidence_records") or []
    selected_records = output.get("selected_approved_evidence_records") or []
    final_cover_letter_text = text(output.get("cover_letter", ""))
    if cover_path.is_file():
        try:
            rendered_cover = Document(cover_path)
            final_cover_letter_text = "\n".join(
                paragraph.text.strip()
                for paragraph in iter_document_paragraphs(rendered_cover)
                if paragraph.text.strip()
            )
            del rendered_cover
        except (OSError, ValueError, zipfile.BadZipFile):
            pass
    return {
        "job_id": job_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "job_hash": output.get("job_hash", ""),
        "candidate_evidence_hash": output.get("candidate_evidence_hash", ""),
        "approved_evidence_count": len(approved_records),
        "approved_evidence_ids": [clamp_int(item.get("id"), 0, 10**9) for item in approved_records if item.get("id") is not None],
        "ranked_approved_evidence_ids": [clamp_int(item.get("id"), 0, 10**9) for item in ranked_records if item.get("id") is not None],
        "selected_approved_evidence_ids": [clamp_int(item.get("id"), 0, 10**9) for item in selected_records if item.get("id") is not None],
        "matched_evidence_ids": [clamp_int(item.get("evidence_id"), 0, 10**9) for item in tailoring_plan.get("phrase_to_evidence_matches", []) if item.get("evidence_id")],
        "cover_letter_paragraphs": [paragraph for paragraph in final_cover_letter_text.split("\n\n") if paragraph],
        "final_cover_letter_text": final_cover_letter_text,
        "resume_bullets": output.get("resume_bullets", []),
        "resume_variants": tailoring_plan.get("resume_change_blocks", [])[:8],
        "approved_evidence_preview": [
            {
                "id": clamp_int(item.get("id"), 0, 10**9),
                "source_field": text(item.get("source_field")),
                "source_kind": text(item.get("source_kind")),
                "content": text(item.get("content")),
                "score": clamp_int(item.get("score"), -1000, 1000),
            }
            for item in selected_records
        ],
        "ollama": output.get("ollama_debug", {}),
        "resume_result": {
            "status": text(resume_result.get("status")),
            "error": text(resume_result.get("error")),
            "output_path": str(resume_path),
        },
        "cover_result": {
            "status": text(cover_result.get("status")),
            "error": text(cover_result.get("error")),
            "output_path": str(cover_path),
        },
        "profile_hash": build_candidate_evidence(profile)["hash"],
        "job_company": text(job.get("company")),
        "job_title": text(job.get("title")),
    }


def repair_cover_letter_document(
    document: Document,
    template_paragraphs: list[str],
    safe_sections: list[str],
    job: dict[str, Any],
    profile: dict[str, str],
) -> bool:
    repaired = False
    paragraphs = list(iter_document_paragraphs(document))
    section_map = build_cover_letter_section_map(profile, job, [], build_candidate_evidence(profile))
    for index, paragraph in enumerate(paragraphs):
        text_value = normalize_space(paragraph.text)
        if not text_value:
            continue
        if classify_keyword_dump_reason(text_value) is None and not _cover_letter_stale_visible_text(text_value):
            continue
        safe_replacement = safe_sections[index] if index < len(safe_sections) else ""
        if safe_replacement and classify_keyword_dump_reason(safe_replacement) is None and normalize_space(safe_replacement) != text_value:
            if replace_paragraph_exact(paragraph, paragraph.text, safe_replacement):
                repaired = True
                continue
        original_template = template_paragraphs[index] if index < len(template_paragraphs) else ""
        if original_template and normalize_space(original_template) != text_value:
            if replace_paragraph_exact(paragraph, paragraph.text, original_template):
                repaired = True
                continue
        if contains_contact_details(text_value) and replace_paragraph_exact(paragraph, paragraph.text, text(profile.get("name") or "")):
            repaired = True
            continue
        if _cover_letter_stale_visible_text(text_value) and replace_paragraph_exact(paragraph, paragraph.text, ""):
            repaired = True
    if repair_cover_letter_xml_text(document, section_map, job, profile):
        repaired = True
    if dedupe_cover_letter_roles(document, job, profile):
        repaired = True
    if ensure_cover_letter_signature(document, profile):
        repaired = True
    if dedupe_cover_letter_body_roles(document, profile):
        repaired = True
    return repaired


def repair_cover_letter_xml_text(document: Document, section_map: dict[str, str], job: dict[str, Any], profile: dict[str, str]) -> bool:
    repaired = False
    job_title = text(job.get("title")) or "the role"
    replacements = {
        "{{DATE}}": section_map.get("date", ""),
        "{{COMPANY}}": section_map.get("company", ""),
        "{{LOCATION}}": section_map.get("location", ""),
        "{{JOB_TITLE}}": job_title,
        "{{HIRING_MANAGER}}": f"{section_map.get('company', '')} Hiring Team".strip(),
        "{{OPENING_PARAGRAPH}}": section_map.get("opening", ""),
        "{{EXPERIENCE_PARAGRAPH}}": section_map.get("experience", ""),
        "{{FIT_PARAGRAPH}}": section_map.get("fit", ""),
        "{{CLOSING_PARAGRAPH}}": section_map.get("closing", ""),
        "CentralSquare Technologies": section_map.get("company", ""),
        "CentralSquare": section_map.get("company", ""),
        "Software Developer Co-op": job_title,
        "software developer co-op": job_title,
        "Remote - Ontario": section_map.get("location", ""),
        "Remote, Ontario": section_map.get("location", ""),
        "Remote – Ontario": section_map.get("location", ""),
        "Remote — Ontario": section_map.get("location", ""),
        "8- or 12-month term": "",
        "8/12-month placement": "",
        "8/12-month": "",
        "Hiring Manager": f"{section_map.get('company', '')} Hiring Team".strip(),
        "CentralSquare’s technology initiatives": section_map.get("company", ""),
        "CentralSquare's technology initiatives": section_map.get("company", ""),
        "CentralSquare Applicant": text(profile.get("name") or ""),
        "hochitterry.mak@georgebrown.ca": text(profile.get("name") or ""),
    }
    package = getattr(getattr(document, "part", None), "package", None)
    for part in getattr(package, "parts", []) if package is not None else []:
        partname = str(getattr(part, "partname", "")).lower()
        if not partname.endswith(".xml"):
            continue
        if not any(marker in partname for marker in ["/word/document.xml", "/word/header", "/word/footer"]):
            continue
        element = getattr(part, "element", None)
        if element is None:
            continue
        for text_node in element.xpath(".//w:t"):
            current = text_node.text or ""
            updated = current
            for old, new in replacements.items():
                if old and old in updated:
                    updated = updated.replace(old, new)
            if updated != current:
                text_node.text = updated
                repaired = True
    return repaired


def dedupe_cover_letter_roles(document: Document, job: dict[str, Any], profile: dict[str, str]) -> bool:
    repaired = False
    profile_name = text(profile.get("name") or "")
    paragraphs = list(iter_document_paragraphs(document))
    body_paragraph_count = len(document.paragraphs)
    seen_roles: set[str] = set()
    single_use_roles = {"date", "company", "location", "subject", "greeting", "opening", "experience", "fit", "closing", "signoff", "signature"}
    for index, paragraph in enumerate(paragraphs):
        text_value = normalize_space(paragraph.text)
        if not text_value:
            continue
        role = classify_cover_letter_paragraph_role(paragraph, index, len(paragraphs), profile_name)
        if (
            not role
            and profile_name
            and text_value.lower() == profile_name.lower()
            and index < body_paragraph_count
            and index >= max(0, body_paragraph_count - 3)
        ):
            role = "signature"
        if role in single_use_roles:
            if role in seen_roles:
                if replace_paragraph_exact(paragraph, paragraph.text, ""):
                    repaired = True
                continue
                seen_roles.add(role)
    return repaired


def ensure_cover_letter_signature(document: Document, profile: dict[str, str]) -> bool:
    profile_name = text(profile.get("name") or "")
    if not profile_name:
        return False
    paragraphs = list(document.paragraphs)
    if not paragraphs:
        return False
    last_paragraph = paragraphs[-1]
    if normalize_space(last_paragraph.text):
        return False
    return replace_paragraph_exact(last_paragraph, last_paragraph.text, profile_name)


def dedupe_cover_letter_body_roles(document: Document, profile: dict[str, str]) -> bool:
    repaired = False
    profile_name = text(profile.get("name") or "")
    paragraphs = list(document.paragraphs)
    seen_roles: set[str] = set()
    single_use_roles = {"date", "company", "location", "subject", "greeting", "opening", "experience", "fit", "closing", "signoff", "signature"}
    for index, paragraph in enumerate(paragraphs):
        text_value = normalize_space(paragraph.text)
        if not text_value:
            continue
        role = classify_cover_letter_paragraph_role(paragraph, index, len(paragraphs), profile_name)
        if role in single_use_roles:
            if role in seen_roles:
                if replace_paragraph_exact(paragraph, paragraph.text, ""):
                    repaired = True
                continue
            seen_roles.add(role)
    return repaired


def build_cover_letter_section_map(
    profile: dict[str, str],
    job: dict[str, Any],
    focus: list[str],
    candidate_evidence: dict[str, Any],
) -> dict[str, str]:
    company = text(job.get("company")) or "your team"
    location = text(job.get("location")) or ""
    title = text(job.get("title")) or "the role"
    job_text = " ".join(
        [
            text(job.get("title")),
            text(job.get("required_skills")),
            text(job.get("preferred_skills")),
            text(job.get("responsibilities")),
            text(job.get("job_description")),
        ]
    ).lower()
    supported_terms = matching_evidence_terms(job, candidate_evidence, limit=3)
    evidence_paragraphs = select_cover_letter_evidence(profile, job, [*focus, *supported_terms], candidate_evidence)
    evidence_paragraphs = [clean_cover_letter_evidence_sentence(item) for item in evidence_paragraphs if clean_cover_letter_evidence_sentence(item)]
    if not evidence_paragraphs:
        evidence_paragraphs = [select_concrete_evidence_sentence(candidate_evidence)] if select_concrete_evidence_sentence(candidate_evidence) else []
    concrete_example = evidence_paragraphs[0]
    supporting_example = evidence_paragraphs[1] if len(evidence_paragraphs) > 1 else ""
    if supported_terms:
        opening = f"I am pleased to apply for the {title} role at {company}. My experience with {short_join(supported_terms)} includes building and supporting software tools and data workflows relevant to this role."
    else:
        opening = f"I am pleased to apply for the {title} role at {company}. My background includes practical experience relevant to the responsibilities described in this posting."
    motivation = build_job_motivation(job, candidate_evidence)
    return {
        "date": format_cover_letter_date(date.today()),
        "company": company,
        "location": location,
        "title": title,
        "subject": f"Re: Application for {title}",
        "greeting": f"Dear {company} Hiring Team,",
        "opening": opening,
        "experience": as_first_person(concrete_example),
        "experience_secondary": as_first_person(supporting_example),
        "motivation": motivation,
        "fit": f"I would bring the same care to the work at {company}.",
        "closing": "Thank you for your time and consideration.",
        "signoff": "Sincerely,",
        "signature": text(profile.get("name") or ""),
        "applicant_email": text(profile.get("email") or ""),
        "applicant_phone": text(profile.get("phone") or ""),
        "applicant_location": text(profile.get("location") or ""),
    }


def build_job_motivation(job: dict[str, Any], candidate_evidence: dict[str, Any] | None = None) -> str:
    """Use only company or role context explicitly present in the current posting."""
    company = text(job.get("company")) or "the company"
    description = text(job.get("job_description"))
    company_lower = company.lower()
    for sentence in split_sentences(description):
        clean = normalize_space(sentence).rstrip(".")
        if company_lower not in clean.lower() or len(clean.split()) < 8:
            continue
        match = re.match(
            rf"^{re.escape(company)}(?:\s*\([^)]*\))?\s+((?:is|provides|develops|builds|offers|delivers)\s+.+)$",
            clean,
            flags=re.I,
        )
        if match:
            detail = normalize_space(match.group(1))
            return (
                f"I am particularly interested in {company} because the posting states that it {detail}. "
                "I would welcome the opportunity to contribute to that work in a collaborative engineering team."
            )
    if candidate_evidence:
        supported = matching_evidence_terms(job, candidate_evidence, limit=4)
        if supported:
            terms = short_join(supported)
            return (
                f"I am particularly interested in the opportunity at {company} because the posting emphasizes {terms}. "
                "That focus connects directly with my documented experience, and I would welcome the opportunity to contribute to the team."
            )
    return (
        "I am particularly interested in the opportunity to contribute to the responsibilities described in this posting. "
        "I would welcome the chance to support the team with careful, reliable work."
    )


def render_cover_letter_template_without_placeholders(document: Document, section_map: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    ordered_sections = [
        section_map["date"],
        section_map["company"],
        section_map["location"],
        section_map["greeting"],
        section_map["subject"],
        section_map["opening"],
        section_map["experience"],
        section_map["fit"],
        section_map["closing"],
        section_map["signoff"],
        section_map["signature"],
    ]
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    body_paragraphs = [paragraph for paragraph in document.paragraphs if normalize_space(paragraph.text)]
    for index, paragraph in enumerate(body_paragraphs[1:], start=1):
        if index - 1 >= len(ordered_sections):
            break
        original = paragraph.text
        replacement = ordered_sections[index - 1]
        if not replacement or normalize_space(original) == normalize_space(replacement):
            continue
        if replace_paragraph_text(paragraph, original, replacement):
            applied.append(
                {
                    "kind": "paragraph",
                    "original": original,
                    "replacement": replacement,
                    "matched_job_requirement": "template sequence",
                    "supporting_evidence": "",
                    "confidence": 80,
                    "validation_status": "passed",
                }
            )
        else:
            skipped.append({"kind": "paragraph", "original": original, "replacement": replacement, "reason": "Paragraph text did not match."})
    return {"applied": applied, "skipped": skipped, "template_mode": "structured_fallback"}


def paragraph_by_index_text(document: Document, index: int) -> str:
    paragraphs = list(document.paragraphs)
    return paragraphs[index].text if 0 <= index < len(paragraphs) else ""


def adapt_cover_letter_opening(original: str, section_map: dict[str, str]) -> str:
    """Change only the prior application's role and company in its opening."""
    target_title = section_map.get("title") or "the role"
    target_company = section_map.get("company") or "the company"
    pattern = re.compile(r"(apply for (?:the )?)(.+?)( position at )([^.!?]+)([.!?])", re.I)
    adapted = pattern.sub(lambda match: f"{match.group(1)}{target_title}{match.group(3)}{target_company}{match.group(5)}", original, count=1)
    if adapted == original:
        return section_map.get("opening", original)
    return adapted


def refresh_cover_letter_identity(
    document: Document,
    section_map: dict[str, str],
    applied: list[dict[str, Any]],
) -> None:
    """Refresh identity only when the selected profile is distinct."""
    nonempty = [(index, paragraph) for index, paragraph in enumerate(document.paragraphs) if normalize_space(paragraph.text)]
    if not nonempty or not section_map.get("signature"):
        return
    first_index, first = nonempty[0]
    if normalize_space(first.text).lower() != normalize_space(section_map["signature"]).lower():
        original = first.text
        if replace_paragraph_text(first, original, section_map["signature"]):
            applied.append({
                "kind": "identity",
                "original": original,
                "replacement": section_map["signature"],
                "changes": ["applicant name"],
                "reason": "Refreshed the selected distinct applicant identity.",
                "validation_status": "passed",
            })
    for index, paragraph in nonempty:
        value = normalize_space(paragraph.text)
        replacement = ""
        change = ""
        if "@" in value and section_map.get("applicant_email"):
            if replace_cover_letter_email(paragraph, section_map["applicant_email"]):
                applied.append({
                    "kind": "identity",
                    "original": value,
                    "replacement": section_map["applicant_email"],
                    "changes": ["applicant email", "hyperlink display text", "mailto target"],
                    "reason": "Replaced the complete selected applicant email hyperlink atomically.",
                    "validation_status": "passed",
                })
            continue
        elif re.search(r"\d[\d ()+.-]{6,}\d", value) and section_map.get("applicant_phone"):
            replacement, change = section_map["applicant_phone"], "applicant phone"
        if replacement and normalize_space(value) != normalize_space(replacement) and replace_paragraph_text(paragraph, paragraph.text, replacement):
            applied.append({
                "kind": "identity",
                "original": value,
                "replacement": replacement,
                "changes": [change],
                "reason": "Refreshed the selected distinct applicant identity.",
                "validation_status": "passed",
            })
    # Contact blocks can live in headers or tables. Handle those nodes too so
    # an old linked address cannot survive outside the main body paragraphs.
    for paragraph in iter_document_paragraphs(document):
        value = normalize_space(paragraph.text)
        if "@" not in value or not section_map.get("applicant_email"):
            continue
        if replace_cover_letter_email(paragraph, section_map["applicant_email"]):
            applied.append({
                "kind": "identity",
                "original": value,
                "replacement": section_map["applicant_email"],
                "changes": ["applicant email", "hyperlink display text", "mailto target"],
                "reason": "Replaced the complete selected applicant email hyperlink atomically.",
                "validation_status": "passed",
            })


def render_cover_letter_template_by_structure(document: Document, section_map: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Refresh a plain cover-letter template while preserving its paragraph layout."""
    paragraphs = list(document.paragraphs)
    nonempty = [(index, paragraph) for index, paragraph in enumerate(paragraphs) if normalize_space(paragraph.text)]
    if not nonempty:
        return {"applied": [], "skipped": [], "template_mode": "structured_fallback"}

    date_index = next((index for index, paragraph in nonempty if _looks_like_date_text(normalize_space(paragraph.text).lower())), None)
    subject_index = next(
        (index for index, paragraph in nonempty if normalize_space(paragraph.text).lower().startswith(("re:", "subject:"))),
        None,
    )
    greeting_index = next(
        (index for index, paragraph in nonempty if normalize_space(paragraph.text).lower().startswith("dear ")),
        None,
    )
    closing_index = next(
        (index for index, paragraph in nonempty if normalize_space(paragraph.text).lower().startswith(("thank you", "i would welcome", "i look forward", "i appreciate"))),
        None,
    )
    signoff_index = next(
        (index for index, paragraph in nonempty if normalize_space(paragraph.text).lower().startswith(("sincerely", "best regards", "kind regards", "regards"))),
        None,
    )
    if subject_index is None or greeting_index is None:
        return {"applied": [], "skipped": [], "template_mode": "structured_fallback"}

    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    replacements: dict[int, str] = {}
    if date_index is not None:
        replacements[date_index] = section_map["date"]
    replacements[greeting_index] = section_map["greeting"]
    replacements[subject_index] = section_map["subject"]
    if closing_index is not None:
        replacements[closing_index] = section_map["closing"]
    if signoff_index is not None:
        replacements[signoff_index] = section_map["signoff"]

    # Preserve the source contact block for the same applicant, but refresh
    # identity fields when a distinct reusable candidate profile is selected.
    first_content_index = next((index for index, _ in nonempty), None)
    if first_content_index is not None and section_map.get("signature"):
        source_name = normalize_space(paragraph_by_index_text(document, first_content_index))
        if source_name and source_name.lower() != normalize_space(section_map["signature"]).lower():
            replacements[first_content_index] = section_map["signature"]
    for index, paragraph in nonempty:
        value = normalize_space(paragraph.text)
        if "@" in value and section_map.get("applicant_email"):
            if replace_cover_letter_email(paragraph, section_map["applicant_email"]):
                applied.append({
                    "kind": "identity",
                    "original": value,
                    "replacement": section_map["applicant_email"],
                    "changes": ["applicant email", "hyperlink display text", "mailto target"],
                    "reason": "Replaced the complete selected applicant email hyperlink atomically.",
                    "validation_status": "passed",
                })
            continue
        elif re.search(r"\d[\d ()+.-]{6,}\d", value) and section_map.get("applicant_phone"):
            replacements[index] = section_map["applicant_phone"]

    # The address block is the nonempty content between the date and subject.
    address_indexes = [index for index, _ in nonempty if date_index is not None and date_index < index < subject_index]
    if len(address_indexes) >= 3:
        # Keep a recipient line such as "Hiring Manager" and refresh the
        # company/location lines that follow it.
        replacements[address_indexes[-2]] = section_map["company"]
        replacements[address_indexes[-1]] = section_map["location"]
    elif address_indexes:
        replacements[address_indexes[0]] = section_map["company"]
        if len(address_indexes) > 1:
            replacements[address_indexes[1]] = section_map["location"]

    body_indexes = [
        index
        for index, _ in nonempty
        if greeting_index < index
        and (closing_index is None or index < closing_index)
        and (signoff_index is None or index < signoff_index)
        and index not in replacements
    ]
    preserved_body: list[dict[str, Any]] = []
    body_replacements: dict[int, tuple[str, str]] = {}
    paragraph_by_index = dict(nonempty)
    if body_indexes:
        opening_index = body_indexes[0]
        opening_original = paragraph_by_index_text(document, opening_index)
        opening = adapt_cover_letter_opening(opening_original, section_map)
        body_replacements[opening_index] = (opening, "Updated the prior application title and company while preserving the source opening.")
    if len(body_indexes) > 1:
        motivation_index = body_indexes[-1]
        motivation_original = paragraph_by_index_text(document, motivation_index)
        body_replacements[motivation_index] = (
            section_map.get("motivation", section_map.get("fit", "")),
            "Replaced the prior employer specific motivation with job description grounded motivation.",
        )
    for index in body_indexes:
        if index not in body_replacements:
            original = paragraph_by_index_text(document, index)
            preserved_body.append(
                {
                    "original": original,
                    "replacement": original,
                    "changes": [],
                    "reason": "Preserved because the paragraph contains candidate evidence that remains factually appropriate.",
                }
            )
    for index, (replacement, reason) in body_replacements.items():
        if replacement:
            replacements[index] = replacement

    # Replace only body text. The first applicant name and contact block remain untouched;
    # the final name is refreshed when it is a distinct signature paragraph.
    if nonempty and signoff_index is not None:
        signature_candidates = [index for index, _ in nonempty if index > signoff_index]
        if signature_candidates:
            replacements[signature_candidates[0]] = section_map["signature"]

    for index, replacement in replacements.items():
        paragraph = paragraph_by_index.get(index)
        if paragraph is None or not replacement or normalize_space(paragraph.text) == normalize_space(replacement):
            continue
        original = paragraph.text
        if replace_paragraph_text(paragraph, original, replacement):
            body_reason = dict(body_replacements).get(index, ("", ""))[1]
            applied.append({
                "kind": "structured_paragraph",
                "original": original,
                "replacement": replacement,
                "changes": ["paragraph text"],
                "reason": body_reason or "Updated a document field required for this application.",
                "matched_job_requirement": "cover letter structure",
                "supporting_evidence": "approved candidate profile and job details",
                "confidence": 90,
                "validation_status": "passed",
            })
        else:
            skipped.append({"kind": "structured_paragraph", "original": original, "replacement": replacement, "reason": "Paragraph text did not match."})
    return {
        "applied": applied,
        "skipped": skipped,
        "preserved": preserved_body,
        "template_mode": "structured_template",
    }


def select_concrete_evidence_sentence(candidate_evidence: dict[str, Any]) -> str:
    sections = candidate_evidence.get("sections") or []
    fallback = ""
    for section in sections:
        if section.get("field") not in {"work_experience", "projects"}:
            continue
        for sentence in split_sentences(section.get("text", "")):
            clean = normalize_space(sentence)
            if not clean or len(clean.split()) < 8:
                continue
            if contains_contact_details(clean) or contains_resume_section_heading(clean) or is_resume_role_heading(clean):
                continue
            if classify_keyword_dump_reason(clean) is not None:
                continue
            if any(char.isdigit() for char in clean) or any(term in clean.lower() for term in ["built", "implemented", "designed", "managed", "maintained", "developed"]):
                return clean if clean.endswith(".") else f"{clean}."
            if not fallback:
                fallback = clean if clean.endswith(".") else f"{clean}."
    return fallback


def as_first_person(value: str) -> str:
    clean = normalize_space(value)
    if not clean:
        return ""
    if clean.lower().startswith("i "):
        return clean
    return f"I {clean[0].lower() + clean[1:]}"


def build_cover_letter_evidence_paragraphs(candidate_evidence: dict[str, Any]) -> list[str]:
    sentences: list[str] = []
    for section in candidate_evidence.get("sections", []):
        if section.get("field") not in {"work_experience", "projects"}:
            continue
        for sentence in split_sentences(section.get("text", "")):
            clean = normalize_space(sentence)
            clean = clean_cover_letter_evidence_sentence(clean)
            if not clean or len(clean.split()) < 8:
                continue
            if contains_contact_details(clean) or contains_resume_section_heading(clean) or is_resume_role_heading(clean):
                continue
            if classify_keyword_dump_reason(clean) is not None:
                continue
            sentences.append(clean if clean.endswith((".", "!", "?")) else f"{clean}.")
            if len(sentences) >= 3:
                break
        if len(sentences) >= 3:
            break
    if not sentences:
        fallback = select_concrete_evidence_sentence(candidate_evidence)
        return [fallback] if fallback else []
    if len(sentences) == 1:
        followup = select_concrete_evidence_sentence(candidate_evidence)
        if followup and followup != sentences[0]:
            sentences.append(followup)
    return [sentence for sentence in dict.fromkeys(sentences) if sentence]


def clean_cover_letter_evidence_sentence(value: str) -> str:
    """Remove flattened résumé headings that precede a supported achievement."""
    clean = normalize_space(value)
    match = re.search(
        r"\b(?:built|designed|developed|implemented|held|configured|added|integrated|used|consolidated)\b",
        clean,
        re.I,
    )
    if match and match.start() > 0:
        prefix = clean[: match.start()]
        if any(marker in prefix.lower() for marker in ("inc.", "co.", "developer", "engineer", "contract", "shopify", "git")):
            clean = clean[match.start() :]
    return normalize_space(clean)


def format_cover_letter_date(value: date) -> str:
    return value.strftime("%B %d, %Y").replace(" 0", " ")


def classify_cover_letter_paragraph_role(paragraph: Any, index: int, total: int, profile_name: str) -> str:
    paragraph_text = normalize_space(paragraph.text)
    lower = paragraph_text.lower()
    if not paragraph_text:
        return ""
    if "{{date}}" in lower or _looks_like_date_text(lower):
        return "date"
    if "{{company}}" in lower:
        return "company"
    if "{{location}}" in lower:
        return "location"
    if "{{job_title}}" in lower:
        return "subject"
    if "{{hiring_manager}}" in lower or lower.startswith("dear "):
        return "greeting"
    if "{{opening_paragraph}}" in lower:
        return "opening"
    if "{{experience_paragraph}}" in lower:
        return "experience"
    if "{{fit_paragraph}}" in lower:
        return "fit"
    if "{{closing_paragraph}}" in lower:
        return "closing"
    if lower.startswith(("thank you", "i would welcome", "i look forward", "i appreciate")):
        return "closing"
    if lower.startswith(("sincerely", "best regards", "regards", "kind regards", "with appreciation")):
        return "signoff"
    if profile_name and normalize_space(profile_name).lower() == lower and index >= max(0, total - 3):
        return "signature"
    if index >= max(0, total - 2) and len(paragraph_text.split()) <= 4 and not contains_contact_details(paragraph_text):
        return "signature"
    if index < 4 and (lower.startswith("re:") or lower.startswith("subject:") or "application" in lower):
        return "subject"
    return ""


def is_cover_letter_template_paragraph_editable(paragraph: Any, index: int) -> bool:
    paragraph_text = normalize_space(paragraph.text)
    if not paragraph_text:
        return False
    style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
    if style_name.lower().startswith("heading"):
        return False
    if index == 0 and len(paragraph_text.split()) <= 4 and not any(ch.isdigit() for ch in paragraph_text) and "{{" not in paragraph_text:
        return False
    return True


def _looks_like_date_text(value: str) -> bool:
    return bool(
        re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", value)
        and re.search(r"\b\d{1,2},?\s+\d{4}\b", value)
    )


def _replacement_for_cover_letter_role(roles: dict[str, str], role: str) -> str:
    return roles.get(role, "")


def apply_cover_letter_template(
    document: Document,
    job: dict[str, Any],
    profile: dict[str, str],
    output: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    tailoring_plan = output.get("tailoring_plan") or build_tailoring_plan(job, profile, output.get("semantic_match", {}))
    generated_sections = tailoring_plan.get("cover_letter_paragraphs") or []
    candidate_evidence = output.get("candidate_evidence") or build_candidate_evidence(profile)
    section_map = build_cover_letter_section_map(profile, job, list(output.get("supported_keywords", [])[:4]), candidate_evidence)
    has_placeholders = any(marker in paragraph.text for paragraph in iter_document_paragraphs(document) for marker in ("{{DATE}}", "{{COMPANY}}", "{{LOCATION}}", "{{JOB_TITLE}}", "{{HIRING_MANAGER}}", "{{OPENING_PARAGRAPH}}", "{{EXPERIENCE_PARAGRAPH}}", "{{FIT_PARAGRAPH}}", "{{CLOSING_PARAGRAPH}}"))
    if generated_sections and has_placeholders:
        if len(generated_sections) > 4:
            section_map["opening"] = generated_sections[4]
        if len(generated_sections) > 5:
            section_map["experience"] = generated_sections[5]
        if len(generated_sections) > 6:
            section_map["fit"] = generated_sections[6]
        if len(generated_sections) > 7:
            section_map["closing"] = generated_sections[7]
    replacements = {
        "{{DATE}}": section_map["date"],
        "{{COMPANY}}": section_map["company"],
        "{{LOCATION}}": section_map["location"],
        "{{JOB_TITLE}}": text(job.get("title")) or "the role",
        "{{HIRING_MANAGER}}": f"{section_map['company']} Hiring Team",
        "{{OPENING_PARAGRAPH}}": section_map["opening"],
        "{{EXPERIENCE_PARAGRAPH}}": section_map["experience"],
        "{{FIT_PARAGRAPH}}": section_map["fit"],
        "{{CLOSING_PARAGRAPH}}": section_map["closing"],
    }
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for paragraph in iter_document_paragraphs(document):
        original = paragraph.text
        if not original.strip():
            continue
        replacement = original
        replaced = False
        for placeholder, resolved in replacements.items():
            if placeholder in original:
                replacement = original.replace(placeholder, resolved)
                replaced = replace_paragraph_text(paragraph, original, replacement)
                if replaced:
                    applied.append(
                        {
                            "kind": "placeholder",
                            "original": original,
                            "replacement": replacement,
                            "matched_job_requirement": placeholder,
                            "supporting_evidence": "",
                            "confidence": 95,
                            "validation_status": "passed",
                        }
                    )
                else:
                    skipped.append({"kind": "placeholder", "original": original, "replacement": replacement, "reason": "Paragraph text did not match."})
                break
        if not replaced and any(marker in original for marker in replacements):
            skipped.append({"kind": "placeholder", "original": original, "replacement": replacement, "reason": "Template marker present but paragraph did not match."})
    refresh_cover_letter_identity(document, section_map, applied)
    if not has_placeholders:
        return render_cover_letter_template_by_structure(document, section_map)
    return {
        "applied": applied,
        "skipped": skipped,
        "template_mode": "placeholder_only",
        "summary": {
            "total_editable_paragraphs": len(list(iter_document_paragraphs(document))),
            "total_proposed_changes": len(applied) + len(skipped),
            "total_applied_changes": len(applied),
            "total_skipped_changes": len(skipped),
        },
    }


SUMMARY_HEADINGS = {
    "summary",
    "professional summary",
    "profile summary",
    "resume summary",
}

SKILLS_HEADINGS = {
    "skills",
    "technical skills",
    "core competencies",
    "skills & competencies",
    "competencies",
}

EXPERIENCE_HEADINGS = {
    "experience",
    "work experience",
    "professional experience",
    "employment history",
}

PROJECTS_HEADINGS = {
    "projects",
    "project experience",
    "selected projects",
    "technical projects",
}

RESUME_HEADING_TO_SECTION = {
    **{heading: "summary" for heading in SUMMARY_HEADINGS},
    **{heading: "skills" for heading in SKILLS_HEADINGS},
    **{heading: "experience" for heading in EXPERIENCE_HEADINGS},
    **{heading: "projects" for heading in PROJECTS_HEADINGS},
}


def build_resume_change_plan(
    document: Document,
    job: dict[str, Any],
    profile: dict[str, str],
    output: dict[str, Any],
) -> list[dict[str, Any]]:
    contexts = collect_resume_paragraph_contexts(document)
    candidate_evidence = build_candidate_evidence(profile)
    job_requirement = normalize_space(
        " ".join(
            [
                text(job.get("required_skills")),
                text(job.get("preferred_skills")),
                text(job.get("responsibilities")),
                text(job.get("job_description")),
                text(job.get("title")),
            ]
        )
    )
    tailoring_plan = output.get("tailoring_plan") or build_tailoring_plan(job, profile, output.get("semantic_match", {}))
    plan: list[dict[str, Any]] = []
    candidate_map: dict[str, dict[str, Any]] = {}

    summary_context = next((ctx for ctx in contexts if ctx["section"] == "summary" and ctx["editable"]), None)
    if summary_context is not None:
        summary_original = summary_context["text"]
        summary_replacement = summary_original
        summary_match = {
            "job_phrase": text(job.get("title")),
            "evidence_text": summary_original,
        }
        summary_replacement, summary_change = minimal_resume_substitution(summary_original, summary_match)
        summary_validation = validate_minimal_substitution(summary_original, summary_replacement, summary_match, candidate_evidence)
        if summary_validation.get("grounded"):
            candidate_map["summary"] = {
                "kind": "summary",
                "paragraph_type": "summary_paragraph",
                "section": "summary",
                "original": summary_original,
                "replacement": summary_replacement,
                "supporting_evidence": summary_original,
                "matched_job_requirement": text(job.get("title")),
                "confidence": 90,
                "validation_status": "pending",
                "priority": 2,
            }
        else:
            plan.append(
                {
                    "kind": "summary",
                    "paragraph_type": "summary_paragraph",
                    "section": "summary",
                    "original": summary_original,
                    "replacement": summary_original,
                    "supporting_evidence": summary_original,
                    "matched_job_requirement": text(job.get("title")),
                    "confidence": 0,
                    "validation_status": "skipped",
                    "reason": summary_validation.get("reason", "No safe minimal summary substitution."),
                }
            )
    else:
        plan.append(
            {
                "kind": "summary",
                "paragraph_type": "summary_paragraph",
                "section": "summary",
                "original": "",
                "replacement": "",
                "supporting_evidence": "",
                "matched_job_requirement": "",
                "confidence": 0,
                "validation_status": "skipped",
                "reason": "Skipped summary tailoring: no existing summary section",
                "priority": 2,
            }
        )

    skills_context = next((ctx for ctx in contexts if ctx["section"] == "skills" and ctx["editable"]), None)
    skills_block = next((item for item in tailoring_plan.get("resume_change_blocks", []) if item.get("section") == "skills"), None)
    if skills_context is not None:
        skill_pool = [
            skill.strip()
            for skill in re.split(r"[,;\n]+", str(profile.get("key_skills") or ""))
            if skill.strip()
        ]
        job_lower = job_requirement.lower()
        phrase_order = [str(phrase.get("phrase", "")).lower() for phrase in tailoring_plan.get("extracted_job_phrases", [])]
        supported_skills = [
            skill
            for skill in skill_pool
            if skill.lower() in job_lower
            or skill.lower() in candidate_evidence["full_text"].lower()
            or any(
                skill.lower() in str(phrase.get("phrase", "")).lower() or str(phrase.get("phrase", "")).lower() in skill.lower()
                for phrase in tailoring_plan.get("extracted_job_phrases", [])
            )
        ]
        if any(term in job_lower for term in ["aws", "linux", "testing", "debugging", "documentation", "collaboration", "database design"]):
            priority_terms = [
                "Python",
                "SQL",
                "AWS",
                "Linux",
                "testing",
                "debugging",
                "documentation",
                "collaboration",
                "Flask",
                "React",
                "cloud",
                "dashboards",
            ]
        else:
            priority_terms = [
                "Python",
                "Flask",
                "SQL",
                "React",
                "dashboards",
                "cloud",
            ]
        ordered_skills: list[str] = []
        for term in priority_terms:
            for skill in supported_skills:
                if skill in ordered_skills:
                    continue
                lower_skill = skill.lower()
                lower_term = term.lower()
                if lower_skill == lower_term or lower_term in lower_skill or lower_skill in lower_term:
                    ordered_skills.append(skill)
        for skill in supported_skills:
            if skill not in ordered_skills:
                ordered_skills.append(skill)
        supported_skills = ordered_skills
        if skills_block is not None:
            replacement = reorder_skills_text(skills_context["text"], supported_skills)
            confidence = clamp_int(skills_block.get("confidence"), 0, 100)
            supporting_evidence = text(skills_block.get("supporting_evidence"))
            matched_job_requirement = text(skills_block.get("matched_job_phrase"))
        else:
            replacement = reorder_skills_text(skills_context["text"], supported_skills)
            confidence = 70 if normalize_space(replacement) != normalize_space(skills_context["text"]) else 40
            supporting_evidence = ", ".join(supported_skills[:8])
            matched_job_requirement = "Supported skills already present in the saved profile and posting"
        if ":" in skills_context["text"]:
            prefix = skills_context["text"].split(":", 1)[0].strip() or "Skills"
            remainder = replacement.split(":", 1)[1].strip() if ":" in replacement else replacement.strip()
            replacement = f"{prefix}: {remainder}"
        elif not replacement.lower().startswith("skills:"):
            replacement = f"Skills: {replacement.strip()}"
        if is_cosmetic_only_change(skills_context["text"], replacement):
            plan.append(
                {
                    "kind": "skills",
                    "paragraph_type": "skills_paragraph",
                    "section": "skills",
                    "original": skills_context["text"],
                    "replacement": skills_context["text"],
                    "supporting_evidence": supporting_evidence,
                    "matched_job_requirement": matched_job_requirement,
                    "confidence": confidence,
                    "validation_status": "skipped",
                    "reason": "Cosmetic-only skill reordering was rejected.",
                    "priority": 3,
                }
            )
        elif normalize_space(replacement) != normalize_space(skills_context["text"]):
            candidate_map["skills"] = {
                "kind": "skills",
                "paragraph_type": "skills_paragraph",
                "section": "skills",
                "original": skills_context["text"],
                "replacement": replacement,
                "supporting_evidence": supporting_evidence,
                "matched_job_requirement": matched_job_requirement,
                "confidence": confidence,
                "validation_status": "pending",
                "priority": 3,
            }
        else:
            plan.append(
                {
                    "kind": "skills",
                    "paragraph_type": "skills_paragraph",
                    "section": "skills",
                    "original": skills_context["text"],
                    "replacement": skills_context["text"],
                    "supporting_evidence": supporting_evidence,
                    "matched_job_requirement": matched_job_requirement,
                    "confidence": confidence,
                    "validation_status": "skipped",
                    "reason": "No ATS benefit: skill order already matches the job-relevant priority.",
                    "priority": 3,
                }
            )

    for block in tailoring_plan.get("resume_change_blocks", []):
        original = normalize_space(text(block.get("original_text")))
        replacement = normalize_space(text(block.get("proposed_text")))
        confidence = clamp_int(block.get("confidence"), 0, 100)
        if not original or not replacement:
            continue
        context = next((ctx for ctx in contexts if normalize_space(ctx["text"]) == original and ctx["editable"]), None)
        if context is None:
            plan.append(
                {
                    "kind": "bullet",
                    "paragraph_type": "bullet_paragraph",
                    "section": text(block.get("section")),
                    "original": original,
                    "replacement": replacement,
                    "supporting_evidence": text(block.get("supporting_evidence")),
                    "matched_job_requirement": text(block.get("matched_job_phrase")),
                    "confidence": confidence,
                    "validation_status": "skipped",
                    "reason": "Exact text not found in an editable paragraph.",
                    "priority": 9,
                    "source": "shared-plan",
                }
            )
            continue
        if context["section"] not in {"experience", "projects"}:
            plan.append(
                {
                    "kind": "bullet",
                    "paragraph_type": "bullet_paragraph",
                    "section": context["section"],
                    "original": original,
                    "replacement": replacement,
                    "supporting_evidence": text(block.get("supporting_evidence")),
                    "matched_job_requirement": text(block.get("matched_job_phrase")),
                    "confidence": confidence,
                    "validation_status": "skipped",
                    "reason": "Protected paragraph.",
                    "priority": 9,
                    "source": "shared-plan",
                }
            )
            continue
        if confidence < 60:
            plan.append(
                {
                    "kind": "bullet",
                    "paragraph_type": "bullet_paragraph",
                    "section": context["section"],
                    "original": original,
                    "replacement": replacement,
                    "supporting_evidence": text(block.get("supporting_evidence")),
                    "matched_job_requirement": text(block.get("matched_job_phrase")),
                    "confidence": confidence,
                    "validation_status": "skipped",
                    "reason": "Low semantic relevance.",
                    "priority": 0 if context["section"] == "experience" else 1,
                    "source": "shared-plan",
                }
            )
            continue
        candidate_map[normalize_space(original)] = {
            "kind": "bullet",
            "paragraph_type": "bullet_paragraph",
            "section": context["section"],
            "original": original,
            "replacement": replacement,
            "supporting_evidence": text(block.get("supporting_evidence")),
            "matched_job_requirement": text(block.get("matched_job_phrase")),
            "confidence": confidence,
            "validation_status": "pending",
            "priority": 0 if context["section"] == "experience" else 1,
            "source": "shared-plan",
        }

    pending_candidates = sorted(
        candidate_map.values(),
        key=lambda item: (item["priority"], -int(item["confidence"]), item["section"], item["original"]),
    )
    selected_candidates = pending_candidates[:6]
    for item in pending_candidates[6:]:
        plan.append(
            {
                **item,
                "validation_status": "skipped",
                "reason": "Lower ranked than selected changes.",
            }
        )
    plan.extend(selected_candidates)
    return plan


def resume_change_confidence(original: str, replacement: str, requirement: str, evidence_text: str) -> int:
    original_terms = {term for term in extract_rewrite_terms(original)}
    replacement_terms = {term for term in extract_rewrite_terms(replacement)}
    requirement_terms = {term for term in extract_rewrite_terms(requirement)}
    evidence_terms = {term for term in extract_rewrite_terms(evidence_text)}
    shared_terms = (original_terms | replacement_terms) & (requirement_terms | evidence_terms)
    score = 55 + min(20, len(shared_terms) * 4)
    if any(term in replacement.lower() for term in ["database", "testing", "documentation", "collaboration", "python", "aws", "linux"]):
        score += 5
    length_ratio = len(replacement) / max(1, len(original))
    if 0.75 <= length_ratio <= 1.25:
        score += 5
    if len(shared_terms) >= 2:
        score += 5
    return clamp_int(score, 0, 100)


def extract_rewrite_terms(content: str) -> list[str]:
    return [
        term
        for term in re.findall(r"[A-Za-z][A-Za-z0-9+#.-]{1,}", content.lower())
        if term not in {"and", "the", "for", "with", "from", "that", "this", "into", "using", "built"}
    ]


def supporting_snippet_for_plan(candidate_evidence: dict[str, Any], output: dict[str, Any], job: dict[str, Any]) -> str:
    snippets = supporting_snippets(output.get("supported_keywords", [])[:4], candidate_evidence, limit=1)
    if snippets:
        return snippets[0]
    return text(job.get("job_description"))[:160]


def apply_resume_change_plan(document: Document, plan: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    paragraphs = list(iter_document_paragraphs(document))
    editable_paragraph_count = sum(
        1 for paragraph in paragraphs if any(
            [
                is_editable_resume_paragraph(paragraph, "summary"),
                is_editable_resume_paragraph(paragraph, "skills"),
                is_editable_resume_paragraph(paragraph, "bullet"),
            ]
        )
    )
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in plan:
        item = dict(item)
        if item.get("validation_status") == "skipped":
            skipped.append({**item, "applied": False, "skip_reason": item.get("reason", "Skipped.")})
            continue
        kind = item["kind"]
        if kind in {"summary", "skills"}:
            target = find_section_paragraph(paragraphs, SUMMARY_HEADINGS if kind == "summary" else SKILLS_HEADINGS)
            if target is None:
                skipped.append({**item, "applied": False, "skip_reason": f"No {kind} section found in master resume."})
                continue
            if kind == "summary" and not is_editable_resume_paragraph(target, "summary"):
                skipped.append({**item, "applied": False, "skip_reason": "Summary paragraph is protected or not editable."})
                continue
            if kind == "skills" and not is_editable_resume_paragraph(target, "skills"):
                skipped.append({**item, "applied": False, "skip_reason": "Skills paragraph is protected or not editable."})
                continue
            if replace_paragraph_exact(target, item["original"], item["replacement"]):
                applied.append({**item, "applied": True})
            else:
                skipped.append({**item, "applied": False, "skip_reason": "Exact paragraph text was not found."})
            continue

        matched = False
        for paragraph in paragraphs:
            if not is_editable_resume_paragraph(paragraph, "bullet"):
                continue
            if replace_paragraph_exact(paragraph, item["original"], item["replacement"]):
                applied.append({**item, "applied": True})
                matched = True
                break
        if not matched:
            skipped.append({**item, "applied": False, "skip_reason": "Exact bullet text was not found."})
    return {
        "summary": {
            "total_editable_paragraphs": editable_paragraph_count,
            "total_proposed_changes": len(plan),
            "total_applied_changes": len(applied),
            "total_skipped_changes": len(skipped),
        },
        "applied": applied,
        "skipped": skipped,
    }


def find_section_paragraph(paragraphs: list[Any], headings: set[str]) -> Any | None:
    for index, paragraph in enumerate(paragraphs):
        if not is_section_heading(paragraph, headings):
            continue
        for following in paragraphs[index + 1 :]:
            if normalize_space(following.text):
                return following
        return None
    return None


def is_section_heading(paragraph: Any, headings: set[str]) -> bool:
    text_value = normalize_space(paragraph.text).lower().rstrip(":")
    if not text_value:
        return False
    return text_value in headings


def paragraph_resume_section(paragraph: Any) -> str:
    text_value = normalize_space(paragraph.text).lower().rstrip(":")
    return RESUME_HEADING_TO_SECTION.get(text_value, "")


def collect_resume_paragraph_contexts(document: Document) -> list[dict[str, Any]]:
    contexts: list[dict[str, Any]] = []
    current_section = ""
    for paragraph in document.paragraphs:
        section = paragraph_resume_section(paragraph)
        if section:
            current_section = section
        paragraph_text = normalize_space(paragraph.text)
        style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
        is_bullet = style_name.lower().startswith("list") or paragraph_text.startswith(("-", "â€¢", "*"))
        editable = False
        if section:
            # The section label itself is metadata, not an editable entry.
            editable = False
        elif current_section == "summary":
            editable = is_editable_resume_paragraph(paragraph, "summary")
        elif current_section == "skills":
            editable = is_editable_resume_paragraph(paragraph, "skills")
        elif current_section in {"experience", "projects"} and is_bullet:
            editable = is_editable_resume_paragraph(paragraph, "bullet")
        contexts.append(
            {
                "paragraph": paragraph,
                "text": paragraph_text,
                "section": current_section,
                "style_name": style_name,
                "editable": editable,
                "is_bullet": is_bullet,
                "is_heading": bool(section),
            }
        )
    return contexts


def iter_document_paragraphs(document: Document) -> list[Any]:
    paragraphs: list[Any] = []
    for paragraph in document.paragraphs:
        paragraphs.append(paragraph)
    for table in document.tables:
        paragraphs.extend(iter_table_paragraphs(table))
    for section in document.sections:
        paragraphs.extend(iter_container_paragraphs(section.header))
        paragraphs.extend(iter_container_paragraphs(section.footer))
    return paragraphs


def iter_container_paragraphs(container: Any) -> list[Any]:
    paragraphs: list[Any] = []
    if hasattr(container, "paragraphs"):
        paragraphs.extend(list(container.paragraphs))
    if hasattr(container, "tables"):
        for table in container.tables:
            paragraphs.extend(iter_table_paragraphs(table))
    return paragraphs


def iter_table_paragraphs(table: Any) -> list[Any]:
    paragraphs: list[Any] = []
    for row in table.rows:
        for cell in row.cells:
            paragraphs.extend(iter_container_paragraphs(cell))
    return paragraphs


def replace_paragraph_exact(paragraph: Any, original: str, replacement: str) -> bool:
    if normalize_space(paragraph.text) != normalize_space(original):
        return False
    runs = list(paragraph.runs)
    if not runs:
        paragraph.add_run(replacement)
        return True
    first_run = next((run for run in runs if text(run.text)), runs[0])
    first_run.text = replacement
    for run in runs:
        if run is not first_run:
            run.text = ""
    return True


def replace_paragraph_text(paragraph: Any, original: str, replacement: str) -> bool:
    return replace_paragraph_exact(paragraph, original, replacement)


def is_editable_resume_paragraph(paragraph: Any, kind: str) -> bool:
    paragraph_text = normalize_space(paragraph.text)
    if not paragraph_text:
        return False
    style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
    if style_name.lower().startswith("heading"):
        return False
    if contains_contact_details(paragraph_text):
        return False
    if kind == "bullet":
        return style_name.lower().startswith("list") or paragraph_text.startswith(("-", "•", "*"))
    if kind in {"summary", "skills"}:
        return not paragraph_text.lower().startswith(("dear ", "sincerely", "best regards"))
    return True


def is_editable_cover_letter_paragraph(paragraph: Any) -> bool:
    paragraph_text = normalize_space(paragraph.text)
    if not paragraph_text:
        return False
    lower = paragraph_text.lower()
    style_name = getattr(getattr(paragraph, "style", None), "name", "") or ""
    if style_name.lower().startswith("heading"):
        return False
    if contains_resume_section_heading(paragraph_text) or contains_contact_details(paragraph_text):
        return False
    if lower.startswith(("dear ", "sincerely", "best regards", "regards", "thank you")):
        return False
    if "{{" in paragraph_text and "}}" in paragraph_text:
        return False
    if len(paragraph_text) <= 40 and len(paragraph_text.split()) <= 5 and "." not in paragraph_text and "," not in paragraph_text:
        return False
    return True


def reorder_skills_text(original: str, supported_skills: list[str]) -> str:
    text_value = original.strip()
    if not text_value:
        return text_value
    prefix = ""
    rest = text_value
    if ":" in text_value:
        prefix, rest = text_value.split(":", 1)
        prefix = prefix.strip()
        rest = rest.strip()
    items = [item.strip() for item in re.split(r"[,;|/]+", rest) if item.strip()]
    if not items:
        return text_value
    ordered: list[str] = []
    remaining = items[:]
    for supported in supported_skills:
        for item in list(remaining):
            if item.lower() == supported.lower() or contains_phrase(item, supported) or contains_phrase(supported, item):
                ordered.append(item)
                remaining.remove(item)
                break
    if not ordered:
        return text_value
    combined = ", ".join([*ordered, *remaining])
    return f"{prefix}: {combined}" if prefix else combined


def is_cosmetic_only_change(original: str, proposed: str) -> bool:
    original_tokens = re.findall(r"[a-z0-9]+", normalize_space(original).lower())
    proposed_tokens = re.findall(r"[a-z0-9]+", normalize_space(proposed).lower())
    if not original_tokens or not proposed_tokens:
        return False
    if original_tokens == proposed_tokens:
        return True
    return "".join(original_tokens) == "".join(proposed_tokens)


def safe_local_path(value: str) -> Path | None:
    raw = text(value)
    if not raw:
        return None
    try:
        path = Path(raw).resolve()
    except (OSError, RuntimeError):
        return None
    root = DATA_DIR.resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def save_master_resume_template(filename: str, content: bytes) -> Path:
    suffix = Path(filename).suffix.lower() or ".docx"
    stem = safe_filename(Path(filename).stem or "resume")
    folder = DATA_DIR / "resume_templates"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}_{uuid.uuid4().hex[:10]}{suffix}"
    path.write_bytes(content)
    return path


def save_master_cover_letter_template(filename: str, content: bytes) -> Path:
    suffix = Path(filename).suffix.lower() or ".docx"
    stem = safe_filename(Path(filename).stem or "cover_letter")
    folder = DATA_DIR / "cover_letter_templates"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}_{uuid.uuid4().hex[:10]}{suffix}"
    path.write_bytes(content)
    return path


def update_generation_status(
    job_id: int,
    resume_status: str,
    cover_status: str,
    resume_path: str,
    cover_path: str,
    generation_error: str,
    resume_error: str,
    cover_error: str,
    resume_warning: str = "",
    cover_warning: str = "",
) -> None:
    generated_at = datetime.now().isoformat(timespec="seconds") if resume_status == "generated" or cover_status == "generated" else ""
    profile_updated = text(load_profile().get("updated_at"))
    get_db().execute(
        """
        UPDATE jobs
        SET resume_generation_status = ?,
            cover_letter_generation_status = ?,
            resume_docx_path = ?,
            cover_letter_docx_path = ?,
            resume_generation_error = ?,
            cover_letter_generation_error = ?,
            cover_letter_generation_warning = ?,
            generation_error = ?,
            generated_at = ?,
            profile_updated_at = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        [
            resume_status,
            cover_status,
            resume_path,
            cover_path,
            resume_error,
            cover_error,
            cover_warning,
            generation_error,
            generated_at,
            profile_updated,
            job_id,
        ],
    )
    get_db().commit()


INCOMPATIBLE_COVER_TEMPLATE_TERMS = [
    "customer service",
    "customer-support",
    "retail",
    "supermarket",
    "cashier",
    "sales associate",
    "store manager",
    "food service",
    "restaurant",
    "hospitality",
    "merchandising",
    "inventory",
    "stockroom",
]

GENERIC_COVER_PHRASES = [
    "practical experience that aligns",
    "my background includes practical experience",
    "together, these examples",
    "my background lines up",
    "careful delivery matters",
    "staying true to my background",
    "reliability, documentation, and collaboration",
    "quality, clear communication, and steady delivery",
]


def write_docx(path: Path, title: str, body: str) -> None:
    document = Document()
    document.add_heading(title, level=1)
    for block in body.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            document.add_paragraph(lines[0])
        else:
            document.add_paragraph(lines[0])
            for line in lines[1:]:
                document.add_paragraph(line.lstrip("- "), style="List Bullet" if line.strip().startswith("-") else None)
    document.save(path)


def write_cover_letter_docx(path: Path, body: str) -> None:
    document = Document()
    for block in body.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            document.add_paragraph(lines[0])
        else:
            document.add_paragraph(lines[0])
            for line in lines[1:]:
                document.add_paragraph(line)
    document.save(path)


def detect_incompatible_cover_letter_template(document: Document) -> str | None:
    for paragraph in iter_document_paragraphs(document):
        content = normalize_space(paragraph.text).lower()
        if not content:
            continue
        if contains_resume_section_heading(content) or contains_contact_details(content):
            continue
        for term in INCOMPATIBLE_COVER_TEMPLATE_TERMS:
            if term in content:
                return f"Standard cover-letter formatting was used because the uploaded template contained incompatible role-specific content: {term}."
    return None


def validate_cover_letter_document(document: Document, job: dict[str, Any], profile: dict[str, str]) -> str | None:
    profile_name = normalize_space(text(profile.get("name") or ""))
    date_count = 0
    greeting_count = 0
    closing_count = 0
    signoff_count = 0
    signature_count = 0
    stale_terms = [
        "centralsquare",
        "centralsquare technologies",
        "software developer co-op",
        "remote - ontario",
        "8- or 12-month term",
        "8/12-month",
        "8 or 12 month",
        "hiring manager",
        "central square's technology initiatives",
        "postgraduate student",
        "grounded wording",
        "saved profile",
        "hochitterry.mak@georgebrown.ca",
        "ats-oriented language",
        "truthful, relevant detail",
    ]
    paragraphs = list(iter_document_paragraphs(document))
    body_paragraphs = list(document.paragraphs)
    body_markers = ["dear ", "i'm excited", "thank you", "sincerely", "i would welcome", "role at", "experience", "documentation"]

    stale_hit = find_cover_letter_stale_hit(document, stale_terms)
    if stale_hit is not None:
        return f"Stale template content remained after replacement: {stale_hit}"

    for index, paragraph in enumerate(body_paragraphs):
        content = normalize_space(paragraph.text)
        lower = content.lower()
        if not content:
            continue
        if _looks_like_date_text(lower):
            date_count += 1
        if lower.startswith("dear "):
            greeting_count += 1
        if lower.startswith(("thank you", "i would welcome", "i look forward", "i appreciate")):
            closing_count += 1
        if lower.startswith(("sincerely,", "best regards,", "regards,", "kind regards,", "with appreciation,")):
            signoff_count += 1
        if profile_name and lower == profile_name.lower() and index >= max(0, len(body_paragraphs) - 3):
            signature_count += 1

    if date_count > 1:
        return "Duplicate date lines remained after replacement."
    if greeting_count > 1:
        return "Duplicate greetings remained after replacement."
    if closing_count > 1:
        return "Duplicate closings remained after replacement."
    if signoff_count > 1:
        return "Duplicate closings remained after replacement."
    if signature_count > 1:
        return "Duplicate signature lines remained after replacement."

    for section in document.sections:
        for paragraph in iter_container_paragraphs(section.header):
            content = normalize_space(paragraph.text)
            lower = content.lower()
            if not content or contains_contact_details(content):
                continue
            if len(content.split()) >= 10 and any(marker in lower for marker in body_markers):
                return "Body text leaked into the header."
    return None


def find_cover_letter_stale_hit(document: Document, stale_terms: list[str]) -> str | None:
    visible_locations = []
    for index, paragraph in enumerate(document.paragraphs):
        content = normalize_space(paragraph.text)
        lower = content.lower()
        if not content:
            continue
        for term in stale_terms:
            if term in lower:
                visible_locations.append(f"body paragraph {index + 1}")
                return f"{term} in {visible_locations[-1]}"

    for section_index, section in enumerate(document.sections, start=1):
        for paragraph_index, paragraph in enumerate(section.header.paragraphs, start=1):
            content = normalize_space(paragraph.text).lower()
            if not content:
                continue
            for term in stale_terms:
                if term in content:
                    return f"{term} in header section {section_index} paragraph {paragraph_index}"
        for paragraph_index, paragraph in enumerate(section.footer.paragraphs, start=1):
            content = normalize_space(paragraph.text).lower()
            if not content:
                continue
            for term in stale_terms:
                if term in content:
                    return f"{term} in footer section {section_index} paragraph {paragraph_index}"

    package = getattr(getattr(document, "part", None), "package", None)
    parts = getattr(package, "parts", []) if package is not None else []
    for part in parts:
        partname = str(getattr(part, "partname", ""))
        if not partname.endswith(".xml"):
            continue
        blob = getattr(part, "blob", b"")
        if not blob:
            continue
        try:
            text = blob.decode("utf-8", errors="ignore").lower()
        except Exception:
            continue
        for term in stale_terms:
            idx = text.find(term)
            if idx == -1:
                continue
            if "docprops" in partname.lower():
                location = f"metadata part {partname.lstrip('/')}"
            elif "customxml" in partname.lower():
                location = f"custom XML part {partname}"
            elif "header" in partname.lower():
                location = f"header XML part {partname}"
            elif "footer" in partname.lower():
                location = f"footer XML part {partname}"
            elif "document.xml" in partname.lower():
                snippet = text[max(0, idx - 120) : idx + 120]
                if "txbxcontent" in snippet or "textbox" in snippet or "shape" in snippet:
                    location = f"text box or shape content in {partname}"
                else:
                    location = f"XML part {partname}"
            else:
                location = f"XML part {partname}"
            return f"{term} in {location.lstrip('/')}"
    return None


def _cover_letter_stale_visible_text(content: str) -> bool:
    lower = normalize_space(content).lower()
    if not lower:
        return False
    stale_terms = [
        "centralsquare",
        "centralsquare technologies",
        "software developer co-op",
        "remote - ontario",
        "remote, ontario",
        "8- or 12-month term",
        "8/12-month",
        "8 or 12 month",
        "hiring manager",
        "central square's technology initiatives",
        "hochitterry.mak@georgebrown.ca",
    ]
    return any(term in lower for term in stale_terms)


def safe_filename(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    cleaned = re.sub(r"_+", "_", cleaned)
    return (cleaned or "document")[:160]


def download_shortlist_document(job_id: int, kind: str) -> Response:
    row = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
    if row is None:
        return jsonify({"error": "Job not found"}), 404
    job = job_to_dict(row)
    status_field = "resume_generation_status" if kind == "resume" else "cover_letter_generation_status"
    if str(job.get(status_field, "")).startswith("Outdated"):
        return jsonify({"error": "Outdated — regenerate using current profile"}), 409
    field = "resume_docx_path" if kind == "resume" else "cover_letter_docx_path"
    path = safe_generated_path(job.get(field))
    if path is None or not path.exists():
        return jsonify({"error": "Generated document is unavailable"}), 404
    return send_file(
        path,
        as_attachment=True,
        download_name=secure_filename(path.name) or "document.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


def safe_generated_path(value: Any) -> Path | None:
    raw = text(value)
    if not raw:
        return None
    root = generated_applications_dir().resolve()
    path = Path(raw).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def safe_preparation_artifact_path(value: Any) -> Path | None:
    raw = text(value)
    if not raw:
        return None
    path = Path(raw).resolve()
    roots = [generated_applications_dir().resolve(), (DATA_DIR / "application_preparations").resolve()]
    if any(path == root or root in path.parents for root in roots):
        return path
    return None


def build_preparation_pdf_preview(item_id: int, kind: str, source: Path, content: bytes | None = None) -> dict[str, Any]:
    """Export one exact package DOCX and cache the PDF by its content hash."""
    content = content if content is not None else source.read_bytes()
    content_hash = hashlib.sha256(content).hexdigest()
    cache_path = DATA_DIR / "application_preparation_previews" / str(item_id) / f"{kind}-{content_hash}.pdf"
    if cache_path.is_file() and cache_path.stat().st_size > 0:
        return {"available": True, "path": str(cache_path), "content_hash": content_hash, "cached": True}
    exported = export_docx_to_pdf(source, cache_path)
    if not exported.get("available") or not cache_path.is_file() or cache_path.stat().st_size == 0:
        return {"available": False, "reason": text(exported.get("reason")) or "Microsoft Word PDF export is unavailable.", "content_hash": content_hash, "cached": False}
    if hashlib.sha256(source.read_bytes()).hexdigest() != content_hash:
        try:
            cache_path.unlink()
        except OSError:
            pass
        return {"available": False, "reason": "The package document changed while its PDF preview was generated. Refresh and try again.", "content_hash": content_hash, "cached": False}
    return {"available": True, "path": str(cache_path), "content_hash": content_hash, "cached": False}


def dedupe_keys(job: dict[str, Any], source_job_id: Any = "") -> set[str]:
    keys = set()
    source_id = normalize_dedupe_text(source_job_id)
    for field in ["url", "application_url"]:
        canonical = canonical_url(text(job.get(field)))
        if canonical:
            keys.add(f"url:{canonical}")
    composite = "|".join(
        [
            normalize_dedupe_company(job.get("company")),
            normalize_dedupe_text(job.get("title")),
            normalize_dedupe_location(job.get("location")),
        ]
    )
    if composite.replace("|", ""):
        keys.add(f"ctl:{composite}")
    source = normalize_dedupe_text(job.get("source"))
    if source_id:
        keys.add(f"source:{source}:{source_id}")
    return keys


def source_link_values(job: dict[str, Any]) -> set[str]:
    """Return canonical URLs from both primary fields and persisted aliases."""
    values = {
        canonical_url(text(job.get(field)))
        for field in ("url", "application_url")
    }
    for item in parse_json_values(job.get("source_links_json", job.get("source_links", []))):
        value = text(item.get("url")) if isinstance(item, dict) else text(item)
        values.add(canonical_url(value))
    return values - {""}


def job_source_aliases(job: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Build durable, indexed aliases without treating title similarity as identity."""
    aliases: set[tuple[str, str, str]] = set()
    for value in source_link_values(job):
        aliases.add(("canonical_url", value, value))
    source = normalize_dedupe_text(job.get("source"))
    source_id = normalize_space(text(job.get("source_job_id")))
    if source and source_id:
        aliases.add(("source_identity", f"{source}:{source_id}", source_id))
    return sorted(aliases)


def sync_job_source_aliases(db: sqlite3.Connection, job_id: int, job: dict[str, Any] | sqlite3.Row) -> None:
    for alias_type, alias_value, raw_value in job_source_aliases(dict(job)):
        db.execute(
            "INSERT OR IGNORE INTO job_source_aliases(job_id, alias_type, alias_value, raw_value) VALUES (?, ?, ?, ?)",
            [int(job_id), alias_type, alias_value, raw_value],
        )


def rebuild_job_source_aliases(db: sqlite3.Connection) -> None:
    """Backfill the additive alias index for existing databases safely."""
    rows = db.execute("SELECT * FROM jobs").fetchall()
    for row in rows:
        sync_job_source_aliases(db, int(row["id"]), row)
    db.commit()


def dedupe_match(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Match vacancies conservatively across providers.

    A verified source identifier is authoritative within a provider.  When
    two providers expose different identifiers, a shared canonical URL is the
    only automatic cross-source proof; company/title/location alone is not
    enough because employers can advertise concurrent vacancies with the same
    wording.
    """
    first_profile = clamp_int(first.get("candidate_profile_id"), 0, 10**9)
    second_profile = clamp_int(second.get("candidate_profile_id"), 0, 10**9)
    if first_profile and second_profile and first_profile != second_profile:
        return False
    first_req, second_req = vacancy_requisition_token(first), vacancy_requisition_token(second)
    # A provider-specific application URL is the strongest cross-source
    # identity available. It remains authoritative when providers expose
    # different opaque IDs for the same application target.
    if (source_link_values(first) - {""}) & (source_link_values(second) - {""}):
        return True
    if first_req and second_req and first_req != second_req:
        return False
    first_workplace = normalize_dedupe_location(first.get("workplace_address") or first.get("workplace_postal_code"))
    second_workplace = normalize_dedupe_location(second.get("workplace_address") or second.get("workplace_postal_code"))
    if first_workplace and second_workplace and not geographic_location_compatible(first_workplace, second_workplace):
        return False
    if first_req and second_req and first_req == second_req:
        same_context = (
            employer_identity_compatible(first.get("company"), second.get("company"))
            and normalize_dedupe_title(first.get("title")) == normalize_dedupe_title(second.get("title"))
            and geographic_location_compatible(first.get("location"), second.get("location"))
        )
        if same_context:
            return True
    # ATS requisition identifiers are opaque and case-sensitive. Normalize
    # surrounding whitespace only; lowercasing can merge distinct IDs.
    first_id = normalize_space(text(first.get("source_job_id")))
    second_id = normalize_space(text(second.get("source_job_id")))
    first_source = normalize_dedupe_text(first.get("source"))
    second_source = normalize_dedupe_text(second.get("source"))
    if first_id and second_id and first_source and first_source == second_source:
        return first_id == second_id
    if bool(first_id) != bool(second_id):
        # A provider supplied a verified requisition ID while the other row
        # did not.  Company/title/location is insufficient evidence to merge
        # that provider vacancy into a profileless/manual row.
        return False
    if first_id and second_id and first_id != second_id:
        return False
    return bool(dedupe_keys(first, first_id) & dedupe_keys(second, second_id) & {
        key for key in dedupe_keys(first, first_id) if key.startswith("ctl:")
    })


def vacancy_requisition_token(job: dict[str, Any]) -> str:
    """Extract only explicit requisition markers; opaque provider IDs stay distinct."""
    # URLs frequently contain provider routing slugs that only look like a
    # requisition number.  Treat only an explicit provider identifier as
    # requisition evidence; URL identity is handled separately by
    # ``source_link_values``.
    values = [text(job.get("requisition_id")), text(job.get("source_job_id"))]
    pattern = re.compile(r"^(?:requisition|req|jobid|job[-_ ]?id)[=: /_-]+([a-z0-9]+(?:[-_][a-z0-9]+)*)$", re.I)
    for value in values:
        match = pattern.search(value)
        if match:
            return normalize_dedupe_text(match.group(1))
    return ""


def vacancy_identity_pair(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Classify identity evidence without treating title similarity as proof."""
    if normalize_dedupe_text(first.get("source")) == normalize_dedupe_text(second.get("source")):
        return {"identity": "separate", "confidence": 0, "evidence": ["same_source"]}
    first_req, second_req = vacancy_requisition_token(first), vacancy_requisition_token(second)
    if first_req and second_req and first_req != second_req:
        return {"identity": "separate", "confidence": 0, "evidence": ["conflicting_requisition_ids"]}
    first_workplace = normalize_dedupe_location(first.get("workplace_address") or first.get("workplace_postal_code"))
    second_workplace = normalize_dedupe_location(second.get("workplace_address") or second.get("workplace_postal_code"))
    if first_workplace and second_workplace and not geographic_location_compatible(first_workplace, second_workplace):
        return {"identity": "separate", "confidence": 0, "evidence": ["conflicting_workplaces"]}
    urls_shared = bool(source_link_values(first) & source_link_values(second))
    if urls_shared:
        return {"identity": "strong", "confidence": 1.0, "evidence": ["shared_canonical_url"]}
    same_context = (
        employer_identity_compatible(first.get("company"), second.get("company"))
        and normalize_dedupe_title(first.get("title")) == normalize_dedupe_title(second.get("title"))
        and geographic_location_compatible(first.get("location"), second.get("location"))
    )
    if not same_context:
        return {"identity": "separate", "confidence": 0, "evidence": ["different_context"]}
    left = normalize_dedupe_text(first.get("job_description"))
    right = normalize_dedupe_text(second.get("job_description"))
    score = difflib.SequenceMatcher(None, left, right).ratio() if left and right else 0
    first_salary = determine_salary(first)
    second_salary = determine_salary(second)
    first_min = float(first_salary.get("salary_min") or 0)
    second_min = float(second_salary.get("salary_min") or 0)
    if first_min and second_min and abs(first_min - second_min) > max(first_min, second_min) * 0.35:
        return {"identity": "separate", "confidence": round(score, 3), "evidence": ["conflicting_salary"]}
    if len(left) >= 120 and len(right) >= 120 and score >= 0.90:
        return {"identity": "strong", "confidence": round(score, 3), "evidence": ["same_employer_title_location", "description_similarity"]}
    if score >= 0.65 or (same_context and (left or right)):
        return {"identity": "uncertain", "confidence": round(score, 3), "evidence": ["same_employer_title_location", "similarity_requires_review"]}
    return {"identity": "separate", "confidence": round(score, 3), "evidence": ["insufficient_identity_evidence"]}


def reconciliation_decision_conflicts(job_ids: Iterable[int]) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Collect applicant decisions consistently for strong and uncertain proposals."""
    ids = sorted({int(job_id) for job_id in job_ids if int(job_id or 0) > 0})
    if not ids:
        return {}, []
    states = query_db(
        f"SELECT job_id, applicant_profile_id, state, date_applied FROM discovery_applicant_states WHERE job_id IN ({','.join('?' for _ in ids)}) ORDER BY applicant_profile_id, job_id",
        ids,
    )
    decisions: dict[str, list[dict[str, Any]]] = {}
    for state in states:
        decisions.setdefault(str(state["applicant_profile_id"]), []).append({"job_id": int(state["job_id"]), "state": text(state["state"]), "date_applied": text(state["date_applied"])})
    conflicts = []
    for profile, profile_decisions in decisions.items():
        distinct = {item["state"] for item in profile_decisions if item["state"]}
        if len(distinct) > 1:
            conflicts.append({"conflict_key": f"{profile}:{','.join(map(str, ids))}", "applicant_profile_id": int(profile), "job_ids": ids, "decisions": profile_decisions})
    return decisions, conflicts


def reconciliation_state_fingerprint(job_ids: Iterable[int]) -> str:
    ids = sorted({int(job_id) for job_id in job_ids if int(job_id or 0) > 0})
    if not ids:
        return hashlib.sha256(b"empty").hexdigest()
    jobs, states = [], []
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        placeholders = ",".join("?" for _ in batch)
        jobs.extend(query_db(f"SELECT id, updated_at, canonical_job_id, source_links_json FROM jobs WHERE id IN ({placeholders}) ORDER BY id", batch))
        states.extend(query_db(f"SELECT job_id, applicant_profile_id, state, date_applied, updated_at, decision_revision FROM discovery_applicant_states WHERE job_id IN ({placeholders}) ORDER BY job_id, applicant_profile_id", batch))
    payload = {"jobs": [dict(row) for row in jobs], "states": [dict(row) for row in states]}
    return hashlib.sha256(dumps_json(payload, sort_keys=True).encode("utf-8")).hexdigest()


_LAST_RECONCILIATION_STATS: dict[str, Any] = {}


def reconciliation_candidate_groups(applicant_profile_id: int = 0) -> list[dict[str, Any]]:
    """Build bounded cross-source groups using URL/context blocking, never O(n²)."""
    rows = query_db("SELECT * FROM jobs WHERE canonical_job_id = 0 OR canonical_job_id = '' ORDER BY id")
    records = [dict(row) for row in rows if not applicant_profile_id or int(dict(row).get("candidate_profile_id") or 0) in {0, applicant_profile_id}]
    by_block: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    by_url: dict[str, list[dict[str, Any]]] = {}
    for item in records:
        # Location is deliberately excluded from the blocking key. Provider
        # strings such as “Toronto, ON, Canada” and “Toronto, Canada” are
        # compatible evidence and must reach the identity comparison stage.
        block = (normalize_dedupe_company(item.get("company")), normalize_dedupe_text(item.get("title")))
        if all(block):
            by_block.setdefault(block, []).append(item)
        for url in source_link_values(item):
            by_url.setdefault(url, []).append(item)
    pairs: dict[tuple[int, int], dict[str, Any]] = {}
    comparison_count = 0
    max_block = 250
    incomplete_blocks = 0
    comparison_buckets = []
    for bucket in by_url.values():
        if len(bucket) > max_block:
            incomplete_blocks += 1
            comparison_buckets.append(bucket[:max_block])
        else:
            comparison_buckets.append(bucket)
    for bucket in by_block.values():
        if len(bucket) <= max_block:
            comparison_buckets.append(bucket)
            continue
        # Split large generic blocks by explicit requisition or a stable
        # description prefix.  This keeps equivalent postings beyond the old
        # first-250 cutoff discoverable while reporting genuinely ambiguous
        # oversized buckets as incomplete rather than silently dropping them.
        subgroups: dict[str, list[dict[str, Any]]] = {}
        for item in bucket:
            key = vacancy_requisition_token(item) or normalize_dedupe_text(item.get("job_description"))[:180]
            subgroups.setdefault(key, []).append(item)
        for subgroup in subgroups.values():
            if len(subgroup) > max_block:
                incomplete_blocks += 1
                comparison_buckets.append(subgroup[:max_block])
            else:
                comparison_buckets.append(subgroup)
    for bucket in comparison_buckets:
        for index, left in enumerate(bucket):
            for right in bucket[index + 1:]:
                comparison_count += 1
                key = tuple(sorted((int(left["id"]), int(right["id"]))))
                if key in pairs:
                    continue
                evidence = vacancy_identity_pair(left, right)
                if evidence["identity"] != "separate":
                    pairs[key] = {"left": left, "right": right, **evidence}
    parent: dict[int, int] = {int(item["id"]): int(item["id"]) for item in records}
    def root(value: int) -> int:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value
    for pair in pairs.values():
        if pair["identity"] == "strong":
            left_id, right_id = int(pair["left"]["id"]), int(pair["right"]["id"])
            parent[root(right_id)] = root(left_id)
    pairs_by_member: dict[int, list[dict[str, Any]]] = {}
    for pair in pairs.values():
        pairs_by_member.setdefault(int(pair["left"]["id"]), []).append(pair)
        pairs_by_member.setdefault(int(pair["right"]["id"]), []).append(pair)
    grouped: dict[int, list[dict[str, Any]]] = {}
    for item in records:
        grouped.setdefault(root(int(item["id"])), []).append(item)
    candidates: list[dict[str, Any]] = []
    for members in grouped.values():
        if len(members) < 2:
            continue
        member_ids = sorted(int(item["id"]) for item in members)
        pair_evidence_map = {}
        for member_id in member_ids:
            for pair in pairs_by_member.get(member_id, []):
                if int(pair["left"]["id"]) in member_ids and int(pair["right"]["id"]) in member_ids:
                    pair_evidence_map[tuple(sorted((int(pair["left"]["id"]), int(pair["right"]["id"]))))] = pair
        pair_evidence = list(pair_evidence_map.values())
        expected_pairs = len(member_ids) * (len(member_ids) - 1) // 2
        complete_strong_clique = len(pair_evidence) == expected_pairs and all(pair["identity"] == "strong" for pair in pair_evidence)
        if not complete_strong_clique and len(members) > 2:
            # Do not let A≈B and B≈C manufacture A≈C.  The whole component is
            # exposed as contradictory review evidence and cannot be applied.
            candidates.append({
                "job_ids": member_ids, "canonical_job_id": member_ids[0],
                "confidence": min(float(pair["confidence"]) for pair in pair_evidence),
                "evidence": sorted({e for pair in pair_evidence for e in pair["evidence"]} | {"non_transitive_identity"}),
                "sources": sorted({text(item["source"]) for item in members}),
                "source_job_ids": sorted({text(item["source_job_id"]) for item in members}),
                "urls": sorted({url for item in members for url in source_link_values(item)}),
                "identity_status": "contradictory", "requires_review": True, "decision_conflicts": reconciliation_decision_conflicts(member_ids)[1],
            })
            continue
        strong = complete_strong_clique and bool(pair_evidence)
        _decisions, conflicts = reconciliation_decision_conflicts(member_ids)
        candidates.append({
            "job_ids": member_ids, "canonical_job_id": min(member_ids),
            "confidence": min(float(pair["confidence"]) for pair in pair_evidence),
            "evidence": sorted({e for pair in pair_evidence for e in pair["evidence"]}),
            "sources": sorted({text(item["source"]) for item in members}),
            "source_job_ids": sorted({text(item["source_job_id"]) for item in members}),
            "urls": sorted({url for item in members for url in source_link_values(item)}),
            "identity_status": "strong" if strong and not conflicts else "uncertain",
            "requires_review": not strong or bool(conflicts),
            "decision_conflicts": conflicts,
        })
    represented = {tuple(candidate["job_ids"]) for candidate in candidates}
    for pair in pairs.values():
        if pair["identity"] != "uncertain":
            continue
        ids = sorted((int(pair["left"]["id"]), int(pair["right"]["id"])))
        if tuple(ids) in represented:
            continue
        candidates.append({
            "job_ids": ids,
            "canonical_job_id": ids[0],
            "confidence": float(pair["confidence"]),
            "evidence": pair["evidence"],
            "sources": sorted({text(pair["left"]["source"]), text(pair["right"]["source"])}),
            "source_job_ids": sorted({text(pair["left"]["source_job_id"]), text(pair["right"]["source_job_id"])}),
            "urls": sorted(source_link_values(pair["left"]) | source_link_values(pair["right"])),
            "identity_status": "uncertain",
            "requires_review": True,
            "decision_conflicts": reconciliation_decision_conflicts(ids)[1],
        })
    _LAST_RECONCILIATION_STATS.clear()
    _LAST_RECONCILIATION_STATS.update({"records": len(records), "comparisons": comparison_count, "candidate_count": len(candidates), "max_block": max_block, "incomplete_blocks": incomplete_blocks, "coverage_complete": incomplete_blocks == 0})
    return candidates


def canonical_url(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value.strip())
    tracking = {"source", "ref", "referrer", "referral", "recruiter", "gh_src", "trk", "from", "campaign"}
    query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in tracking]
    path = parts.path.rstrip("/") or "/"
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunsplit((parts.scheme.lower(), host, path, urlencode(query), "")).rstrip("/")


def normalize_dedupe_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text(value).lower()).strip()


def normalize_dedupe_title(value: Any) -> str:
    """Normalize provider title punctuation and harmless token ordering."""
    return " ".join(sorted(normalize_dedupe_text(value).split()))


def normalize_dedupe_company(value: Any) -> str:
    normalized = normalize_dedupe_text(value)
    normalized = re.sub(r"\b(?:incorporated|inc|corporation|corp|limited|ltd|llc|co|company|plc)\b", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    # Common employer trading-name variants are identity aliases, not a new
    # requisition signal.  The vacancy evidence rules still require title,
    # location and description/requisition support before merging.
    aliases = {
        "amazon web services": "amazon",
        "microsoft corporation": "microsoft",
        "microsoft canada": "microsoft",
        "rbc royal bank": "royal bank of canada",
        "healthcare of ontario pension plan": "hoopp",
        "hoopp": "hoopp",
        "td bank": "td",
        "td canada trust": "td",
        "toronto dominion bank": "td",
        "university health network": "uhn",
        "priceline com": "priceline",
        "pricelinecom": "priceline",
        "yuja inc": "yuja",
        "prolucid technologies": "prolucid",
        "microart systems": "microart",
        "citibank": "citi",
        "citi bank": "citi",
        "scotiabank canada": "scotiabank",
        "aon canada": "aon",
        "symcor services": "symcor",
    }
    return aliases.get(normalized, normalized)


def normalize_dedupe_location(value: Any) -> str:
    normalized = normalize_dedupe_text(value)
    normalized = re.sub(r"\b(?:canada|ca)\b", " ", normalized)
    replacements = {
        "ontario": "on", "quebec": "qc", "alberta": "ab", "british columbia": "bc",
        "manitoba": "mb", "saskatchewan": "sk", "nova scotia": "ns", "new brunswick": "nb",
        "newfoundland and labrador": "nl", "prince edward island": "pe",
    }
    for name, code in replacements.items():
        normalized = normalized.replace(name, code)
    return re.sub(r"\s+", " ", normalized).strip()


def employer_identity_compatible(first: Any, second: Any) -> bool:
    """Compare employer identity without requiring provider spelling equality."""
    left = normalize_dedupe_company(first)
    right = normalize_dedupe_company(second)
    if not left or not right:
        return False
    if left == right:
        return True
    left_tokens, right_tokens = set(left.split()), set(right.split())
    return len(left_tokens) >= 2 and len(right_tokens) >= 2 and (left_tokens <= right_tokens or right_tokens <= left_tokens)


def geographic_location_compatible(first: Any, second: Any) -> bool:
    """Return compatibility for advertised locations at city/region precision.

    Provider location strings are not canonical addresses. Country and
    province suffixes may be omitted, while a different city remains a hard
    conflict. Exact workplace fields are checked separately by callers.
    """
    province_names = {
        "ontario": "on", "on": "on", "quebec": "qc", "qc": "qc",
        "alberta": "ab", "ab": "ab", "british columbia": "bc", "bc": "bc",
        "manitoba": "mb", "mb": "mb", "saskatchewan": "sk", "sk": "sk",
        "nova scotia": "ns", "ns": "ns", "new brunswick": "nb", "nb": "nb",
        "newfoundland and labrador": "nl", "nl": "nl", "prince edward island": "pe", "pe": "pe",
    }

    def location_parts(value: Any) -> tuple[str, str]:
        raw = normalize_space(text(value)).lower()
        segments = [normalize_dedupe_text(part) for part in raw.split(",") if normalize_dedupe_text(part)]
        city = segments[0] if segments else ""
        province = ""
        for segment in segments[1:] + [city]:
            normalized = normalize_space(segment)
            if normalized in province_names:
                province = province_names[normalized]
                break
            match = re.search(r"\b(on|qc|ab|bc|mb|sk|ns|nb|nl|pe)\b", normalized)
            if match:
                province = match.group(1)
                break
        city = re.sub(r"\b(?:canada|ca|on|qc|ab|bc|mb|sk|ns|nb|nl|pe|ontario|quebec|alberta|british columbia|manitoba|saskatchewan|nova scotia|new brunswick|newfoundland and labrador|prince edward island)\b", " ", city)
        return normalize_dedupe_text(city), province

    left, left_province = location_parts(first)
    right, right_province = location_parts(second)
    if not left or not right or left != right:
        return False
    # Omitted province/country suffixes are compatible, but two explicit
    # provinces are a hard conflict. Exact workplace identity is handled by
    # the callers' address/requisition checks and never by this regional gate.
    return not left_province or not right_province or left_province == right_province


def determine_salary(job: dict[str, Any]) -> dict[str, Any]:
    structured = structured_salary(job)
    if structured["salary_source"] != "missing":
        # JobSpy often supplies numeric fields alongside the original text.
        # Keep a meaningful qualifier such as "From" instead of presenting a
        # floor as a guaranteed range.
        original = text(job.get("salary_text") or job.get("salary"))
        qualifier = re.match(r"\s*(from|starting(?:\s+at)?|up\s+to)\b", original, re.I)
        if qualifier:
            structured["salary_text"] = f"{qualifier.group(1).title()} {structured['salary_text']}"
            structured["salary_original_text"] = original
            structured["salary_evidence_text"] = original
        description_salary = parse_salary_text(text(job.get("job_description")))
        if salary_evidence_conflicts(structured, description_salary):
            structured["salary_ambiguity"] = "; ".join(filter(None, (
                structured.get("salary_ambiguity", ""),
                "structured provider salary conflicts with description evidence; verify source",
            )))
        return annualize_using_posted_weekly_hours(structured, text(job.get("job_description")))

    salary_text = text(job.get("salary_text") or job.get("salary"))
    if salary_text and not looks_like_estimate(salary_text):
        parsed = parse_salary_text(salary_text)
        if parsed["salary_source"] != "missing":
            parsed["salary_source"] = "jobspy_text"
            parsed["salary_confidence"] = max(parsed["salary_confidence"], 82)
            parsed["salary_original_text"] = salary_text
            parsed["salary_text"] = normalized_salary_display(parsed, salary_text)
            return annualize_using_posted_weekly_hours(parsed, text(job.get("job_description")))

    parsed_description = parse_salary_text(text(job.get("job_description")))
    if parsed_description["salary_source"] != "missing":
        parsed_description["salary_source"] = "description"
        parsed_description["salary_confidence"] = max(parsed_description["salary_confidence"], 72)
        parsed_description["salary_original_text"] = parsed_description.get("salary_evidence_text", "")
        parsed_description["salary_text"] = normalized_salary_display(parsed_description, parsed_description.get("salary_evidence_text", ""))
        return annualize_using_posted_weekly_hours(parsed_description, text(job.get("job_description")))

    # Missing compensation must remain missing.  A market estimate is not an
    # advertised salary and must never influence a recommendation as if it
    # were evidence from the posting.
    return missing_salary()


def annualize_using_posted_weekly_hours(salary: dict[str, Any], description: str) -> dict[str, Any]:
    """Use a stated weekly schedule rather than silently assuming 40 hours."""
    if salary.get("salary_interval") != "hourly":
        return salary
    hours = {
        float(value)
        for value in re.findall(r"\b(\d{1,2}(?:\.\d+)?)\s*(?:hours?|hrs?)\s*(?:per|/)\s*week\b", description, re.I)
        if 1 <= float(value) <= 80
    }
    if len(hours) != 1:
        salary["salary_annual_min"] = 0
        salary["salary_annual_max"] = 0
        salary["salary_annual_midpoint"] = 0
        note = "weekly hours not stated; annual equivalent unavailable"
        salary["salary_ambiguity"] = "; ".join(filter(None, (salary.get("salary_ambiguity", ""), note)))
        return salary
    weekly_hours = hours.pop()
    annual_min = float(salary.get("salary_advertised_min") or 0) * weekly_hours * 52
    annual_max = float(salary.get("salary_advertised_max") or 0) * weekly_hours * 52
    salary["salary_annual_min"] = int(round(annual_min))
    salary["salary_annual_max"] = int(round(annual_max))
    salary["salary_annual_midpoint"] = int(round((annual_min + annual_max) / 2)) if annual_min and annual_max else 0
    note = f"Annualized using advertised {weekly_hours:g} hours/week"
    previous = salary.get("salary_ambiguity", "").replace("weekly hours not stated; annual equivalent unavailable", "").strip("; ")
    salary["salary_ambiguity"] = "; ".join(filter(None, (previous, note)))
    return salary


def structured_salary(job: dict[str, Any]) -> dict[str, Any]:
    # Discovery payloads retain exact advertised decimals separately from
    # legacy integer salary_min/max. Do not round a posted hourly wage again
    # when normalizing it for persistence.
    advertised_min = money_number(job.get("salary_advertised_min"))
    advertised_max = money_number(job.get("salary_advertised_max"))
    minimum = advertised_min if advertised_min is not None and advertised_min > 0 else money_number(job.get("salary_min") or job.get("min_amount"))
    maximum = advertised_max if advertised_max is not None and advertised_max > 0 else money_number(job.get("salary_max") or job.get("max_amount"))
    raw_interval = text(job.get("salary_interval") or job.get("interval"))
    interval = normalize_salary_interval(raw_interval)
    currency = normalize_currency(text(job.get("salary_currency") or job.get("currency")))
    if minimum is None and maximum is None:
        return missing_salary()
    qualifier = salary_qualifier(text(job.get("salary_text") or job.get("salary")))
    # A provider can supply one numeric amount for an explicitly lower- or
    # upper-bounded offer.  Keep the unknown endpoint as zero in the existing
    # nullable-by-convention columns instead of manufacturing a fixed salary.
    if qualifier == "lower" and (minimum is not None or maximum is not None) and not (minimum is not None and maximum is not None):
        minimum = minimum if minimum is not None else maximum
        maximum = None
    elif qualifier == "upper" and (minimum is not None or maximum is not None) and not (minimum is not None and maximum is not None):
        maximum = maximum if maximum is not None else minimum
        minimum = None
    elif maximum is None:
        maximum = minimum
    elif minimum is None:
        minimum = maximum
    # A few providers truncate the upper bound (for example 60,000 and 63)
    # while still labelling the pair as annual salary. Never turn that into a
    # misleading advertised range; let the original text parser decide whether
    # a complete authoritative range is available.
    if minimum is not None and maximum is not None and maximum < minimum and maximum < minimum * 0.5:
        return missing_salary()
    # Amount magnitude is not evidence of pay cadence. Keep a source that
    # omits its unit reviewable instead of silently treating it as annual.
    annual_min, annual_max = annualize_salary(minimum or 0, maximum or 0, interval)
    original = salary_range_label(minimum or 0, maximum or 0, interval, currency)
    midpoint = ((minimum + maximum) / 2) if minimum is not None and maximum is not None else 0
    bound_note = "only lower bound advertised" if qualifier == "lower" and maximum is None else (
        "only upper bound advertised" if qualifier == "upper" and minimum is None else ""
    )
    return {
        "salary_min": int(round(minimum or 0)),
        "salary_max": int(round(maximum or 0)),
        "salary_midpoint": int(round(midpoint)),
        "salary_advertised_min": minimum or 0,
        "salary_advertised_max": maximum or 0,
        "salary_advertised_midpoint": midpoint,
        "salary_annual_min": int(round(annual_min)),
        "salary_annual_max": int(round(annual_max)),
        "salary_annual_midpoint": int(round((annual_min + annual_max) / 2)) if annual_min and annual_max else 0,
        "salary_interval": interval,
        "salary_currency": currency,
        "salary_text": original,
        "salary_source": "structured",
        "salary_confidence": 95,
        "salary_evidence_text": original,
        "salary_ambiguity": bound_note or ("" if raw_interval or interval in {"hourly", "yearly"} else "cadence not explicit; verify advertised unit"),
    }


def parse_salary_text(value: str) -> dict[str, Any]:
    content = normalize_space(value)
    if not content:
        return missing_salary()
    ranges = split_salary_contexts(content)
    best = missing_salary()
    best_score = -1
    for context in ranges:
        if false_salary_context(context):
            continue
        currency = normalize_currency(context)
        match = salary_number_match(context)
        numbers = salary_numbers(context)
        if not numbers:
            continue
        qualifier = salary_qualifier(context, match.start() if match else None)
        candidate_score = salary_candidate_score(context, numbers, qualifier)
        if candidate_score <= 0:
            continue
        minimum = numbers[0]
        maximum = numbers[1] if len(numbers) > 1 else numbers[0]
        if len(numbers) > 1 and maximum < minimum:
            # A truncated upper endpoint (for example $60,000-$63/year)
            # cannot be repaired from the posting without inventing digits.
            continue
        if qualifier == "upper" and len(numbers) == 1:
            minimum = 0
        if qualifier == "lower" and len(numbers) == 1:
            maximum = 0
        explicit_interval = infer_salary_interval(context)
        interval = explicit_interval
        if not plausible_base_salary(minimum, maximum, interval):
            continue
        annual_min, annual_max = annualize_salary(minimum, maximum, interval)
        candidate = {
            "salary_min": int(round(minimum)),
            "salary_max": int(round(maximum)),
            "salary_midpoint": int(round((minimum + maximum) / 2)) if minimum and maximum else 0,
            "salary_advertised_min": minimum,
            "salary_advertised_max": maximum,
            "salary_advertised_midpoint": (minimum + maximum) / 2 if minimum and maximum else 0,
            "salary_annual_min": int(round(annual_min)),
            "salary_annual_max": int(round(annual_max)),
            "salary_annual_midpoint": int(round((annual_min + annual_max) / 2)) if annual_min and annual_max else 0,
            "salary_interval": interval,
            "salary_currency": currency,
            "salary_text": context.strip(" .;"),
            "salary_source": "description",
            "salary_confidence": 70,
            "salary_evidence_text": context.strip(" .;"),
            "salary_ambiguity": (
                "only lower bound advertised" if qualifier == "lower" and not maximum else
                "only upper bound advertised" if qualifier == "upper" and not minimum else
                "weekly hours not stated; annual equivalent unavailable" if interval == "hourly" else
                "" if explicit_interval else "cadence inferred from magnitude; verify advertised unit" if interval else "cadence not explicit; verify advertised unit"
            ),
        }
        if candidate_score > best_score:
            best = candidate
            best_score = candidate_score
    return best


def split_salary_contexts(content: str) -> list[str]:
    contexts = []
    salary_words = r"(salary|compensation|pay|wage|range|from|up to|cad|\$)"
    for match in re.finditer(salary_words, content, re.I):
        start = max(0, match.start() - 35)
        end = min(len(content), match.end() + 130)
        contexts.append(content[start:end])
    return contexts or [content[:180]]


def salary_numbers(context: str) -> list[float]:
    match = salary_number_match(context)
    if not match:
        return []
    numbers = [money_number(part) for part in match.groups() if part]
    return [number for number in numbers if number is not None]


def salary_number_match(context: str) -> re.Match[str] | None:
    # The decimal suffix belongs to both comma-separated and plain numbers.
    # Previously `$100,772.50–$136,337.50` stopped at `100,772`, silently
    # discarding both decimal precision and the upper endpoint.
    number = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:k)?"
    pattern = rf"(?:CAD|USD|CA)?\s*\$?\s*({number})(?:\s*(?:-|to|–|—)\s*(?:CAD|USD|CA)?\s*\$?\s*({number}))?"
    return re.search(pattern, context, re.I)


def salary_qualifier(value: str, amount_start: int | None = None) -> str:
    """Return a source-declared one-sided salary qualifier, if any."""
    prefix = text(value)
    if amount_start is not None:
        prefix = prefix[max(0, amount_start - 40):amount_start]
    if re.search(r"\b(?:from|starting(?:\s+at)?)\s*$", prefix, re.I):
        return "lower"
    if re.search(r"\bup\s+to\s*$", prefix, re.I):
        return "upper"
    return ""


def salary_candidate_score(context: str, numbers: list[float], qualifier: str) -> int:
    """Prefer actual compensation evidence over incidental dollar figures."""
    lowered = context.lower()
    score = 0
    if re.search(r"\b(?:salary|compensation|base\s+pay|pay|wage)\b", lowered):
        score += 5
    if len(numbers) > 1:
        score += 4
    if infer_salary_interval(context):
        score += 3
    if re.search(r"\b(?:cad|usd)\b|(?:ca|us)?\$", context, re.I):
        score += 2
    if qualifier:
        score += 2
    return score


def salary_evidence_conflicts(structured: dict[str, Any], description: dict[str, Any]) -> bool:
    """Keep structured provider pay authoritative while making disagreement reviewable."""
    if description.get("salary_source") == "missing":
        return False
    for key in ("salary_advertised_min", "salary_advertised_max"):
        description_value = float(description.get(key) or 0)
        if description_value and float(structured.get(key) or 0) != description_value:
            return True
    if description.get("salary_interval") and structured.get("salary_interval") != description.get("salary_interval"):
        return True
    evidence = text(description.get("salary_evidence_text"))
    if re.search(r"\b(?:CAD|USD)\b|(?:CA|US)\$", evidence, re.I) and structured.get("salary_currency") != description.get("salary_currency"):
        return True
    return False


def money_number(value: Any) -> float | None:
    raw = text(value).lower().replace("$", "").replace(",", "").replace("cad", "").strip()
    if not raw:
        return None
    multiplier = 1000 if raw.endswith("k") else 1
    raw = raw.rstrip("k")
    try:
        return float(raw) * multiplier
    except ValueError:
        return None


def infer_salary_interval(context: str) -> str:
    lowered = context.lower()
    if any(term in lowered for term in ["hour", "/hr", "hourly", "/hour"]):
        return "hourly"
    if "week" in lowered:
        return "weekly"
    if "month" in lowered:
        return "monthly"
    if re.search(r"\b(?:year|yearly|annual|annually|yr)\b|/yr\b", lowered):
        return "yearly"
    if "contract" in lowered or "day rate" in lowered:
        return "contract"
    return ""


def infer_salary_interval_from_magnitude(minimum: float, maximum: float) -> str:
    high = max(minimum, maximum)
    if 20 <= high <= 40:
        return "hourly"
    if 40_000 <= high <= 500_000:
        return "yearly"
    return ""


def normalize_salary_interval(value: str) -> str:
    lowered = value.lower()
    if any(term in lowered for term in ["hour", "hr"]):
        return "hourly"
    if "week" in lowered:
        return "weekly"
    if "month" in lowered:
        return "monthly"
    if "contract" in lowered:
        return "contract"
    return "yearly" if lowered else ""


def normalize_currency(value: str) -> str:
    lowered = value.lower()
    if "usd" in lowered:
        return "USD"
    return "CAD"


def annualize_salary(minimum: float, maximum: float, interval: str) -> tuple[float, float]:
    # An hourly pay rate has no defensible annual equivalent unless the source
    # also states the weekly schedule.  That schedule-aware conversion happens
    # in annualize_using_posted_weekly_hours().
    if interval in {"", "hourly"}:
        return 0, 0
    multiplier = {
        "weekly": 52,
        "monthly": 12,
        "contract": 1,
        "yearly": 1,
    }.get(interval, 0)
    return minimum * multiplier, maximum * multiplier


def plausible_base_salary(minimum: float, maximum: float, interval: str) -> bool:
    high = max(minimum, maximum)
    if not interval:
        return 15 <= high <= 1_000_000
    if interval == "hourly":
        return 15 <= high <= 250
    if interval == "weekly":
        return 400 <= high <= 7000
    if interval == "monthly":
        return 1500 <= high <= 30000
    return 25000 <= high <= 1_000_000


def false_salary_context(context: str) -> bool:
    lowered = context.lower()
    # Company-market figures (for example "$700+ billion trucking market")
    # are neither candidate compensation nor a defensible salary fallback.
    if re.search(r"\$\s*[\d,.]+\s*\+?\s*(?:billion|million)\b", lowered):
        return True
    blocked = ["bonus", "signing", "benefit", "allowance", "expense", "revenue", "budget", "equity", "stock", "rrsp", "401k"]
    if not any(term in lowered for term in blocked):
        return False
    # A sentence can mention benefits after a real base-pay statement. Keep
    # that evidence, while still rejecting standalone benefit amounts.
    explicit_pay = re.search(r"\b(?:salary|compensation|base\s+pay|pay|wage)\b", lowered)
    return not explicit_pay


def looks_like_estimate(value: str) -> bool:
    return "estimated market range" in value.lower()


def estimate_market_salary(job: dict[str, Any]) -> dict[str, Any]:
    role = text(job.get("role_type")) or guess_role_type(f"{text(job.get('title'))} {text(job.get('job_description'))}")
    seniority = text(job.get("seniority_level")).lower()
    location = text(job.get("location")).lower()
    base_ranges = {
        "software developer": (65000, 90000),
        "full-stack developer": (70000, 95000),
        "cloud support": (55000, 76000),
        "technical support engineer": (58000, 80000),
        "implementation specialist": (56000, 78000),
        "analyst": (55000, 76000),
        "intern": (42000, 55000),
        "new grad": (55000, 70000),
        "other": (52000, 72000),
    }
    minimum, maximum = base_ranges.get(role, base_ranges["other"])
    if any(term in seniority for term in ["senior", "lead", "principal"]):
        minimum += 25000
        maximum += 40000
    if any(term in seniority for term in ["intern", "junior", "new grad"]):
        minimum -= 8000
        maximum -= 10000
    if any(term in location for term in ["toronto", "gta", "vancouver"]):
        minimum += 5000
        maximum += 7000
    minimum = max(35000, minimum)
    maximum = max(minimum + 8000, maximum)
    return {
        "salary_min": int(minimum),
        "salary_max": int(maximum),
        "salary_midpoint": int(round((minimum + maximum) / 2)),
        "salary_advertised_min": minimum,
        "salary_advertised_max": maximum,
        "salary_advertised_midpoint": (minimum + maximum) / 2,
        "salary_annual_min": int(minimum),
        "salary_annual_max": int(maximum),
        "salary_annual_midpoint": int(round((minimum + maximum) / 2)),
        "salary_interval": "yearly",
        "salary_currency": "CAD",
        "salary_text": f"Estimated market range: CAD ${minimum:,}-${maximum:,} per year",
        "salary_source": "estimated",
        "salary_confidence": 38,
    }


def missing_salary() -> dict[str, Any]:
    return {
        "salary_min": 0,
        "salary_max": 0,
        "salary_midpoint": 0,
        "salary_advertised_min": 0,
        "salary_advertised_max": 0,
        "salary_advertised_midpoint": 0,
        "salary_annual_min": 0,
        "salary_annual_max": 0,
        "salary_annual_midpoint": 0,
        "salary_interval": "",
        "salary_currency": "CAD",
        "salary_text": "",
        "salary_source": "missing",
        "salary_confidence": 0,
        "salary_evidence_text": "",
        "salary_ambiguity": "not stated",
    }


def salary_range_label(minimum: float, maximum: float, interval: str, currency: str) -> str:
    def format_amount(value: float) -> str:
        # Preserve decimal precision from structured source values.  A value
        # such as 100772.50 must not become an apparently truncated integer.
        return f"{value:,.2f}"

    left = f"{currency} ${format_amount(minimum)}" if minimum else ""
    right = f"{currency} ${format_amount(maximum)}" if maximum else ""
    cadence = {
        "hourly": "/hour",
        "weekly": "per week",
        "monthly": "per month",
        "contract": "contract",
        "yearly": "per year",
    }.get(interval, "unit unspecified")
    separator = "" if cadence.startswith("/") else " "
    if left and right:
        return f"{left}-{right}{separator}{cadence}" if minimum != maximum else f"{left}{separator}{cadence}"
    return f"{left or right}{separator}{cadence}".strip()


def normalized_salary_display(parsed: dict[str, Any], original: str) -> str:
    label = salary_range_label(
        float(parsed.get("salary_advertised_min") or 0),
        float(parsed.get("salary_advertised_max") or 0),
        text(parsed.get("salary_interval")),
        text(parsed.get("salary_currency") or "CAD"),
    )
    qualifier = re.match(r"\s*(from|starting(?:\s+at)?|up\s+to)\b", text(original), re.I)
    return f"{qualifier.group(1).title()} {label}" if qualifier else label


DISCOVERY_CITY_COORDS = {
    "toronto": (43.6532, -79.3832),
    "mississauga": (43.589, -79.6441),
    "brampton": (43.7315, -79.7624),
    "markham": (43.8561, -79.337),
    "scarborough": (43.7764, -79.2318),
    "north york": (43.7615, -79.4111),
    "gta": (43.6532, -79.3832),
    "hamilton": (43.2557, -79.8711),
    "oakville": (43.4675, -79.6877),
    "burlington": (43.3255, -79.799),
    "waterloo": (43.4643, -80.5204),
    "kitchener": (43.4516, -80.4925),
    "london": (42.9849, -81.2453),
    "ottawa": (45.4215, -75.6972),
    "montreal": (45.5017, -73.5673),
    "quebec city": (46.8139, -71.208),
    "winnipeg": (49.8951, -97.1384),
    "calgary": (51.0447, -114.0719),
    "edmonton": (53.5461, -113.4938),
    "vancouver": (49.2827, -123.1207),
    "victoria": (48.4284, -123.3656),
    "halifax": (44.6488, -63.5752),
    "remote": (0.0, 0.0),
}


def discovery_search_signature(payload: dict[str, Any]) -> str:
    search = discovery_search_config(payload)
    relevant = {
        "keywords": search["keywords"],
        "location": search["location"],
        "distance_origin_input": search.get("distance_origin_input", ""),
        "distance": search["distance"],
        "enabled_sources": search["enabled_sources"],
        "remote_preference": search["remote_preference"],
        "search_depth": search["search_depth"],
        "date_window": search["date_window"],
        "per_source_cap": search["per_source_cap"],
        "total_cap": search["total_cap"],
        "requested_target": search.get("requested_target", 50),
        "search_mode": search["search_mode"],
        "title_match_mode": search["title_match_mode"],
        "candidate_profile_id": text(payload.get("candidate_profile_id") or payload.get("auto_prepare_candidate_profile_id")),
        "applicant_profile_id": text(payload.get("applicant_profile_id")),
        "resume_id": text(payload.get("resume_id") or payload.get("auto_prepare_resume_id")),
    }
    return grounding_hash(dumps_json(relevant, sort_keys=True))


def load_discovery_preferences(search_key: str) -> dict[str, Any]:
    if not search_key:
        return {}
    row = query_db("SELECT preferences_json FROM discovery_preferences WHERE search_key = ?", [search_key], one=True)
    if row is None:
        return {}
    return parse_json_object(text(row["preferences_json"]))


def save_discovery_preferences(search_key: str, preferences: dict[str, Any]) -> None:
    if not search_key:
        return
    get_db().execute(
        """
        INSERT INTO discovery_preferences (search_key, preferences_json, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(search_key) DO UPDATE SET preferences_json = excluded.preferences_json, updated_at = CURRENT_TIMESTAMP
        """,
        [search_key, dumps_json(preferences, sort_keys=True)],
    )
    get_db().commit()


def discovery_search_defaults(depth: str = "standard") -> dict[str, Any]:
    preset = DISCOVERY_SEARCH_DEPTHS.get(depth, DISCOVERY_SEARCH_DEPTHS["standard"])
    return {
        "search_depth": depth if depth in DISCOVERY_SEARCH_DEPTHS else "standard",
        "date_window": f"{preset['days']}d" if preset["days"] else "any",
        "per_source_cap": preset["per_source_cap"],
        "total_cap": preset["total_cap"],
        "remote_preference": "",
        "distance": 50,
        "search_mode": "title",
        "title_match_mode": "related",
    }


def occupation_title_terms(keywords: str) -> list[str]:
    query = normalize_space(keywords).lower()
    terms: list[str] = []
    for occupation, synonyms in OCCUPATION_TITLE_SYNONYMS.items():
        if occupation in query or any(re.search(rf"(?<![a-z]){re.escape(token)}(?![a-z])", query) for token in synonyms):
            terms.extend(synonyms)
    if not terms:
        terms.extend([part for part in re.split(r"[,/|]+", query) if len(part.strip()) >= 3])
    return list(dict.fromkeys(normalize_space(term) for term in terms if normalize_space(term)))


def occupation_for_keywords(keywords: str) -> str:
    query = normalize_space(keywords).lower()
    if "early childhood educator" in query or re.search(r"\b(?:ece|rece)\b", query):
        return "early childhood educator"
    if any(term in query for term in ("software developer", "software engineer", "full stack", "frontend", "front-end", "backend", "back-end", "web developer", "python developer", "javascript developer")):
        return "software developer"
    return query


def _software_title_match(title_text: str, terms: list[str], match_mode: str) -> tuple[str, int]:
    if any(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", title_text) for term in terms):
        return "exact", 100
    technical_context = re.search(
        r"\b(?:software|full[- ]?stack|front[- ]?end|back[- ]?end|web|application|python|javascript)\b",
        title_text,
    )
    technical_role = re.search(r"\b(?:developer|engineer|programmer)\b", title_text)
    if technical_context and technical_role:
        return ("related", 75) if match_mode == "related" else ("uncertain", 30)
    return "uncertain", 0


def _ece_title_match(title_text: str, terms: list[str], match_mode: str) -> tuple[str, int]:
    exact_blockers = r"\b(?:sales|representative|manager|director|supervisor|assistant|aide|coordinator|administrator|instructor|faculty|therapist)\b"
    # A classroom context must not wash out a supervisory, administrative, or
    # unrelated occupational title.  This guard applies to both exact and
    # related matching; otherwise titles such as "Early Childhood Educator
    # Supervisor" fall through to the related-role branch.
    if re.search(exact_blockers, title_text):
        return "uncertain", 0
    exact_terms = [term for term in terms if term not in {"early childhood education", "registered early childhood education"}]
    has_exact = any(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", title_text) for term in exact_terms)
    if has_exact:
        return "exact", 100
    early_context = re.search(r"\b(?:early childhood|early years|preschool|daycare|childcare|child care)\b", title_text)
    educator_role = re.search(r"\b(?:educator|teacher|worker)\b", title_text)
    if early_context and educator_role:
        return ("related", 75) if match_mode == "related" else ("uncertain", 30)
    return "uncertain", 0


def classify_title_match(title: str, keywords: str, match_mode: str = "related") -> tuple[str, int]:
    title_text = normalize_space(title).lower()
    terms = occupation_title_terms(keywords)
    if not title_text or not terms:
        return "uncertain", 0
    occupation = occupation_for_keywords(keywords)
    if occupation == "early childhood educator":
        return _ece_title_match(title_text, terms, match_mode)
    if occupation == "software developer":
        return _software_title_match(title_text, terms, match_mode)
    if any(re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", title_text) for term in terms):
        return "exact", 100
    return "uncertain", 0


def discovery_search_config(payload: dict[str, Any]) -> dict[str, Any]:
    depth = normalize_choice(payload.get("search_depth"), set(DISCOVERY_SEARCH_DEPTHS)) or "standard"
    preset = DISCOVERY_SEARCH_DEPTHS[depth]
    date_window = normalize_choice(payload.get("date_window"), set(DISCOVERY_DATE_WINDOWS)) or f"{preset['days']}d"
    per_source_cap = clamp_int_default(payload.get("per_source_cap"), preset["per_source_cap"], 1, 1000)
    enabled_sources = normalize_discovery_sources(payload.get("enabled_sources"))
    explicit_target = payload.get("new_matching_target", payload.get("shortlist_size"))
    requested_target = clamp_int_default(explicit_target, 50, 1, 500)
    # total_cap is an internal provider inspection budget.  The public target
    # is deliberately separate so a user asking for 25 new matches does not
    # accidentally receive only 25 raw provider rows.
    default_fetch_budget = (
        max(preset["total_cap"], requested_target * max(4, len(enabled_sources)))
        if explicit_target not in (None, "") else preset["total_cap"]
    )
    total_cap = clamp_int_default(payload.get("total_cap"), default_fetch_budget, 1, 5000)
    distance = clamp_int_default(payload.get("distance"), 50, 0, 1000)
    search_mode = normalize_choice(payload.get("search_mode"), {"title", "explore", "shortlist"}) or "title"
    title_match_mode = normalize_choice(payload.get("title_match_mode"), {"strict", "related"}) or "related"
    validate_discovery_budget(total_cap, enabled_sources)
    # Initial allocation stays within the configured aggregate safety budget.
    # Acquisition later redistributes the unused share when sources fail.
    source_count = max(1, len(enabled_sources))
    request_per_source_cap = min(per_source_cap, max(1, total_cap // source_count))
    occupation = occupation_for_keywords(text(payload.get("keywords")))
    workflow = discovery_workflow(payload, {"occupation": occupation})
    ece_workflow = workflow == "ece"
    if ece_workflow:
        occupation = "early childhood educator"
    elif normalize_space(text(payload.get("workflow"))).lower() == "software":
        occupation = "software developer"
    origin_input = normalize_space(text(payload.get("distance_origin") or payload.get("distance_origin_input")))
    effective_location = origin_input if workflow == "ece" and origin_input else text(payload.get("location"))
    match_policy = normalize_choice(payload.get("match_policy"), {"apply_broadly", "strict_matching"}) or (
        "apply_broadly" if search_mode == "shortlist" and occupation == "software developer" else "strict_matching"
    )
    return {
        "policy_version": "goal-c-v1",
        "search_depth": depth,
        "date_window": date_window,
        "hours_old": None if date_window == "any" else DISCOVERY_DATE_WINDOWS.get(date_window, preset["days"]) * 24,
        "per_source_cap": per_source_cap,
        "total_cap": total_cap,
        "requested_target": requested_target,
        "request_per_source_cap": request_per_source_cap,
        "aggregate_request_budget": request_per_source_cap * len(enabled_sources),
        "enabled_source_count": len(enabled_sources),
        "remote_preference": normalize_choice(payload.get("remote_preference"), {"remote", "hybrid", "on-site"}),
        "keywords": text(payload.get("keywords")),
        "location": effective_location,
        "distance_origin_input": origin_input,
        "original_origin": origin_input,
        "workflow": workflow,
        "distance": distance,
        "enabled_sources": enabled_sources,
        "search_mode": search_mode,
        "title_match_mode": title_match_mode,
        "match_policy": match_policy,
        "seniority": "" if ece_workflow else normalize_seniority_levels(payload.get("seniority")),
        "maximum_required_years": "" if ece_workflow else clamp_int_default(payload.get("maximum_required_years"), 3, 0, 30),
        "include_provisional_matches": True if ece_workflow else as_bool(payload.get("include_provisional_matches", True)),
        "include_internships": False if ece_workflow else as_bool(payload.get("include_internships", False)),
        "geographic_match_mode": "provisional" if ece_workflow else (normalize_choice(payload.get("geographic_match_mode"), {"strict", "provisional"}) or "provisional"),
        "occupation": occupation,
        "applicant_profile_id": clamp_int(payload.get("applicant_profile_id"), 0, 10**9),
        "profile_independent": search_mode == "title" and not text(payload.get("candidate_profile_id")),
    }


def validate_discovery_budget(total_cap: int, enabled_sources: list[str]) -> None:
    source_count = len(enabled_sources)
    if total_cap < source_count:
        source_word = "source" if source_count == 1 else "sources"
        raise ValueError(
            f"Aggregate fetch limit must be at least {source_count} for {source_count} enabled {source_word}; "
            "increase the limit or deselect a source."
        )


def save_discovery_search_run(search_key: str, search_json: dict[str, Any], metadata_json: dict[str, Any], raw_jobs: list[dict[str, Any]]) -> None:
    if not search_key:
        return
    get_db().execute(
        """
        INSERT INTO discovery_search_runs (search_key, search_json, metadata_json, raw_jobs_json, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(search_key) DO UPDATE SET
            search_json = excluded.search_json,
            metadata_json = excluded.metadata_json,
            raw_jobs_json = excluded.raw_jobs_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        [search_key, dumps_json(search_json, sort_keys=True), dumps_json(metadata_json, sort_keys=True), dumps_json(raw_jobs, sort_keys=True)],
    )
    get_db().commit()


def load_discovery_search_run(search_key: str) -> dict[str, Any]:
    if not search_key:
        return {}
    row = query_db("SELECT * FROM discovery_search_runs WHERE search_key = ?", [search_key], one=True)
    if row is None:
        return {}
    raw_jobs = parse_json_array(row["raw_jobs_json"])
    metadata = parse_json_object(row["metadata_json"])
    jobs = metadata.get("display_jobs") if isinstance(metadata.get("display_jobs"), list) else raw_jobs
    return {
        "search_key": search_key,
        "search": parse_json_object(row["search_json"]),
        "metadata": metadata,
        "jobs": jobs,
        "cache_hit": True,
        "cache_created_at": text(row["created_at"]),
        "cache_updated_at": text(row["updated_at"]),
        "cached_raw_result_count": int(metadata.get("raw_jobs_returned") or len(raw_jobs)),
    }


def load_latest_discovery_search_run() -> dict[str, Any]:
    row = query_db("SELECT search_key FROM discovery_search_runs ORDER BY updated_at DESC, created_at DESC LIMIT 1", one=True)
    return load_discovery_search_run(text(row["search_key"])) if row else {}


def save_discovery_debug_run(search_key: str, request_json: dict[str, Any], metadata_json: dict[str, Any], source_snapshot_json: dict[str, Any]) -> None:
    if not search_key:
        return
    get_db().execute(
        """
        INSERT INTO discovery_debug_runs (search_key, request_json, metadata_json, source_snapshot_json, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(search_key) DO UPDATE SET
            request_json = excluded.request_json,
            metadata_json = excluded.metadata_json,
            source_snapshot_json = excluded.source_snapshot_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        [search_key, dumps_json(request_json, sort_keys=True), dumps_json(metadata_json, sort_keys=True), dumps_json(source_snapshot_json, sort_keys=True)],
    )
    get_db().commit()


def load_latest_discovery_debug_run() -> dict[str, Any]:
    row = query_db("SELECT * FROM discovery_debug_runs ORDER BY updated_at DESC, id DESC LIMIT 1", one=True)
    if row is None:
        return {}
    return {
        "search_key": text(row["search_key"]),
        "request": parse_json_object(row["request_json"]),
        "metadata": parse_json_object(row["metadata_json"]),
        "source_snapshots": parse_json_object(row["source_snapshot_json"]),
        "created_at": text(row["updated_at"]),
    }


def normalize_canadian_postal_code(value: str) -> str:
    compact = re.sub(r"[^A-Za-z0-9]", "", normalize_space(value)).upper()
    if len(compact) != 6:
        return ""
    candidate = f"{compact[:3]} {compact[3:]}"
    return candidate if CANADIAN_POSTAL_CODE_RE.match(candidate) else ""


def extract_canadian_postal_code(value: str) -> str:
    match = CANADIAN_POSTAL_CODE_EXTRACT_RE.search(normalize_space(value).upper())
    return normalize_canadian_postal_code(match.group(1)) if match else ""


def infer_province_from_text(value: str) -> str:
    lowered = normalize_space(value).lower()
    for key, province in PROVINCE_LOOKUP.items():
        if re.search(rf"\b{re.escape(key)}\b", lowered):
            return province
    return ""


def classify_location_input(value: str) -> str:
    raw = normalize_space(value)
    if not raw:
        return "empty"
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    postal = extract_canadian_postal_code(raw)
    if postal:
        compact = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
        if compact == postal.replace(" ", ""):
            return "postal_code"
        return "street_address"
    lowered = raw.lower()
    if len(parts) >= 2 and province_code_from_text(parts[-1]):
        return "city_region"
    if infer_province_from_text(raw) and len(parts) == 1:
        return "province"
    if "," in raw or " " in raw:
        if any(token in lowered for token in ["st ", "street", "ave", "avenue", "rd ", "road", "blvd", "drive", "dr ", "suite", "unit"]):
            return "street_address"
    return "city"


def build_location_lookup_candidates(raw_value: str, profile: dict[str, str] | None = None) -> list[dict[str, Any]]:
    raw = normalize_space(raw_value)
    if not raw:
        return []
    province = infer_province_from_text(raw) or infer_province_from_text(text((profile or {}).get("preferred_locations"))) or "Ontario"
    province_code = province_code_from_text(raw) or province_code_from_text(text((profile or {}).get("preferred_locations")))
    if not province_code:
        province_code = PROVINCE_CODE_BY_NAME.get(province.lower(), "ON")
    postal = extract_canadian_postal_code(raw)
    kind = classify_location_input(raw)
    candidates: list[dict[str, Any]] = []
    if postal:
        normalized_postal = normalize_canadian_postal_code(postal)
        if kind == "street_address":
            candidates.append(
                {
                    "query": f"{raw}, Canada",
                    "normalized_query": raw,
                    "precision": "street address",
                    "confidence": 90,
                    "used_postal_fallback": False,
                }
            )
            candidates.append(
                {
                    "query": f"{normalized_postal}, Canada",
                    "normalized_query": f"{normalized_postal}, Canada",
                    "precision": "postal code",
                    "confidence": 95,
                    "used_postal_fallback": True,
                }
            )
        else:
            candidates.append(
                {
                    "query": f"{normalized_postal}, Canada",
                    "normalized_query": f"{normalized_postal}, Canada",
                    "precision": "postal code",
                    "confidence": 95,
                    "used_postal_fallback": False,
                }
            )
    elif kind == "city_region":
        city = normalize_space(raw.split(",")[0].strip())
        province_name = province
        candidates.append(
            {
                "query": f"{city}, {province_name}, Canada",
                "normalized_query": f"{city}, {province_code}",
                "precision": "city",
                "confidence": 82,
                "used_postal_fallback": False,
            }
        )
    elif kind == "province":
        candidates.append(
            {
                "query": f"{province}, Canada",
                "normalized_query": f"{province}, Canada",
                "precision": "approximate",
                "confidence": 45,
                "used_postal_fallback": False,
            }
        )
    elif raw.lower() == "toronto":
        candidates.append(
            {
                "query": "Toronto, Ontario, Canada",
                "normalized_query": "Toronto, ON",
                "precision": "city",
                "confidence": 75,
                "used_postal_fallback": False,
            }
        )
    else:
        city = raw.split(",")[0].strip()
        if city and city.lower() == "toronto":
            city = "Toronto"
        normalized_query = f"{city}, {province_code}" if city and province_code and "," in raw else f"{raw}, Canada" if "," not in raw else f"{raw}"
        if city and city.lower() == "toronto" and "ontario" not in raw.lower():
            normalized_query = "Toronto, ON"
            candidates.append(
                {
                    "query": "Toronto, Ontario, Canada",
                    "normalized_query": normalized_query,
                    "precision": "city",
                    "confidence": 75,
                    "used_postal_fallback": False,
                }
            )
        else:
            candidates.append(
                {
                    "query": f"{raw}, Canada" if "," not in raw else f"{raw}",
                    "normalized_query": normalized_query,
                    "precision": "approximate",
                    "confidence": 60,
                    "used_postal_fallback": False,
                }
            )
        if raw.lower() != normalized_query.lower():
            candidates.append(
                {
                    "query": f"{province}, Canada" if kind == "province" else f"{raw.split(',')[0].strip()}, Canada",
                    "normalized_query": f"{province}, Canada" if kind == "province" else f"{raw.split(',')[0].strip()}, Canada",
                    "precision": "approximate" if kind != "city" else "city",
                    "confidence": 55 if kind != "city" else 70,
                    "used_postal_fallback": False,
                }
            )
    return candidates


def geocoding_cache_key(lookup_type: str, query_text: str, normalized_query: str) -> str:
    payload = {"lookup_type": lookup_type, "query_text": canonical_location_cache_value(query_text), "normalized_query": canonical_location_cache_value(normalized_query)}
    return grounding_hash(dumps_json(payload, sort_keys=True))


def canonical_location_cache_value(value: str) -> str:
    raw = normalize_space(value)
    postal = extract_canadian_postal_code(raw)
    if postal:
        return postal.replace(" ", "").lower()
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    city = normalize_space(parts[0]) if parts else raw
    province_code = province_code_from_text(raw)
    if city and province_code:
        return f"{city.lower()}|{province_code.lower()}"
    return raw.lower()


def load_geocoding_cache(cache_key: str) -> dict[str, Any] | None:
    if not cache_key:
        return None
    if not has_app_context():
        return None
    row = query_db("SELECT * FROM geocoding_cache WHERE cache_key = ?", [cache_key], one=True)
    if row is None:
        return None
    success = bool(int(row["success"] or 0))
    updated_at = text(row["updated_at"])
    if not success and updated_at:
        try:
            age = (datetime.now() - datetime.fromisoformat(updated_at)).total_seconds()
            if age >= GEOCODING_FAILURE_CACHE_SECONDS:
                return None
        except ValueError:
            return None
    return {
        "cache_key": cache_key,
        "lookup_type": text(row["lookup_type"]),
        "query_text": text(row["query_text"]),
        "normalized_query": text(row["normalized_query"]),
        "provider": text(row["provider"]),
        "success": success,
        "updated_at": updated_at,
        "result": parse_json_object(row["result_json"]),
    }


def save_geocoding_cache(cache_key: str, lookup_type: str, query_text: str, normalized_query: str, provider: str, result: dict[str, Any], success: bool) -> None:
    if not cache_key:
        return
    if not has_app_context():
        return
    get_db().execute(
        """
        INSERT INTO geocoding_cache (cache_key, lookup_type, query_text, normalized_query, provider, result_json, success, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(cache_key) DO UPDATE SET
            lookup_type = excluded.lookup_type,
            query_text = excluded.query_text,
            normalized_query = excluded.normalized_query,
            provider = excluded.provider,
            result_json = excluded.result_json,
            success = excluded.success,
            updated_at = CURRENT_TIMESTAMP
        """,
        [cache_key, lookup_type, query_text, normalized_query, provider, dumps_json(result, sort_keys=True), 1 if success else 0],
    )
    get_db().commit()


class GeocodingProvider:
    name = "base"

    def geocode(self, query: str, *, country: str = "Canada") -> dict[str, Any]:
        raise NotImplementedError


class NominatimGeocodingProvider(GeocodingProvider):
    name = "nominatim"

    def geocode(self, query: str, *, country: str = "Canada") -> dict[str, Any]:
        # Request postal fields: without addressdetails Nominatim's JSON
        # results generally omit 'address.postcode', causing valid exact
        # postal queries to fail the strict Canadian postal comparison.
        params = {"format": "jsonv2", "limit": 5, "q": query, "addressdetails": 1}
        if country.lower() == "canada":
            params["countrycodes"] = "ca"
        url = f"https://nominatim.openstreetmap.org/search?{urlencode(params)}"
        request_obj = urllib.request.Request(url, headers={"User-Agent": "Job Tracker/1.0 (local geocoding)"})
        with urllib.request.urlopen(request_obj, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, list) or not payload:
            raise ValueError("No geocoding match found")
        requested_postal = extract_canadian_postal_code(query)
        # A Nominatim result at rank 1 might be a nearby address or an
        # unrelated city. Prefer an explicitly matching returned postal code,
        # never a generic Toronto coordinate offered for a six-character code.
        match = payload[0]
        if requested_postal:
            exact = [
                item for item in payload if isinstance(item, dict)
                and extract_canadian_postal_code(
                    text((item.get("address") or {}).get("postcode")) if isinstance(item.get("address"), dict)
                    else ""
                ) == requested_postal
            ]
            if exact:
                match = exact[0]
        return {
            "latitude": float(match.get("lat")),
            "longitude": float(match.get("lon")),
            "display_name": text(match.get("display_name")),
            "postal_code": text((match.get("address") or {}).get("postcode")) if isinstance(match.get("address"), dict) else "",
            "match_level": text(match.get("type") or match.get("category")),
            "raw": match,
        }


class GeocoderCaProvider(GeocodingProvider):
    """Optional Canadian postal/address resolver selected by configuration.

    The service is deliberately opt-in.  It is useful when the public
    Nominatim instance does not return a postal-code match, but callers must
    still respect the provider's current terms, rate limits, and any required
    account/token.  No credentials are embedded in the application.
    """

    name = "geocoder.ca"

    def geocode(self, query: str, *, country: str = "Canada") -> dict[str, Any]:
        # geocoder.ca's current JSON endpoint is XML mode with json=1. The
        # older geoit=json form serves the HTML map page and cannot be parsed.
        params = {"locate": query, "geoit": "XML", "json": "1", "standard": "1"}
        token = text(os.environ.get("JOB_TRACKER_GEOCODER_CA_TOKEN"))
        if token:
            params["auth"] = token
        url = f"https://geocoder.ca/?{urlencode(params)}"
        request_obj = urllib.request.Request(url, headers={"User-Agent": "Job Tracker/1.0 (local geocoding)"})
        with urllib.request.urlopen(request_obj, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("No geocoding match found")
        latitude = payload.get("latt") or payload.get("lat") or payload.get("latitude")
        longitude = payload.get("longt") or payload.get("lon") or payload.get("longitude")
        if latitude in [None, ""] or longitude in [None, ""]:
            if text(payload.get("error")):
                raise ValueError(text(payload.get("error")))
            raise ValueError("No geocoding match found")
        return {
            "latitude": float(latitude),
            "longitude": float(longitude),
            "display_name": text(payload.get("standardized") or payload.get("address") or query),
            "raw": payload,
            "postal_code": text(payload.get("postal") or payload.get("postalcode") or payload.get("postcode")),
            "match_level": text(payload.get("matchlevel") or payload.get("match_level")),
        }


class CanadianPostalAwareProvider(GeocodingProvider):
    """Use a Canadian postal resolver for postal inputs, with Nominatim fallback.

    geocoder.ca is an optional, no-subscription public service. It is used only
    for postal-bearing queries so city/address lookups retain the existing
    Nominatim behavior. Users can still explicitly select either provider.
    """

    name = "geocoder.ca+nominatim"

    def __init__(self) -> None:
        self.canadian = GeocoderCaProvider()
        self.nominatim = NominatimGeocodingProvider()

    def geocode(self, query: str, *, country: str = "Canada") -> dict[str, Any]:
        if extract_canadian_postal_code(query):
            try:
                return self.canadian.geocode(query, country=country)
            except Exception as first_error:
                try:
                    return self.nominatim.geocode(query, country=country)
                except Exception:
                    raise first_error
        return self.nominatim.geocode(query, country=country)


class DisabledGeocodingProvider(GeocodingProvider):
    name = "disabled"

    def geocode(self, query: str, *, country: str = "Canada") -> dict[str, Any]:
        raise RuntimeError("Geocoding is disabled by configuration")


def get_geocoding_provider() -> GeocodingProvider:
    configured = text(os.environ.get("JOB_TRACKER_GEOCODING_PROVIDER")).lower().replace("_", ".")
    if configured in {"none", "disabled", "off"}:
        return DisabledGeocodingProvider()
    if configured == "geocoder.ca":
        return GeocoderCaProvider()
    if configured in {"nominatim", "osm"}:
        return NominatimGeocodingProvider()
    # geocoder.ca requires registration and eligibility for its free tier.
    # An explicit installation setting is the consent boundary.
    return NominatimGeocodingProvider()


def classify_geocoding_exception(exc: Exception) -> tuple[str, str]:
    """Return a stable, user-safe diagnostic category and message."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            return "http_403", "The geocoding provider denied this request (HTTP 403)."
        if exc.code == 429:
            return "rate_limited", "The geocoding provider is temporarily rate limited (HTTP 429)."
        return f"http_{exc.code}", f"The geocoding provider returned HTTP {exc.code}."
    if isinstance(exc, urllib.error.URLError):
        return "network_error", "The geocoding provider could not be reached."
    if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
        return "network_error", "The geocoding provider request timed out."
    if isinstance(exc, ValueError) and "no geocoding match" in str(exc).lower():
        return "no_match", "The geocoding provider found no Canadian match."
    if isinstance(exc, ValueError) and "did not match" in str(exc).lower():
        return "rejected_result", "The geocoding result was rejected because it did not match the requested Canadian location."
    if isinstance(exc, RuntimeError) and "disabled" in str(exc).lower():
        return "provider_disabled", "Geocoding is disabled in this installation."
    return "provider_error", "The geocoding provider returned an unusable result."


def redact_location_input(value: str) -> str:
    """Keep diagnostics useful without echoing a complete private postal code."""
    raw = normalize_space(value)
    postal = extract_canadian_postal_code(raw)
    if postal:
        return f"Canadian postal code ending {postal[-3:]}"
    return raw[:80]


def geocode_location_value(
    raw_value: str,
    *,
    lookup_type: str,
    profile: dict[str, str] | None = None,
    provider: GeocodingProvider | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    profile = profile or {}
    provider = provider or get_geocoding_provider()
    raw = normalize_space(raw_value)
    if not raw:
        return {
            "ok": False,
            "status": "missing",
            "original_input": "",
            "normalized_query": "",
            "latitude": "",
            "longitude": "",
            "provider": provider.name,
            "confidence": 0,
            "precision": "",
            "geocoded_at": "",
            "error": "",
            "used_fallback": False,
            "cached": False,
        }

    if looks_like_invalid_postal_code(raw):
        return {
            "ok": False,
            "status": "invalid_input",
            "original_input": raw,
            "normalized_query": raw,
            "latitude": "",
            "longitude": "",
            "provider": provider.name,
            "confidence": 0,
            "precision": "",
            "geocoded_at": datetime.now().isoformat(timespec="seconds"),
            "error": "The Canadian postal code format is invalid.",
            "failure_reasons": ["invalid_input"],
            "attempt_count": 0,
            "used_fallback": False,
            "cached": False,
        }

    candidates = build_location_lookup_candidates(raw, profile)
    if extract_canadian_postal_code(raw) and text(provider.name).lower() in {"nominatim", "geocoder.ca", "geocoder.ca+nominatim"}:
        postal = extract_canadian_postal_code(raw)
        province = infer_province_from_text(raw) or "Ontario"
        candidates.append(
            {
                "query": f"{postal[:3]}, {province}, Canada",
                "normalized_query": f"{postal[:3]} FSA, {province}, Canada",
                "precision": "FSA approximate",
                "confidence": 55,
                "used_postal_fallback": True,
            }
        )
    if not candidates:
        return {
            "ok": False,
            "status": "missing",
            "original_input": raw,
            "normalized_query": "",
            "latitude": "",
            "longitude": "",
            "provider": provider.name,
            "confidence": 0,
            "precision": "",
            "geocoded_at": "",
            "error": "No location candidate could be constructed.",
            "used_fallback": False,
            "cached": False,
        }

    errors: list[str] = []
    failure_reasons: list[str] = []
    for candidate in candidates:
        cache_key = geocoding_cache_key(lookup_type, candidate["query"], candidate["normalized_query"])
        try:
            cached = load_geocoding_cache(cache_key) if use_cache else None
        except Exception:
            cached = None
            failure_reasons.append("cache_failure")
        if cached is not None:
            cached_result = dict(cached["result"])
            cached_result.update(
                {
                    "ok": cached["success"],
                    "status": "cached" if cached["success"] else text(cached_result.get("status") or "failed"),
                    "original_input": raw,
                    "normalized_query": text(cached_result.get("normalized_query") or candidate["normalized_query"]),
                    "provider": text(cached_result.get("provider") or cached["provider"] or provider.name),
                    "cached": True,
                }
            )
            if cached_result.get("ok") and geocoding_result_matches_query(raw, candidate["normalized_query"], cached_result):
                return cached_result
            if cached_result.get("ok"):
                cached_result = {**cached_result, "ok": False, "status": "invalid_cached_result", "error": "Cached geocoding coordinates did not match the requested location."}
                failure_reasons.append("invalid_cached_result")
            errors.append(text(cached_result.get("error")) or "Cached geocoding failure.")
            if not cached_result.get("ok"):
                failure_reasons.append(text(cached_result.get("status")) or "provider_error")
            if cached_result.get("status") == "rate_limited":
                break
            # A previous rejected_result/no_match is not authoritative. Retry
            # the provider so a transient response or corrected resolver can
            # recover without waiting for the negative-cache TTL.
        try:
            lookup = provider.geocode(candidate["query"], country="Canada")
            latitude = lookup.get("latitude")
            longitude = lookup.get("longitude")
            if latitude in [None, ""] or longitude in [None, ""]:
                raise ValueError("No geocoding coordinates returned.")
            result = {
                "ok": True,
                "status": "saved",
                "original_input": raw,
                "normalized_query": candidate["normalized_query"],
                "latitude": float(latitude),
                "longitude": float(longitude),
                "provider": provider.name,
                "confidence": int(candidate["confidence"]),
                "precision": candidate["precision"],
                "geocoded_at": datetime.now().isoformat(timespec="seconds"),
                "error": "",
                "used_fallback": bool(candidate["used_postal_fallback"]),
                "display_name": text(lookup.get("display_name")),
                "postal_code": text(lookup.get("postal_code") or lookup.get("postcode") or lookup.get("postalcode")),
                "match_level": text(lookup.get("match_level") or lookup.get("matchlevel")),
                "raw": lookup.get("raw") if isinstance(lookup.get("raw"), dict) else {},
                "cached": False,
            }
            returned_postal = extract_canadian_postal_code(" ".join([
                text(result.get("postal_code")), text((lookup.get("raw") or {}).get("address", {}).get("postcode"))
                if isinstance(lookup.get("raw"), dict) and isinstance((lookup.get("raw") or {}).get("address"), dict) else "",
            ]))
            if candidate["precision"] == "postal code" and not returned_postal:
                result["precision"] = "FSA approximate"
                result["confidence"] = min(int(result["confidence"]), 55)
                result["used_fallback"] = True
                result["status"] = "approximate"
            if not geocoding_result_matches_query(raw, candidate["normalized_query"], result):
                raise ValueError("Geocoding result did not match the requested Canadian location.")
            if use_cache:
                try:
                    save_geocoding_cache(cache_key, lookup_type, candidate["query"], candidate["normalized_query"], provider.name, result, True)
                except Exception:
                    failure_reasons.append("cache_failure")
            return result
        except Exception as exc:
            status, error_message = classify_geocoding_exception(exc)
            failure = {
                "ok": False, "status": status, "original_input": raw,
                "normalized_query": candidate["normalized_query"], "latitude": "", "longitude": "",
                "provider": provider.name, "confidence": 0, "precision": candidate["precision"],
                "geocoded_at": datetime.now().isoformat(timespec="seconds"), "error": error_message,
                "used_fallback": bool(candidate["used_postal_fallback"]), "cached": False,
            }
            if use_cache:
                try:
                    save_geocoding_cache(cache_key, lookup_type, candidate["query"], candidate["normalized_query"], provider.name, failure, False)
                except Exception:
                    failure_reasons.append("cache_failure")
            errors.append(error_message)
            failure_reasons.append(status)
            if status == "rate_limited":
                break
    return {
        "ok": False,
        "status": "rate_limited" if "rate_limited" in failure_reasons else (failure_reasons[-1] if failure_reasons else "failed"),
        "original_input": raw,
        "normalized_query": candidates[-1]["normalized_query"],
        "latitude": "",
        "longitude": "",
        "provider": provider.name,
        "confidence": 0,
        "precision": candidates[-1]["precision"],
        "geocoded_at": datetime.now().isoformat(timespec="seconds"),
        "error": errors[-1] if errors else "Location could not be geocoded.",
        "failure_reasons": list(dict.fromkeys(failure_reasons)),
        "attempt_count": len(candidates),
        "used_fallback": bool(candidates[-1]["used_postal_fallback"]),
        "cached": False,
    }


def geocode_matches_canadian_location(raw_location: str, geocode: dict[str, Any]) -> bool:
    display = normalize_space(text(geocode.get("display_name") or geocode.get("normalized_query"))).lower()
    raw = normalize_space(raw_location).lower()
    expected_code = province_code_from_text(raw)
    postal = extract_canadian_postal_code(raw)
    returned_postal = extract_canadian_postal_code(
        " ".join(
            text(value)
            for value in (
                geocode.get("postal_code"),
                geocode.get("postcode"),
                geocode.get("postalcode"),
                (geocode.get("raw") or {}).get("postal_code") if isinstance(geocode.get("raw"), dict) else "",
                (geocode.get("raw") or {}).get("postalcode") if isinstance(geocode.get("raw"), dict) else "",
                (geocode.get("raw") or {}).get("postcode") if isinstance(geocode.get("raw"), dict) else "",
                (geocode.get("raw") or {}).get("address", {}).get("postcode") if isinstance((geocode.get("raw") or {}).get("address"), dict) else "",
            )
        )
    )
    if postal and returned_postal:
        return postal == returned_postal
    if postal:
        # Some Canadian geocoders return a city/province approximation for a
        # valid postal query but omit the echoed postal code. Accept that only
        # when the FSA's known locality is present; province-only evidence is
        # deliberately insufficient because it can point to arbitrary Ontario
        # coordinates. A different explicit postal code remains a rejection.
        if postal[:3] == "M2J":
            locality = any(token in display for token in ("toronto", "north york", "scarborough"))
            province = "ontario" in display or re.search(r"(?:,|\s)on(?:,|\s|$)", display) is not None
            return locality and province
        postal_prefix_province = {"A": "NL", "B": "NS", "C": "PE", "E": "NB", "G": "QC", "H": "QC", "J": "QC", "K": "ON", "L": "ON", "M": "ON", "N": "ON", "P": "ON", "R": "MB", "S": "SK", "T": "AB", "V": "BC"}.get(postal[0])
        if postal_prefix_province:
            province_name = next((normalize_space(text(name)).lower() for name, code in PROVINCE_CODE_BY_NAME.items() if code.lower() == postal_prefix_province.lower()), "")
            return province_name in display or re.search(rf"(?:,|\s){re.escape(postal_prefix_province.lower())}(?:,|\s|$)", display) is not None
        return False
    if postal and postal[0] == "M":
        expected_code = "ON"
    if expected_code:
        province_name = next((normalize_space(text(name)).lower() for name, code in PROVINCE_CODE_BY_NAME.items() if code.lower() == expected_code.lower()), "")
        return province_name in display or re.search(rf"(?:,|\s){re.escape(expected_code.lower())}(?:,|\s|$)", display) is not None
    if any(token in display for token in ("united states", "usa", "new york", "london, uk", "england")):
        return False
    return True


def geocode_matches_advertised_city(job: dict[str, Any], geocode: dict[str, Any]) -> bool:
    """Reject a successful Canadian lookup that belongs to another city."""
    advertised = " ".join(text(job.get(field)) for field in ("location", "provider_location", "workplace_address", "workplace_postal_code")).lower()
    display = normalize_space(text(geocode.get("display_name") or geocode.get("normalized_query"))).lower()
    expected = [city for city in DISCOVERY_CITY_COORDS if city != "remote" and city in advertised]
    returned = [city for city in DISCOVERY_CITY_COORDS if city != "remote" and city in display]
    # If the provider does not return a city token, preserve the result for
    # postal/street evidence; a contradictory city is the unsafe case.
    return not expected or not returned or any(city in returned for city in expected)


def geocoding_result_matches_query(raw_value: str, normalized_query: str, geocode: dict[str, Any]) -> bool:
    if not geocode_matches_canadian_location(raw_value, geocode):
        return False
    raw = normalize_space(raw_value).lower()
    if extract_canadian_postal_code(raw):
        return True
    if province_code_from_text(raw):
        return True
    city = normalize_space(raw.split(",", 1)[0]).lower()
    display = normalize_space(text(geocode.get("display_name") or geocode.get("normalized_query"))).lower()
    if city in {"", "canada", "canadian", "nationwide", "canada-wide"}:
        return True
    return city in display or city in normalize_space(normalized_query).lower()


def workplace_alternatives_for_job(job: dict[str, Any]) -> list[dict[str, Any]]:
    value = job.get("workplace_alternatives", job.get("workplace_alternatives_json"))
    alternatives = parse_json_array(value) if not isinstance(value, list) else [dict(item) for item in value if isinstance(item, dict)]
    if not alternatives and text(job.get("workplace_address")):
        alternatives = [{
            "address": text(job.get("workplace_address")),
            "postal_code": text(job.get("workplace_postal_code")),
            "precision": text(job.get("workplace_precision")) or "street address",
            "confidence": clamp_int(job.get("workplace_confidence"), 0, 100),
            "evidence": text(job.get("workplace_evidence")) or text(job.get("workplace_address")),
            "evidence_source": text(job.get("workplace_evidence_source")) or "legacy single workplace",
            "assignment_status": "confirmed",
        }]
    return alternatives


def workplace_precision_is_useful(job: dict[str, Any]) -> bool:
    """Whether a record already has a source-backed precise workplace."""
    alternatives = workplace_alternatives_for_job(job)
    if text(job.get("workplace_address")) or text(job.get("workplace_postal_code")):
        return True
    return any(text(item.get("precision")).lower() in {"street address", "postal code"} for item in alternatives)


def _safe_public_destination(url: str) -> bool:
    """Allow public HTTP(S) destinations while rejecting local/private hosts."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return False
        host = parsed.hostname.rstrip(".").lower()
        if host in {"localhost", "localhost.localdomain", "0.0.0.0", "::1"} or host.endswith(".local"):
            return False
        addresses = []
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, None)]
        return bool(addresses) and all(not address.is_private and not address.is_loopback and not address.is_link_local and not address.is_reserved for address in addresses)
    except (OSError, ValueError):
        return False


class _SafePublicRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str] | None = None):
        super().__init__()
        self.allowed_hosts = {text(host).lower().rstrip(".") for host in (allowed_hosts or set()) if text(host)}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        if not _safe_public_destination(target):
            raise urllib.error.URLError("Redirect target is not a permitted public destination")
        if self.allowed_hosts and (urlsplit(target).hostname or "").lower().rstrip(".") not in self.allowed_hosts:
            raise urllib.error.URLError("Redirect target is not an approved job-page host")
        return super().redirect_request(req, fp, code, msg, headers, target)


def _approved_job_page_url(job: dict[str, Any], url: str) -> tuple[bool, set[str]]:
    """Restrict automatic retrieval to the proven Indeed job-page shape."""
    parsed = urlsplit(normalize_space(url))
    source = text(job.get("source") or job.get("provider")).lower().replace("-", "_")
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed_hosts = {host} if host == "indeed.com" or host.endswith(".indeed.com") else set()
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    job_key = normalize_indeed_source_id(job.get("source_job_id") or job.get("job_id"))
    requested_key = text(query.get("jk"))
    if source != "indeed" or not allowed_hosts or parsed.scheme not in {"http", "https"} or parsed.path.rstrip("/") != "/viewjob":
        return False, allowed_hosts
    if not requested_key or (job_key and requested_key != job_key):
        return False, allowed_hosts
    return True, allowed_hosts


def _enrichment_fetch(url: str, *, max_age_hours: int = 168, allowed_hosts: set[str] | None = None) -> dict[str, Any]:
    """Fetch one original page with persistent cache and a hard byte/time bound."""
    url = normalize_space(url)
    if not _safe_public_destination(url):
        return {"ok": False, "status": "invalid_url", "error": "Original URL is unavailable."}
    cached = query_db("SELECT * FROM workplace_enrichment_cache WHERE url = ?", [url], one=True)
    if cached:
        try:
            age = datetime.now() - datetime.fromisoformat(text(cached["fetched_at"]).replace("Z", "+00:00").replace("+00:00", ""))
        except ValueError:
            age = timedelta.max
        if age <= timedelta(hours=max_age_hours):
            return {"ok": text(cached["status"]) == "ok", "status": text(cached["status"]), "body": text(cached["body"]), "content_type": text(cached["content_type"]), "error": text(cached["error"]), "cached": True}
    request_obj = urllib.request.Request(url, headers={"Accept": "text/html,application/xhtml+xml", "User-Agent": "Job Tracker workplace enrichment/1.0"})
    try:
        opener = urllib.request.build_opener(_SafePublicRedirect(allowed_hosts))
        with opener.open(request_obj, timeout=float(os.environ.get("JOB_TRACKER_WORKPLACE_FETCH_TIMEOUT_SECONDS", "8"))) as response:
            body = response.read(1_500_000).decode("utf-8", errors="replace")
            content_type = text(response.headers.get("Content-Type"))
            final_url = text(response.geturl()) if hasattr(response, "geturl") else url
            if allowed_hosts and (urlsplit(final_url).hostname or "").lower().rstrip(".") not in allowed_hosts:
                raise urllib.error.URLError("Final URL is not an approved job-page host")
        result = {"ok": True, "status": "ok", "body": body, "content_type": content_type, "error": "", "cached": False, "final_url": final_url}
    except urllib.error.HTTPError as exc:
        result = {"ok": False, "status": f"http_{int(exc.code)}", "body": "", "content_type": "", "error": f"HTTP {int(exc.code)}: access denied or unavailable.", "cached": False, "final_url": ""}
    except Exception as exc:
        result = {"ok": False, "status": "failed", "body": "", "content_type": "", "error": f"{type(exc).__name__}: {exc}", "cached": False, "final_url": ""}
    get_db().execute(
        """INSERT INTO workplace_enrichment_cache(url, fetched_at, status, content_type, body, error)
           VALUES (?, CURRENT_TIMESTAMP, ?, ?, ?, ?)
           ON CONFLICT(url) DO UPDATE SET fetched_at = CURRENT_TIMESTAMP, status = excluded.status,
             content_type = excluded.content_type, body = excluded.body, error = excluded.error""",
        [url, result["status"], result["content_type"], result["body"], result["error"]],
    )
    get_db().commit()
    return result


def _visible_job_page_text(page: str) -> str:
    """Return visible page prose without scripts, styles or security chrome."""
    value = html.unescape(page or "")
    value = re.sub(r"<!--.*?-->", " ", value, flags=re.I | re.S)
    value = re.sub(r"<\s*(?:script|style|noscript|template|svg|canvas)\b[^>]*>.*?<\s*/\s*(?:script|style|noscript|template|svg|canvas)\s*>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<\s*br\s*/?>", "\n", value, flags=re.I)
    value = re.sub(r"</\s*(?:p|div|li|h[1-6]|tr|td|section)\s*>", "\n", value, flags=re.I)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"[ \t]+", " ", value).strip()


def _job_page_matches_intended_posting(job: dict[str, Any], page: str, page_url: str) -> bool:
    """Reject an approved-host page if it no longer identifies this vacancy."""
    parsed = urlsplit(page_url)
    if (parsed.hostname or "").lower().endswith("indeed.com"):
        expected = normalize_indeed_source_id(job.get("source_job_id") or job.get("job_id"))
        page_key = dict(parse_qsl(parsed.query, keep_blank_values=True)).get("jk", "")
        if expected and page_key and page_key != expected:
            return False
        if expected and not page_key:
            visible = _visible_job_page_text(page).lower()
            identity_terms = [normalize_space(text(job.get("title"))).lower(), normalize_space(text(job.get("company"))).lower()]
            identity_terms = [term for term in identity_terms if len(term) >= 4]
            return any(term in visible for term in identity_terms)
    return True


def _workplace_location_is_plausible(item: dict[str, Any], advertised_location: str) -> bool:
    """Reject postal/province evidence that cannot belong to the advertised area."""
    advertised = normalize_space(advertised_location).upper()
    postal = normalize_canadian_postal_code(extract_canadian_postal_code(text(item.get("postal_code") or item.get("address"))))
    if postal:
        province = province_code_from_text(advertised)
        postal_prefixes = {"ON": "KLMNP", "BC": "V", "AB": "T", "SK": "S", "MB": "R", "QC": "GHJ", "NB": "E", "NS": "B", "PE": "C", "NL": "A"}
        if province and postal[:1] not in postal_prefixes.get(province, ""):
            return False
        if "TORONTO" in advertised and not postal.startswith("M"):
            return False
        if "MISSISSAUGA" in advertised and not postal.startswith("L"):
            return False
    address = normalize_space(text(item.get("address"))).upper()
    known_cities = ("TORONTO", "MISSISSAUGA", "MARKHAM", "VAUGHAN", "RICHMOND HILL", "NORTH YORK", "SCARBOROUGH", "BRAMPTON", "OAKVILLE")
    advertised_cities = [city for city in known_cities if city in advertised]
    address_cities = [city for city in known_cities if city in address]
    return not (advertised_cities and address_cities and not set(advertised_cities) & set(address_cities))


def _stored_workplace_alternatives(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Recover workplace evidence already retained by JobSpy before fetching."""
    row = dict(job)
    raw = parse_json_object(job.get("provider_raw_json"))
    if raw:
        row["provider_raw_json"] = raw
        row["raw"] = raw
    row["location_header"] = text(job.get("provider_location")) or text(job.get("location"))
    row["title_header"] = "\n".join(filter(None, [text(job.get("provider_title")), text(job.get("title")), row["location_header"]]))
    result = extract_workplace_location(row, text(job.get("job_description")), row["location_header"])
    alternatives = result.get("alternatives") or ([] if not result.get("address") and not result.get("postal_code") else [result])
    recovered: list[dict[str, Any]] = []
    for item in alternatives:
        candidate = dict(item)
        if text(candidate.get("precision")).lower() not in {"street address", "postal code"}:
            continue
        if not _workplace_location_is_plausible(candidate, text(job.get("location")) or row["location_header"]):
            continue
        candidate["source_url"] = text(job.get("url")) or text(job.get("application_url"))
        candidate["extraction_method"] = text(candidate.get("extraction_method")) or "stored_jobspy_evidence"
        candidate["evidence_source"] = text(candidate.get("evidence_source")) or "saved JobSpy evidence"
        candidate["assignment_status"] = "candidate_unverified"
        candidate["verification_note"] = "Recovered from saved provider evidence; verify the workplace before relying on commute distance."
        recovered.append(candidate)
    return recovered


def _extract_workplace_from_page(job: dict[str, Any], page: str, original_url: str) -> list[dict[str, Any]]:
    """Extract matching JSON-LD and visible role text, never page scripts/chrome."""
    lowered = page.lower()
    if any(marker in lowered for marker in ("cf-chl-", "__cf$cv$params", "challenge-platform", "just a moment...")):
        return []
    if not _job_page_matches_intended_posting(job, page, original_url):
        return []
    structured: list[Any] = []
    for raw in re.findall(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", page, re.I | re.S):
        try:
            structured.append(json.loads(html.unescape(raw)))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    row = {"structured_data": structured, "location": text(job.get("location")), "location_header": text(job.get("provider_location")) or text(job.get("location")), "title": text(job.get("title")), "source": text(job.get("source"))}
    extracted = extract_workplace_location(row, _visible_job_page_text(page), text(job.get("location")))
    alternatives = extracted.get("alternatives") or []
    accepted: list[dict[str, Any]] = []
    for item in alternatives:
        if text(item.get("precision")).lower() not in {"street address", "postal code"}:
            continue
        item["source_url"] = original_url
        item["extraction_method"] = text(item.get("extraction_method")) or ("json_ld" if "JSON-LD" in text(item.get("evidence_source")) else "labelled_text")
        item["assignment_status"] = "candidate_unverified"
        item["verification_note"] = "Extracted from the original posting; verify the workplace before relying on commute distance."
        if not _workplace_location_is_plausible(item, text(job.get("location"))):
            continue
        accepted.append(item)
    return accepted


def _attach_candidate_workplaces(job: dict[str, Any], alternatives: list[dict[str, Any]], *, source: str) -> dict[str, Any]:
    """Attach retrieved evidence without turning it into an owner confirmation."""
    if not alternatives:
        return job
    had_existing_precise_workplace = workplace_precision_is_useful(job)
    alternatives = [dict(item, assignment_status="candidate_unverified") for item in alternatives]
    job["workplace_alternatives"] = alternatives
    job["workplace_alternatives_json"] = dumps_json(alternatives)
    # Keep the legacy scalar fields empty for unconfirmed evidence. The
    # alternatives remain available to the UI/geocoder and owner confirmation
    # endpoint, while existing owner-confirmed values are never overwritten.
    if not had_existing_precise_workplace or "candidate" in text(job.get("workplace_precision")).lower():
        job["workplace_address"] = ""
        job["workplace_postal_code"] = ""
        strongest = max(
            alternatives,
            key=lambda item: (text(item.get("precision")).lower() == "street address", bool(item.get("postal_code")), clamp_int(item.get("confidence"), 0, 100)),
        )
        job["workplace_precision"] = "candidate street address" if text(strongest.get("precision")).lower() == "street address" else "candidate postal code"
        job["workplace_confidence"] = clamp_int(strongest.get("confidence"), 0, 100)
        job["workplace_evidence"] = text(strongest.get("evidence"))
        job["workplace_evidence_source"] = source
    return job


def _automatically_enrich_indeed_jobs(jobs: list[dict[str, Any]], *, limit: int = MAX_AUTOMATIC_INDEED_WORKPLACE_FETCHES) -> dict[str, int]:
    """Recover a small number of missing Indeed locations during discovery.

    This deliberately runs after JobSpy normalization but before geographic
    scoring. It is a bounded sequential queue so Flask/SQLite request state is
    not shared across worker threads; the persistent URL cache still avoids
    repeated successful or blocked requests.
    """
    stats = {"considered": 0, "requested": 0, "succeeded": 0, "precise": 0, "city_only": 0, "failed": 0}
    denial_attempts = 0
    provider_blocked = False
    denial_limit = 3
    for job in jobs:
        if stats["considered"] >= max(0, int(limit)):
            break
        source = text(job.get("source") or job.get("provider")).lower().replace("-", "_")
        if source != "indeed" or workplace_precision_is_useful(job):
            continue
        original_url = text(job.get("url")) or text(job.get("original_posting_url"))
        approved, allowed_hosts = _approved_job_page_url(job, original_url)
        if not approved:
            continue
        stats["considered"] += 1
        stored = _stored_workplace_alternatives(job)
        if stored:
            _attach_candidate_workplaces(job, stored, source="saved JobSpy evidence")
            stats["succeeded"] += 1
            stats["precise"] += 1
            continue
        if provider_blocked:
            continue
        stats["requested"] += 1
        fetched = _enrichment_fetch(original_url, allowed_hosts=allowed_hosts)
        if text(fetched.get("status")) in {"http_401", "http_403"}:
            denial_attempts += 1
            if denial_attempts >= denial_limit:
                provider_blocked = True
        if not fetched.get("ok"):
            stats["failed"] += 1
            continue
        alternatives = _extract_workplace_from_page(job, text(fetched.get("body")), text(fetched.get("final_url")) or original_url)
        if not alternatives:
            stats["city_only"] += 1
            continue
        _attach_candidate_workplaces(job, alternatives, source="Indeed original posting")
        stats["succeeded"] += 1
        stats["precise"] += 1
    return stats


def enrich_existing_workplace_locations(*, apply: bool = False, limit: int = 25, offset: int = 0, candidate_profile_id: int = 0, search_execution_id: str = "", job_ids: list[int] | None = None) -> dict[str, Any]:
    """Preview/apply bounded workplace enrichment for any job category."""
    empty = {"processed": 0, "gained_verified": 0, "gained_candidate": 0, "remained_city_only": 0, "failed": 0, "preview": not apply, "records": [], "blocked_providers": [], "provider_denial_attempts": {}}
    if not candidate_profile_id:
        return {**empty, "error": "Select an applicant profile before enriching workplace locations."}
    execution_id = text(search_execution_id)
    if execution_id and not re.fullmatch(r"[0-9a-fA-F]{16,64}", execution_id):
        return {**empty, "error": "The saved search identifier is invalid."}
    requested_ids = sorted({clamp_int(item, 1, 10**9) for item in (job_ids or []) if clamp_int(item, 1, 10**9)})
    if execution_id:
        memberships = query_db(
            """SELECT m.job_id FROM discovery_search_memberships m
               WHERE m.search_execution_id = ? AND m.applicant_profile_id IN (0, ?)
                 AND m.category IN ('actionable', 'review_required')""",
            [execution_id, candidate_profile_id],
        )
        available_ids = {int(row["job_id"]) for row in memberships}
        if requested_ids and not set(requested_ids).issubset(available_ids):
            return {**empty, "error": "One or more selected jobs do not belong to the selected applicant search."}
        cohort_ids = requested_ids or sorted(available_ids)
    elif requested_ids:
        placeholders = ",".join("?" for _ in requested_ids)
        owned = query_db(
            f"""SELECT DISTINCT j.id FROM jobs j
                WHERE j.id IN ({placeholders}) AND (j.candidate_profile_id IN ('', 0, ?)
                   OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = j.id AND p.applicant_profile_id = ?)
                   OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ?))""",
            [*requested_ids, candidate_profile_id, candidate_profile_id, candidate_profile_id],
        )
        cohort_ids = [int(row["id"]) for row in owned]
        if len(cohort_ids) != len(requested_ids):
            return {**empty, "error": "One or more selected jobs is not owned by the selected applicant."}
    else:
        rows = query_db(
            """SELECT DISTINCT j.id FROM jobs j
               WHERE j.discovery_first_seen_at <> ''
                 AND j.discovery_result_category IN ('actionable', 'review_required')
                 AND (j.candidate_profile_id IN ('', 0, ?)
                   OR EXISTS (SELECT 1 FROM discovery_applicant_presentations p WHERE p.job_id = j.id AND p.applicant_profile_id = ?)
                   OR EXISTS (SELECT 1 FROM discovery_applicant_states s WHERE s.job_id = j.id AND s.applicant_profile_id = ?))
               ORDER BY j.id DESC LIMIT ?""",
            [candidate_profile_id, candidate_profile_id, candidate_profile_id, clamp_int(limit, 1, 50)],
        )
        cohort_ids = [int(row["id"]) for row in rows]
    if not cohort_ids:
        return {**empty, "search_execution_id": execution_id, "cohort_total": 0, "error": "No applicant-owned actionable or review jobs need workplace enrichment."}
    placeholders = ",".join("?" for _ in cohort_ids)
    cohort_rows = query_db(f"SELECT * FROM jobs WHERE id IN ({placeholders}) ORDER BY id", cohort_ids)
    def precision_counts(rows: list[Any]) -> dict[str, int]:
        counts = {"total": len(rows), "street": 0, "postal": 0, "candidate": 0, "city_only": 0}
        for row in rows:
            item = dict(row)
            precision = text(item.get("workplace_precision")).lower()
            if "candidate" in precision:
                counts["candidate"] += 1
            elif text(item.get("workplace_address")):
                counts["street"] += 1
            elif text(item.get("workplace_postal_code")) or precision == "postal code":
                counts["postal"] += 1
            else:
                counts["city_only"] += 1
        return counts
    before_counts = precision_counts(cohort_rows)
    conditions = ["discovery_first_seen_at != ''", "(workplace_address = '' AND workplace_postal_code = '')", f"id IN ({placeholders})"]
    args: list[Any] = list(cohort_ids)
    total = query_db(f"SELECT COUNT(*) AS count FROM jobs WHERE {' AND '.join(conditions)}", args, one=True)
    # The browser may send the durable actionable IDs to prove applicant and
    # search membership.  Keep pagination independent of whether that explicit
    # cohort list was supplied.
    # A selected search is a durable cohort. Even when the browser sends all
    # member IDs as proof of scope, offset must advance through that cohort.
    # An explicit apply request names only the preview records being applied,
    # so it must process those IDs regardless of the preview page offset.
    page_offset = 0 if apply and requested_ids else max(0, int(offset or 0))
    rows = query_db(f"SELECT * FROM jobs WHERE {' AND '.join(conditions)} ORDER BY id LIMIT ? OFFSET ?", [*args, clamp_int(limit, 1, 50), page_offset])
    summary = {**empty, "offset": max(0, int(offset or 0)), "next_offset": max(0, int(offset or 0)) + len(rows), "has_more": max(0, int(offset or 0)) + len(rows) < int(total["count"] or 0), "before_counts": before_counts, "after_counts": dict(before_counts), "cohort_total": len(cohort_ids), "search_execution_id": execution_id}
    denial_attempts: dict[str, int] = {}
    blocked_providers: set[str] = set()
    denial_limit = 3
    for row in rows:
        job = dict(row)
        job_id = int(job["id"])
        before_precision = text(job.get("workplace_precision")) or "city-only"
        original_url = text(job.get("url")) or text(job.get("application_url"))
        alternatives = _stored_workplace_alternatives(job)
        evidence_source = "saved JobSpy evidence" if alternatives else ""
        fetched = None
        if not alternatives and "remote" in text(job.get("remote_type") or job.get("work_arrangement")).lower():
            summary["records"].append({"id": job_id, "title": text(job.get("title")), "company": text(job.get("company")), "status": "remote_not_required", "before_precision": before_precision, "after_precision": before_precision, "reason": "Remote posting does not require workplace retrieval.", "url": original_url})
            continue
        provider_host = (urlsplit(original_url).hostname or "").lower().rstrip(".")
        if not alternatives and original_url and provider_host in blocked_providers:
            fetched = {"ok": False, "status": "provider_blocked", "error": f"Provider access was stopped after {denial_limit} repeated HTTP denial responses."}
        elif not alternatives and original_url:
            approved, allowed_hosts = _approved_job_page_url(job, original_url)
            if not approved:
                fetched = {"ok": False, "status": "not_eligible", "error": "Automatic retrieval is limited to approved Indeed job pages."}
            else:
                fetched = _enrichment_fetch(original_url, allowed_hosts=allowed_hosts)
                if text(fetched.get("status")) in {"http_401", "http_403"}:
                    denial_attempts[provider_host] = denial_attempts.get(provider_host, 0) + 1
                    if denial_attempts[provider_host] >= denial_limit:
                        blocked_providers.add(provider_host)
            summary["processed"] += 1
            if fetched.get("ok"):
                alternatives = _extract_workplace_from_page(job, text(fetched.get("body")), original_url)
                evidence_source = "original posting"
        if not alternatives:
            summary["remained_city_only"] += 1
            status = "blocked" if fetched and (text(fetched.get("status")).startswith("http_") or text(fetched.get("status")) == "provider_blocked") else ("not_eligible" if fetched and text(fetched.get("status")) == "not_eligible" else "city_only")
            if fetched and not fetched.get("ok"):
                summary["failed"] += 1
            summary["records"].append({"id": job_id, "title": text(job.get("title")), "company": text(job.get("company")), "status": status, "before_precision": before_precision, "after_precision": before_precision, "reason": (fetched or {}).get("error", "No reliable stored workplace evidence."), "url": original_url})
            continue
        has_street = any(text(item.get("precision")).lower() == "street address" for item in alternatives)
        status = "candidate_address" if has_street else "postal_code"
        summary["gained_candidate"] += 1
        summary["records"].append({"id": job_id, "title": text(job.get("title")), "company": text(job.get("company")), "status": status, "before_precision": before_precision, "after_precision": "candidate street address" if has_street else "postal code", "alternatives": alternatives, "url": original_url, "evidence_source": evidence_source})
        if apply:
            current = query_db("SELECT * FROM jobs WHERE id = ?", [job_id], one=True)
            if current and not workplace_precision_is_useful(dict(current)):
                update = alternatives[0] if len(alternatives) == 1 else None
                get_db().execute(
                    """UPDATE jobs SET workplace_alternatives_json = ?, workplace_address = '', workplace_postal_code = '', workplace_evidence = ?, workplace_evidence_source = ?, workplace_precision = ?, workplace_confidence = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    [dumps_json(alternatives), text(update.get("evidence")) if update else "", text(update.get("evidence_source")) if update else evidence_source, "candidate street address" if has_street else "postal code", clamp_int(update.get("confidence"), 0, 100) if update else 0, job_id],
                )
    summary["blocked_providers"] = sorted(blocked_providers)
    summary["provider_denial_attempts"] = denial_attempts
    if apply:
        get_db().commit()
        refreshed = query_db(f"SELECT * FROM jobs WHERE id IN ({placeholders}) ORDER BY id", cohort_ids)
        summary["after_counts"] = precision_counts(refreshed)
    return summary


def geocode_workplace_alternative(
    alternative: dict[str, Any], profile: dict[str, str], origin: dict[str, Any],
    provider: GeocodingProvider, *, use_cache: bool, parent_location: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    enriched = {
        **alternative,
        "location": text(alternative.get("location")) or parent_location,
        # The city matcher uses normalized workplace fields. Preserve the
        # source alternative address so a Mississauga alternative is not
        # judged only against the parent posting's Toronto city.
        "workplace_address": text(alternative.get("workplace_address")) or text(alternative.get("address")),
        "workplace_postal_code": text(alternative.get("workplace_postal_code")) or text(alternative.get("postal_code")),
    }
    lookups = list(dict.fromkeys(filter(None, [text(enriched.get("address")), text(enriched.get("postal_code"))])))
    geocode: dict[str, Any] = {}
    for lookup in lookups:
        candidate = geocode_location_value(lookup, lookup_type="job", profile=profile, provider=provider, use_cache=use_cache)
        if candidate.get("ok") and geocode_matches_canadian_location(lookup, candidate) and geocode_matches_advertised_city(enriched, candidate):
            geocode = candidate
            break
        # Rejected successful lookups are never safe fallbacks. Retain only a
        # failure for diagnostics, otherwise leave coordinates unverified.
        if not geocode and not candidate.get("ok"):
            geocode = candidate
    verified = bool(
        geocode.get("ok")
        and text(enriched.get("precision")) == "street address"
        and text(geocode.get("precision")).lower() not in {"", "city", "region", "province", "country"}
    )
    enriched.update({
        "normalized_address": text(geocode.get("normalized_query")) if verified else "",
        "latitude": geocode.get("latitude") if verified else "",
        "longitude": geocode.get("longitude") if verified else "",
        "geocode_provider": text(geocode.get("provider")),
        "geocode_precision": text(geocode.get("precision")),
        "geocode_confidence": clamp_int(geocode.get("confidence"), 0, 100),
        "geocode_status": text(geocode.get("status")) or ("verified" if verified else "unverified"),
        "coordinates_verified": verified,
    })
    if verified:
        distance = location_distance_snapshot(origin, text(enriched.get("address")), "On-site", "remote_after_local", geocode)
        enriched.update({
            "distance_km": distance["distance_km"],
            "distance_label": distance["distance_label"],
            "distance_note": distance.get("distance_note", ""),
            "distance_origin_label": distance.get("origin_label", ""),
        })
    else:
        enriched.update({"distance_km": 9999, "distance_label": "unknown", "distance_note": "Distance unavailable"})
    return enriched, geocode


def calculate_driving_route(origin: dict[str, Any], destination: dict[str, Any]) -> dict[str, Any]:
    """Return a routed commute only when the installation opted into Routes.

    Straight-line geocoding remains useful context, but is never reported as
    driving.  The API call is bounded and deliberately has no traffic claim.
    """
    api_key = text(os.environ.get("JOB_TRACKER_GOOGLE_ROUTES_API_KEY"))
    try:
        origin_lat, origin_lon = float(origin.get("latitude")), float(origin.get("longitude"))
        dest_lat, dest_lon = float(destination.get("latitude")), float(destination.get("longitude"))
    except (TypeError, ValueError):
        return {"ok": False, "status": "unavailable", "error": "Both commute endpoints need verified coordinates."}
    if not api_key:
        return {"ok": False, "status": "not_configured", "error": "Google Routes API is not configured; Maps links remain available."}
    body = json.dumps({
        "origin": {"location": {"latLng": {"latitude": origin_lat, "longitude": origin_lon}}},
        "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lon}}},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_UNAWARE",
        "computeAlternativeRoutes": False,
    }).encode("utf-8")
    request_obj = urllib.request.Request(
        "https://routes.googleapis.com/directions/v2:computeRoutes", data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": api_key,
                 "X-Goog-FieldMask": "routes.distanceMeters,routes.duration"},
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=float(os.environ.get("JOB_TRACKER_ROUTING_TIMEOUT_SECONDS", "8"))) as response:
            payload = json.loads(response.read().decode("utf-8"))
        route = (payload.get("routes") or [{}])[0]
        distance_m = float(route.get("distanceMeters") or 0)
        duration_seconds = float(str(route.get("duration") or "0").rstrip("s"))
        if distance_m <= 0:
            raise ValueError("Routes API returned no usable route")
        return {"ok": True, "status": "routed", "distance_km": distance_m / 1000,
                "duration_minutes": duration_seconds / 60, "source": "google_routes",
                "assumption": "Driving, traffic-unaware provider estimate."}
    except Exception as exc:  # bounded optional enrichment must not block discovery
        return {"ok": False, "status": "unavailable", "source": "google_routes", "error": str(exc)}


def geocode_discovery_job(
    job: dict[str, Any],
    profile: dict[str, str],
    origin: dict[str, Any],
    provider: GeocodingProvider | None = None,
    use_cache: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    provider = provider or get_geocoding_provider()
    alternatives = workplace_alternatives_for_job(job)
    if len(alternatives) > 1:
        enriched_alternatives = []
        geocodes = []
        for alternative in alternatives:
            enriched, alternative_geocode = geocode_workplace_alternative(
                alternative, profile, origin, provider, use_cache=use_cache, parent_location=text(job.get("location")),
            )
            enriched["assignment_status"] = "advertised_alternative"
            enriched_alternatives.append(enriched)
            geocodes.append(alternative_geocode)
        job["workplace_alternatives"] = enriched_alternatives
        job["workplace_alternatives_json"] = dumps_json(enriched_alternatives)
        job["workplace_address"] = ""
        job["workplace_postal_code"] = ""
        job["workplace_precision"] = "multiple alternatives"
        job["location_original"] = text(job.get("location"))
        job["normalized_location"] = f"{len(enriched_alternatives)} advertised workplace alternatives"
        job["location_provider"] = "multiple"
        job["location_confidence"] = min((clamp_int(item.get("geocode_confidence"), 0, 100) for item in enriched_alternatives), default=0)
        job["location_precision"] = "multiple street addresses"
        job["location_geocoded_at"] = datetime.now().isoformat(timespec="seconds")
        job["location_geocoding_error"] = "; ".join(
            text(item.get("error")) for item in geocodes if item and not item.get("ok") and text(item.get("error"))
        )
        job["location_cached"] = bool(geocodes) and all(bool(item.get("cached")) for item in geocodes if item)
        job["location_geocode_status"] = "multiple_alternatives"
        job["location_latitude"] = ""
        job["location_longitude"] = ""
        # Never substitute the closest option for an assigned workplace.
        job["distance_km"] = 9999
        job["city_estimate_km"] = None
        job["distance_confidence"] = 0
        job["distance_type"] = "multiple_alternatives"
        job["commute_status"] = "unassigned_workplace"
        job["commute_source"] = ""
        job["distance_label"] = "multiple_alternatives"
        job["distance_note"] = "Multiple advertised workplace alternatives; assigned site not confirmed."
        job["distance_origin_label"] = text(origin.get("normalized"))
        job["distance_origin_precision"] = text(origin.get("precision"))
        job["distance_origin_status"] = text(origin.get("status"))
        job["distance_cached"] = job["location_cached"]
        return job, {
            "ok": any(bool(item.get("coordinates_verified")) for item in enriched_alternatives),
            "status": "multiple_alternatives", "provider": "multiple",
            "alternative_count": len(enriched_alternatives),
            "verified_count": sum(bool(item.get("coordinates_verified")) for item in enriched_alternatives),
            "cached": job["location_cached"], "error": job["location_geocoding_error"],
        }
    raw_location = text(job.get("location"))
    provider_location = text(job.get("provider_location"))
    workplace_address = text(job.get("workplace_address"))
    workplace_postal = text(job.get("workplace_postal_code"))
    lookup_values: list[tuple[str, str]] = []
    for label, value in (
        ("street address", workplace_address),
        ("postal code", workplace_postal),
        ("provider location", provider_location),
        ("posting location", raw_location),
    ):
        if value and value not in {item[1] for item in lookup_values}:
            lookup_values.append((label, value))
    geocode = {}
    geocode_lookup_value = ""
    attempts: list[str] = []
    for label, lookup in lookup_values or [("posting location", raw_location)]:
        candidate = geocode_location_value(lookup, lookup_type="job", profile=profile, provider=provider, use_cache=use_cache)
        attempts.append(f"{label}: {lookup} -> {text(candidate.get('status')) or ('ok' if candidate.get('ok') else 'failed')}")
        if candidate.get("ok") and geocode_matches_canadian_location(lookup, candidate) and geocode_matches_advertised_city(job, candidate):
            geocode = candidate
            geocode_lookup_value = lookup
            break
        if not geocode:
            geocode = candidate
    if geocode.get("ok") and (
        not geocode_lookup_value
        or not geocode_matches_canadian_location(geocode_lookup_value, geocode)
        or not geocode_matches_advertised_city(job, geocode)
    ):
        geocode = {
            **geocode, "ok": False, "status": "invalid_location", "latitude": "", "longitude": "",
            "normalized_query": raw_location,
            "error": "Geocoding result did not match the posting's advertised city or Canadian location.",
        }
    job["location_original"] = raw_location
    job["normalized_location"] = text(geocode.get("normalized_query")) or raw_location
    job["location_provider"] = text(geocode.get("provider"))
    job["location_confidence"] = clamp_int(geocode.get("confidence"), 0, 100)
    job["location_precision"] = text(geocode.get("precision"))
    job["location_geocoded_at"] = text(geocode.get("geocoded_at"))
    job["location_geocoding_error"] = "; ".join(attempts) if attempts and not geocode.get("ok") else text(geocode.get("error"))
    job["location_cached"] = bool(geocode.get("cached"))
    job["location_geocode_status"] = text(geocode.get("status"))
    job["location_latitude"] = geocode.get("latitude")
    job["location_longitude"] = geocode.get("longitude")
    distance = location_distance_snapshot(origin, raw_location, text(job.get("remote_type")), "remote_after_local", geocode)
    job["distance_km"] = distance["distance_km"]
    job["city_estimate_km"] = distance.get("city_estimate_km")
    job["distance_confidence"] = distance["confidence"]
    job["distance_type"] = "remote" if distance["distance_label"] == "remote" else "straight_line" if distance["distance_label"] == "approximate" else "unknown"
    job["commute_status"] = "not_applicable" if distance["distance_label"] == "remote" else "unavailable"
    job["commute_source"] = ""
    job["distance_label"] = distance["distance_label"]
    job["distance_note"] = distance.get("distance_note", "")
    job["distance_origin_label"] = distance.get("origin_label", "")
    job["distance_origin_precision"] = text(origin.get("precision"))
    job["distance_origin_status"] = text(origin.get("status"))
    job["distance_cached"] = bool(geocode.get("cached"))
    job["commute_distance_km"] = 0
    job["commute_duration_minutes"] = 0
    job["commute_calculated_at"] = ""
    job["commute_assumption"] = ""
    if distance["distance_label"] == "remote":
        job["commute_assumption"] = "Remote role; commute does not apply."
    elif geocode.get("ok") and origin.get("latitude") not in (None, "") and origin.get("longitude") not in (None, ""):
        route = calculate_driving_route(origin, geocode)
        if route.get("ok"):
            job["commute_status"] = "routed"
            job["commute_source"] = text(route.get("source"))
            job["commute_distance_km"] = route.get("distance_km", 0)
            job["commute_duration_minutes"] = route.get("duration_minutes", 0)
            job["commute_calculated_at"] = datetime.now().isoformat(timespec="seconds")
            job["commute_assumption"] = text(route.get("assumption"))
        else:
            job["commute_source"] = text(route.get("source"))
            job["commute_assumption"] = text(route.get("error"))
    if len(alternatives) == 1:
        enriched, _ = geocode_workplace_alternative(alternatives[0], profile, origin, provider, use_cache=use_cache)
        job["workplace_alternatives"] = [enriched]
        job["workplace_alternatives_json"] = dumps_json([enriched])
    return job, geocode


def profile_home_location(profile: dict[str, str]) -> dict[str, Any]:
    normalized = text(profile.get("home_location_normalized")) or text(profile.get("location"))
    lat = profile.get("home_location_latitude")
    lon = profile.get("home_location_longitude")
    status = text(profile.get("home_location_status"))
    try:
        latitude = float(lat) if text(lat) else None
        longitude = float(lon) if text(lon) else None
    except (TypeError, ValueError):
        latitude = longitude = None
    error = text(profile.get("home_location_error"))
    if latitude is not None and longitude is not None and not home_coordinates_match_location(profile, latitude, longitude):
        latitude = longitude = None
        status = "invalid_cached"
        error = "Cached home coordinates do not match the saved Canadian location; distance remains unknown."
    return {
        "input": text(profile.get("home_location_original") or profile.get("location")),
        "normalized": normalized,
        "latitude": latitude,
        "longitude": longitude,
        "provider": text(profile.get("home_location_provider")),
        "confidence": clamp_int(profile.get("home_location_confidence"), 0, 100),
        "precision": text(profile.get("home_location_precision")),
        "geocoded_at": text(profile.get("home_location_geocoded_at")),
        "status": status or ("saved" if normalized else "missing"),
        "error": error,
    }


CANADIAN_PROVINCE_COORDINATE_BOUNDS = {
    "ON": (41.6, 56.9, -95.2, -74.3), "AB": (48.9, 60.0, -120.0, -109.0),
    "BC": (48.2, 60.0, -139.1, -114.0), "QC": (45.0, 62.6, -79.8, -57.0),
    "MB": (49.0, 60.1, -102.1, -88.9), "SK": (49.0, 60.1, -110.1, -101.9),
    "NS": (43.3, 47.1, -66.5, -59.5), "NB": (44.5, 48.1, -69.1, -63.7),
    "NL": (46.5, 60.5, -67.8, -52.5), "PE": (46.0, 47.1, -64.6, -61.9),
    "YT": (59.0, 69.7, -141.1, -123.8), "NT": (60.0, 78.5, -136.5, -102.0),
    "NU": (51.0, 83.2, -120.0, -61.0),
}


def home_coordinates_match_location(profile: dict[str, Any], latitude: float, longitude: float) -> bool:
    raw = " ".join(text(profile.get(field)) for field in ("location", "home_location_original", "home_location_normalized"))
    postal = extract_canadian_postal_code(raw)
    province = "ON" if postal and postal[0] == "M" else province_code_from_text(raw)
    lowered = raw.lower()
    if not province:
        province = {"toronto": "ON", "calgary": "AB", "vancouver": "BC"}.get(
            next((city for city in ("toronto", "calgary", "vancouver") if city in lowered), ""), ""
        )
    bounds = CANADIAN_PROVINCE_COORDINATE_BOUNDS.get(province)
    if not bounds:
        return True
    min_lat, max_lat, min_lon, max_lon = bounds
    return min_lat <= latitude <= max_lat and min_lon <= longitude <= max_lon


def discovery_origin_available(profile: dict[str, str]) -> bool:
    origin = profile_home_location(profile)
    return origin["latitude"] is not None and origin["longitude"] is not None and origin["status"] in {"saved", "cached"}


def looks_like_invalid_postal_code(raw_value: str) -> bool:
    raw = normalize_space(raw_value)
    compact = re.sub(r"[^A-Za-z0-9]", "", raw)
    if len(compact) > 7 or len(compact) < 5:
        return False
    if not any(char.isalpha() for char in compact) or not any(char.isdigit() for char in compact):
        return False
    return extract_canadian_postal_code(raw) == ""


def geocode_profile_home_location(profile: dict[str, str], provider: GeocodingProvider | None = None) -> tuple[dict[str, str], dict[str, Any]]:
    raw = text(profile.get("location"))
    if raw and looks_like_invalid_postal_code(raw):
        raise ValueError("Invalid Canadian postal code. Use a format like M5V 2T6.")

    if not raw:
        profile.update(
            {
                "home_location_original": "",
                "home_location_normalized": "",
                "home_location_query": "",
                "home_location_latitude": "",
                "home_location_longitude": "",
                "home_location_provider": "",
                "home_location_confidence": "",
                "home_location_precision": "",
                "home_location_geocoded_at": "",
                "home_location_status": "missing",
                "home_location_error": "",
            }
        )
        return profile, {
            "ok": False,
            "status": "missing",
            "message": "Location not configured.",
            "display": "",
        }

    result = geocode_location_value(raw, lookup_type="profile", profile=profile, provider=provider)
    profile.update(
        {
            "home_location_original": raw,
            "home_location_normalized": text(result.get("normalized_query")),
            "home_location_query": text(result.get("normalized_query")),
            "home_location_latitude": text(result.get("latitude")),
            "home_location_longitude": text(result.get("longitude")),
            "home_location_provider": text(result.get("provider")),
            "home_location_confidence": str(clamp_int(result.get("confidence"), 0, 100)) if result.get("ok") else "",
            "home_location_precision": text(result.get("precision")),
            "home_location_geocoded_at": text(result.get("geocoded_at")),
            "home_location_status": text(result.get("status")),
            "home_location_error": text(result.get("error")),
        }
    )
    display = text(result.get("normalized_query")) or raw
    message = (
        f"Location saved: {display} — {text(result.get('precision')) or 'unknown'}"
        + (f", {text(result.get('status'))}." if text(result.get("status")) else ".")
    )
    return profile, {"ok": bool(result.get("ok")), "status": text(result.get("status")), "message": message, "display": display, "precision": text(result.get("precision")), "result": result}


def province_code_from_text(value: str) -> str:
    lowered = normalize_space(value).lower()
    if not lowered:
        return ""
    for key, province in sorted(PROVINCE_LOOKUP.items(), key=lambda item: len(item[0]), reverse=True):
        if re.search(rf"\b{re.escape(key)}\b", lowered):
            return PROVINCE_CODE_BY_NAME.get(province.lower(), key.upper())
    return ""


def normalize_discovery_city_region(display_name: str, fallback: str = "") -> str:
    raw = normalize_space(display_name) or normalize_space(fallback)
    if not raw:
        return ""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    province_code = ""
    for part in reversed(parts):
        code = province_code_from_text(part)
        if code:
            province_code = code
            break
    city = ""
    if province_code:
        for part in parts:
            if province_code_from_text(part):
                break
            if part.lower() == "canada" or extract_canadian_postal_code(part):
                continue
            city = part
        city = normalize_space(city or fallback)
    else:
        city = normalize_space(parts[0] if parts else fallback)
    if city and province_code:
        return f"{city}, {province_code}"
    return city or raw


def resolve_search_distance_origin(location_context: dict[str, Any], fallback_origin: dict[str, Any]) -> dict[str, Any]:
    """Do not silently substitute a home address for an unresolvable search postal origin."""
    lookup = location_context.get("distance_origin_lookup") or {}
    if not lookup:
        return fallback_origin
    requested = text(location_context.get("distance_origin"))
    if lookup.get("ok"):
        return {
            "input": lookup.get("original_input") or requested,
            "normalized": lookup.get("normalized_query") or requested,
            "latitude": lookup.get("latitude"),
            "longitude": lookup.get("longitude"),
            "provider": lookup.get("provider"),
            "confidence": lookup.get("confidence"),
            "precision": lookup.get("precision"),
            "geocoded_at": lookup.get("geocoded_at"),
            "status": lookup.get("status") or "saved",
            "error": lookup.get("error", ""),
            "cached": lookup.get("cached", False),
            "failure_reasons": lookup.get("failure_reasons", []),
        }
    return {
        "input": requested,
        "normalized": lookup.get("normalized_query") or requested,
        "provider": lookup.get("provider", ""),
        "status": lookup.get("status") or "unresolved",
        "precision": "unknown",
        "error": lookup.get("error") or "Search-origin geocoding failed; distance cannot be verified.",
        "failure_reasons": lookup.get("failure_reasons", []),
    }


def resolve_discovery_location_context(
    raw_location: str,
    profile: dict[str, str] | None = None,
    provider: GeocodingProvider | None = None,
    use_cache: bool = True,
    distance_origin_input: str = "",
) -> dict[str, Any]:
    profile = profile or {}
    provider = provider or get_geocoding_provider()
    original_input = text(raw_location)
    normalized_input = normalize_space(original_input)
    postal = extract_canadian_postal_code(original_input)
    normalized_postal = normalize_canadian_postal_code(postal) if postal else ""
    private_origin = normalize_space(distance_origin_input)
    distance_origin = normalize_canadian_postal_code(extract_canadian_postal_code(private_origin)) if extract_canadian_postal_code(private_origin) else private_origin or normalized_postal or normalized_input
    # A postal-code search is also a valid approximate origin when the user
    # has not supplied a separate home/commute origin. Keep this distinct from
    # the search-area geocode and label it with postal precision.
    origin_lookup_input = private_origin or normalized_postal
    distance_origin_lookup = geocode_location_value(origin_lookup_input, lookup_type="distance_origin", profile=profile, provider=provider, use_cache=use_cache) if origin_lookup_input else {}
    # A single-origin search may intentionally omit the legacy search-area
    # field. Resolve the saved Commute From value into a provider city/region;
    # keep it distinct from the geographic origin metadata below.
    provider_location_input = normalized_postal or normalized_input or private_origin
    lookup_input = provider_location_input
    if is_countrywide_search_location(normalized_input):
        return {
            "original_input": original_input,
            "normalized_input": "Canada",
            "distance_origin": distance_origin or "Canada",
            "discovery_location": "Canada",
            "resolution_method": "countrywide_scope",
            "lookup": {
                "ok": False,
                "status": "countrywide_scope",
                "original_input": original_input,
                "normalized_query": "Canada",
                "latitude": "",
                "longitude": "",
                "provider": provider.name,
                "confidence": 0,
                "precision": "country",
                "geocoded_at": "",
                "error": "Country-wide search does not require a single distance origin.",
                "cached": False,
            },
            "distance_origin_lookup": distance_origin_lookup,
        }
    lookup_result: dict[str, Any]
    postal_fallback_location = ""
    if postal:
        # The search postal code belongs to this search. Never silently
        # substitute an unrelated saved home city when its lookup fails.
        # A Toronto postal prefix can safely narrow provider keyword search
        # to Toronto, but this is NOT a postal-centroid distance estimate.
        if normalized_postal.startswith("M"):
            postal_fallback_location = "Toronto, ON"
    if lookup_input:
        lookup_result = geocode_location_value(lookup_input, lookup_type="search", profile=profile, provider=provider, use_cache=use_cache)
    else:
        lookup_result = {
            "ok": False,
            "status": "missing",
            "normalized_query": "",
            "latitude": "",
            "longitude": "",
            "provider": provider.name,
            "confidence": 0,
            "precision": "",
            "geocoded_at": "",
            "error": "",
            "cached": False,
        }
    discovery_location = ""
    resolution_method = "raw"
    if lookup_result.get("ok"):
        if postal:
            if postal_fallback_location:
                discovery_location = postal_fallback_location
                resolution_method = "profile_city_fallback" if text(profile.get("home_location_normalized")) else "postal_code_prefix_fallback"
            else:
                discovery_location = normalize_discovery_city_region(
                    text(lookup_result.get("display_name")) or text(lookup_result.get("normalized_query")),
                    fallback=normalized_input,
                )
                resolution_method = "postal_code_to_city_region"
        elif province_code_from_text(normalized_input.split(",")[-1] if normalized_input else ""):
            discovery_location = normalize_discovery_city_region(normalized_input, fallback=normalized_input)
            resolution_method = "normalized_city_region"
        else:
            discovery_location = normalize_discovery_city_region(
                text(lookup_result.get("display_name")) or text(lookup_result.get("normalized_query")),
                fallback=normalized_input,
            )
            resolution_method = "geocoded_city_region" if discovery_location != normalized_input else "normalized_city_region"
    elif postal:
        if postal_fallback_location:
            discovery_location = postal_fallback_location
            resolution_method = "profile_city_fallback" if text(profile.get("home_location_normalized")) else "postal_code_prefix_fallback"
        else:
            raise ValueError("Could not resolve the postal code to a discovery city or region.")
    else:
        discovery_location = normalized_input or private_origin
        resolution_method = "normalized_city_region" if discovery_location else "raw"
    return {
        "original_input": original_input,
        "normalized_input": normalized_postal or normalized_input,
        "distance_origin": distance_origin,
        "discovery_location": discovery_location,
        "resolution_method": resolution_method,
        "lookup": lookup_result,
        "distance_origin_lookup": distance_origin_lookup,
    }


CANADA_DISCOVERY_REGIONS = ("Toronto, ON", "Montreal, QC", "Vancouver, BC", "Calgary, AB", "Halifax, NS")


def discovery_query_locations(location: str) -> list[str]:
    if is_countrywide_search_location(location):
        return list(CANADA_DISCOVERY_REGIONS)
    return [normalize_space(location)]


def is_countrywide_search_location(location: str) -> bool:
    normalized = normalize_space(location).lower().replace(",", "")
    return normalized in {"canada", "canadian", "canada wide", "canada-wide", "nationwide", "nation wide"}


def fetch_discovery_jobs_for_search(
    search: dict[str, Any], *, country_indeed: str = "Canada",
    qualification_probe: Callable[[dict[str, Any]], bool] | None = None,
    qualifying_predicate: Callable[[dict[str, Any]], bool] | None = None,
    target_matches: int | None = None,
    stop_when_target: bool = True,
    on_provider_update: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Acquire distinct provider batches without treating a first page as exhaustion.

    JobSpy has no portable offset/cursor argument across all supported boards.
    We therefore use a stable, de-duplicated sequence of distinct occupation
    queries and retain the attempted sequence in diagnostics.  A caller may
    resume with ``continuation_index``; a partial run is never labelled as a
    provider exhaustion.
    """
    started = time.monotonic()
    locations = discovery_query_locations(search.get("discovery_location") or search.get("location"))
    base_queries = [normalize_space(part) for part in re.split(r"[\n;]+", text(search.get("keywords"))) if normalize_space(part)]
    variants: list[str] = []
    progressive = bool(search.get("progressive_acquisition") or "requested_target" in search)
    for query in base_queries:
        variants.extend([query, f"{query} junior", f"{query} entry level", f"{query} new grad"] if progressive else [query])
    queries = list(dict.fromkeys(query for query in variants if query))[:28]
    # ``qualifying_predicate`` was the name used by the independent QA suite.
    # Keep it as a supported alias so callers share one acquisition contract.
    if qualification_probe is None:
        qualification_probe = qualifying_predicate
    if target_matches is None and qualification_probe is not None and stop_when_target:
        target_matches = clamp_int(search.get("requested_target"), 0, 10000) or None
    completed_records = [item for item in search.get("completed_query_batches", []) if isinstance(item, dict)]
    # Legacy records without a provider mean the whole batch completed. New
    # records retain provider identity so a healthy Indeed batch never hides a
    # failed LinkedIn retry on continuation.
    completed = {
        (text(item.get("location")), text(item.get("keywords")))
        for item in completed_records if not text(item.get("provider"))
    }
    completed_by_provider = {
        (normalize_space(text(item.get("provider"))).lower(), text(item.get("location")), text(item.get("keywords")))
        for item in completed_records if text(item.get("provider"))
    }
    continuation_index = clamp_int(search.get("continuation_index"), 0, 1000)
    # Keep the first acquisition page at the user-selected per-source budget;
    # later distinct queries are progressive continuation, not a silent
    # reduction of the provider page size.
    batch_count = max(1, len(locations) * len(base_queries))
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    combined: dict[str, Any] = {"jobs": [], "errors": {}, "source_counts": {}, "source_diagnostics": {}, "source_snapshots": {}}
    attempted: list[dict[str, str]] = []
    all_batches_short_or_empty = True
    target_reached = False
    qualified_count = 0
    pending_batches = 0
    all_planned_batches = [(location, query) for location in locations for query in queries]
    # Compatibility for the earlier index-only contract. It is safe only when
    # no provider-specific records exist; otherwise a numeric cursor could
    # promote partial work into a false all-provider completion.
    if not completed and not completed_by_provider and continuation_index:
        completed = set(all_planned_batches[:continuation_index])
    planned_batches = [batch for batch in all_planned_batches if batch not in completed]
    completed_this_run: list[dict[str, str]] = []
    providers = [normalize_space(source).lower() for source in search["enabled_sources"]]
    jobspy_providers = [source for source in providers if source != "employer_direct"]
    ats_work_item = ("employer_direct", "__employer_registry__", "all_boards")
    all_work_items = {(provider, location, query) for location, query in all_planned_batches for provider in jobspy_providers}
    if "employer_direct" in providers:
        all_work_items.add(ats_work_item)
    completed_work_items = set(completed_by_provider)
    completed_work_items.update((provider, location, query) for location, query in completed for provider in providers)
    attempted_work_items: set[tuple[str, str, str]] = set()
    failed_work_items: set[tuple[str, str, str]] = set()
    active_sources = [source for source in search["enabled_sources"] if source != "employer_direct"]
    # Scope the breaker to this attempt. A continuation can retry a source,
    # but a repeatedly failing source cannot consume every remaining batch.
    circuit_breaker = ProviderCircuitBreaker()
    # Employer boards list their published jobs without keyword searches.
    # One bounded ATS scan is a single resumable work item; do not make eight
    # identical API requests for eight JobSpy keyword variants.
    if "employer_direct" in providers and ats_work_item not in completed_work_items:
        direct_result = fetch_employer_direct_jobs(
            max_jobs=min(250, int(search.get("total_cap") or 250)),
            hours_old=search.get("hours_old"),
        )
        attempted_work_items.add(ats_work_item)
        combined["errors"].update(direct_result.get("errors", {}))
        combined["source_counts"].update(direct_result.get("source_counts", {}))
        combined["source_diagnostics"].update(direct_result.get("source_diagnostics", {}))
        combined["source_snapshots"].update(direct_result.get("source_snapshots", {}))
        if on_provider_update is not None:
            on_provider_update({
                "location": "__employer_registry__", "keywords": "all_boards",
                "source": "employer_direct",
                "jobs": direct_result.get("jobs", []),
                "errors": direct_result.get("errors", {}),
                "source_diagnostics": direct_result.get("source_diagnostics", {}),
            })
        for raw in direct_result.get("jobs", []):
            key = text(raw.get("source_job_id") or raw.get("job_url")).lower()
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(raw)
            if qualification_probe is not None and qualification_probe(raw):
                qualified_count += 1
                if target_matches is not None and qualified_count >= target_matches:
                    target_reached = True
        if direct_result.get("errors"):
            failed_work_items.add(ats_work_item)
        else:
            completed_work_items.add(ats_work_item)
            completed_this_run.append({"provider": "employer_direct", "location": "__employer_registry__", "keywords": "all_boards"})

    for batch_index, (location, keyword_query) in enumerate(planned_batches):
        if target_reached:
            break
        elapsed = time.monotonic() - started
        if elapsed >= DISCOVERY_OVERALL_TIMEOUT_SECONDS:
            combined["errors"]["overall"] = f"Discovery timed out after {DISCOVERY_OVERALL_TIMEOUT_SECONDS}s before all locations completed."
            break
        remaining_budget = max(0, int(DISCOVERY_OVERALL_TIMEOUT_SECONDS - elapsed))
        if remaining_budget < DISCOVERY_MIN_PROVIDER_BUDGET_SECONDS:
            combined["errors"]["budget"] = (
                f"Discovery stopped with {remaining_budget}s remaining; the next provider request was not started."
            )
            combined["pending_budget"] = True
            break
        attempted.append({"location": location, "keywords": keyword_query})
        def provider_update(source: str, provider_result: dict[str, Any]) -> None:
            if on_provider_update is None:
                return
            on_provider_update({
                "location": location,
                "keywords": keyword_query,
                "source": source,
                "jobs": provider_result.get("jobs") if isinstance(provider_result.get("jobs"), list) else [],
                "errors": provider_result.get("errors") if isinstance(provider_result.get("errors"), dict) else {},
                "source_diagnostics": provider_result.get("source_diagnostics") if isinstance(provider_result.get("source_diagnostics"), dict) else {},
            })

        if not active_sources:
            break
        batch_sources = [source for source in active_sources if (normalize_space(source).lower(), location, keyword_query) not in completed_work_items]
        # Every currently active provider already completed this batch. There
        # is no new work item to write and, crucially, no providerless record.
        if not batch_sources:
            continue
        # Redistribute the original aggregate share only among providers still
        # working in this attempt; never increase the configured total budget.
        configured_cap = int(search.get("per_source_cap") or search["request_per_source_cap"])
        total_budget = int(search.get("total_cap") or configured_cap * max(1, len(search["enabled_sources"])))
        per_region = max(1, min(configured_cap, total_budget // max(1, len(active_sources) * batch_count)))
        result = fetch_jobspy_jobs(
            keywords=keyword_query, location=location, distance=search["distance"],
            remote_preference=search["remote_preference"], job_type=None,
            results_wanted=per_region, hours_old=search["hours_old"],
            enabled_sources=batch_sources, country_indeed=country_indeed,
            provider_timeout_seconds=min(DISCOVERY_PROVIDER_TIMEOUT_SECONDS, remaining_budget),
            circuit_breaker=circuit_breaker,
            fetch_linkedin_description=False,
            on_provider_update=provider_update,
        )
        attempted_work_items.update((normalize_space(source).lower(), location, keyword_query) for source in batch_sources)
        if result.get("errors"):
            # Do not repeatedly hammer a provider that has already reported a
            # timeout/block/rate-limit in this acquisition run.
            combined["errors"].update(result.get("errors", {}))
        if len(result.get("jobs", [])) >= per_region:
            all_batches_short_or_empty = False
        for raw in result.get("jobs", []):
            key = text(raw.get("source_job_id") or raw.get("job_url") or raw.get("job_url_direct"))
            if not key:
                key = "|".join(normalize_space(text(raw.get(field))).lower() for field in ("company", "title", "location"))
            key = key.lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(raw)
            if qualification_probe is not None and qualification_probe(raw):
                qualified_count += 1
                if target_matches is not None and qualified_count >= target_matches:
                    target_reached = True
                    break
        for source, count in result.get("source_counts", {}).items():
            combined["source_counts"][source] = int(combined["source_counts"].get(source, 0)) + int(count or 0)
        combined["errors"].update(result.get("errors", {}))
        combined["source_snapshots"].update(result.get("source_snapshots", {}))
        for source, diagnostic in result.get("source_diagnostics", {}).items():
            if source not in batch_sources:
                continue
            if source not in combined["source_diagnostics"]:
                combined["source_diagnostics"][source] = dict(diagnostic)
                combined["source_diagnostics"][source]["region_queries"] = locations
                continue
            current = combined["source_diagnostics"][source]
            current["result_count"] = int(current.get("result_count") or 0) + int(diagnostic.get("result_count") or 0)
            current["raw_records_row_count"] = int(current.get("raw_records_row_count") or 0) + int(diagnostic.get("raw_records_row_count") or 0)
            current["region_queries"] = locations
            current["success"] = bool(current.get("success") or diagnostic.get("success"))
        # Errors are provider-scoped. Do not invoke a failed provider again in
        # this attempt, but continue later distinct batches for every provider
        # that remains healthy (for example Indeed after LinkedIn times out).
        failed_sources = {normalize_space(source).lower() for source in result.get("errors", {})}
        failed_work_items.update((normalize_space(source).lower(), location, keyword_query) for source in batch_sources if normalize_space(source).lower() in failed_sources)
        active_sources = [source for source in active_sources if normalize_space(source).lower() not in failed_sources]
        successful_sources = [source for source in batch_sources if normalize_space(source).lower() not in failed_sources]
        for source in successful_sources:
            provider = normalize_space(source).lower()
            completed_work_items.add((provider, location, keyword_query))
            completed_this_run.append({"location": location, "keywords": keyword_query, "provider": source})
        if target_reached:
            break
    combined["jobs"] = merged
    combined["keyword_queries"] = [query for _, query in planned_batches]
    combined["attempted_query_batches"] = attempted
    pending_work_items = all_work_items - completed_work_items
    completed_query_keys = {
        (location, query) for location, query in all_planned_batches
        if all((provider, location, query) in completed_work_items for provider in jobspy_providers)
    }
    pending_query_keys = [batch for batch in all_planned_batches if batch not in completed_query_keys]
    retryable_work_items = sorted(failed_work_items)
    pending_batches = len(pending_query_keys)
    combined["completed_query_batches"] = completed_records + completed_this_run
    combined["pending_query_batches"] = [
        {"location": location, "keywords": query} for location, query in pending_query_keys
    ]
    combined["attempted_work_items"] = [{"provider": provider, "location": location, "keywords": query} for provider, location, query in sorted(attempted_work_items)]
    combined["completed_work_items"] = [{"provider": provider, "location": location, "keywords": query} for provider, location, query in sorted(completed_work_items)]
    combined["pending_work_items"] = [{"provider": provider, "location": location, "keywords": query} for provider, location, query in sorted(pending_work_items)]
    combined["retryable_work_items"] = [{"provider": provider, "location": location, "keywords": query} for provider, location, query in retryable_work_items]
    combined["target_reached"] = target_reached
    combined["probe_qualifying_count"] = qualified_count
    combined["planned_queries_completed"] = pending_batches == 0 and not pending_work_items and not combined.get("errors") and not target_reached
    # Target completion does not prove that the supported provider work is
    # exhausted.  Continue Search remains available for pending batches or
    # retryable/provider work, while diagnostics separately report whether the
    # requested target has already been met.
    combined["continuation_available"] = bool(
        combined.get("errors") or pending_work_items or pending_batches > 0
    )
    combined["continuation_index"] = len(completed_query_keys)
    combined["attempted_queries_exhausted"] = bool(combined["planned_queries_completed"])
    # A short provider page is not proof of total provider exhaustion. It only
    # proves that the currently planned distinct query batch was short.
    combined["providers_exhausted"] = False
    combined["countrywide_region_queries"] = locations if len(locations) > 1 else []
    return combined


def discovery_city_coordinates(location: str) -> tuple[float, float] | None:
    lowered = normalize_space(location).lower()
    if not lowered:
        return None
    for key, coords in DISCOVERY_CITY_COORDS.items():
        if key != "remote" and key in lowered:
            return coords
    return None


def location_distance_snapshot(
    origin: dict[str, Any] | None,
    job_location: str,
    remote_type: str = "",
    remote_rule: str = "remote_after_local",
    job_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    origin = origin or {}
    job_record = job_record or {}
    job_loc = normalize_space(job_location)
    remote = normalize_space(remote_type).lower()
    if "remote" in remote or "remote" in job_loc.lower():
        if remote_rule == "remote_zero":
            return {"distance_km": 0, "confidence": 95, "distance_label": "remote", "distance_note": "Remote", "origin_label": text(origin.get("normalized"))}
        if remote_rule == "remote_first":
            return {"distance_km": -1, "confidence": 95, "distance_label": "remote", "distance_note": "Remote", "origin_label": text(origin.get("normalized"))}
        return {"distance_km": 9999, "confidence": 95, "distance_label": "remote", "distance_note": "Remote", "origin_label": text(origin.get("normalized"))}
    if not origin.get("latitude") or not origin.get("longitude"):
        return {"distance_km": 9999, "confidence": 0, "distance_label": "unknown", "distance_note": "Distance unavailable", "origin_label": text(origin.get("normalized"))}
    job_lat = job_record.get("latitude")
    job_lon = job_record.get("longitude")
    if job_lat in [None, ""] or job_lon in [None, ""]:
        return {"distance_km": 9999, "confidence": 0, "distance_label": "unknown", "distance_note": "Distance unavailable", "origin_label": text(origin.get("normalized"))}
    job_precision = text(job_record.get("precision"))
    origin_precision = text(origin.get("precision"))
    origin_fsa = location_fsa_evidence(origin)
    destination_fsa = location_fsa_evidence(job_record)
    if "fsa" in origin_precision.lower() or "fsa" in job_precision.lower():
        if not origin_fsa or not destination_fsa or origin_fsa != destination_fsa:
            return {"distance_km": 9999, "confidence": 20, "distance_label": "unknown", "distance_precision": "locality approximate", "distance_note": "FSA evidence is missing or conflicts; radius eligibility is not verified.", "origin_label": text(origin.get("normalized"))}
    if job_precision in {"province", "unknown"}:
        return {"distance_km": 9999, "confidence": 20, "distance_label": "unknown", "distance_note": "Distance unavailable", "origin_label": text(origin.get("normalized"))}
    if origin_precision in {"province", "unknown"}:
        return {"distance_km": 9999, "confidence": 20, "distance_label": "unknown", "distance_note": "Distance unavailable", "origin_label": text(origin.get("normalized"))}
    try:
        distance_km = haversine_distance_km((float(origin["latitude"]), float(origin["longitude"])), (float(job_lat), float(job_lon)))
    except Exception:
        return {"distance_km": 9999, "confidence": 0, "distance_label": "unknown", "distance_note": "Distance unavailable", "origin_label": text(origin.get("normalized"))}
    confidence = min(clamp_int(origin.get("confidence"), 0, 100), clamp_int(job_record.get("confidence"), 0, 100))
    if "city" in {origin_precision, job_precision}:
        confidence = min(confidence or 75, 78)
        origin_label = text(origin.get("normalized")) or text(origin.get("input"))
        return {
            "distance_km": 9999,
            "city_estimate_km": distance_km,
            # A locality centroid is useful context, but it is not precise
            # enough to enforce a user's hard commute radius.
            "confidence": min(confidence or 55, 55),
            "distance_label": "unknown",
            "distance_precision": "locality approximate",
            "distance_note": "Locality approximate; city-centre distance is an estimate and is not used for radius eligibility.",
            "origin_label": origin_label,
        }
    if "fsa" in origin_precision.lower() or "fsa" in job_precision.lower():
        confidence = min(confidence or 55, 55)
        origin_label = text(origin.get("normalized")) or text(origin.get("input"))
        return {"distance_km": distance_km, "city_estimate_km": None, "confidence": confidence, "distance_label": "approximate", "distance_precision": "FSA approximate", "distance_note": f"FSA approximate distance from {origin_label or 'saved origin'}; not a verified workplace commute.", "origin_label": origin_label}
    if "street address" in {origin_precision, job_precision} or "postal code" in {origin_precision, job_precision}:
        confidence = max(confidence, 85)
    distance_label = "approximate"
    origin_label = text(origin.get("normalized")) or text(origin.get("input"))
    distance_note = f"Approx. distance from {origin_label or 'saved origin'}"
    if origin_precision == "city" and origin_label:
        distance_note = f"Approx. distance from {origin_label} city centre"
    return {"distance_km": distance_km, "city_estimate_km": None, "confidence": confidence or 70, "distance_label": distance_label, "distance_note": distance_note, "origin_label": origin_label}


def location_fsa_evidence(record: dict[str, Any]) -> str:
    """Extract only explicit Canadian FSA evidence from a geocode record."""
    values = [record.get(key) for key in ("postal_code", "postcode", "postalcode", "normalized", "normalized_query", "display_name", "fsa")]
    for value in values:
        postal = extract_canadian_postal_code(text(value))
        if postal:
            return postal[:3]
        match = re.search(r"\b([ABCEGHJ-NPRSTV-Z]\d[ABCEGHJ-NPRSTV-Z])\b", text(value).upper())
        if match:
            return match.group(1)
    return ""


def haversine_distance_km(origin: tuple[float, float], destination: tuple[float, float]) -> int:
    from math import asin, cos, radians, sin, sqrt

    lat1, lon1 = origin
    lat2, lon2 = destination
    if (lat1, lon1) == (0.0, 0.0) or (lat2, lon2) == (0.0, 0.0):
        return 0
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return int(round(6371 * 2 * asin(min(1, sqrt(a)))))


def approximate_distance_from_home(job_location: str, home_location: str, remote_type: str = "", remote_rule: str = "remote_after_local") -> dict[str, Any]:
    job_loc = normalize_space(job_location)
    home_loc = normalize_space(home_location)
    remote = normalize_space(remote_type).lower()
    if "remote" in remote or "remote" in job_loc.lower():
        if remote_rule == "remote_zero":
            return {"distance_km": 0, "confidence": 95, "distance_label": "remote"}
        if remote_rule == "remote_first":
            return {"distance_km": -1, "confidence": 95, "distance_label": "remote"}
        return {"distance_km": 9999, "confidence": 95, "distance_label": "remote"}
    if not job_loc or not home_loc:
        return {"distance_km": 9999, "confidence": 0, "distance_label": "unknown"}
    if job_loc.lower() == home_loc.lower():
        return {"distance_km": 0, "confidence": 100, "distance_label": "local"}
    job_coords = discovery_city_coordinates(job_loc)
    home_coords = discovery_city_coordinates(home_loc)
    if job_coords and home_coords:
        return {"distance_km": haversine_distance_km(home_coords, job_coords), "confidence": 88, "distance_label": "approximate"}
    home_tokens = set(re.findall(r"[a-z0-9]+", home_loc.lower()))
    job_tokens = set(re.findall(r"[a-z0-9]+", job_loc.lower()))
    overlap = len(home_tokens & job_tokens)
    if overlap:
        return {"distance_km": 0, "confidence": 70, "distance_label": "approximate"}
    return {"distance_km": 9999, "confidence": 25, "distance_label": "unknown"}


def normalize_salary_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    salary_min = clamp_int(job.get("salary_min"), 0, 1_000_000)
    salary_max = clamp_int(job.get("salary_max"), 0, 1_000_000)
    salary_midpoint = clamp_int(job.get("salary_midpoint"), 0, 1_000_000)
    advertised_min = float(job.get("salary_advertised_min") or salary_min or 0)
    advertised_max = float(job.get("salary_advertised_max") or salary_max or 0)
    advertised_midpoint = float(job.get("salary_advertised_midpoint") or 0)
    if not advertised_midpoint and advertised_min and advertised_max:
        advertised_midpoint = (advertised_min + advertised_max) / 2
    if not salary_midpoint and salary_min and salary_max:
        salary_midpoint = int(round((salary_min + salary_max) / 2))
    interval = text(job.get("salary_interval"))
    annual_min = clamp_int(job.get("salary_annual_min"), 0, 1_000_000)
    annual_max = clamp_int(job.get("salary_annual_max"), 0, 1_000_000)
    if not annual_min and (salary_min or salary_max):
        annual_min, annual_max = annualize_salary(salary_min, salary_max, interval)
    return {
        "salary_original_text": text(job.get("salary_original_text") or job.get("salary") or job.get("salary_text")),
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_midpoint": salary_midpoint,
        "salary_advertised_min": advertised_min,
        "salary_advertised_max": advertised_max,
        "salary_advertised_midpoint": advertised_midpoint,
        "salary_annual_min": int(round(annual_min)),
        "salary_annual_max": int(round(annual_max)),
        "salary_annual_midpoint": int(round((annual_min + annual_max) / 2)) if annual_min and annual_max else 0,
        "salary_interval": interval,
        "salary_currency": text(job.get("salary_currency")) or "CAD",
        "salary_source": text(job.get("salary_source")) or "missing",
        "salary_confidence": clamp_int(job.get("salary_confidence"), 0, 100),
        "salary_listed": bool(text(job.get("salary_source")) and text(job.get("salary_source")) != "estimated" and text(job.get("salary_source")) != "missing"),
    }


def discovery_salary_score(job: dict[str, Any], profile: dict[str, str]) -> int:
    snapshot = normalize_salary_snapshot(job)
    salary_min = snapshot["salary_annual_min"]
    salary_max = snapshot["salary_annual_max"]
    source = text(job.get("salary_source"))
    confidence = clamp_int(job.get("salary_confidence"), 0, 100)
    if not salary_max:
        return 45 if text(job.get("salary")) else 38
    target = desired_min_salary(profile)
    midpoint = snapshot["salary_annual_midpoint"] or int(round((salary_min + salary_max) / 2))
    score = 50
    if midpoint >= target:
        score += 22
    if salary_min >= target:
        score += 10
    if salary_max >= target + 15000:
        score += 8
    if source == "estimated":
        score -= 10
    if confidence < 60:
        score -= 6
    return clamp_int(score, 0, 100)


def discovery_recency_score(job: dict[str, Any]) -> int:
    posted = text(job.get("posted_date"))
    if not posted:
        return 42
    try:
        days = max(0, (date.today() - parse_date(posted)).days)
    except Exception:
        return 42
    if days <= 1:
        return 100
    if days <= 3:
        return 92
    if days <= 7:
        return 84
    if days <= 14:
        return 72
    if days <= 30:
        return 58
    return 35


def discovery_source_quality_score(job: dict[str, Any]) -> int:
    source = text(job.get("source")).lower()
    score = {
        "linkedin": 90,
        "indeed": 82,
        "google": 76,
        "zip_recruiter": 74,
    }.get(source, 65)
    if text(job.get("job_description")):
        score += 6
    if text(job.get("application_url")) and text(job.get("application_url")) != text(job.get("url")):
        score += 4
    if text(job.get("posted_date")):
        score += 2
    return clamp_int(score, 0, 100)


def discovery_completion_score(job: dict[str, Any]) -> tuple[int, list[str]]:
    missing = []
    score = 100
    if not text(job.get("location")):
        score -= 12
        missing.append("location")
    if not text(job.get("salary")):
        score -= 8
        missing.append("salary")
    if not text(job.get("posted_date")):
        score -= 8
        missing.append("posted date")
    if not text(job.get("job_description")):
        score -= 6
        missing.append("description")
    return clamp_int(score, 0, 100), missing


def discovery_distance_score(distance_km: int, remote_type: str, remote_rule: str = "remote_after_local") -> int:
    remote = normalize_space(remote_type).lower()
    if "remote" in remote:
        return 100 if remote_rule == "remote_zero" else (92 if remote_rule == "remote_first" else 72)
    if distance_km <= 5:
        return 100
    if distance_km <= 25:
        return 90
    if distance_km <= 50:
        return 82
    if distance_km <= 100:
        return 72
    if distance_km <= 250:
        return 58
    if distance_km >= 9999:
        return 24
    return 48


def discovery_work_arrangement_label(remote_type: str) -> str:
    lowered = normalize_space(remote_type).lower()
    if "remote" in lowered:
        return "Remote"
    if "hybrid" in lowered:
        return "Hybrid"
    if "on-site" in lowered or "onsite" in lowered:
        return "On-site"
    return "Unknown"


def discovery_score_breakdown(job: dict[str, Any], profile: dict[str, str], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or {}
    weights = {**DISCOVERY_SCORE_WEIGHTS, **parse_json_object(settings.get("weights"))}
    resume_profile = {} if as_bool(job.get("discovery_profile_independent")) else profile
    semantic = analyze_resume_match(job, resume_profile, cache_dir=semantic_cache_dir(), use_semantic=False)
    skill_match = clamp_int(max(
        semantic.get("scores", {}).get("required_skills", 0),
        semantic.get("scores", {}).get("preferred_skills", 0),
        len(keyword_hits(" ".join([text(job.get("title")), text(job.get("job_description")), text(job.get("required_skills")), text(job.get("preferred_skills"))]).lower(), REWARD_KEYWORDS)) * 7,
    ), 0, 100)
    role_fit = clamp_int(max(semantic.get("scores", {}).get("role_title", 0), 40 + len(keyword_hits(text(job.get("title")), ROLE_KEYWORDS)) * 8), 0, 100)
    seniority_fit = clamp_int(score_seniority_fit(resume_profile, analyze_job_seniority(job)).get("score", 0), 0, 100)
    salary_snapshot = normalize_salary_snapshot(job)
    salary_score = discovery_salary_score({**job, **salary_snapshot}, profile)
    origin = settings.get("distance_origin") if isinstance(settings.get("distance_origin"), dict) else profile_home_location(profile)
    distance_rule = normalize_choice(settings.get("remote_rule") or settings.get("remote_distance_rule"), DISCOVERY_REMOTE_DISTANCE_RULES) or "remote_after_local"
    job_location_record = {
        "latitude": job.get("location_latitude"),
        "longitude": job.get("location_longitude"),
        "confidence": job.get("location_confidence"),
        "precision": text(job.get("location_precision")),
        "normalized": text(job.get("normalized_location")) or text(job.get("location")),
        "input": text(job.get("location")),
    }
    distance_snapshot = location_distance_snapshot(origin, text(job.get("location")), text(job.get("remote_type")), distance_rule, job_location_record)
    distance_score = discovery_distance_score(distance_snapshot["distance_km"], text(job.get("remote_type")), distance_rule)
    unknown_location_penalty = 4 if distance_snapshot["distance_km"] >= 9999 and not "remote" in text(job.get("remote_type")).lower() and not text(job.get("location")) else 0
    recency_score = discovery_recency_score(job)
    source_score = discovery_source_quality_score(job)
    data_quality_score, missing_fields = discovery_completion_score(job)
    penalty_terms = keyword_hits(" ".join([text(job.get("title")), text(job.get("job_description")), text(job.get("responsibilities"))]).lower(), PENALTY_KEYWORDS)
    excluded_penalty = len(penalty_terms) * 6
    missing_penalty = len(missing_fields) * 4
    total = round(
        skill_match * (weights["skill_match"] / 100)
        + role_fit * (weights["role_fit"] / 100)
        + seniority_fit * (weights["seniority_fit"] / 100)
        + salary_score * (weights["salary"] / 100)
        + max(distance_score, 0) * (weights["distance_work_arrangement"] / 100)
        + recency_score * (weights["recency"] / 100)
        + source_score * (weights["source_quality"] / 100)
        - excluded_penalty
        - missing_penalty
        - unknown_location_penalty
    )
    components = [
        {"label": "Skill match", "score": round(skill_match * weights["skill_match"] / 100), "max": weights["skill_match"]},
        {"label": "Role fit", "score": round(role_fit * weights["role_fit"] / 100), "max": weights["role_fit"]},
        {"label": "Seniority fit", "score": round(seniority_fit * weights["seniority_fit"] / 100), "max": weights["seniority_fit"]},
        {"label": "Salary", "score": round(salary_score * weights["salary"] / 100), "max": weights["salary"]},
        {"label": "Distance/work arrangement", "score": round(distance_score * weights["distance_work_arrangement"] / 100), "max": weights["distance_work_arrangement"]},
        {"label": "Recency", "score": round(recency_score * weights["recency"] / 100), "max": weights["recency"]},
        {"label": "Data quality", "score": round(source_score * weights["source_quality"] / 100), "max": weights["source_quality"]},
    ]
    penalties = []
    if missing_fields:
        penalties.append({"label": "Missing data", "items": missing_fields, "points": missing_penalty})
    if penalty_terms:
        penalties.append({"label": "Excluded keywords", "items": penalty_terms, "points": excluded_penalty})
    if unknown_location_penalty:
        penalties.append({"label": "Workplace location missing", "items": ["workplace location unknown"], "points": 4})
    elif distance_snapshot["distance_km"] >= 9999 and text(job.get("location")) and "remote" not in text(job.get("remote_type")).lower():
        distance_snapshot["distance_note"] = "Workplace location is known; distance unavailable because no usable origin or geocode is available."
    return {
        "overall_score": clamp_int(total, 0, 100),
        "components": components,
        "penalties": penalties,
        "weights": weights,
        "salary": salary_snapshot,
        "distance": distance_snapshot,
        "recency": {"posted_date": text(job.get("posted_date")), "score": recency_score},
        "source_quality": source_score,
        "data_quality": data_quality_score,
        "skill_match": skill_match,
        "role_fit": role_fit,
        "seniority_fit": seniority_fit,
        "salary_score": salary_score,
        "distance_score": distance_score,
        "recency_score": recency_score,
        "source_score": source_score,
        "missing_fields": missing_fields,
        "excluded_keywords": penalty_terms,
        "remote_rule": distance_rule,
        "semantic_model": semantic.get("model", "keyword-fallback"),
        "semantic_model_available": semantic.get("model_available", False),
        "semantic_scores": semantic.get("scores", {}),
    }


def enrich_discovery_job(job: dict[str, Any], profile: dict[str, str], settings: dict[str, Any] | None = None, evidence_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    salary_snapshot = normalize_salary_snapshot(job)
    scoring = discovery_score_breakdown({**job, **salary_snapshot}, profile, settings)
    qualification = build_qualification_fit({**job, **salary_snapshot}, evidence_profile)
    remote_label = discovery_work_arrangement_label(text(job.get("remote_type")))
    enriched = {
        **job,
        **salary_snapshot,
        "distance_km": scoring["distance"]["distance_km"],
        "distance_confidence": scoring["distance"]["confidence"],
        "distance_label": scoring["distance"]["distance_label"],
        "city_estimate_km": scoring["distance"].get("city_estimate_km"),
        "overall_score": scoring["overall_score"],
        "qualification_fit_score": qualification.get("qualification_fit_score", 0),
        "qualification_match_score": qualification.get("qualification_match_score", 0),
        "application_priority_score": qualification.get("application_priority_score", 0),
        "qualification_fit_label": qualification.get("qualification_fit_label", "Qualification unavailable"),
        "qualification_fit_reasons": qualification.get("qualification_fit_reasons", []),
        "qualification_fit_missing_requirements": qualification.get("qualification_fit_missing_requirements", []),
        "qualification_fit_matched_requirements": qualification.get("qualification_fit_matched_requirements", []),
        "qualification_fit_partial_requirements": qualification.get("qualification_fit_partial_requirements", []),
        "qualification_requirements": qualification.get("qualification_requirements", []),
        "technical_compatibility": qualification.get("technical_compatibility", {}),
        "experience_requirements": qualification.get("experience_requirements", {}),
        "qualification_evidence_profile_id": qualification.get("qualification_evidence_profile_id", ""),
        "qualification_evidence_profile_name": qualification.get("qualification_evidence_profile_name", "Active Profile"),
        "qualification_evidence_source": qualification.get("qualification_evidence_source", ""),
        "qualification_components": qualification.get("qualification_components", {}),
        "qualification_fit_seniority": qualification.get("qualification_fit_seniority", {}),
        "application_priority_reasons": qualification.get("application_priority_reasons", []),
        "opportunity_score": qualification.get("opportunity_score", 0),
        "opportunity_score_reasons": qualification.get("opportunity_score_reasons", []),
        "match_score": scoring["skill_match"],
        "score_breakdown": {
            "overall_score": scoring["overall_score"],
            "weights": scoring["weights"],
            "components": scoring["components"],
            "penalties": scoring["penalties"],
            "salary": scoring["salary"],
            "distance": scoring["distance"],
            "recency": scoring["recency"],
            "source_quality": scoring["source_quality"],
            "data_quality": scoring["data_quality"],
            "skill_match": scoring["skill_match"],
            "role_fit": scoring["role_fit"],
            "seniority_fit": scoring["seniority_fit"],
            "salary_score": scoring["salary_score"],
            "distance_score": scoring["distance_score"],
            "recency_score": scoring["recency_score"],
            "source_score": scoring["source_score"],
            "missing_fields": scoring["missing_fields"],
            "excluded_keywords": scoring["excluded_keywords"],
            "remote_rule": scoring["remote_rule"],
            "semantic_model": scoring["semantic_model"],
            "semantic_model_available": scoring["semantic_model_available"],
            "semantic_scores": scoring["semantic_scores"],
        },
        "work_arrangement": remote_label,
        "canadian_eligibility": {"canadian_eligible": "confirmed_eligible", "restricted": "confirmed_ineligible"}.get(text(job.get("remote_eligibility")).lower(), "unknown"),
        "posting_availability": text(job.get("posting_availability")) or "unverified",
        "ontario_eligibility": discovery_ontario_eligibility(job)[0],
        "ontario_eligibility_explanation": discovery_ontario_eligibility(job)[1],
        "description_completeness": classify_job_description_completeness(job.get("job_description")),
        "qualification_evidence_profile_name": qualification.get("qualification_evidence_profile_name", "Active Profile"),
        "posted_date_sort": text(job.get("posted_date")) or "9999-12-31",
        "distance_sort": scoring["distance"]["distance_km"],
    }
    if "salary_listed" not in enriched:
        enriched["salary_listed"] = int(salary_snapshot["salary_listed"])
    return enriched


def apply_discovery_search_constraints(
    job: dict[str, Any], remote_preference: str, search_location: str = "",
    max_distance_km: int = 0, geographic_match_mode: str = "provisional",
) -> dict[str, Any]:
    """Apply work-arrangement and requested-location constraints before ranking."""
    preference = normalize_space(text(remote_preference)).lower()
    if preference != "remote":
        # An unverified/postal-only location mismatch is not evidence that a
        # job is outside the requested area. Keep it reviewable until the
        # workplace distance is actually established.
        job_location = normalize_space(text(job.get("location")))
        postal_only = bool(re.fullmatch(r"[A-Z]\d[A-Z]\s?\d[A-Z]\d", job_location, re.IGNORECASE))
        search_province = province_code_from_text(search_location)
        advertised_province = province_code_from_text(job_location)
        confirmed_province_conflict = bool(search_province and advertised_province and search_province != advertised_province)
        # A Toronto city label is a provider SEARCH AREA, not the edge of a
        # 20 km circle around a postal code. North York, Markham and Vaughan
        # may all be relevant. With a radius configured, do not hard-exclude
        # a job merely because its city string differs from "Toronto".
        # Only a known province conflict or verified out-of-radius distance
        # can establish geographic ineligibility at this stage.
        city_scope_mismatch = not max_distance_km and (int(job.get("distance_km") or 9999) < 9999 or not postal_only) and outside_requested_location(job, search_location)
        if search_location and (confirmed_province_conflict or city_scope_mismatch):
            job["location_search_eligible"] = False
            job["application_priority_score"] = 0
            job.setdefault("application_priority_reasons", []).append(
                "Excluded because the confirmed province is outside the requested search region."
                if confirmed_province_conflict else
                "Excluded because the confirmed job location is outside the requested search area."
            )
        elif max_distance_km and "remote" not in text(job.get("remote_type")).lower() and clamp_int(job.get("distance_km"), 0, 9999) >= 9999:
            job["distance_radius_status"] = "unknown"
            job["geographic_eligibility"] = "provisional" if geographic_match_mode == "provisional" else "unverified"
            job["location_search_eligible"] = True if geographic_match_mode == "provisional" else None
            job["distance_confidence_reason"] = "Exact workplace distance is unknown; the advertised city/region is retained as a provisional geographic match."
        elif max_distance_km and "remote" not in text(job.get("remote_type")).lower() and int(job.get("distance_km") or 0) > max_distance_km:
            job["distance_radius_status"] = "outside_radius"
            job["location_search_eligible"] = False
            job["application_priority_score"] = 0
        else:
            job["distance_radius_status"] = "within_radius" if max_distance_km else "not_checked"
            job["location_search_eligible"] = True if search_location else None
            job["geographic_eligibility"] = "verified" if max_distance_km else "not_enforced"
        return job
    job["location_search_eligible"] = True
    job["geographic_eligibility"] = "not_applicable" if "remote" in text(job.get("remote_type")).lower() else "verified"
    if province_code_from_text(search_location) == "ON":
        ontario_status, ontario_reason = discovery_ontario_eligibility(job)
        job["ontario_eligibility"] = ontario_status
        job["ontario_eligibility_explanation"] = ontario_reason
        if ontario_status == "confirmed_ineligible":
            job["application_priority_score"] = 0
            job["remote_search_eligible"] = False
            job.setdefault("application_priority_reasons", []).append("Excluded from the Ontario remote campaign because the posting explicitly excludes Ontario.")
            return job
    arrangement = normalize_space(text(job.get("work_arrangement") or job.get("remote_type"))).lower()
    if arrangement not in {"remote", "unknown"}:
        job["application_priority_score"] = 0
        job["remote_search_eligible"] = False
        job.setdefault("application_priority_reasons", []).append("Excluded from remote-only priority because the posting is confirmed onsite or hybrid.")
    else:
        job["remote_search_eligible"] = True if arrangement == "remote" else None
        if arrangement == "unknown":
            job["application_priority_score"] = min(int(job.get("application_priority_score") or 0), 59)
            job.setdefault("application_priority_reasons", []).append("Work arrangement is unknown and requires review for a remote-only search.")
    return job


def discovery_result_category(job: dict[str, Any], remote_preference: str = "") -> tuple[str, str]:
    target_role_families = ACTIONABLE_DISCOVERY_ROLE_FAMILIES
    search_mode = text(job.get("discovery_search_mode")).lower() or "legacy"
    broad = text(job.get("discovery_match_policy")) == "apply_broadly"
    # Apply the user-selected SWE hard gates before any location, remote, or
    # provisional-review branch. Otherwise unresolved geography can turn a
    # confirmed senior role into a Needs Review opportunity.
    hard_reason = discovery_hard_exclusion_reason(job)
    if hard_reason:
        return "excluded", hard_reason
    if normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower() == "early childhood educator":
        # ECE employment classification must not bypass the shared geographic
        # gate.  Supply/provisional roles remain queue-eligible only when the
        # posting itself is geographically eligible or explicitly provisional.
        if text(job.get("distance_radius_status")).lower() == "outside_radius" and clamp_int(job.get("distance_confidence"), 0, 100) >= 70:
            return "excluded", "Confirmed workplace distance is outside the requested radius."
        if job.get("location_search_eligible") is False or text(job.get("location_search_eligible")).lower() == "false":
            return "excluded", "Confirmed job location is outside the requested search area."
        if text(job.get("distance_radius_status")).lower() == "unknown" and text(job.get("discovery_geographic_match_mode")).lower() == "strict":
            return "review_required", "Exact workplace distance could not be verified under strict-radius matching."
        return ece_result_category(job)
    title = normalize_space(text(job.get("title"))).lower()
    title_for_internship = re.sub(r"\bnon[- ]?(?:intern|internship)\b", " ", title)
    explicit_internship_title = bool(re.search(r"\b(?:intern|internship|co[- ]?op|cooperative education|placement|trainee)\b", title_for_internship))
    provider_internship = text(job.get("role_type")).lower() in {"intern", "internship"}
    # A provider role label is useful evidence only when the title is absent
    # or agrees with it.  Several feeds label ordinary software jobs as
    # internships because the description mentions an intern programme.
    if (explicit_internship_title or (provider_internship and not title)) and not as_bool(job.get("discovery_include_internships")):
        return "excluded", "Internships are excluded by the selected search preference."
    occupation = normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower()
    if clearly_non_software_role(job) and (occupation in {"software developer", "software development", "software engineer", "swe"} or (broad and search_mode == "shortlist")):
        return "excluded", "The grounded title or posting evidence identifies a non-software occupation."
    if normalize_space(text(remote_preference)).lower() != "remote":
        if text(job.get("posting_availability")).lower() == "confirmed_closed":
            return "excluded", "Posting is confirmed closed."
        if text(job.get("distance_radius_status")).lower() == "outside_radius":
            # A stale or relabelled radius status is not evidence of a hard
            # exclusion when the workplace distance was never verified.
            if clamp_int(job.get("distance_confidence"), 0, 100) < 70:
                return "review_required", "The radius label is unverified because workplace distance evidence is missing."
            return "excluded", "Confirmed workplace distance is outside the requested radius."
        if text(job.get("distance_radius_status")).lower() == "unknown" and text(job.get("geographic_eligibility")).lower() != "provisional":
            return "review_required", "Exact workplace distance could not be verified under strict-radius matching."
        if (
            job.get("location_search_eligible") is False
            or text(job.get("location_search_eligible")).lower() == "false"
        ) and text(job.get("distance_radius_status")).lower() != "within_radius":
            return "excluded", "Confirmed job location is outside the requested search area."
        if search_mode == "title":
            return title_search_result_category(job)
        role_type = text(job.get("role_type")).lower()
        if broad and search_mode == "shortlist":
            # Apply Broadly is recall-first.  Missing technical evidence is
            # qualification uncertainty, not proof that a technically titled
            # posting is unrelated. A row with no technical occupational
            # signal is kept for review but cannot enter the actionable queue.
            if clearly_non_software_role(job):
                return "excluded", "Confirmed unrelated occupation is outside the Apply Broadly software scope."
            if not has_technical_occupational_relevance(job):
                return "review_required", "The posting does not provide sufficient evidence that the advertised occupation is technical."
            return "actionable", apply_broadly_reason(job)
        if role_type and role_type not in target_role_families:
            return ("adjacent_opportunity", "Explore mode retained an adjacent role for manual review.") if search_mode == "explore" else ("review_required", "The stored role family is outside the selected software-developer target family.")
        seniority = job.get("qualification_fit_seniority") or {}
        if seniority.get("stretch_role") or (text(job.get("application_priority_score")).isdigit() and int(job.get("application_priority_score")) < 50):
            if seniority.get("stretch_role"):
                return "review_required", "The posting expects experience or seniority that is not confirmed as aligned with the selected target."
            if text(job.get("qualification_evidence_source")):
                return "archived_low_priority", "Relevant role retained in history because its verified technical priority is below the application threshold."
            return "review_required", "Technical fit is uncertain because the posting evidence is incomplete."
        if text(job.get("distance_radius_status")).lower() == "unknown":
            return "actionable", "Title and hard requirements are suitable; workplace distance remains a provisional city/region match."
        return "actionable", "No remote-only restriction applies."
    if text(job.get("remote_search_eligible")).lower() == "false" or text(job.get("remote_eligibility")).lower() in {"restricted", "confirmed_ineligible"} or text(job.get("ontario_eligibility")).lower() == "confirmed_ineligible" or text(job.get("posting_availability")).lower() == "confirmed_closed":
        return "excluded", "Confirmed onsite, hybrid, ineligible, or closed posting."
    if text(job.get("remote_search_eligible")).lower() == "true" and text(job.get("remote_eligibility")).lower() == "canadian_eligible" and "remote" in text(job.get("remote_type")).lower():
        if search_mode == "title":
            return title_search_result_category(job)
        role_type = text(job.get("role_type")).lower()
        if broad and search_mode == "shortlist":
            if clearly_non_software_role(job):
                return "excluded", "Confirmed unrelated occupation is outside the Apply Broadly software scope."
            if not has_technical_occupational_relevance(job):
                return "review_required", "The posting does not provide sufficient evidence that the advertised occupation is technical."
            return "actionable", apply_broadly_reason(job)
        if role_type and role_type not in target_role_families:
            return ("adjacent_opportunity", "Explore mode retained an adjacent role for manual review.") if search_mode == "explore" else ("review_required", "The stored role family is outside the selected software-developer target family.")
        seniority = job.get("qualification_fit_seniority") or {}
        if seniority.get("stretch_role") or (text(job.get("application_priority_score")).isdigit() and int(job.get("application_priority_score")) < 50):
            if seniority.get("stretch_role"):
                return "review_required", "The posting expects experience or seniority that is not confirmed as aligned with the selected target."
            if text(job.get("qualification_evidence_source")):
                return "archived_low_priority", "Relevant role retained in history because its verified technical priority is below the application threshold."
            return "review_required", "Technical fit is uncertain because the posting evidence is incomplete."
        return "actionable", "Remote arrangement and Canadian eligibility are supported by the posting data; commute distance does not apply."
    return "review_required", "Work arrangement or Canadian eligibility requires review."


def ece_result_category(job: dict[str, Any]) -> tuple[str, str]:
    """Classify the bounded ECE policy without résumé or seniority controls.

    Employment evidence is intentionally conservative: explicit full-time
    educator postings are actionable; unknown wording remains provisional;
    supply/casual is retained for history but is never a target match.
    """
    durable_status = text(job.get("discovery_employment_status")).lower()
    title = normalize_space(text(job.get("title"))).lower()
    body = " ".join(text(job.get(key)) for key in ("job_description", "description", "employment_type", "job_type")).lower()
    combined = f"{title} {body}"
    has_rece_evidence = bool(re.search(r"\b(?:rece|reces|registered early child(?:hood)? educator|early childhood educator|ece educator)\b", title)) or bool(re.search(r"\bece\s*/\s*eca\b", title))
    if re.search(r"\b(?:eca|early childhood assistant|child care assistant|childcare assistant|aide)\b", title) and not has_rece_evidence:
        return "excluded", "ECA/assistant-only roles are outside the RECE/ECE target."
    mixed_educator_listing = bool(re.search(r"\b(?:rece|reces)\b[^,;]{0,30}\b(?:eca|early childhood assistant)\b|\b(?:eca|early childhood assistant)\b[^,;]{0,30}\b(?:rece|reces)\b", title))
    if re.search(r"\b(?:supervisor|supevisor|director|manager|administrator|coordinator)\b", title) and not mixed_educator_listing:
        return "excluded", "Supervisory, director, and management roles are outside the ECE target."
    title_match_is_authoritative = text(job.get("occupation_match_type")).lower() == "exact"
    body_has_ece = bool(re.search(r"\b(?:early childhood education|early years educator|registered early child(?:hood)? educator|RECEs?|ECE)\b", body, re.I))
    if re.search(r"\b(?:kindergarten|school|classroom)\s+teacher\b|\bteacher\b", title) and not has_rece_evidence:
        return "review_required", "A teacher title does not by itself establish RECE/ECE eligibility."
    if not title_match_is_authoritative and not has_rece_evidence and not body_has_ece:
        return "review_required", "The posting does not provide a grounded RECE/ECE educator title."
    employment_metadata = normalize_space(" ".join(text(job.get(key)) for key in ("employment_type", "job_type"))).lower()
    title_employment = title
    # Metadata and title describe the advertised vacancy.  Body mentions of
    # casual colleagues, supply lists, or staffing coverage do not change a
    # full-time vacancy unless they are scoped to the offered position.
    evidence_text = " ".join(part for part in (employment_metadata, title_employment) if part)
    if not evidence_text:
        evidence_text = body
    negated_supply = bool(re.search(r"\b(?:not|no longer)\s+(?:a\s+)?(?:supply|casual|part[- ]time|on[- ]call)\b", evidence_text))
    supply = bool(re.search(r"\b(?:supply|casual|on[- ]call|occasional)\b", evidence_text)) and not negated_supply
    part_time = bool(re.search(r"\bpart[- ]time\b", evidence_text)) and not supply
    full_time = bool(re.search(r"\bfull[- ]time\b", evidence_text))
    if not evidence_text.strip() or evidence_text == title_employment and not re.search(r"\b(?:full[- ]time|part[- ]time|supply|casual|on[- ]call|occasional)\b", evidence_text):
        full_time = full_time or bool(re.search(r"\bfull[- ]time\b", body))
        part_time = part_time or bool(re.search(r"\bpart[- ]time\b", body))
        supply = supply or bool(re.search(r"\b(?:supply|casual|on[- ]call|occasional)\s+(?:position|role|educator|RECE|ECE|staff|coverage)\b|\b(?:position|role)\s+(?:is|:)?\s*(?:supply|casual|on[- ]call|occasional)\b", body, re.I))
    # A mixed title/body advertisement is only a target match if the posting
    # actually offers RECE work.  ECA-only duties are not rescued by a bare
    # “ECE/ECA” search title.
    assistant_only = bool(re.search(r"\b(?:ECAs?|early childhood assistants?|child care assistants?|childcare assistants?)\b", body, re.I)) and not bool(re.search(r"\b(?:RECE|RECEs|registered early child(?:hood)? educator|early childhood educator)\b", body, re.I))
    assistant_only = assistant_only and (
        not has_rece_evidence
        or bool(re.search(r"\b(?:assistant|ECA)s?\b[^.\n]{0,50}\b(?:only|exclusively|solely)\b|\b(?:only|exclusively|solely)\b[^.\n]{0,50}\b(?:assistant|ECA)s?\b", body, re.I))
    )
    assistant_only = assistant_only or (
        not re.search(r"\b(?:RECE|registered early child(?:hood)? educator|early childhood educator)\b", body, re.I)
        and bool(re.search(r"\b(?:seeking|looking for|hiring|need|requires?)\b[^.\n]{0,80}\b(?:assistant|ECA)s?\b", body, re.I))
    )
    if assistant_only:
        return "excluded", "The posting evidence is assistant-only; a mixed or generic title does not establish RECE/ECE work."
    # Durable employment metadata is not occupational evidence.  Only use it
    # after the current title/body has passed the same occupation gates as a
    # fresh discovery result; this prevents stale supply classifications from
    # rescuing an assistant-only vacancy during reassessment.
    if durable_status in {"permanent_full_time", "temporary_full_time", "full_time_unspecified_term", "provisional", "supply_or_casual"}:
        if durable_status == "supply_or_casual":
            return "actionable", "Supply/casual RECE/ECE work is retained at the bottom of the durable eligible queue."
        if durable_status == "provisional":
            return "actionable", "RECE/ECE employment remains provisional based on the durable search evidence."
        return "actionable", "RECE/ECE employment classification was persisted with the search evidence."
    permanent = bool(re.search(r"\b(?:permanent|regular)\b", combined))
    temporary = bool(re.search(r"\b(?:temporary|contract|term|seasonal)\b", combined))
    if supply:
        job["discovery_employment_status"] = "supply_or_casual"
        job["discovery_employment_evidence"] = normalize_space(title or body)[:600]
        job["application_priority_score"] = min(clamp_int(job.get("application_priority_score"), 0, 100), 15)
        return "actionable", "Supply/casual RECE/ECE work is visible at the bottom of the eligible queue and does not satisfy the full-time target."
    if part_time and not full_time:
        return "excluded", "Part-time-only ECE work is outside the full-time target."
    if full_time:
        job["discovery_employment_status"] = "permanent_full_time" if permanent and not temporary else "temporary_full_time" if temporary and not permanent else "full_time_unspecified_term"
        job["discovery_employment_evidence"] = normalize_space(" ".join(part for part in (employment_metadata, title, body) if part))[:600]
        job["application_priority_score"] = max(clamp_int(job.get("application_priority_score"), 0, 100), 90)
        return "actionable", "Full-time RECE/ECE educator role; employment evidence is grounded in the posting."
    # A title-only provider result is still a valid recall-first opportunity.
    # Mark its employment status explicitly so it remains distinguishable from
    # grounded full-time evidence without silently inventing employment facts.
    job["discovery_employment_status"] = "provisional"
    job["discovery_employment_evidence"] = normalize_space(" ".join(part for part in (title, body) if part))[:600]
    job["application_priority_score"] = max(clamp_int(job.get("application_priority_score"), 0, 100), 50)
    return "actionable", "RECE/ECE title matched; employment status remains provisional pending review."


def plausible_software_role(job: dict[str, Any]) -> bool:
    """Plausible software/adjacent technical IC work, not every developer title."""
    title = normalize_space(text(job.get("title"))).lower()
    role_type = normalize_space(text(job.get("role_type"))).lower()
    if re.search(r"\b(manager|director|vice president|vp|head of|chief)\b", title) and not technical_manager_without_people_scope(job):
        return False
    if re.search(r"\b(academic assistant|teaching assistant|instructor|teacher|faculty|professor|tutor|research assistant|recruiter|recruitment|human resources|(?:office|school|clinic|medical|property|administrative) administrator|coordinator|cnc|machinist|metal fabrication|bridge engineer|civil engineer|structural engineer|registered nurse|nurse contractor|provider operations|packaging developer|community program(?:ming)?|fundraising|employment development|fp&a|client success|customer success|business development|graphic design|margin supervision|growth associate|development officer|producer|talent development|employment consultant|training specialist|accounting|insurance sales|executive assistant)\b", title):
        return False
    # A title that explicitly says it is not development work is not a SWE
    # match merely because the provider classified it as a 'developer' role.
    if re.search(r"\b(?:not\s+(?:a\s+)?developer|production\s+support)\b", title):
        return False
    nonsoftware_industries = r"\b(?:packaging|sustainability|food\s+product|industrial\s+design|manufacturing|fashion\s+product|cosmetic\s+product)\b"
    software_signal = r"\b(?:software|web|application|cloud|api|platform|computer|automation|systems|backend|frontend|full[ -]?stack)\b"
    if re.search(nonsoftware_industries, title) and not re.search(software_signal, title):
        return False
    software_title = bool(re.search(r"\b(software engineer|software developer|software dev|web developer|application developer|full[ -]?stack|front[ -]?end|back[ -]?end|qa automation|test automation|devops|cloud engineer|api engineer|integration engineer|automation engineer|platform engineer|infrastructure engineer|solutions engineer|technical specialist|sre|site reliability|ai engineer|ml engineer|data engineer|sdet)\b", title))
    if software_title:
        return True
    # Providers often classify adjacent technical roles as generic or
    # non-software families. Require technical evidence in the title or
    # description, while leaving clearly unrelated occupations hard excluded.
    adjacent_title = bool(re.search(r"\b(?:technical|systems?|database|cloud|salesforce) administrator\b|\b(?:technical|engineering|software|development|platform|systems?|data|cloud)\s+(?:\w+\s+){0,2}(?:manager|administrator)\b|\b(?:infrastructure|cloud|devops|platform|site reliability|sre|solutions|technical consultant|technical implementation|technical specialist|integration|automation|test|ai|machine learning|aws|azure|gcp)\b", title))
    technical_evidence = bool(re.search(r"\b(?:software|code|coding|programming|javascript|typescript|python|java|react|node(?:\.js)?|api|cloud|aws|azure|kubernetes|automation|ci/cd|devops|database|sql|machine learning|artificial intelligence|full[ -]?stack|backend|frontend|systems?|integrations?|technical implementation)\b", " ".join(text(job.get(key)) for key in ("job_description", "required_skills", "responsibilities")), re.I))
    generic_technical_role = bool(re.search(r"\b(?:developer|engineer|specialist|programmer|scientist|researcher|sdet)\b", title))
    return (adjacent_title or generic_technical_role) and technical_evidence


def technical_manager_without_people_scope(job: dict[str, Any]) -> bool:
    """Recognize hands-on technical manager titles without inventing IC status."""
    title = normalize_space(text(job.get("title"))).lower()
    content = " ".join(text(job.get(key)) for key in ("job_description", "responsibilities", "required_skills")).lower()
    technical_title = bool(re.search(r"\b(?:software|engineering|technical|development|platform|systems?|data|cloud|security)(?:\s+\w+){0,2}\s+manager\b", title))
    content = re.sub(r"\b(?:no|without|does not have)\s+(?:any\s+)?(?:direct reports?|people management|personnel responsibility|staff responsibility|people leadership)\b", "", content)
    people_scope = bool(re.search(r"\b(?:manage|lead)\s+(?:a\s+)?team\b|\bdirect reports?\b|\bpeople management\b|\bhiring|performance reviews|headcount|budget responsibility", content))
    technical_evidence = bool(re.search(r"\b(?:software|code|coding|programming|python|java|javascript|api|cloud|systems?|platform|database|sql|automation|engineering)\b", content))
    return technical_title and technical_evidence and not people_scope


def clearly_non_software_role(job: dict[str, Any]) -> bool:
    """Return true only for grounded, explicit non-SWE title evidence.

    A vague title is retained for review.  This gate is deliberately narrower
    than ``plausible_software_role`` so provider misclassification cannot turn
    low-information records into hard exclusions.
    """
    title = normalize_space(text(job.get("title"))).lower()
    content = " ".join(text(job.get(key)) for key in ("job_description", "responsibilities", "required_skills", "preferred_skills")).lower()
    # Generic verbs and broad technology nouns are deliberately insufficient:
    # an accounting, marketing, nursing or customer-success posting can say it
    # will build, develop or use software without being software engineering.
    technical_responsibility = bool(re.search(
        r"\b(?:write|writes|writing|code|coding|program(?:ming)?|software\s+(?:applications?|services?|systems?|development|engineering)|develop(?:ing)?\s+(?:software|applications?|services?|systems?)|build(?:ing)?\s+(?:software|applications?|services?|systems?)|maintain(?:ing)?\s+(?:software|applications?|services?|systems?)|web\s+applications?|full[ -]?stack|back[- ]?end|front[- ]?end|api(?:s)?|database\s+(?:schema|design|development)|deploy(?:ing)?\s+(?:software|applications?|services?|to\s+production)|ci/cd|code\s+review|version\s+control|\bgit\b|javascript|typescript|python|java|c#|ruby|golang|react|node(?:\.js)?)\b",
        content,
        re.I,
    ))
    explicit_software_title = bool(re.search(r"\b(?:software|web|application|full[ -]?stack|front[ -]?end|back[ -]?end|devops|sre|api|data engineer|qa automation|sdet)\b", title))
    educational_title = bool(re.search(r"\b(?:academic assistant|teaching assistant|instructor|teacher|faculty|professor|tutor)\b", title))
    if educational_title:
        return True
    unrelated_title = re.search(r"\b(academic assistant|teaching assistant|instructor|teacher|faculty|professor|tutor|research assistant|recruiter|recruitment|human resources|(?:office|school|clinic|medical|property|administrative) administrator|administrative assistant|marketing specialist|technical writer|ux designer|coordinator|cnc|machinist|metal fabrication|bridge engineer|civil engineer|structural engineer|registered nurse|nurse contractor|provider operations|packaging developer|community program(?:ming)?|fundraising|employment development|fp&a|finance|treasury|account executive|client experience|client success|customer success|customer service|customer support|weekend agent|fraud risk strategy|people systems|business development|social media|graphic design|margin supervision|growth associate|development officer|producer|talent development|employment consultant|training specialist|accounting|accounts receivable|ar specialist|insurance\s+(?:sales|advisor|broker)|executive assistant|hr specialist|benefits|credit risk|wealth advisor|art director|product manager|program manager)\b", title)
    # A title may contain an adjacent occupation label while the actual
    # responsibilities are unmistakably software work (for example FSRA's
    # Full Stack Developer). Responsibilities outrank the adjacent title.
    if explicit_software_title and technical_responsibility:
        return False
    if unrelated_title or (re.search(r"\badministrator\b", title) and not re.search(r"\b(?:cloud|salesforce|systems?|database) administrator\b", title)):
        # An unrelated advertised occupation remains excluded even when its
        # description contains generic technology language. Only an explicit
        # software/full-stack title with concrete engineering evidence above
        # can override the adjacent occupation label.
        return True
    if re.search(r"\b(?:finance|treasury|hr|human resources|customer success|client success|customer service|account executive|benefits|credit risk|wealth advisor|art director|social media|product manager|program manager)\b", title) and not technical_responsibility:
        return True
    if re.search(r"\bmanager\b", title) and not technical_manager_without_people_scope(job):
        return True
    if re.search(r"\bproduct developer\b", title) and not re.search(r"\bsoftware\b|\bweb\b|\bapplication\b|\btechnical\b", title) and not technical_responsibility:
        return True
    if re.search(r"\bproduction\s+support\b", title) and re.search(r"\b(?:not\s+(?:a\s+)?developer|mainframe)\b", title):
        return True
    if re.search(r"\b(?:packaging|sustainability|food\s+product|industrial\s+design|manufacturing|fashion\s+product|cosmetic\s+product)\b", title) and not re.search(r"\b(?:software|web|application|cloud|api|platform|computer|automation|systems|backend|frontend|full[ -]?stack)\b", title):
        return True
    return False


def has_technical_occupational_relevance(job: dict[str, Any]) -> bool:
    """Separate incomplete technical qualification evidence from no technical role evidence."""
    title = normalize_space(text(job.get("title"))).lower()
    content = " ".join(text(job.get(key)) for key in ("job_description", "responsibilities", "required_skills", "preferred_skills")).lower()
    explicit_technical_title = bool(re.search(
        r"\b(?:software|web|application|full[ -]?stack|front[ -]?end|back[ -]?end|devops|sre|api|data|qa automation|sdet|cloud|infrastructure|platform|automation|integration|technical implementation|technical specialist|solutions engineer|systems engineer|database engineer|ai engineer|ml engineer|machine learning engineer|engineer)\b",
        title,
        re.I,
    ))
    technical_content = bool(re.search(
        r"\b(?:software|code|coding|program(?:ming)?|javascript|typescript|python|java|react|node(?:\.js)?|api|cloud|aws|azure|kubernetes|automation|ci/cd|devops|database|sql|machine learning|artificial intelligence|full[ -]?stack|backend|frontend|systems?|integrations?|technical implementation)\b",
        content,
        re.I,
    ))
    return explicit_technical_title or (technical_content and plausible_software_role(job))


def apply_broadly_reason(job: dict[str, Any]) -> str:
    hard_reason = discovery_hard_exclusion_reason(job)
    if hard_reason:
        job["discovery_fit_label"] = "Not eligible"
        return hard_reason
    analysis = job.get("qualification_fit_seniority") or {}
    required = analysis.get("required_experience") or {}
    years = required.get("minimum") if isinstance(required, dict) else None
    score = clamp_int(job.get("application_priority_score"), 0, 100)
    evidence = text(job.get("qualification_evidence_source"))
    if years is not None and float(years) >= 4:
        job["discovery_fit_label"] = "Stretch"
        return "Relevant technical stretch role; required experience is above the early-career preference."
    if score < 50 or not evidence:
        job["discovery_fit_label"] = "Possible fit"
        return "Relevant technical role; match is not fully assessed from the selected résumé evidence."
    job["discovery_fit_label"] = "Strong fit"
    return "Relevant technical role ranked by likely fit."


def discovery_hard_exclusion_reason(job: dict[str, Any], search: dict[str, Any] | None = None) -> str:
    """Apply the same non-negotiable SWE gates to sync and async discovery.

    Missing or ambiguous evidence remains reviewable.  Only explicit required
    experience and title/seniority evidence can make this a hard exclusion.
    """
    search = search or {}
    occupation = normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower()
    policy = text(search.get("match_policy") or job.get("discovery_match_policy")).lower()
    broad_scope = policy == "apply_broadly"
    if clearly_non_software_role(job) and (occupation in {"software developer", "software development", "software engineer", "swe"} or broad_scope):
        return "The grounded title or posting evidence identifies a non-software occupation."
    if occupation and occupation not in {"software developer", "software development", "swe", "software engineer"}:
        return ""
    analysis = job.get("qualification_fit_seniority") or {}
    required = analysis.get("required_experience") or {}
    # The provider-shaped path may retain the authoritative extracted
    # requirement in experience_requirements while the résumé-fit summary has
    # no required_experience member. Both structures must feed the same hard
    # policy; a missing summary field must not downgrade a confirmed posting.
    if not isinstance(required, dict) or required.get("minimum") is None:
        extracted_required = (job.get("experience_requirements") or {}).get("required")
        if isinstance(extracted_required, dict):
            required = extracted_required
    try:
        minimum = float(required.get("minimum")) if isinstance(required, dict) and required.get("minimum") is not None else None
    except (TypeError, ValueError):
        minimum = None
    configured_max = search.get("maximum_required_years")
    if configured_max in (None, ""):
        configured_max = job.get("discovery_maximum_required_years")
    try:
        maximum = float(configured_max) if configured_max not in (None, "") else None
    except (TypeError, ValueError):
        maximum = None
    # A bare 30+/35+ value is commonly a malformed age/history extraction.
    # Keep it reviewable until the posting supplies role-scoped evidence; it
    # must never silently remove a potentially eligible junior role.
    if minimum is not None and minimum >= 20:
        return ""
    # Apply Broadly ranks experience mismatch as stretch; it does not make it
    # a hard exclusion.  Strict matching retains the configured years gate.
    if not broad_scope and minimum is not None and maximum is not None and minimum > maximum:
        return f"Confirmed required experience starts at {minimum:g} years, above the selected maximum of {maximum:g}."

    selected = normalize_space(text(search.get("seniority") or job.get("discovery_seniority"))).lower().replace("-", "_")
    junior_target = not selected or any(token in selected.split(",") for token in ("junior", "entry_level", "entry"))
    if junior_target and not any(token in selected.split(",") for token in ("intermediate", "senior", "lead", "manager", "director", "any")):
        level = text(analysis.get("detected_level") or job.get("seniority_level")).lower().replace("-", "_")
        title = normalize_space(text(job.get("title"))).lower()
        if not broad_scope and (level in {"senior", "lead", "manager", "director"} or re.search(r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head of)\b", title)):
            return "Confirmed seniority is outside the selected junior/entry-level target."
        if not broad_scope and bool(analysis.get("management_role")):
            return "Confirmed management responsibility is outside the selected junior/entry-level target."
    return ""


def discovery_reason_bucket(job: dict[str, Any]) -> str:
    """One mutually exclusive diagnostic reason per non-new discovery row."""
    category = text(job.get("discovery_result_category"))
    reason = text(job.get("discovery_result_reason")).lower()
    if normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower() == "early childhood educator":
        employment = text(job.get("discovery_employment_status")).lower()
        return "ece_supply_or_casual" if employment == "supply_or_casual" else "ece_provisional_employment" if employment == "provisional" else "ece_employment_or_title_review"
    if category == "excluded":
        return "confirmed_hard_ineligibility"
    if "location" in reason or "workplace" in reason or "arrangement" in reason or "canadian" in reason:
        return "unverified_location_or_work_arrangement"
    if "role family" in reason or "occupation" in reason:
        return "software_adjacent_occupation"
    analysis = job.get("qualification_fit_seniority") or {}
    required = analysis.get("required_experience") or {}
    if bool(analysis.get("stretch_role")) or (isinstance(required, dict) and required.get("minimum") is not None and float(required["minimum"]) > 3):
        return "stretch_or_intermediate_seniority"
    if clamp_int(job.get("application_priority_score"), 0, 100) < 50:
        return "technical_priority_below_50"
    if not text(job.get("qualification_evidence_source")):
        return "unknown_resume_evidence"
    return "other_review_required"


def discovery_exclusion_reason_bucket(job: dict[str, Any]) -> str:
    """Return one auditable hard-exclusion reason for diagnostics.

    Missing evidence is deliberately not an exclusion.  Only facts already
    classified as hard blockers are counted here so an uncertain posting can
    remain available in the review queue.
    """
    reason = normalize_space(text(job.get("discovery_result_reason"))).lower()
    if text(job.get("posting_availability")).lower() in {"closed", "expired", "removed"} or any(token in reason for token in ("closed", "expired", "no longer available")):
        return "closed_or_unavailable"
    radius_status = text(job.get("distance_radius_status")).lower()
    if radius_status == "outside_radius":
        if text(job.get("distance_confidence")) not in {"", "0", "unknown"}:
            return "confirmed_outside_radius"
        return "unverified_location_not_hard_exclusion"
    if "internship" in reason or text(job.get("role_type")).lower() == "internship":
        return "internship_not_requested"
    if "role family" in reason or "occupation" in reason or "unrelated" in reason or "management" in reason:
        return "confirmed_unrelated_or_management"
    if "salary" in reason and "minimum" in reason:
        return "confirmed_salary_below_minimum"
    if "canadian" in reason or "ontario" in reason or "province" in reason or "search area" in reason or "eligib" in reason:
        return "confirmed_geographic_ineligibility"
    return "other_confirmed_hard_exclusion"


def apply_discovery_criteria_to_item(item: dict[str, Any], criteria: dict[str, Any]) -> dict[str, Any]:
    """Project immutable search settings onto a read-only reassessment item."""
    if not isinstance(criteria, dict):
        return item
    mapping = {
        "discovery_occupation": "occupation",
        "discovery_search_mode": "search_mode",
        "discovery_match_policy": "match_policy",
        "discovery_seniority": "seniority",
        "discovery_maximum_required_years": "maximum_required_years",
        "discovery_include_internships": "include_internships",
        "discovery_remote_preference": "remote_preference",
        "discovery_geographic_match_mode": "geographic_match_mode",
        "discovery_distance": "distance",
    }
    for target, source in mapping.items():
        if source in criteria and criteria[source] not in (None, ""):
            item[target] = criteria[source]
    return item


def resolve_reassessment_policy(
    payload: dict[str, Any], historical_criteria: dict[str, Any], workflow: str,
) -> dict[str, Any]:
    """Resolve an explicit, validated policy for historical reassessment.

    Older memberships intentionally lack matching-policy fields.  They must
    never be interpreted as strict matching by accident; callers must provide
    the missing policy explicitly unless it is present in trusted membership
    metadata.  The returned object is also included in the preview token.
    """
    historical = historical_criteria if isinstance(historical_criteria, dict) else {}

    def selected(name: str, *aliases: str) -> Any:
        for key in (name, *aliases):
            if key in payload and payload[key] not in (None, ""):
                return payload[key]
        for key in (name, *aliases):
            if historical.get(key) not in (None, ""):
                return historical[key]
        return None

    required = {
        "match_policy": selected("match_policy"),
        "geographic_match_mode": selected("geographic_match_mode"),
        "distance": selected("distance"),
        "seniority": selected("seniority") if workflow != "ece" else "",
        "maximum_required_years": selected("maximum_required_years") if workflow != "ece" else "",
    }
    missing = [name for name, value in required.items() if value in (None, "") and name not in {"seniority", "maximum_required_years"}]
    if missing:
        raise ValueError(
            "Explicit reassessment settings are required for this historical cohort: "
            + ", ".join(missing)
        )
    match_policy = normalize_choice(required["match_policy"], {"apply_broadly", "strict_matching"})
    geographic_mode = normalize_choice(required["geographic_match_mode"], {"strict", "provisional"})
    if not match_policy or not geographic_mode:
        raise ValueError("match_policy must be apply_broadly or strict_matching, and geographic_match_mode must be strict or provisional.")
    try:
        distance = clamp_int(required["distance"], 0, 1000)
        maximum = clamp_int(required["maximum_required_years"], 0, 30)
    except (TypeError, ValueError) as exc:
        raise ValueError("distance and maximum_required_years must be numeric values within their supported ranges.") from exc
    seniority = normalize_seniority_levels(required["seniority"]) if workflow != "ece" else ""
    if workflow != "ece" and not seniority:
        raise ValueError("At least one reassessment seniority level is required.")
    include_value = payload["include_internships"] if "include_internships" in payload else historical.get("include_internships", False)
    location = selected("location", "location_scope") or text(historical.get("location_scope"))
    return {
        "workflow": workflow,
        "occupation": "early childhood educator" if workflow == "ece" else "software developer",
        "match_policy": match_policy,
        "geographic_match_mode": geographic_mode,
        "distance": distance,
        "seniority": seniority,
        "maximum_required_years": maximum if workflow != "ece" else "",
        "include_internships": as_bool(include_value),
        "remote_preference": text(selected("remote_preference")),
        "search_mode": text(selected("search_mode")) or "shortlist",
        "location": location,
    }


def discovery_diagnostic_breakdown(items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Summarize a discovery replay without collapsing review into exclusion.

    This is intentionally a pure diagnostic helper.  It lets acceptance
    reports show the exact reason buckets for a representative replay while
    retaining every posting and avoiding any mutation of applicant data.
    """
    category_counts: dict[str, int] = {}
    exclusion_reason_counts: dict[str, int] = {}
    review_reason_counts: dict[str, int] = {}
    previously_presented = 0
    new_count = 0
    for item in items:
        category = text(item.get("discovery_result_category")) or "new"
        category_counts[category] = category_counts.get(category, 0) + 1
        if category == "excluded":
            bucket = discovery_exclusion_reason_bucket(item)
            exclusion_reason_counts[bucket] = exclusion_reason_counts.get(bucket, 0) + 1
        elif category in {"review_required", "adjacent_opportunity"}:
            bucket = discovery_reason_bucket(item)
            review_reason_counts[bucket] = review_reason_counts.get(bucket, 0) + 1
        if as_bool(item.get("previously_presented")):
            previously_presented += 1
        elif category == "new":
            new_count += 1
    return {
        "category_counts": category_counts,
        "exclusion_reason_counts": exclusion_reason_counts,
        "review_reason_counts": review_reason_counts,
        "previously_presented": previously_presented,
        "new_count": new_count,
        "total": sum(category_counts.values()),
    }


def title_search_result_category(job: dict[str, Any]) -> tuple[str, str]:
    match_type = text(job.get("occupation_match_type")).lower()
    if match_type not in {"exact", "related"}:
        return "review_required", "The advertised title is not an exact or recognized related occupation match."
    seniority = job.get("qualification_fit_seniority") or analyze_job_seniority(job)
    if seniority.get("management_role") or seniority.get("detected_level") in {"senior", "lead", "manager", "director"}:
        return "review_required", "The occupation matches, but the posting indicates senior or management scope requiring review."
    required = seniority.get("required_experience") or {}
    if required.get("minimum") is not None and float(required["minimum"]) > 5:
        return "review_required", "The occupation matches, but the required experience is above the default early-career scope."
    return "actionable", "The advertised title matches the requested occupation and no hard seniority blocker was found."


def discovery_is_clear_senior_role(job: dict[str, Any], search: dict[str, Any]) -> bool:
    """Identify seniority for strict targeting without filtering broad recall."""
    if search.get("search_mode") != "shortlist" or search.get("occupation") != "software developer":
        return False
    if text(search.get("match_policy")).lower() == "apply_broadly":
        return False
    analysis = job.get("qualification_fit_seniority") or {}
    level = text(analysis.get("detected_level") or job.get("seniority_level")).lower().replace("-", "_")
    required = analysis.get("required_experience") or {}
    minimum = required.get("minimum") if isinstance(required, dict) else None
    # Required-years eligibility is enforced by discovery_hard_exclusion_reason
    # against the user-selected maximum. Do not impose a second fixed 5-year
    # gate here: broad Apply Broadly must retain intermediate/stretch roles
    # when the configured policy permits them.
    return level in {"senior", "lead", "manager", "director"} or bool(analysis.get("management_role")) or bool(analysis.get("leadership_expectations"))


def discovery_target_assessment(job: dict[str, Any], search: dict[str, Any]) -> tuple[str, str]:
    """Count only evidence-backed opportunities as new; retain uncertainty for review."""
    hard_reason = discovery_hard_exclusion_reason(job, search)
    if hard_reason:
        return "ineligible", hard_reason
    if discovery_is_clear_senior_role(job, search):
        return "ineligible", "Confirmed seniority or required experience is outside the selected early-career target."

    selected_levels = {item.strip().replace("-", "_") for item in text(search.get("seniority")).lower().split(",") if item.strip()}
    analysis = job.get("qualification_fit_seniority") or {}
    level = text(analysis.get("detected_level") or job.get("seniority_level")).lower().replace("-", "_")
    required = analysis.get("required_experience") or (job.get("experience_requirements") or {}).get("required") or {}
    try:
        minimum = float(required.get("minimum")) if isinstance(required, dict) and required.get("minimum") is not None else None
    except (TypeError, ValueError):
        minimum = None
    maximum = float(search.get("maximum_required_years") if search.get("maximum_required_years") not in (None, "") else 3)
    broad_software = search.get("match_policy") == "apply_broadly"
    if not broad_software and minimum is not None and minimum > maximum:
        if minimum >= 20:
            return "review_required", "The extracted experience value is implausibly high or insufficiently scoped; confirm the employer's actual requirement."
        return "ineligible", "Confirmed required professional experience exceeds the selected maximum."

    unknown_levels = {"", "unknown", "ambiguous", "unverified"}
    broad_software = search.get("match_policy") == "apply_broadly" and search.get("search_mode") == "shortlist"
    # Strict matching keeps the configured seniority filter. Apply Broadly is
    # recall-first: intermediate/adjacent levels remain visible as Possible
    # fit or Stretch unless a hard seniority/experience rule already rejected
    # them above.
    if not broad_software and selected_levels and "any" not in selected_levels and level not in unknown_levels and level not in selected_levels:
        return "ineligible", "Confirmed seniority is outside the selected discovery seniority levels."

    if broad_software and clearly_non_software_role(job):
        return "ineligible", "Confirmed unrelated or management-only occupation is outside the Apply Broadly software scope."

    if broad_software and not has_technical_occupational_relevance(job):
        return "review_required", "The posting does not provide sufficient evidence that the advertised occupation is technical; it remains available for review without consuming the target."

    if search.get("search_mode") == "shortlist":
        ambiguous = analysis.get("ambiguous_experience") or (job.get("experience_requirements") or {}).get("ambiguous") or []
        for item in ambiguous:
            try:
                ambiguous_minimum = float(item.get("minimum")) if isinstance(item, dict) else 0
            except (TypeError, ValueError):
                ambiguous_minimum = 0
            if not broad_software and ambiguous_minimum > maximum:
                return "review_required", (
                    f"A possible {ambiguous_minimum:g}-year experience requirement exceeds the {maximum:g}-year maximum; "
                    "confirm the employer's actual required years before including this result."
                )
        evidence_content = any(text(job.get(key)) for key in ("job_description", "required_skills", "preferred_skills", "responsibilities"))
        if not evidence_content and not broad_software:
            return "review_required", "The provider supplied no usable requirements; experience and technical fit cannot be verified."
        if text(job.get("qualification_match_status")).lower() == "unavailable" and not broad_software:
            return "review_required", "Qualifications could not be assessed from the posting evidence."
        if clamp_int_default(search.get("distance"), 0, 0, 1000) and "remote" not in text(job.get("remote_type")).lower():
            if text(job.get("distance_radius_status")).lower() == "unknown":
                # Respect the user's explicit location-confidence selection.
                # City/region matches can be reviewed in Apply Broadly, but
                # they are NEVER represented as verified within the radius.
                # Strict radius keeps the exact same record in Needs Review.
                if search.get("geographic_match_mode") == "strict":
                    return "review_required", "Exact workplace distance is unverified under strict-radius matching."
                return "provisional", (
                    "Relevant technical role with an unverified commute. The provider's city/region location "
                    "does not establish that the workplace is within the selected radius."
                )

    if broad_software:
        if minimum is not None and minimum >= 4:
            return "provisional", (
                f"Relevant technical role retained for Apply Broadly review; the posting states at least {minimum:g} years "
                "of required experience and is ranked as a stretch opportunity."
            )
        if not evidence_content:
            return "provisional", "Relevant role retained for Apply Broadly review, but qualification evidence is incomplete."
        return "provisional", "Plausible software role with usable posting evidence; review résumé compatibility before applying."
    if level in unknown_levels:
        return "provisional", "Seniority is not stated; title and hard requirements are compatible, but this is not a verified junior role."
    return "verified", "Confirmed eligible: stated seniority and required experience meet the selected target."


def discovery_target_eligible(job: dict[str, Any], search: dict[str, Any]) -> bool:
    if normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower() == "early childhood educator":
        # Only grounded full-time classifications satisfy the requested ECE
        # target. Provisional, supply/casual, and other non-full-time work
        # remain application-queue opportunities but cannot stop acquisition
        # or consume a full-time target slot.
        return text(job.get("discovery_employment_status")).lower() in {
            "permanent_full_time", "temporary_full_time", "full_time_unspecified_term",
        }
    status, _ = discovery_target_assessment(job, search)
    return status == "verified" or (status == "provisional" and as_bool(search.get("include_provisional_matches", True)))


def discovery_target_ineligibility_reason(job: dict[str, Any], search: dict[str, Any]) -> str:
    """Explain a user-selected target gate without silently dropping a job."""
    _status, reason = discovery_target_assessment(job, search)
    return reason


def application_priority_sort_key(job: dict[str, Any]) -> tuple[Any, ...]:
    """Canonical default application order shared by discovery and Inbox."""
    analysis = job.get("qualification_fit_seniority") or {}
    if not isinstance(analysis, dict):
        analysis = parse_json_object(analysis)
    level = text(analysis.get("detected_level") or job.get("seniority_level")).lower().replace("-", "_")
    score = clamp_int(job.get("application_priority_score"), 0, 100)
    occupation = normalize_space(text(job.get("discovery_occupation") or job.get("occupation"))).lower()
    if occupation == "early childhood educator":
        employment_rank = {
            "permanent_full_time": 0,
            "temporary_full_time": 1,
            "full_time_unspecified_term": 2,
            "provisional": 3,
            "supply_or_casual": 4,
        }.get(text(job.get("discovery_employment_status")).lower(), 3)
        return (employment_rank, -score, clamp_int(job.get("id"), 0, 10**12))
    required_experience = analysis.get("required_experience") or {}
    try:
        required_minimum = float(required_experience.get("minimum")) if required_experience.get("minimum") is not None else 0
    except (TypeError, ValueError):
        required_minimum = 0
    # Apply Broadly keeps stretch roles in recall, but clearly senior titles or
    # substantial experience requirements must not outrank reasonable early-
    # career opportunities merely because their skills score is high.
    tier = 0 if level in {"entry_level", "junior", "internship"} else 1 if level in {"intermediate", "unknown", ""} else 2
    if required_minimum >= 5:
        tier = max(tier, 2)
    return (
        tier,
        -score,
        clamp_int(job.get("id"), 0, 10**12),
        normalize_space(text(job.get("company"))).lower(),
        normalize_space(text(job.get("title"))).lower(),
        text(job.get("source_job_id")),
    )


def discovery_sort_value(job: dict[str, Any], field: str, direction: str = "desc", remote_rule: str = "remote_after_local", unknown_salary_position: str = "last") -> tuple[Any, ...]:
    field = normalize_space(field or "overall_score")
    direction = "asc" if str(direction).lower() == "asc" else "desc"
    salary_known = 1 if int(job.get("salary_listed") or 0) else 0
    salary_value = clamp_int(job.get("salary_annual_midpoint") or job.get("salary_midpoint") or job.get("salary_max") or job.get("salary_min"), 0, 1_000_000)
    distance_value = clamp_int(job.get("distance_km"), 0, 9999)
    remote_label = discovery_work_arrangement_label(text(job.get("remote_type")))
    if field == "salary":
        missing_marker = 1 if not salary_known else 0
        if direction == "desc":
            return (missing_marker, -salary_value, normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())
        if missing_marker:
            return ((-1 if unknown_salary_position == "first" else 1), 0, normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())
        return (0, salary_value, normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())
    if field == "distance":
        if remote_label == "Remote":
            if remote_rule == "remote_first":
                distance_value = -1
            elif remote_rule == "remote_zero":
                distance_value = 0
            else:
                distance_value = 9999
        unknown_location = 1 if distance_value >= 9999 and remote_label != "Remote" else 0
        location_conf = clamp_int(job.get("distance_confidence"), 0, 100)
        return (
            unknown_location,
            distance_value if direction == "asc" else -distance_value,
            -location_conf,
            normalize_space(text(job.get("company"))).lower(),
            normalize_space(text(job.get("title"))).lower(),
        )
    if field == "posted_date":
        posted = text(job.get("posted_date")) or "9999-12-31"
        return (posted if direction == "asc" else "".join(chr(255 - ord(ch)) for ch in posted), normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())
    if field == "company":
        return (normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())
    if field == "title":
        return (normalize_space(text(job.get("title"))).lower(), normalize_space(text(job.get("company"))).lower())
    if field == "source":
        return (normalize_space(text(job.get("source"))).lower(), normalize_space(text(job.get("company"))).lower())
    if field == "work_arrangement":
        order = {"Remote": 0, "Hybrid": 1, "On-site": 2, "Unknown": 3}
        return (order.get(remote_label, 3), normalize_space(text(job.get("company"))).lower())
    if field == "seniority":
        return (normalize_space(text(job.get("seniority_level"))).lower(), normalize_space(text(job.get("company"))).lower())
    if field in {"match_score", "overall_score", "application_priority_score", "score"}:
        score_value = clamp_int(job.get("match_score") if field == "match_score" else job.get("application_priority_score") if field == "application_priority_score" else job.get("overall_score"), 0, 100)
        level = text((job.get("qualification_fit_seniority") or {}).get("detected_level") or job.get("seniority_level")).lower().replace("-", "_")
        # Unknown seniority is neutral evidence.  It must not be silently
        # grouped with senior/lead roles, which previously buried ordinary
        # unlevelled developer postings in the default Inbox order.
        shared = application_priority_sort_key({**job, "application_priority_score": score_value})
        if direction == "asc":
            return tuple(-value if isinstance(value, int) else value for value in shared[:2]) + shared[2:]
        return shared
    if field == "deadline":
        deadline = text(job.get("deadline")) or "9999-12-31"
        return (deadline if direction == "asc" else "".join(chr(255 - ord(ch)) for ch in deadline), normalize_space(text(job.get("company"))).lower())
    return ((-clamp_int(job.get("overall_score"), 0, 100) if direction == "desc" else clamp_int(job.get("overall_score"), 0, 100)), normalize_space(text(job.get("company"))).lower(), normalize_space(text(job.get("title"))).lower())


def sort_discovery_jobs(
    jobs: list[dict[str, Any]],
    sort_field: str,
    sort_direction: str = "desc",
    secondary_field: str = "",
    secondary_direction: str = "asc",
    remote_rule: str = "remote_after_local",
    unknown_salary_position: str = "last",
) -> list[dict[str, Any]]:
    primary = normalize_space(sort_field or "overall_score")
    secondary = normalize_space(secondary_field)
    primary_direction = "asc" if str(sort_direction).lower() == "asc" else "desc"
    secondary_direction = "asc" if str(secondary_direction).lower() == "asc" else "desc"
    ordered = list(jobs)
    if secondary:
        ordered.sort(key=lambda job: discovery_sort_value(job, secondary, secondary_direction, remote_rule, unknown_salary_position))
    ordered.sort(key=lambda job: discovery_sort_value(job, primary, primary_direction, remote_rule, unknown_salary_position))
    return ordered


def discovery_preferences_payload(payload: dict[str, Any]) -> dict[str, Any]:
    def as_bool(value: Any) -> bool:
        return text(value).lower() in {"1", "true", "yes", "on", "allowed"}

    sort_payload = parse_json_object(payload.get("sort")) if isinstance(payload.get("sort"), dict) else parse_json_object(payload.get("sort"))
    secondary_payload = parse_json_object(payload.get("secondary_sort")) if isinstance(payload.get("secondary_sort"), dict) else parse_json_object(payload.get("secondary_sort"))
    filters_payload = parse_json_object(payload.get("filters")) if isinstance(payload.get("filters"), dict) else parse_json_object(payload.get("filters"))
    weights_payload = parse_json_object(payload.get("weights")) if isinstance(payload.get("weights"), dict) else parse_json_object(payload.get("weights"))
    preferences = {
        "sort": {
            "field": normalize_space(text(sort_payload.get("field") or payload.get("sort_field") or payload.get("primary_sort_field") or "application_priority_score")),
            "direction": "asc" if text(sort_payload.get("direction") or payload.get("sort_direction") or payload.get("primary_sort_direction")).lower() == "asc" else "desc",
            "secondary_field": normalize_space(text(secondary_payload.get("field") or payload.get("secondary_sort_field") or "")),
            "secondary_direction": "asc" if text(secondary_payload.get("direction") or payload.get("secondary_sort_direction") or "asc").lower() == "asc" else "desc",
            "unknown_salary_position": normalize_choice(
                sort_payload.get("unknown_salary_position") or payload.get("unknown_salary_position"),
                {"first", "last"},
            )
            or "last",
            "remote_rule": normalize_choice(
                sort_payload.get("remote_rule") or payload.get("remote_rule") or payload.get("remote_distance_rule"),
                DISCOVERY_REMOTE_DISTANCE_RULES,
            )
            or "remote_after_local",
        },
        "filters": {
            "salary_min": clamp_int_default(filters_payload.get("salary_min") or payload.get("salary_min"), 0, 0, 1_000_000),
            "max_distance": clamp_int_default(filters_payload.get("max_distance") or payload.get("max_distance"), 0, 0, 10_000),
            "overall_score_min": clamp_int_default(filters_payload.get("overall_score_min") or payload.get("overall_score_min"), 0, 0, 100),
            "posted_within": clamp_int_default(filters_payload.get("posted_within") or payload.get("posted_within"), 0, 0, 3650),
            "remote_type": normalize_space(text(filters_payload.get("remote_type") or payload.get("remote_type") or "")),
            "source": normalize_space(text(filters_payload.get("source") or payload.get("source") or "")),
            "job_field": normalize_space(text(filters_payload.get("job_field") or payload.get("job_field") or "")),
            "seniority": normalize_space(text(filters_payload.get("seniority") or payload.get("seniority") or "")),
            "known_salary_only": as_bool(filters_payload.get("known_salary_only") if "known_salary_only" in filters_payload else payload.get("known_salary_only")),
            "known_location_only": as_bool(filters_payload.get("known_location_only") if "known_location_only" in filters_payload else payload.get("known_location_only")),
            "exact_date_only": as_bool(filters_payload.get("exact_date_only") if "exact_date_only" in filters_payload else payload.get("exact_date_only")),
            "company": normalize_space(text(filters_payload.get("company") or payload.get("company") or "")),
            "title_keywords": normalize_space(text(filters_payload.get("title_keywords") or payload.get("title_keywords") or "")),
        },
        "weights": {
            key: clamp_int_default(weights_payload.get(key) or payload.get(key), default, 0, 100)
            for key, default in DISCOVERY_SCORE_WEIGHTS.items()
        },
    }
    # Keep the applicant's search controls beside the display preferences. A
    # search-key snapshot remains useful for completed-search restoration, but
    # applicant-scoped preferences are the authority when switching profiles.
    search = payload.get("search")
    if isinstance(search, dict):
        preferences["search"] = dict(search)
    return preferences


def discovery_applicant_preferences_key(profile_id: int, workflow: str = "") -> str:
    """Stable private preference namespace for one applicant workflow."""
    normalized_workflow = normalize_choice(workflow, {"software", "ece"}) or "software"
    return f"applicant:{int(profile_id)}:{normalized_workflow}"


def apply_discovery_filters(job: dict[str, Any], filters: dict[str, Any]) -> bool:
    filters = filters or {}
    if clamp_int_default(filters.get("salary_min"), 0, 0, 1_000_000) and int(normalize_salary_snapshot(job).get("salary_annual_max") or 0) < clamp_int_default(filters.get("salary_min"), 0, 0, 1_000_000):
        return False
    if clamp_int_default(filters.get("max_distance"), 0, 0, 10_000) and clamp_int(job.get("distance_km"), 0, 9999) > clamp_int_default(filters.get("max_distance"), 0, 0, 10_000):
        return False
    if clamp_int_default(filters.get("overall_score_min"), 0, 0, 100) and clamp_int(job.get("overall_score"), 0, 100) < clamp_int_default(filters.get("overall_score_min"), 0, 0, 100):
        return False
    if text(filters.get("posted_within")):
        posted = text(job.get("posted_date"))
        if not posted:
            return False
        try:
            days = (date.today() - parse_date(posted)).days
        except Exception:
            days = 9999
        if days > clamp_int_default(filters.get("posted_within"), 9999, 0, 3650):
            return False
    remote_filter = normalize_space(text(filters.get("remote_type") or filters.get("remote") or filters.get("work_arrangement"))).lower()
    if remote_filter and remote_filter != "any":
        job_remote = text(job.get("remote_type")).lower()
        job_arrangement = text(job.get("work_arrangement")).lower()
        if remote_filter not in job_remote and remote_filter not in job_arrangement:
            return False
    source = normalize_space(text(filters.get("source")))
    if source and source.lower() != "any" and source.lower() != text(job.get("source")).lower():
        return False
    job_field = normalize_space(text(filters.get("job_field"))).lower()
    if job_field and job_field != "any":
        content = " ".join([text(job.get("title")), text(job.get("job_description")), text(job.get("required_skills")), text(job.get("preferred_skills"))]).lower()
        if job_field not in content:
            return False
    seniority = normalize_space(text(filters.get("seniority"))).lower()
    if seniority and seniority != "any" and seniority not in text(job.get("seniority_level")).lower():
        return False
    if filters.get("known_salary_only") and not int(job.get("salary_listed") or 0):
        return False
    if filters.get("known_location_only") and not text(job.get("location")):
        return False
    if filters.get("exact_date_only") and not text(job.get("posted_date")):
        return False
    company = normalize_space(text(filters.get("company"))).lower()
    if company and company not in text(job.get("company")).lower():
        return False
    title_keywords = normalize_space(text(filters.get("title_keywords"))).lower()
    if title_keywords and title_keywords not in text(job.get("title")).lower():
        return False
    return True


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        DATA_DIR.mkdir(exist_ok=True)
        g.db = sqlite3.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000)
        g.db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.row_factory = sqlite3.Row
    return g.db


def init_db() -> None:
    global _INITIALIZED_DATABASE_PATH, _LAST_MIGRATION_BACKUP
    if _INITIALIZED_DATABASE_PATH != DB_PATH.resolve():
        _LAST_MIGRATION_BACKUP = None
    database_existed = DB_PATH.exists()
    db = get_db()
    existing_version = int(db.execute("PRAGMA user_version").fetchone()[0] or 0)
    existing_job_columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
    additive_job_migration_needed = bool(existing_job_columns) and any(column not in existing_job_columns for column in JOB_COLUMNS)
    if database_existed and (existing_version < CURRENT_DB_SCHEMA_VERSION or additive_job_migration_needed) and _LAST_MIGRATION_BACKUP is None:
        _LAST_MIGRATION_BACKUP = backup_database_before_migration()
        if _LAST_MIGRATION_BACKUP is None:
            raise RuntimeError("Database migration aborted: a consistent pre-migration backup could not be created.")
    # WAL lets refresh/read requests proceed while discovery commits.  This is
    # intentionally performed only during guarded initialization rather than
    # on every request, where changing journal mode would itself be a lock
    # source.  SQLite will retain the setting for subsequent connections.
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA synchronous = NORMAL")
    db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns("jobs", JOB_COLUMNS)
    db.execute("CREATE INDEX IF NOT EXISTS jobs_source_identity_idx ON jobs(source, source_job_id)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_url_idx ON jobs(url)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_application_url_idx ON jobs(application_url)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_company_title_location_idx ON jobs(company, title, location)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_title_lower_idx ON jobs(lower(title))")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_discovery_lifecycle_idx ON jobs(discovery_first_seen_at, discovery_archived_at, discovery_result_category, application_priority_score)")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS job_source_aliases (
            job_id INTEGER NOT NULL,
            alias_type TEXT NOT NULL,
            alias_value TEXT NOT NULL,
            raw_value TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (job_id, alias_type, alias_value),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS job_source_aliases_lookup_idx ON job_source_aliases(alias_type, alias_value)")
    db.execute("CREATE INDEX IF NOT EXISTS job_source_aliases_job_idx ON job_source_aliases(job_id)")
    rebuild_job_source_aliases(db)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns("profile", PROFILE_COLUMNS)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS evidence_library (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns("evidence_library", EVIDENCE_COLUMNS)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS resume_variants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns("resume_variants", RESUME_VARIANT_COLUMNS)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS generated_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            profile_hash TEXT NOT NULL DEFAULT '',
            job_hash TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'current',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )
        """
    )
    ensure_columns(
        "generated_versions",
        {
            "profile_hash": "TEXT NOT NULL DEFAULT ''",
            "job_hash": "TEXT NOT NULL DEFAULT ''",
            "status": "TEXT NOT NULL DEFAULT 'current'",
        },
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_preferences (
            search_key TEXT PRIMARY KEY,
            preferences_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "discovery_preferences",
        {
            "preferences_json": "TEXT NOT NULL DEFAULT '{}'",
        },
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_search_runs (
            search_key TEXT PRIMARY KEY,
            search_json TEXT NOT NULL DEFAULT '{}',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            raw_jobs_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "discovery_search_runs",
        {
            "search_json": "TEXT NOT NULL DEFAULT '{}'",
            "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
            "raw_jobs_json": "TEXT NOT NULL DEFAULT '[]'",
        },
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_async_searches (
            search_id TEXT PRIMARY KEY,
            applicant_profile_id INTEGER NOT NULL DEFAULT 0,
            search_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'queued',
            requested_target INTEGER NOT NULL DEFAULT 50,
            progress_json TEXT NOT NULL DEFAULT '{}',
            results_json TEXT NOT NULL DEFAULT '[]',
            next_sequence INTEGER NOT NULL DEFAULT 0,
            continuation_available INTEGER NOT NULL DEFAULT 0,
            termination_reason TEXT NOT NULL DEFAULT '',
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            error_json TEXT NOT NULL DEFAULT '{}',
            timings_json TEXT NOT NULL DEFAULT '{}',
            started_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS discovery_async_searches_status_idx ON discovery_async_searches(status, updated_at)")
    db.execute(
        "UPDATE discovery_async_searches SET status = 'paused', continuation_available = 1, termination_reason = 'application_restarted' WHERE status = 'running'"
    )
    # Per-applicant discovery actions are deliberately additive.  Global job
    # rows remain the shared source record so existing history is untouched.
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_applicant_states (
            job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            date_applied TEXT NOT NULL DEFAULT '',
            decision_revision INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (job_id, applicant_profile_id),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    ensure_columns("discovery_applicant_states", {"date_applied": "TEXT NOT NULL DEFAULT ''"})
    ensure_columns("discovery_applicant_states", {"decision_revision": "INTEGER NOT NULL DEFAULT 0"})
    db.execute("CREATE INDEX IF NOT EXISTS discovery_applicant_states_profile_idx ON discovery_applicant_states(applicant_profile_id, state)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_applicant_workplaces (
            job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL,
            workplace_address TEXT NOT NULL DEFAULT '',
            workplace_postal_code TEXT NOT NULL DEFAULT '',
            evidence_source TEXT NOT NULL DEFAULT 'owner_verified',
            confidence TEXT NOT NULL DEFAULT 'confirmed_by_owner',
            confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (job_id, applicant_profile_id),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS discovery_applicant_workplaces_profile_idx ON discovery_applicant_workplaces(applicant_profile_id)")
    # Applicant-scoped uncertainty from historical application imports. This
    # durable hold prevents a possible duplicate from reappearing in New or
    # Ready to Apply after restart, provider changes, or upgrades.
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_applicant_duplicate_matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            imported_job_id INTEGER NOT NULL,
            existing_job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL,
            application_date TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            evidence_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(imported_job_id, applicant_profile_id),
            FOREIGN KEY(imported_job_id) REFERENCES jobs(id) ON DELETE CASCADE,
            FOREIGN KEY(existing_job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS discovery_applicant_duplicate_matches_profile_idx ON discovery_applicant_duplicate_matches(applicant_profile_id, status)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_reconciliation_runs (
            reconciliation_id TEXT PRIMARY KEY,
            applicant_profile_id INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'preview',
            candidate_json TEXT NOT NULL DEFAULT '[]',
            backup_json TEXT NOT NULL DEFAULT '[]',
            state_fingerprint TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            applied_at TEXT NOT NULL DEFAULT '',
            rolled_back_at TEXT NOT NULL DEFAULT ''
        )"""
    )
    ensure_columns("discovery_reconciliation_runs", {
        "state_fingerprint": "TEXT NOT NULL DEFAULT ''",
    })
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_reconciliation_changes (
            reconciliation_id TEXT NOT NULL,
            duplicate_job_id INTEGER NOT NULL,
            canonical_job_id INTEGER NOT NULL,
            previous_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (reconciliation_id, duplicate_job_id),
            FOREIGN KEY(reconciliation_id) REFERENCES discovery_reconciliation_runs(reconciliation_id)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_reconciliation_conflicts (
            reconciliation_id TEXT NOT NULL,
            conflict_key TEXT NOT NULL,
            applicant_profile_id INTEGER NOT NULL DEFAULT 0,
            job_ids_json TEXT NOT NULL DEFAULT '[]',
            decisions_json TEXT NOT NULL DEFAULT '[]',
            resolution TEXT NOT NULL DEFAULT '',
            resolved_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (reconciliation_id, conflict_key),
            FOREIGN KEY(reconciliation_id) REFERENCES discovery_reconciliation_runs(reconciliation_id)
        )"""
    )
    # Presented is deliberately separate from a user's Saved/Applied/Skipped
    # choice. It makes New Opportunities applicant-scoped without rewriting
    # legacy job history or hiding a shared posting from another applicant.
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_applicant_presentations (
            job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL,
            presented_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (job_id, applicant_profile_id),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS discovery_applicant_presentations_profile_idx ON discovery_applicant_presentations(applicant_profile_id, presented_at)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_search_memberships (
            search_execution_id TEXT NOT NULL,
            job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL DEFAULT 0,
            category TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (search_execution_id, job_id),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    ensure_columns(
        "discovery_search_memberships",
        {
            "evidence_json": "TEXT NOT NULL DEFAULT '{}'",
            "criteria_json": "TEXT NOT NULL DEFAULT '{}'",
        },
    )
    db.execute("CREATE INDEX IF NOT EXISTS discovery_search_memberships_category_idx ON discovery_search_memberships(search_execution_id, category)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS discovery_reassessment_flags (
            job_id INTEGER NOT NULL,
            applicant_profile_id INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(job_id, applicant_profile_id),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )"""
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_debug_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            search_key TEXT NOT NULL DEFAULT '',
            request_json TEXT NOT NULL DEFAULT '{}',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            source_snapshot_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "discovery_debug_runs",
        {
            "request_json": "TEXT NOT NULL DEFAULT '{}'",
            "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
            "source_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
        },
    )
    db.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS discovery_debug_runs_search_key_idx
        ON discovery_debug_runs(search_key)
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS saved_search_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            keywords TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            remote_preference TEXT NOT NULL DEFAULT '',
            seniority TEXT NOT NULL DEFAULT '',
            minimum_salary INTEGER NOT NULL DEFAULT 0,
            enabled_sources_json TEXT NOT NULL DEFAULT '["indeed", "glassdoor", "employer_direct"]',
            include_internships INTEGER NOT NULL DEFAULT 0,
            date_window TEXT NOT NULL DEFAULT '14d',
            search_depth TEXT NOT NULL DEFAULT 'standard',
            distance INTEGER NOT NULL DEFAULT 50,
            per_source_cap INTEGER NOT NULL DEFAULT 100,
            new_matching_target INTEGER NOT NULL DEFAULT 50,
            total_cap INTEGER NOT NULL DEFAULT 500,
            interval_minutes INTEGER NOT NULL DEFAULT 360,
            enabled INTEGER NOT NULL DEFAULT 0,
            last_run_at TEXT NOT NULL DEFAULT '',
            next_run_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "saved_search_profiles",
        {
            "search_mode": "TEXT NOT NULL DEFAULT 'title'",
            "title_match_mode": "TEXT NOT NULL DEFAULT 'related'",
            "include_internships": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_run_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            search_id INTEGER,
            trigger TEXT NOT NULL DEFAULT 'manual',
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ended_at TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            fetched_count INTEGER NOT NULL DEFAULT 0,
            new_count INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            source_outcomes_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(search_id) REFERENCES saved_search_profiles(id) ON DELETE SET NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_worker_leases (
            name TEXT PRIMARY KEY,
            owner TEXT NOT NULL DEFAULT '',
            acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_search_leases (
            search_id INTEGER PRIMARY KEY,
            owner TEXT NOT NULL DEFAULT '',
            acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(search_id) REFERENCES saved_search_profiles(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "saved_search_profiles",
        {
            "seniority": "TEXT NOT NULL DEFAULT ''",
            "minimum_salary": "INTEGER NOT NULL DEFAULT 0",
            "enabled_sources_json": "TEXT NOT NULL DEFAULT '[\"linkedin\", \"indeed\"]'",
            "date_window": "TEXT NOT NULL DEFAULT '14d'",
            "search_depth": "TEXT NOT NULL DEFAULT 'standard'",
            "distance": "INTEGER NOT NULL DEFAULT 50",
            "per_source_cap": "INTEGER NOT NULL DEFAULT 100",
            "new_matching_target": "INTEGER NOT NULL DEFAULT 50",
            "total_cap": "INTEGER NOT NULL DEFAULT 500",
            "interval_minutes": "INTEGER NOT NULL DEFAULT 360",
            "enabled": "INTEGER NOT NULL DEFAULT 0",
            "last_run_at": "TEXT NOT NULL DEFAULT ''",
            "next_run_at": "TEXT NOT NULL DEFAULT ''",
            "auto_prepare_enabled": "INTEGER NOT NULL DEFAULT 0",
            "auto_prepare_min_priority": "INTEGER NOT NULL DEFAULT 75",
            "auto_prepare_require_canadian": "INTEGER NOT NULL DEFAULT 1",
            "auto_prepare_candidate_profile_id": "INTEGER NOT NULL DEFAULT 0",
            "auto_prepare_resume_id": "INTEGER NOT NULL DEFAULT 0",
            "auto_prepare_cover_letter_template_id": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS application_preparation_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'queued',
            review_status TEXT NOT NULL DEFAULT 'pending',
            eligibility_review_status TEXT NOT NULL DEFAULT 'not_required',
            candidate_profile_id INTEGER NOT NULL DEFAULT 0,
            resume_id INTEGER NOT NULL DEFAULT 0,
            cover_letter_template_id INTEGER NOT NULL DEFAULT 0,
            job_priority INTEGER NOT NULL DEFAULT 0,
            keywords_score_json TEXT NOT NULL DEFAULT '{}',
            resume_status TEXT NOT NULL DEFAULT 'pending',
            cover_letter_status TEXT NOT NULL DEFAULT 'pending',
            resume_error TEXT NOT NULL DEFAULT '',
            cover_letter_error TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            eligibility_note TEXT NOT NULL DEFAULT '',
            lease_owner TEXT NOT NULL DEFAULT '',
            lease_expires_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            prepared_at TEXT NOT NULL DEFAULT '',
            prepared_resume_path TEXT NOT NULL DEFAULT '',
            prepared_cover_letter_path TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        )
        """
    )
    ensure_columns(
        "application_preparation_queue",
        {
            "eligibility_review_status": "TEXT NOT NULL DEFAULT 'not_required'",
            "prepared_resume_path": "TEXT NOT NULL DEFAULT ''",
            "prepared_cover_letter_path": "TEXT NOT NULL DEFAULT ''",
        },
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS geocoding_cache (
            cache_key TEXT PRIMARY KEY,
            lookup_type TEXT NOT NULL DEFAULT '',
            query_text TEXT NOT NULL DEFAULT '',
            normalized_query TEXT NOT NULL DEFAULT '',
            provider TEXT NOT NULL DEFAULT '',
            result_json TEXT NOT NULL DEFAULT '{}',
            success INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    ensure_columns(
        "geocoding_cache",
        {
            "lookup_type": "TEXT NOT NULL DEFAULT ''",
            "query_text": "TEXT NOT NULL DEFAULT ''",
            "normalized_query": "TEXT NOT NULL DEFAULT ''",
            "provider": "TEXT NOT NULL DEFAULT ''",
            "result_json": "TEXT NOT NULL DEFAULT '{}'",
            "success": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    repair_malformed_saved_salaries()
    run_migrations(db)
    from db.migrations import ensure_candidate_workflow_column
    ensure_candidate_workflow_column(db)
    db.execute(f"PRAGMA user_version = {CURRENT_DB_SCHEMA_VERSION}")
    db.commit()
    _INITIALIZED_DATABASE_PATH = DB_PATH.resolve()


def backup_database_before_migration() -> Path | None:
    """Create a consistent SQLite backup before an in-place schema upgrade."""
    if not DB_PATH.exists():
        return None
    backup_dir = DATA_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"jobs-before-migration-{stamp}.sqlite"
    temporary = target.with_suffix(".sqlite.tmp")
    source = destination = None
    try:
        source = sqlite3.connect(f"file:{DB_PATH.resolve()}?mode=ro", uri=True)
        destination = sqlite3.connect(temporary)
        with destination:
            source.backup(destination)
        destination.close()
        destination = None
        temporary.replace(target)
        return target
    except (OSError, sqlite3.Error):
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    finally:
        if source is not None:
            source.close()
        if destination is not None:
            destination.close()


def ensure_columns(table: str, columns: dict[str, str]) -> None:
    db = get_db()
    existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    for name, definition in columns.items():
        if name not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def repair_malformed_saved_salaries() -> None:
    """Repair only clearly annualized hourly records using stored evidence."""
    rows = query_db(
        """SELECT id, salary, salary_original_text, salary_evidence_text, job_description,
                  salary_min, salary_max, salary_interval
           FROM jobs WHERE lower(salary_interval) = 'hourly'
             AND (salary_min > 1000 OR salary_max > 1000)"""
    )
    for row in rows:
        evidence = text(row["salary_evidence_text"] or row["salary_original_text"] or row["salary"] or row["job_description"])
        parsed = parse_salary_text(evidence)
        if parsed["salary_interval"] != "hourly":
            continue
        get_db().execute(
            """UPDATE jobs SET salary = ?, salary_min = ?, salary_max = ?, salary_midpoint = ?,
                 salary_advertised_min = ?, salary_advertised_max = ?, salary_advertised_midpoint = ?,
                 salary_annual_min = ?, salary_annual_max = ?, salary_annual_midpoint = ?,
                 salary_evidence_text = ?, salary_ambiguity = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
            [
                parsed["salary_text"], parsed["salary_min"], parsed["salary_max"], parsed["salary_midpoint"],
                parsed["salary_advertised_min"], parsed["salary_advertised_max"], parsed["salary_advertised_midpoint"],
                parsed["salary_annual_min"], parsed["salary_annual_max"], parsed["salary_annual_midpoint"],
                parsed["salary_evidence_text"], parsed["salary_ambiguity"], row["id"],
            ],
        )


def query_db(query: str, args: list[Any] | None = None, one: bool = False) -> Any:
    cursor = get_db().execute(query, args or [])
    rows = cursor.fetchall()
    cursor.close()
    return (rows[0] if rows else None) if one else rows


def json_value_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return text(value)


def dumps_json(value: Any, **kwargs: Any) -> str:
    kwargs.setdefault("default", json_value_default)
    return json.dumps(value, **kwargs)


def normalize_profile_payload(payload: dict[str, Any], existing: dict[str, str] | None = None) -> dict[str, str]:
    existing = existing or {}
    profile = {field: text(payload.get(field, existing.get(field))) for field in PROFILE_COLUMNS}
    profile["target_seniority_levels"] = normalize_seniority_levels(payload.get("target_seniority_levels"))
    profile["maximum_required_years"] = text(payload.get("maximum_required_years")) or "3"
    profile["willing_to_apply_to_stretch_roles"] = normalize_bool_text(payload.get("willing_to_apply_to_stretch_roles"), True)
    profile["management_roles_allowed"] = normalize_bool_text(payload.get("management_roles_allowed"), False)
    ollama_defaults = ollama_profile_defaults()
    for field, default_value in ollama_defaults.items():
        if not profile.get(field):
            profile[field] = default_value
    if "resume_docx_template_path" not in payload and existing.get("resume_docx_template_path"):
        profile["resume_docx_template_path"] = text(existing.get("resume_docx_template_path"))
    if "cover_letter_docx_template_path" not in payload and existing.get("cover_letter_docx_template_path"):
        profile["cover_letter_docx_template_path"] = text(existing.get("cover_letter_docx_template_path"))
    if "cover_letter_template_status" not in payload and existing.get("cover_letter_template_status"):
        profile["cover_letter_template_status"] = text(existing.get("cover_letter_template_status"))
    return profile


def load_profile() -> dict[str, str]:
    row = query_db("SELECT * FROM profile WHERE id = 1", one=True)
    if row is None:
        profile = normalize_profile_payload({})
        upsert_profile(profile)
        sync_evidence_library(profile)
        return profile
    profile = normalize_profile_payload(dict(row))
    profile["updated_at"] = text(dict(row).get("updated_at"))
    return profile


def upsert_profile(profile: dict[str, str]) -> None:
    fields = list(normalize_profile_payload(profile).keys())
    values = [profile.get(field, "") for field in fields]
    assignments = ", ".join([f"{field} = excluded.{field}" for field in fields])
    get_db().execute(
        f"""
        INSERT INTO profile (id, {', '.join(fields)})
        VALUES (1, {', '.join(['?'] * len(fields))})
        ON CONFLICT(id) DO UPDATE SET {assignments}, updated_at = CURRENT_TIMESTAMP
        """,
        values,
    )
    get_db().commit()


def sync_evidence_library(profile: dict[str, str]) -> None:
    db = get_db()
    db.execute("DELETE FROM evidence_library WHERE source_kind IN ('profile', 'resume_import')")
    rows: list[dict[str, Any]] = []
    for field, label in [
        ("work_experience", "Work experience"),
        ("projects", "Projects"),
        ("education", "Education"),
        ("key_skills", "Key skills"),
        ("resume_text", "Resume text"),
    ]:
        content = normalize_space(text(profile.get(field)))
        if not content:
            continue
        if field == "resume_text":
            for sentence in split_sentences(content):
                clean = normalize_space(sentence)
                if len(clean) < 20:
                    continue
                rows.append(
                    {
                        "source_kind": "resume_import",
                        "source_field": field,
                        "source_label": label,
                        "content": clean,
                        "content_hash": grounding_hash(clean),
                        "approved": 1,
                        "review_notes": "",
                        "job_id": 0,
                    }
                )
        else:
            rows.append(
                {
                    "source_kind": "profile",
                    "source_field": field,
                    "source_label": label,
                    "content": content,
                    "content_hash": grounding_hash(content),
                    "approved": 1,
                    "review_notes": "",
                    "job_id": 0,
                }
            )
    for row in rows:
        db.execute(
            f"""
            INSERT INTO evidence_library ({', '.join(EVIDENCE_COLUMNS.keys())})
            VALUES ({', '.join(['?'] * len(EVIDENCE_COLUMNS))})
            """,
            tuple(row[column] for column in EVIDENCE_COLUMNS),
        )
    db.commit()


def list_evidence_library() -> list[dict[str, Any]]:
    rows = query_db("SELECT * FROM evidence_library ORDER BY approved DESC, updated_at DESC, id DESC")
    return [evidence_row_to_dict(row) for row in rows]


def load_approved_evidence_records(job_id: int | None = None) -> list[dict[str, Any]]:
    if job_id is None:
        rows = query_db("SELECT * FROM evidence_library WHERE approved = 1 ORDER BY updated_at DESC, id DESC")
    else:
        rows = query_db(
            """
            SELECT * FROM evidence_library
            WHERE approved = 1 AND (job_id = 0 OR job_id = ? OR job_id IS NULL)
            ORDER BY updated_at DESC, id DESC
            """,
            [job_id],
        )
    return [evidence_row_to_dict(row) for row in rows]


def evidence_row_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    data["approved"] = bool(int(data.get("approved") or 0))
    return data


def update_evidence_review(evidence_id: int, approved: Any = None, review_notes: str = "") -> dict[str, Any] | None:
    existing = query_db("SELECT * FROM evidence_library WHERE id = ?", [evidence_id], one=True)
    if existing is None:
        return None
    if approved is None:
        approved_value = int(existing["approved"])
    else:
        approved_value = 1 if str(approved).lower() in {"1", "true", "yes", "approved"} else 0
    get_db().execute(
        "UPDATE evidence_library SET approved = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [approved_value, review_notes, evidence_id],
    )
    get_db().commit()
    return evidence_row_to_dict(query_db("SELECT * FROM evidence_library WHERE id = ?", [evidence_id], one=True))


def rank_approved_evidence_records(job: dict[str, Any], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    job_terms = job_keywords(job)
    keywords = {
        "python",
        "flask",
        "postgresql",
        "postgres",
        "sql",
        "validation",
        "logging",
        "data cleaning",
        "data-cleaning",
        "backend",
        "integrations",
        "documentation",
        "monitoring",
        "automation",
        "api",
        "apis",
        "dashboard",
        "dashboards",
        "reliability",
        "records",
        "90%",
        "300,000",
    }
    ranked: list[dict[str, Any]] = []
    for record in records:
        content = text(record.get("content"))
        lowered = content.lower()
        tokens = set(re.findall(r"[a-z0-9+#.-]+", lowered))
        overlap = [term for term in job_terms if term.lower() in lowered]
        score = 0
        source_field = text(record.get("source_field"))
        source_kind = text(record.get("source_kind"))
        if source_field == "work_experience":
            score += 45
        elif source_field == "resume_text":
            score += 28
        elif source_field == "projects":
            score += 12
        elif source_field == "key_skills":
            score += 8
        elif source_field == "education":
            score += 4
        if source_kind == "profile":
            score += 5
        if len(overlap) >= 2:
            score += 10
        score += min(30, len(overlap) * 4)
        if any(term in lowered for term in ["python", "flask", "postgresql", "postgres", "sql", "backend", "validation", "logging", "documentation", "automation", "monitoring"]):
            score += 8
        if any(term in lowered for term in ["reliability", "data cleaning", "data-cleaning", "data entry", "error", "errors"]):
            score += 8
        if any(term in lowered for term in ["retail", "customer service", "sales associate", "cashier", "support"]):
            score -= 12
        if any(re.search(pattern, lowered) for pattern in [r"\b\d{1,3}(?:,\d{3})+\b", r"\b\d{2,3}%\b", r"\b\d+\+\s*(?:records|skus|users|items|events)\b"]):
            score += 18
        if any(term in lowered for term in ["at ", "co.", "inc.", "ltd.", "labs", "company"]):
            score += 8
        if any(term in lowered for term in ["collaboration", "delivery", "alignment", "fit", "quality"]) and not any(term in lowered for term in ["python", "flask", "postgresql", "records", "validation", "logging"]):
            score -= 8
        if any(keyword in lowered for keyword in keywords):
            score += 6
        ranked.append(
            {
                **record,
                "score": score,
                "matched_terms": overlap,
                "token_count": len(tokens),
            }
        )
    ranked.sort(
        key=lambda item: (
            int(item.get("score", 0)),
            len(text(item.get("content"))),
            -clamp_int(item.get("id"), 0, 10**9),
        ),
        reverse=True,
    )
    return ranked


def select_approved_evidence_records(job: dict[str, Any], records: list[dict[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    ranked = rank_approved_evidence_records(job, records)
    selected = ranked[:limit]
    return selected


def build_job_evidence_analysis(job: dict[str, Any], profile: dict[str, str]) -> dict[str, Any]:
    evidence_rows = [row for row in list_evidence_library() if row.get("approved")]
    job_terms = job_keywords(job)
    matches: list[dict[str, Any]] = []
    for row in evidence_rows:
        content = text(row.get("content"))
        content_terms = sorted(set(re.findall(r"[a-z0-9+#.-]+", content.lower())))
        overlap = sorted(set(job_terms) & set(content_terms))
        if overlap:
            matches.append(
                {
                    **row,
                    "matched_terms": overlap[:8],
                    "match_score": len(overlap),
                }
            )
    matches.sort(key=lambda item: (int(item.get("match_score", 0)), len(text(item.get("content")))), reverse=True)
    return {
        "job_id": job.get("id", 0),
        "job_terms": job_terms[:20],
        "approved_evidence_count": len(evidence_rows),
        "matched_evidence": matches[:10],
        "missing_terms": [term for term in job_terms if term not in {t for item in matches for t in item.get("matched_terms", [])}],
        "profile_hash": build_candidate_evidence(profile)["hash"],
    }


def sync_resume_variants(job_id: int, job: dict[str, Any], profile: dict[str, str], output: dict[str, Any]) -> None:
    db = get_db()
    db.execute("DELETE FROM resume_variants WHERE job_id = ?", [job_id])
    for block in output.get("tailoring_plan", {}).get("resume_change_blocks", []):
        source_text = text(block.get("original_text"))
        proposed_text = text(block.get("proposed_text"))
        if not source_text or not proposed_text:
            continue
        approved = 1 if block.get("grounded") and block.get("validation_status") == "passed" else 0
        db.execute(
            f"""
            INSERT INTO resume_variants ({', '.join(RESUME_VARIANT_COLUMNS.keys())})
            VALUES ({', '.join(['?'] * len(RESUME_VARIANT_COLUMNS))})
            """,
            (
                job_id,
                text(block.get("section")),
                source_text,
                proposed_text,
                text(block.get("matched_job_phrase")),
                clamp_int(block.get("confidence"), 0, 100),
                approved,
                text(block.get("reason")) or ("Approved grounded variant" if approved else "Pending review"),
            ),
        )
    db.commit()


def list_resume_variants(job_id: int) -> list[dict[str, Any]]:
    rows = query_db("SELECT * FROM resume_variants WHERE job_id = ? ORDER BY approved DESC, confidence DESC, id DESC", [job_id])
    return [resume_variant_to_dict(row) for row in rows]


def resume_variant_to_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    data["approved"] = bool(int(data.get("approved") or 0))
    return data


def update_resume_variant_review(variant_id: int, approved: Any = None, review_notes: str = "") -> dict[str, Any] | None:
    existing = query_db("SELECT * FROM resume_variants WHERE id = ?", [variant_id], one=True)
    if existing is None:
        return None
    if approved is None:
        approved_value = int(existing["approved"])
    else:
        approved_value = 1 if str(approved).lower() in {"1", "true", "yes", "approved"} else 0
    get_db().execute(
        "UPDATE resume_variants SET approved = ?, review_notes = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [approved_value, review_notes, variant_id],
    )
    get_db().commit()
    return resume_variant_to_dict(query_db("SELECT * FROM resume_variants WHERE id = ?", [variant_id], one=True))


def normalize_job_payload(payload: dict[str, Any]) -> dict[str, Any]:
    today = date.today().isoformat()
    supplied_description = text(payload.get("job_description")) or text(payload.get("paste_description")) or text(payload.get("description"))
    payload_for_extraction = {**payload, "job_description": supplied_description}
    extracted = extract_job_details(
        supplied_description,
        text(payload.get("source")),
        existing=payload_for_extraction,
    )
    clean = {column: text(payload_for_extraction.get(column, extracted.get(column, ""))) for column in JOB_COLUMNS}
    clean["canonical_job_id"] = clamp_int(payload.get("canonical_job_id"), 0, 10**12)
    clean["canonical_reconciliation_id"] = text(payload.get("canonical_reconciliation_id"))
    source_links = payload.get("source_links_json", payload.get("source_links", []))
    if not isinstance(source_links, list):
        source_links = parse_json_values(source_links)
    links = [text(item.get("url")) if isinstance(item, dict) else text(item) for item in source_links]
    links.extend([text(payload.get("url")), text(payload.get("application_url"))])
    clean["source_links_json"] = dumps_json(sorted({link for link in links if link.startswith("http")}, key=str.casefold))
    clean["candidate_profile_id"] = str(clamp_int(payload.get("candidate_profile_id"), 0, 10**9))
    alternatives_value = payload.get("workplace_alternatives", payload.get("workplace_alternatives_json", extracted.get("workplace_alternatives_json", "[]")))
    alternatives = parse_json_array(alternatives_value) if not isinstance(alternatives_value, list) else [item for item in alternatives_value if isinstance(item, dict)]
    if not alternatives:
        alternatives = extract_workplace_alternatives(payload_for_extraction, supplied_description)
    credentials_value = payload.get("credentials", payload.get("credentials_json", extracted.get("credentials_json", "[]")))
    credentials = parse_json_array(credentials_value) if not isinstance(credentials_value, list) else [item for item in credentials_value if isinstance(item, dict)]
    if not credentials:
        credentials = extract_explicit_credentials(supplied_description)
    benefits_value = payload.get("benefits", payload.get("benefits_json", extracted.get("benefits_json", "[]")))
    benefits = parse_json_array(benefits_value) if not isinstance(benefits_value, list) else [item for item in benefits_value if isinstance(item, dict)]
    if not benefits:
        benefits = extract_explicit_benefits(supplied_description)
    clean["workplace_alternatives_json"] = dumps_json(alternatives)
    clean["credentials_json"] = dumps_json(credentials)
    clean["benefits_json"] = dumps_json(benefits)
    if len(alternatives) > 1:
        # Multiple advertised possibilities are not an assigned workplace.
        clean["workplace_address"] = ""
        clean["workplace_postal_code"] = ""
        clean["workplace_evidence"] = ""
        clean["workplace_evidence_source"] = ""
        clean["workplace_precision"] = "multiple alternatives"
        clean["workplace_confidence"] = "95"
    clean["date_added"] = text(payload.get("date_added")) or today
    clean["status"] = clean["status"] if clean["status"] in STATUSES else "Saved"
    if text(payload.get("discovery_first_seen_at")) and not text(payload.get("status")):
        clean["status"] = "Discovered"
    quality_flags = []
    if text(clean.get("provider_company")) and normalize_space(text(clean.get("provider_company"))).lower() != normalize_space(text(clean.get("company"))).lower():
        quality_flags.append("provider/company mismatch")
    if text(clean.get("provider_location")) and normalize_space(text(clean.get("provider_location"))).lower() != normalize_space(text(clean.get("location"))).lower():
        quality_flags.append("provider/location mismatch")
    if text(clean.get("provider_title")) and normalize_space(text(clean.get("provider_title"))).lower() != normalize_space(text(clean.get("title"))).lower():
        quality_flags.append("provider/title mismatch")
    clean["data_quality_flags"] = dumps_json(quality_flags)
    clean["fit_score"] = clamp_int(payload.get("fit_score"), 0, 100)
    salary = determine_salary({**payload, **extracted, **clean})
    for field in ["salary_min", "salary_max", "salary_midpoint", "salary_advertised_min", "salary_advertised_max", "salary_advertised_midpoint", "salary_annual_min", "salary_annual_max", "salary_annual_midpoint", "salary_interval", "salary_currency", "salary_source", "salary_confidence", "salary_evidence_text", "salary_ambiguity"]:
        clean[field] = salary[field]
    clean["salary"] = salary["salary_text"]
    clean["salary_original_text"] = text(payload.get("salary_original_text") or payload.get("salary") or salary["salary_text"])
    clean["salary_listed"] = 0 if clean["salary_source"] in {"estimated", "missing"} else 1

    scoring = score_job(
        {
            **extracted,
            **clean,
            "title": clean["title"],
            "location": clean["location"],
            "salary": clean["salary"],
            "job_description": clean["job_description"],
        },
        load_profile(),
    )
    for key, value in scoring.items():
        if key.endswith("_score") or key == "fit_score":
            clean[key] = value
    clean["score_breakdown"] = dumps_json(scoring["breakdown"], sort_keys=True)
    return clean


def _qualification_profile_key(profile: dict[str, Any] | None) -> str:
    if not profile:
        return "active-profile"
    relevant = {
        key: profile.get(key)
        for key in (
            "id", "_candidate_profile_id", "updated_at", "resume_text", "work_experience",
            "projects", "education", "key_skills", "target_seniority_levels", "maximum_required_years",
            "willing_to_apply_to_stretch_roles", "management_roles_allowed",
        )
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _qualification_job_key(job: dict[str, Any], profile: dict[str, Any] | None) -> str:
    relevant = {
        "version": QUALIFICATION_CACHE_VERSION,
        "profile": _qualification_profile_key(profile),
        "job": {key: job.get(key) for key in (
            "id", "updated_at", "title", "job_description", "required_skills", "preferred_skills",
            "responsibilities", "required_experience", "preferred_experience", "remote_eligibility",
            "posting_availability", "application_effort_score", "location", "remote_type", "role_type",
        )},
    }
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _cached_resume_evidence(profile: dict[str, Any]) -> list[dict[str, Any]]:
    key = _qualification_profile_key(profile)
    evidence = _RESUME_EVIDENCE_CACHE.get(key)
    if evidence is None:
        evidence = extract_resume_evidence(profile)
        for item in evidence:
            lowered = text(item.get("text")).lower()
            item["_token_sequence"] = re.findall(r"[a-z0-9+#.]+", lowered)
            item["_tokens"] = set(item["_token_sequence"])
        if len(_RESUME_EVIDENCE_CACHE) >= QUALIFICATION_CACHE_LIMIT:
            _RESUME_EVIDENCE_CACHE.pop(next(iter(_RESUME_EVIDENCE_CACHE)))
        _RESUME_EVIDENCE_CACHE[key] = evidence
    return evidence


def _cached_qualification_terms(job: dict[str, Any]) -> list[dict[str, Any]]:
    raw = {key: job.get(key) for key in ("title", "required_skills", "preferred_skills", "responsibilities", "job_description")}
    key = hashlib.sha256(json.dumps(raw, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    terms = _QUALIFICATION_TERMS_CACHE.get(key)
    if terms is None:
        terms = _qualification_terms(job)
        if len(_QUALIFICATION_TERMS_CACHE) >= QUALIFICATION_CACHE_LIMIT:
            _QUALIFICATION_TERMS_CACHE.pop(next(iter(_QUALIFICATION_TERMS_CACHE)))
        _QUALIFICATION_TERMS_CACHE[key] = terms
    return terms


def _cached_qualification_fit(job: dict[str, Any], profile: dict[str, Any] | None) -> dict[str, Any]:
    key = _qualification_job_key(job, profile)
    cached = _QUALIFICATION_CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached)
    result = build_qualification_fit(job, profile)
    if len(_QUALIFICATION_CACHE) >= QUALIFICATION_CACHE_LIMIT:
        _QUALIFICATION_CACHE.pop(next(iter(_QUALIFICATION_CACHE)))
    _QUALIFICATION_CACHE[key] = copy.deepcopy(result)
    return result


def _preparation_statuses(job_ids: list[int]) -> dict[int, str]:
    if not job_ids:
        return {}
    placeholders = ",".join("?" for _ in job_ids)
    rows = query_db(
        f"SELECT job_id, status FROM application_preparation_queue WHERE job_id IN ({placeholders}) ORDER BY updated_at DESC, id DESC",
        job_ids,
    )
    statuses: dict[int, str] = {}
    for row in rows:
        job_id = int(row["job_id"])
        statuses.setdefault(job_id, text(row["status"]))
    return statuses


def job_to_dict(
    row: sqlite3.Row | None,
    evidence_profile: dict[str, Any] | None = None,
    *,
    include_qualification: bool = True,
    include_legacy_details: bool = True,
    preparation_status: str | None = None,
) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    data["record_origin"] = "discovered" if text(data.get("discovery_first_seen_at")) else "manual"
    data["description_completeness"] = classify_job_description_completeness(data.get("job_description"))
    data["work_arrangement"] = discovery_work_arrangement_label(text(data.get("remote_type")))
    legacy_eligibility = text(data.get("remote_eligibility")).lower()
    data["canadian_eligibility"] = {
        "canadian_eligible": "confirmed_eligible",
        "restricted": "confirmed_ineligible",
    }.get(legacy_eligibility, "unknown")
    data["ontario_eligibility"], data["ontario_eligibility_explanation"] = discovery_ontario_eligibility(data)
    data["qualification_fit_seniority"] = parse_json_object(data.get("qualification_fit_seniority"))
    # Legacy databases acquire these columns during migration. Normalize the
    # JSON defaults before any classification helper reads them; otherwise a
    # migrated row's textual '{}' value can be mistaken for a mapping.
    for field in ("experience_requirements", "technical_compatibility"):
        if isinstance(data.get(field), str):
            data[field] = parse_json_object(data.get(field))
    if text(data.get("discovery_location_scope")) and normalize_space(text(data.get("discovery_remote_preference"))).lower() != "remote":
        data["location_search_eligible"] = not outside_requested_location(data, text(data.get("discovery_location_scope")))
    stored_category = text(data.get("discovery_result_category"))
    stored_reason = text(data.get("discovery_result_reason"))
    if not stored_category:
        data["discovery_result_category"], data["discovery_result_reason"] = discovery_result_category(data, text(data.get("discovery_remote_preference")))
    else:
        # Persisted historical reassessment is the current source of truth.
        # Re-running the classifier here can apply obsolete search policy and
        # replace an owner-confirmed ECE/SWE reason during response hydration.
        data["discovery_result_category"] = stored_category
        data["discovery_result_reason"] = stored_reason
    data["recommendation_eligible"] = data["discovery_result_category"] == "actionable"
    data["score_breakdown"] = parse_json_object(data.get("score_breakdown"))
    for field in ("qualification_fit_matched_requirements", "qualification_fit_missing_requirements", "qualification_fit_partial_requirements", "qualification_fit_reasons", "application_priority_reasons", "warnings"):
        data[field] = parse_json_array(data.get(field))
    data["opportunity_score_reasons"] = parse_json_values(data.get("opportunity_score_reasons"))
    data["data_quality_flags"] = parse_json_values(data.get("data_quality_flags"))
    data["workplace_alternatives"] = parse_json_array(data.get("workplace_alternatives_json"))
    data["source_links"] = parse_json_values(data.get("source_links_json"))
    if not data["source_links"]:
        data["source_links"] = sorted({text(data.get("url")), text(data.get("application_url"))} - {""}, key=str.casefold)
    if not data["workplace_alternatives"] and text(data.get("workplace_address")):
        data["workplace_alternatives"] = [{
            "address": text(data.get("workplace_address")),
            "postal_code": text(data.get("workplace_postal_code")),
            "precision": text(data.get("workplace_precision")) or "street address",
            "confidence": clamp_int(data.get("workplace_confidence"), 0, 100),
            "evidence": text(data.get("workplace_evidence")) or text(data.get("workplace_address")),
            "evidence_source": text(data.get("workplace_evidence_source")) or "legacy single workplace",
            "assignment_status": "confirmed",
        }]
    data["workplace_assignment_status"] = "alternatives_unassigned" if len(data["workplace_alternatives"]) > 1 else "confirmed" if data["workplace_alternatives"] else "unavailable"
    data["credentials"] = parse_json_array(data.get("credentials_json"))
    data["benefits"] = parse_json_array(data.get("benefits_json"))
    if "profile_updated_at" in data and data.get("profile_updated_at"):
        profile_row = query_db("SELECT updated_at FROM profile WHERE id = 1", one=True)
        current_profile_updated = text(profile_row["updated_at"]) if profile_row else ""
        if current_profile_updated and data["profile_updated_at"] != current_profile_updated:
            if data.get("resume_generation_status") == "generated":
                data["resume_generation_status"] = "Outdated — regenerate using current profile"
            if data.get("cover_letter_generation_status") == "generated":
                data["cover_letter_generation_status"] = "Outdated — regenerate using current profile"
    job_id = clamp_int(data.get("id"), 0, 10**9)
    if job_id:
        if include_legacy_details:
            data["tailoring_changes"] = load_tailoring_changes(job_id)
            data["generation_debug"] = load_generation_debug(job_id)
        if include_qualification:
            data.update(_cached_qualification_fit(data, evidence_profile))
        if text(data.get("discovery_remote_preference")).lower() == "remote" and (text(data.get("remote_search_eligible")).lower() == "false" or text(data.get("ontario_eligibility")).lower() == "confirmed_ineligible"):
            data["application_priority_score"] = 0
            reasons = list(data.get("application_priority_reasons") or [])
            if not any("remote-only" in text(reason).lower() for reason in reasons):
                reasons.append("Excluded from remote-only priority because the posting was confirmed onsite or hybrid during discovery.")
            data["application_priority_reasons"] = reasons
        if preparation_status is None and include_legacy_details:
            preparation = query_db(
                "SELECT status FROM application_preparation_queue WHERE job_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
                [job_id],
                one=True,
            )
            preparation_status = text(preparation["status"]) if preparation else ""
        data["preparation_status"] = preparation_status or ""
    return data


def classify_job_description_completeness(value: Any) -> str:
    """Label stored description availability without inventing provider content."""
    description = normalize_space(text(value))
    if not description:
        return "missing"
    if len(description) < 800:
        return "partial"
    return "complete"


QUALIFICATION_ALIASES = {
    "git": {"git", "version control"},
    "version control": {"git", "version control"},
    "nodejs": {"nodejs", "node.js"},
    "node.js": {"nodejs", "node.js"},
    "java script": {"java script", "javascript"},
    "javascript": {"java script", "javascript"},
    "back-end": {"back-end", "backend"},
    "front-end": {"front-end", "frontend"},
    "restful apis": {"restful apis", "rest apis", "rest api"},
    "rest apis": {"restful apis", "rest apis", "rest api"},
    "rest api": {"restful apis", "rest apis", "rest api"},
    "postgres": {"postgres", "postgresql"},
    "postgresql": {"postgres", "postgresql"},
    "tests": {"test", "tests", "testing"},
    "testing": {"test", "tests", "testing"},
}

QUALIFICATION_TECHNICAL_TERMS = [
    *(term for term in TECHNICAL_TERMS if term not in {"engineering", "version control"}),
    "c++", "c#", "go", "golang", "django", "graphql", "grpc", "websocket", "nestjs",
    "docker", "kubernetes", "linux", "systems", "systems programming", "system design",
    "architecture", "programming", "scripting", "observability", "troubleshooting",
    "networking", "integrations", "frameworks", "web applications", "databases",
    "data processing", "rbac", "cloud infrastructure", "multithreaded", "full-stack", "full stack",
    "full-stack development", "full-stack software development", "full-stack engineering", "software development",
    "redux", "ai api/model experience", "agentic coding tools", "agile project management tools",
]

QUALIFICATION_EVIDENCE_ALIASES = {
    "ai api/model experience": ("ai apis/models", "ai apis", "ai models"),
    "agentic coding tools": ("ai coding agents", "agentic coding tool", "claude code", "cursor"),
    "agile project management tools": ("agile project management tools",),
}


def _qualification_key(value: Any) -> str:
    clean = normalize_space(text(value)).lower().strip(".,:;()[]")
    return next((key for key, values in QUALIFICATION_ALIASES.items() if clean in values), clean)


def _qualification_phrase_present(content: str, phrase: str) -> bool:
    pattern = r"(?<![a-z0-9])" + r"\s+".join(re.escape(part) for part in phrase.lower().split()) + r"(?![a-z0-9])"
    return bool(re.search(pattern, content.lower()))


def _description_requirement_importance(description: str, term: str) -> str:
    """Classify a term using its nearest explicit qualifications section."""
    classified, evidence = requirement_phrase_evidence(description, QUALIFICATION_EVIDENCE_ALIASES.get(term, (term,)))
    if evidence:
        return classified
    lowered = description.lower()
    index = lowered.find(term.lower())
    if index < 0:
        return "unclassified"
    headings = list(re.finditer(
        r"(?im)^\s*[*_`#=~\\ -]*(?P<heading>(?:minimum|basic|required)\s+qualifications?|requirements?|preferred\s+qualifications?|preferred|nice\s+to\s+have|bonus|assets?|what\s+you\s+bring|what\s+we(?:'re|\s+are|’re)\s+looking\s+for|who\s+you\s+are|your\s+background|core\s+skills(?:\s+and\s+experience)?|education\s+and\s+experience)[*_`#=~\\ -]*\s*:?[ \t]*$",
        description[:index],
    ))
    if headings:
        heading = headings[-1].group("heading").lower()
        return "preferred" if any(value in heading for value in ("preferred", "nice", "bonus", "asset")) else "required"
    context = lowered[max(0, index - 260):index + len(term)]
    if re.search(r"\b(required|requirements|must have|minimum qualifications|qualifications|what you bring|what we're looking for|what we are looking for|what you’re looking for|who you are|your background|core skills)\b", context):
        return "required"
    if re.search(r"\b(preferred|nice to have|bonus|asset)\b", context):
        return "preferred"
    return "unclassified"


def _qualification_terms(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Build a bounded, explainable inventory from structured fields and JD text."""
    description = text(job.get("job_description"))
    content = " ".join(text(job.get(field)) for field in ("title", "required_skills", "preferred_skills", "responsibilities", "job_description"))
    terms: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(value: str, importance: str, category: str, source: str, source_evidence: str = "") -> None:
        value = normalize_space(value).strip(" -*•")
        if len(value) < 3 or len(value) > 120:
            return
        key = _qualification_key(value)
        if key in seen:
            return
        seen.add(key)
        terms.append({
            "requirement": value, "normalized": key, "importance": importance,
            "category": category, "source": source, "source_evidence": source_evidence,
        })

    has_required_section = bool(re.search(r"(?:^|\n)\s*(?:required(?: qualifications?)?|requirements?|minimum qualifications?|must have|what you bring|what we're looking for|what we are looking for|what you’re looking for|who you are|your background|core skills(?: and experience)?|education and experience)\s*(?::|$)", description, re.I | re.M))
    for field, importance, category in (("required_skills", "required" if (not description or has_required_section) else "unclassified", "technical"), ("preferred_skills", "preferred", "technical"), ("responsibilities", "unclassified", "experience")):
        for part in re.split(r"[,;\n]+|(?<=[.!?])\s+", text(job.get(field))):
            classified, evidence = requirement_phrase_evidence(description, QUALIFICATION_EVIDENCE_ALIASES.get(_qualification_key(part), (part,)))
            resolved_importance = classified if evidence and field == "required_skills" else importance
            add(part, resolved_importance, category, field, evidence)

    for term in sorted(QUALIFICATION_TECHNICAL_TERMS, key=len, reverse=True):
        importance, evidence = requirement_phrase_evidence(description, QUALIFICATION_EVIDENCE_ALIASES.get(term, (term,)))
        if evidence:
            add(term, importance, "technical", "job description", evidence)

    for match in re.finditer(r"\b\d+\+?\s*(?:to\s*\d+\+?\s*)?(?:years?|yrs?)\b[^.\n]{0,80}", content, re.I):
        add(match.group(0), "required", "experience", "experience requirement", normalize_space(match.group(0)))
    return terms


def _evidence_match(requirement: str, evidence: dict[str, Any]) -> tuple[str, str, int]:
    cache_key = hashlib.sha256((requirement + "\0" + text(evidence.get("evidence_type")) + "\0" + text(evidence.get("text"))).encode("utf-8")).hexdigest()
    cached = _EVIDENCE_MATCH_CACHE.get(cache_key)
    if cached is not None:
        return cached
    req = requirement.lower()
    candidate = text(evidence.get("text")).lower()
    aliases = QUALIFICATION_ALIASES.get(_qualification_key(requirement), {req})
    candidate_sequence = evidence.get("_token_sequence") or re.findall(r"[a-z0-9+#.]+", candidate)
    candidate_tokens = evidence.get("_tokens") or set(candidate_sequence)
    alias_sequences = [re.findall(r"[a-z0-9+#.]+", alias.lower()) for alias in aliases]
    exact = any(
        sequence and any(
            candidate_sequence[index:index + len(sequence)] == sequence
            for index in range(max(0, len(candidate_sequence) - len(sequence) + 1))
        )
        for sequence in alias_sequences
    )
    req_tokens = set(re.findall(r"[a-z0-9+#.]+", req))
    stem_overlap = 0
    for token in req_tokens:
        forms = {token}
        if token.endswith("ing"):
            forms.add(token[:-3])
        if token.endswith("s"):
            forms.add(token[:-1])
        if candidate_tokens & forms:
            stem_overlap += 1
    related = ("api" in req or "service" in req) and bool(candidate_tokens & {"rest", "flask", "backend"})
    if exact:
        result = ("matched", "exact or accepted equivalent wording", 88 if evidence.get("evidence_type") == "professional experience" else 68)
        if len(_EVIDENCE_MATCH_CACHE) >= QUALIFICATION_CACHE_LIMIT * 8:
            _EVIDENCE_MATCH_CACHE.pop(next(iter(_EVIDENCE_MATCH_CACHE)))
        _EVIDENCE_MATCH_CACHE[cache_key] = result
        return result
    if related or (len(req_tokens) >= 2 and stem_overlap / len(req_tokens) >= 0.6):
        result = ("partial", "related résumé evidence is present, but the requirement is not stated in full", 58)
        if len(_EVIDENCE_MATCH_CACHE) >= QUALIFICATION_CACHE_LIMIT * 8:
            _EVIDENCE_MATCH_CACHE.pop(next(iter(_EVIDENCE_MATCH_CACHE)))
        _EVIDENCE_MATCH_CACHE[cache_key] = result
        return result
    result = ("missing", "no sufficiently related evidence was found in the selected résumé", 0)
    if len(_EVIDENCE_MATCH_CACHE) >= QUALIFICATION_CACHE_LIMIT * 8:
        _EVIDENCE_MATCH_CACHE.pop(next(iter(_EVIDENCE_MATCH_CACHE)))
    _EVIDENCE_MATCH_CACHE[cache_key] = result
    return result


def _technical_compatibility(assessed: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    """Present conservative résumé-assisted technical evidence states.

    A missing résumé match is intentionally Unverified.  It becomes No
    experience only after an explicit negative skill confirmation has been
    recorded for the selected candidate profile.
    """
    confirmations: dict[str, str] = {}
    profile_id = profile.get("_candidate_profile_id") or profile.get("id")
    if profile_id and has_app_context():
        try:
            rows = query_db(
                "SELECT normalized_keyword, status FROM keyword_memory WHERE candidate_profile_id = ? AND confirmation_source = 'skill_confirmation'",
                [int(profile_id)],
            )
            confirmations = {normalize_keyword(text(row["normalized_keyword"])): text(row["status"]) for row in rows}
        except Exception:
            confirmations = {}
    items = []
    for item in assessed:
        if item.get("category") != "technical":
            continue
        normalized = normalize_keyword(text(item.get("normalized") or item.get("requirement")))
        confirmation = confirmations.get(normalized) or confirmations.get(normalize_keyword(text(item.get("requirement"))))
        if confirmation == "no":
            state = "No experience"
        elif item.get("status") == "matched":
            state = "Demonstrated"
        elif item.get("status") == "partial":
            state = "Familiar" if confirmation == "yes" else "Unverified"
        elif confirmation == "yes":
            state = "Familiar"
        else:
            state = "Unverified"
        items.append({
            "requirement": item.get("requirement", ""),
            "importance": item.get("importance", "unclassified"),
            "state": state,
            "evidence": item.get("evidence_text", ""),
            "evidence_source": item.get("evidence_source", ""),
        })
    required = [item for item in items if item["importance"] == "required"]
    confirmed_gaps = [item["requirement"] for item in required if item["state"] == "No experience"]
    unverified = [item["requirement"] for item in required if item["state"] == "Unverified"]
    if confirmed_gaps:
        decision = "Significant gaps"
    elif not required or unverified:
        decision = "Possible / stretch — evidence incomplete"
    else:
        decision = "Strong technical match" if all(item["state"] == "Demonstrated" for item in required) else "Possible / stretch"
    return {
        "decision": decision,
        "items": items,
        "required_demonstrated": [item["requirement"] for item in required if item["state"] == "Demonstrated"],
        "required_unverified": unverified,
        "required_no_experience": confirmed_gaps,
        "explanation": "Missing résumé evidence is Unverified; only an explicit skill confirmation marks No experience.",
    }


def _application_priority(
    job: dict[str, Any],
    qualification_score: int | None,
    profile: dict[str, Any] | None = None,
    seniority: dict[str, Any] | None = None,
) -> tuple[int, list[str]]:
    if qualification_score is None:
        return 0, ["Qualification cannot be ranked until the posting has a usable description."]
    blocking = []
    if text(job.get("remote_eligibility")).lower() in {"restricted", "confirmed_ineligible"}:
        blocking.append("Canadian eligibility is confirmed incompatible.")
    if text(job.get("posting_availability")).lower() == "confirmed_closed":
        blocking.append("The posting is confirmed closed.")
    if blocking:
        return 0, blocking
    recency = discovery_recency_score(job)
    effort = clamp_int(job.get("application_effort_score") or 70, 0, 100)
    profile = {} if as_bool(job.get("discovery_profile_independent")) else (profile if profile is not None else load_profile())
    preferred_roles = [part.strip().lower() for part in re.split(r"[,;\n]+", text(profile.get("preferred_roles"))) if part.strip()]
    title = text(job.get("title")).lower()
    role_preference = 100 if preferred_roles and any(role in title or title in role for role in preferred_roles) else 60 if preferred_roles else 70
    preferred_locations = text(profile.get("preferred_locations")).lower()
    location = text(job.get("location")).lower()
    location_preference = 100 if preferred_locations and any(part.strip() in location for part in re.split(r"[,;\n]+", preferred_locations) if part.strip()) else 70
    preference = round((role_preference + location_preference) / 2)
    seniority = seniority or {}
    seniority_score = clamp_int(seniority.get("score"), 0, 100)
    priority = round(qualification_score * 0.50 + seniority_score * 0.25 + recency * 0.10 + effort * 0.05 + preference * 0.10)
    reasons = ["Qualification Match and evidence-backed seniority fit are weighted first; recency, effort, and stated role/location preferences are secondary."]
    role_type = text(job.get("role_type")).lower()
    if role_type and role_type not in ACTIONABLE_DISCOVERY_ROLE_FAMILIES and text(job.get("discovery_search_mode")).lower() not in {"explore", "title"}:
        priority = min(priority, 49)
        reasons.append("The stored role family is outside the selected software-developer target family, so it requires review before applying.")
    if seniority.get("stretch_role"):
        reasons.append(text(seniority.get("explanation")) or "The posting expects experience or seniority above the selected target.")
    if text(job.get("remote_eligibility")).lower() in {"", "unknown"}:
        priority = min(priority, 59)
        reasons.append("Canadian eligibility is unverified, so this is not treated as a confirmed eligible recommendation.")
    if text(job.get("posting_availability")).lower() in {"", "unverified"}:
        priority = min(priority, 69)
        reasons.append("Posting availability is unverified.")
    return clamp_int(priority, 0, 100), reasons


def build_qualification_fit(job: dict[str, Any], evidence_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Calculate transparent Qualification Match without changing Job Priority."""
    if as_bool(job.get("discovery_profile_independent")):
        return build_job_opportunity_fit(job)
    try:
        profile = {} if as_bool(job.get("discovery_profile_independent")) else (evidence_profile if evidence_profile is not None else load_profile())
        inventory = _cached_qualification_terms(job)
        evidence = _cached_resume_evidence(profile)
        analysis = analyze_job_seniority(job)
        seniority = score_seniority_fit(profile, analysis)
    except Exception:
        return {"qualification_match_status": "error", "qualification_fit_score": 0, "qualification_fit_label": "Review required", "qualification_fit_reasons": ["Qualification fit could not be assessed."]}

    if not normalize_space(text(job.get("job_description"))) and not any(text(job.get(field)) for field in ("required_skills", "preferred_skills", "responsibilities")):
        return {"qualification_match_status": "unavailable", "qualification_fit_score": 0, "qualification_fit_label": "Qualification unavailable", "qualification_fit_reasons": ["The posting does not contain enough description or structured requirements to assess qualification."]}

    assessed: list[dict[str, Any]] = []
    for item in inventory:
        best = {"status": "missing", "reason": "no sufficiently related evidence was found in the selected résumé", "confidence": 0, "evidence": None}
        for candidate in evidence:
            status, reason, confidence = _evidence_match(item["requirement"], candidate)
            if confidence > best["confidence"]:
                best = {"status": status, "reason": reason, "confidence": confidence, "evidence": candidate}
        assessed.append({
            **item,
            **{key: value for key, value in best.items() if key != "evidence"},
            "evidence_text": text((best.get("evidence") or {}).get("text")),
            "evidence_source": text((best.get("evidence") or {}).get("source_section")),
            "evidence_type": text((best.get("evidence") or {}).get("evidence_type")),
        })

    required = [item for item in assessed if item["importance"] == "required"]
    technical = [item for item in assessed if item["category"] == "technical"]
    experience = [item for item in assessed if item["category"] == "experience"]

    def coverage(items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        return round(sum(1 if item["status"] == "matched" else 0.5 if item["status"] == "partial" else 0 for item in items) / len(items) * 100)

    mandatory_score = coverage(required) if required else None
    technical_score = coverage(technical) if technical else None
    experience_score = coverage(experience) if experience else None
    available_components = [(mandatory_score, 40), (technical_score, 25), (experience_score, 20), (seniority.get("score", 0), 15)]
    available_components = [(value, weight) for value, weight in available_components if value is not None]
    score = round(sum(value * weight for value, weight in available_components) / sum(weight for _, weight in available_components)) if available_components else 0
    role_type = text(job.get("role_type")).lower()
    search_mode = text(job.get("discovery_search_mode")).lower()
    non_target_role = bool(role_type and role_type not in ACTIONABLE_DISCOVERY_ROLE_FAMILIES and search_mode not in {"explore", "title"})
    if non_target_role:
        score = min(score, 49)
    insufficient_mandatory_evidence = mandatory_score is None
    if insufficient_mandatory_evidence:
        # A high keyword/seniority average is not evidence of qualification when
        # the posting never supplied a clearly mandatory requirement set.
        score = min(score, 59)
    required_experience = analysis.get("required_experience") or {}
    try:
        profile_max_years = float(text(profile.get("maximum_required_years"))) if text(profile.get("maximum_required_years")) else None
    except (TypeError, ValueError):
        profile_max_years = None
    stretch = bool(seniority.get("stretch_role")) or bool(required_experience.get("minimum") and seniority.get("score", 0) < 70)
    if required_experience.get("maximum") and profile_max_years is not None and float(required_experience["maximum"]) > profile_max_years:
        stretch = True
    matched = [item for item in assessed if item["status"] == "matched"]
    partial = [item for item in assessed if item["status"] == "partial"]
    missing = [item for item in assessed if item["status"] == "missing"]
    technical_compatibility = _technical_compatibility(assessed, profile)
    reasons = [
        f"Mandatory qualifications: {mandatory_score}% evidence coverage." if mandatory_score is not None else "Mandatory qualifications: unavailable; no clearly classified mandatory requirements were extracted.",
        f"Technical skills and tools: {technical_score}% evidence coverage." if technical_score is not None else "Technical skills and tools: unavailable from the stored posting.",
        f"Professional and project experience: {experience_score}% evidence coverage." if experience_score is not None else "Professional and project experience: unavailable from the stored posting.",
        f"Seniority assessment: {seniority.get('score', 0)}%.",
    ]
    if insufficient_mandatory_evidence:
        reasons.append("Qualification confidence is limited because the stored posting has no clearly classified mandatory requirements.")
    if missing:
        reasons.append("Not demonstrated in the selected résumé: " + ", ".join(item["requirement"] for item in missing[:6]) + ".")
    if stretch:
        reasons.append("Stretch opportunity: the posting expects experience or seniority not fully established by the selected résumé.")
    if non_target_role:
        reasons.append("The advertised role family is outside the selected software-developer targets and requires review before applying.")
    priority, priority_reasons = _application_priority(job, score, profile, seniority)
    if technical_compatibility["required_no_experience"]:
        priority = min(priority, 39)
        priority_reasons.append(
            "Confirmed missing core technology: " + ", ".join(technical_compatibility["required_no_experience"][:5]) + "."
        )
    label = "Review required — non-target role family" if non_target_role else "Insufficient requirement evidence" if insufficient_mandatory_evidence else "Stretch opportunity" if stretch or score < 60 else "Strong qualification match" if score >= 75 else "Review qualification fit"
    resume_text_available = bool(profile.get("_resume_text") or profile.get("resume_text") or profile.get("_resume_sections"))
    candidate_years = explicit_professional_years(profile)
    resume_evidence_status = (
        "resume_loaded_years_verified" if candidate_years is not None else
        "resume_loaded_years_unquantified" if resume_text_available or evidence else
        "resume_unavailable"
    )
    return {
        "qualification_match_status": "assessed" if mandatory_score is not None else "partial_evidence",
        "qualification_fit_score": clamp_int(score, 0, 100),
        "qualification_match_score": clamp_int(score, 0, 100),
        "qualification_fit_label": label,
        "qualification_evidence_confidence": "low" if insufficient_mandatory_evidence else "standard",
        "qualification_fit_reasons": reasons,
        "qualification_fit_matched_requirements": [item["requirement"] for item in matched],
        "qualification_fit_missing_requirements": [item["requirement"] for item in missing],
        "qualification_fit_partial_requirements": [item["requirement"] for item in partial],
        "qualification_requirements": assessed,
        "technical_compatibility": technical_compatibility,
        "experience_requirements": {
            "required": analysis.get("required_experience"),
            "preferred": analysis.get("preferred_experience"),
            "ambiguous": analysis.get("ambiguous_experience", []),
            "candidate_professional_years": candidate_years,
            "candidate_years_status": "verified from explicit résumé evidence" if candidate_years is not None else "résumé loaded; professional years are not explicitly quantified" if resume_evidence_status == "resume_loaded_years_unquantified" else "selected résumé evidence is unavailable",
            "fit_status": (
                "unverified" if explicit_professional_years(profile) is None and (required_experience or analysis.get("detected_level") != "unknown") else
                "stretch" if stretch else
                "aligned" if explicit_professional_years(profile) is not None and (required_experience or analysis.get("detected_level") != "unknown") else
                "unknown"
            ),
            "source_evidence": analysis.get("required_experience", {}).get("source_evidence", "") if analysis.get("required_experience") else analysis.get("preferred_experience", {}).get("source_evidence", "") if analysis.get("preferred_experience") else "",
        },
        "qualification_components": {"mandatory": mandatory_score, "technical": technical_score, "experience": experience_score, "seniority": seniority.get("score", 0)},
        "qualification_evidence_profile_id": profile.get("id") or profile.get("_candidate_profile_id") or "",
        "qualification_evidence_profile_name": "No résumé selected — title search" if as_bool(job.get("discovery_profile_independent")) else profile.get("_candidate_profile_name") or "Active Profile",
        "qualification_evidence_source": "No résumé selected; qualification is optional for occupation title search" if as_bool(job.get("discovery_profile_independent")) else "selected candidate profile résumé DOCX, structured experience, projects, education, and skills" if profile.get("_candidate_profile_id") else "active Profile résumé text and structured evidence",
        "resume_evidence_status": resume_evidence_status,
        "qualification_fit_seniority": seniority,
        "application_priority_score": priority,
        "application_priority_reasons": priority_reasons,
    }


def build_job_opportunity_fit(job: dict[str, Any]) -> dict[str, Any]:
    """Rank title searches from posting evidence without résumé/profile evidence."""
    title_score = clamp_int(job.get("title_match_score"), 0, 100)
    title_type = text(job.get("occupation_match_type")).lower()
    title_component = title_score if title_score else {"exact": 100, "related": 72}.get(title_type, 35)
    salary = normalize_salary_snapshot(job)
    salary_component, salary_reason = opportunity_salary_component(job, salary)
    distance = clamp_int(job.get("distance_km"), 0, 9999)
    distance_known = distance < 9999 and (text(job.get("distance_type")).lower() in {"straight_line", "approximate", ""})
    distance_component = max(20, 100 - min(distance * 2, 80)) if distance_known else 60
    arrangement = text(job.get("work_arrangement") or job.get("remote_type")).lower()
    arrangement_component = 90 if arrangement in {"remote", "hybrid"} else 72 if arrangement in {"onsite", "on-site"} else 60
    eligibility = text(job.get("remote_eligibility")).lower()
    eligibility_component = 95 if eligibility in {"canadian_eligible", "eligible"} else 45 if eligibility in {"restricted", "confirmed_ineligible"} else 60
    benefits_component, benefits_reason = opportunity_benefits_component(job)
    freshness_component, freshness_reason = opportunity_freshness_component(job)
    score = round(
        title_component * 0.55
        + salary_component * 0.18
        + distance_component * 0.08
        + arrangement_component * 0.07
        + eligibility_component * 0.07
        + benefits_component * 0.03
        + freshness_component * 0.02
    )
    unpaid = explicit_unpaid_evidence(job)
    if unpaid:
        score = min(score, 20)
    reasons = [
        f"Title relevance: {title_component}/100 ({title_type or 'unclassified'} match; strongest factor).",
        salary_reason,
        f"Distance: {distance_component}/100 ({distance} km straight-line)." if distance_known else "Distance: unavailable; neutral score used.",
        f"Work arrangement: {arrangement or 'unspecified'}.",
        f"Eligibility evidence: {eligibility or 'unknown'}.",
        benefits_reason,
        freshness_reason,
    ]
    if unpaid:
        reasons.append("The posting explicitly describes the role as unpaid or volunteer; recommendation score capped.")
    if title_type not in {"exact", "related"}:
        score = min(score, 49)
    if eligibility in {"restricted", "confirmed_ineligible"}:
        score = 0
    return {
        "qualification_match_status": "not_applicable",
        "qualification_fit_score": 0,
        "qualification_match_score": 0,
        "qualification_fit_label": "Not assessed — title search",
        "qualification_evidence_confidence": "not_applicable",
        "qualification_fit_reasons": ["Résumé qualification is optional and was not used.", *reasons],
        "qualification_fit_missing_requirements": [],
        "qualification_fit_matched_requirements": [],
        "qualification_fit_partial_requirements": [],
        "qualification_requirements": [],
        "experience_requirements": {
            "required": analyze_job_seniority(job).get("required_experience"),
            "preferred": analyze_job_seniority(job).get("preferred_experience"),
            "ambiguous": analyze_job_seniority(job).get("ambiguous_experience", []),
            "candidate_years_status": "not applicable — no résumé selected",
            "fit_status": "not assessed",
        },
        "qualification_components": {},
        "qualification_evidence_profile_id": "",
        "qualification_evidence_profile_name": "No résumé selected — title search",
        "qualification_evidence_source": "No résumé selected; job opportunity evidence only",
        "qualification_fit_seniority": analyze_job_seniority(job),
        "application_priority_score": score,
        "application_priority_reasons": reasons,
        "opportunity_score": score,
        "opportunity_score_reasons": reasons,
    }


def opportunity_salary_component(job: dict[str, Any], salary: dict[str, Any]) -> tuple[int, str]:
    if explicit_unpaid_evidence(job):
        return 10, "Advertised compensation: explicitly unpaid; lowest component used."
    annual_midpoint = float(salary.get("salary_annual_midpoint") or 0)
    source = text(salary.get("salary_source")).lower()
    currency = text(salary.get("salary_currency") or "CAD").upper()
    if annual_midpoint <= 0 or source in {"missing", "estimated"}:
        return 55, "Advertised compensation: unspecified; neutral component used."
    if currency != "CAD":
        return 55, f"Advertised compensation: {currency} {salary.get('salary_interval') or 'unit'}; currency conversion unavailable, neutral component used."
    component = round(max(35, min(90, 35 + ((annual_midpoint - 40_000) / 80_000) * 55)))
    advertised = salary.get("salary_original_text") or salary.get("salary_text") or salary_range_label(
        float(salary.get("salary_advertised_min") or 0), float(salary.get("salary_advertised_max") or 0), text(salary.get("salary_interval")), currency,
    )
    return component, f"Advertised compensation: {advertised}; annual comparison value ${round(annual_midpoint):,}/year ({component}/100)."


def opportunity_benefits_component(job: dict[str, Any]) -> tuple[int, str]:
    structured = job.get("benefits") if isinstance(job.get("benefits"), list) else parse_json_array(job.get("benefits_json"))
    benefits = normalize_space(" ".join(text(item.get("value") or item.get("evidence")) for item in structured if isinstance(item, dict)))
    description = normalize_space(text(job.get("job_description")))
    evidence = benefits or description
    terms = re.findall(r"\b(?:health|dental|vision|medical|rrsp|pension|paid vacation|paid time off|benefits|wellness|insurance)\b", evidence.lower())
    if terms:
        return 78, "Benefits: advertised evidence found (" + ", ".join(sorted(set(terms))[:4]) + ")."
    return 60, "Benefits: not specified; neutral component used rather than treating it as no benefits."


def opportunity_freshness_component(job: dict[str, Any]) -> tuple[int, str]:
    raw = text(job.get("posted_date"))
    if not raw:
        return 60, "Posting freshness: date unavailable; neutral component used."
    try:
        posted = datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        days_old = max(0, (date.today() - posted).days)
    except (TypeError, ValueError):
        return 60, "Posting freshness: date could not be interpreted; neutral component used."
    component = 95 if days_old <= 3 else 82 if days_old <= 7 else 68 if days_old <= 14 else 52 if days_old <= 30 else 40
    return component, f"Posting freshness: {days_old} day(s) old ({component}/100)."


def load_tailoring_changes(job_id: int) -> dict[str, Any]:
    folder = generated_applications_dir() / str(job_id)
    return {
        "resume": load_tailoring_change_log(folder / "resume_change_log.json"),
        "cover_letter": load_tailoring_change_log(folder / "cover_letter_change_log.json"),
    }


def load_tailoring_change_log(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"template_mode": "", "summary": {}, "applied": [], "skipped": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"template_mode": "", "summary": {}, "applied": [], "skipped": []}
    applied = raw.get("applied") if isinstance(raw.get("applied"), list) else []
    skipped = raw.get("skipped") if isinstance(raw.get("skipped"), list) else []
    return {
        "template_mode": text(raw.get("template_mode")),
        "summary": raw.get("summary") if isinstance(raw.get("summary"), dict) else {},
        "applied": [summarize_tailoring_change(item) for item in applied[:5] if isinstance(item, dict)],
        "skipped": [summarize_tailoring_change(item) for item in skipped[:5] if isinstance(item, dict)],
    }


def load_generation_debug(job_id: int) -> dict[str, Any]:
    folder = generated_applications_dir() / str(job_id)
    debug_path = folder / "generation_debug.json"
    metadata_path = folder / "metadata.json"
    raw: dict[str, Any] = {}
    for path in [debug_path, metadata_path]:
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            break
        except (OSError, json.JSONDecodeError):
            continue
    if not raw:
        return {}
    raw["generated_at"] = text(raw.get("generated_at"))
    raw["generation_token"] = text(raw.get("generation_token"))
    raw["job_hash"] = text(raw.get("job_hash"))
    raw["candidate_evidence_hash"] = text(raw.get("candidate_evidence_hash"))
    return raw


def summarize_tailoring_change(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": text(item.get("kind")),
        "original": text(item.get("original")),
        "replacement": text(item.get("replacement")),
        "reason": text(item.get("reason")),
        "matched_job_requirement": text(item.get("matched_job_requirement")),
        "supporting_evidence": text(item.get("supporting_evidence")),
        "confidence": clamp_int(item.get("confidence"), 0, 100),
        "validation_status": text(item.get("validation_status")),
        "skip_reason": text(item.get("skip_reason")),
    }


def text(value: Any) -> str:
    return str(value or "").strip()


def clamp_int(value: Any, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = low
    return max(low, min(high, number))


def clamp_int_default(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return date.min


def parse_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def parse_json_array(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    try:
        parsed = json.loads(value or "[]")
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def parse_json_values(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def tokenize(content: str) -> set[str]:
    return set(re.findall(r"[a-z0-9+#.-]+", content.lower()))


def contains_phrase(content: str, phrase: str) -> bool:
    return phrase.lower() in content.lower()


def keyword_hits(content: str, keywords: list[str]) -> list[str]:
    seen = []
    for keyword in keywords:
        if contains_phrase(content, keyword) and keyword not in seen:
            seen.append(keyword)
    return seen


def extract_job_details(content: str, source: str = "", existing: dict[str, Any] | None = None) -> dict[str, str]:
    existing = existing or {}
    compact = normalize_space(content)
    lines = [line.strip(" -*\t") for line in content.splitlines() if line.strip()]
    title = text(existing.get("title")) or guess_title(lines)
    company = text(existing.get("company")) or guess_company(lines)
    location = text(existing.get("location")) or guess_location(compact)
    salary = text(existing.get("salary")) or guess_salary(compact)
    workplace_alternatives = extract_workplace_alternatives(existing, content)
    remote_type = text(existing.get("remote_type")) or guess_remote_type(compact)
    if not remote_type and workplace_alternatives and re.search(r"\b(?:work\s+locations?|work\s+at|float\s+(?:between|across|among)|centres?|sites?)\b", compact, re.I):
        remote_type = "On-site"
    role_type = text(existing.get("role_type")) or guess_role_type_for_job(title, compact)
    seniority = text(existing.get("seniority_level")) or guess_seniority(f"{title} {compact}")
    extracted_required, extracted_preferred = extract_keyword_requirements(content)
    skills = keyword_hits(compact, REWARD_KEYWORDS)
    required = extract_section(content, ["requirements", "required qualifications", "what you bring"])
    preferred = extract_section(content, ["preferred", "nice to have", "bonus"])
    responsibilities = extract_section(content, ["responsibilities", "what you will do", "about the role"])
    return {
        "company": company,
        "title": title,
        "location": location,
        "remote_type": remote_type,
        "salary": salary,
        "required_skills": extracted_required or (trim(required, 1200) if required else ", ".join(skills)),
        "preferred_skills": extracted_preferred or trim(preferred, 1200),
        "responsibilities": trim(responsibilities, 1600),
        "seniority_level": seniority,
        "application_url": text(existing.get("application_url")) or text(existing.get("url")),
        "source": source or text(existing.get("source")),
        "role_type": role_type,
        "workplace_alternatives_json": dumps_json(workplace_alternatives),
        "credentials_json": dumps_json(extract_explicit_credentials(content)),
        "benefits_json": dumps_json(extract_explicit_benefits(content)),
        "arrangement_evidence": arrangement_evidence(existing, content, remote_type, workplace_alternatives),
    }


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def as_bool(value: Any) -> bool:
    return text(value).lower() in {"1", "true", "yes", "on", "allowed"}


def guess_title(lines: list[str]) -> str:
    for line in lines[:8]:
        if 4 <= len(line) <= 90 and any(word in line.lower() for word in ["developer", "engineer", "analyst", "support", "specialist", "intern"]):
            return line
    return lines[0][:90] if lines else ""


def guess_company(lines: list[str]) -> str:
    for line in lines[:10]:
        match = re.search(r"(?:company|employer)[:\-]\s*(.+)", line, re.I)
        if match:
            return match.group(1)[:80]
    return ""


def guess_location(content: str) -> str:
    for keyword in LOCATION_KEYWORDS:
        if contains_phrase(content, keyword):
            return "Toronto / GTA" if keyword in {"toronto", "gta"} else keyword.title()
    return ""


def guess_salary(content: str) -> str:
    patterns = [
        r"\$ ?\d{2,3}(?:,\d{3})?(?:k|K)?\s*(?:-|to|–)\s*\$? ?\d{2,3}(?:,\d{3})?(?:k|K)?",
        r"\$ ?\d{2,3},\d{3}",
        r"\$ ?\d{2,3}k",
    ]
    for pattern in patterns:
        match = re.search(pattern, content)
        if match:
            return match.group(0)
    return ""


def guess_remote_type(content: str) -> str:
    lowered = content.lower()
    if "hybrid" in lowered:
        return "Hybrid"
    if "remote" in lowered:
        return "Remote"
    if "on-site" in lowered or "onsite" in lowered:
        return "On-site"
    return ""


def guess_role_type(content: str) -> str:
    lowered = content.lower()
    for role_type in ROLE_TYPES:
        if role_type != "other" and role_type in lowered:
            return role_type
    if "full stack" in lowered or "full-stack" in lowered:
        return "full-stack developer"
    if "support" in lowered and "cloud" in lowered:
        return "cloud support"
    return "other"


def guess_role_type_for_job(title: str, description: str) -> str:
    """Prefer the advertised title and avoid body-only role-family leakage."""
    lowered_title = normalize_space(title).lower()
    if re.search(r"\b(?:software|full[- ]?stack|fullstack|backend|front[- ]?end|application|web|java|python|mobile)\s+(?:engineer|developer)\b", lowered_title) or re.search(r"\bfull[- ]?stack\b|\bdeveloper\b", lowered_title):
        return "software developer"
    title_role = guess_role_type(title)
    if title_role != "other":
        return title_role
    # A description can mention software engineering while advertising a
    # different job family. Keep security, quality, and executive roles out of
    # the software-developer bucket unless the title itself says so.
    if re.search(r"\b(?:head|chief|director|manager)\b|\bsecurity\b|\bquality\b", lowered_title):
        return "other"
    return guess_role_type(f"{title} {description}")


def guess_seniority(content: str) -> str:
    lowered = content.lower()
    if any(term in lowered for term in ["intern", "internship"]):
        return "Intern"
    if any(term in lowered for term in ["junior", "new grad", "entry level"]):
        return "Junior/New Grad"
    if "senior" in lowered or re.search(r"\b[5-9]\+ years", lowered):
        return "Senior"
    if "lead" in lowered or "principal" in lowered:
        return "Lead"
    return "Not specified"


def extract_section(content: str, headings: list[str]) -> str:
    lines = [line.rstrip() for line in content.splitlines()]
    capture: list[str] = []
    active = False
    for line in lines:
        lower = line.lower().strip(" :")
        if any(heading in lower for heading in headings):
            active = True
            continue
        if active and len(capture) > 2 and re.match(r"^[A-Z][A-Za-z /&-]{3,40}:?$", line.strip()):
            break
        if active:
            capture.append(line.strip())
        if len(capture) >= 10:
            break
    return "\n".join([line for line in capture if line])


def trim(value: str, limit: int) -> str:
    return normalize_space(value)[:limit]


def score_job(job: dict[str, Any], profile: dict[str, str], semantic_result: dict[str, Any] | None = None) -> dict[str, Any]:
    content = " ".join(
        [
            text(job.get("title")),
            text(job.get("location")),
            text(job.get("remote_type")),
            text(job.get("salary")),
            text(job.get("required_skills")),
            text(job.get("preferred_skills")),
            text(job.get("responsibilities")),
            text(job.get("job_description")),
        ]
    ).lower()
    profile_text = " ".join(text(value) for key, value in profile.items() if not str(key).startswith("_")).lower()
    skill_hits = keyword_hits(content, REWARD_KEYWORDS)
    supported_hits = [hit for hit in skill_hits if contains_phrase(profile_text, hit)]
    penalties = keyword_hits(content, PENALTY_KEYWORDS)
    coding_hits = keyword_hits(content, CODING_RISK_KEYWORDS)
    effort_hits = keyword_hits(content, EFFORT_KEYWORDS)

    semantic_result = semantic_result or analyze_resume_match(job, profile, cache_dir=semantic_cache_dir(), use_semantic=False)
    semantic_scores = semantic_result.get("scores", {})
    legacy_skills_score = 35 + len(supported_hits) * 8 - len(penalties) * 4
    semantic_skills_score = round((semantic_scores.get("required_skills", 0) * 0.7) + (semantic_scores.get("preferred_skills", 0) * 0.3))
    skills_score = clamp_int(max(legacy_skills_score, semantic_skills_score), 0, 100)
    responsibility_score = clamp_int(max(semantic_scores.get("responsibilities", 0), 48 + len(supported_hits) * 5), 0, 100)
    role_hits = keyword_hits(content, ROLE_KEYWORDS)
    preferred_roles = profile.get("preferred_roles", "").lower()
    role_score = clamp_int(semantic_scores.get("role_title", 0) or (45 + len(role_hits) * 7 + sum(8 for role in ROLE_TYPES if role in content and role in preferred_roles)), 0, 100)
    location_score = score_location(content, profile, job)
    remote_score = score_remote(content)
    salary_score = score_salary(job, profile, content)
    seniority_analysis = analyze_job_seniority(job)
    seniority_fit = score_seniority_fit(profile, seniority_analysis)
    seniority_score = seniority_fit["score"]
    coding_risk_score = clamp_int(100 - len(coding_hits) * 22, 0, 100)
    effort_score = clamp_int(92 - len(effort_hits) * 12, 0, 100)
    suspicion_penalty = 12 if suspicious_job(content, text(job.get("company")), text(job.get("salary"))) else 0
    warnings = []
    rejections = []
    if int(job.get("salary_confidence") or 0) < 50:
        warnings.append("Salary is estimated, not employer-provided.")
    if salary_score <= 25:
        rejections.append("Compensation appears below the saved minimum or is unpaid/commission-only.")
    if location_score <= 35:
        rejections.append("Location or remote setup appears outside saved preferences.")
    if remote_score <= 45:
        warnings.append("Remote preference may not match.")

    overall = round(
        skills_score * (SCORING_WEIGHTS["skills"] / 100)
        + responsibility_score * (SCORING_WEIGHTS["responsibilities"] / 100)
        + location_score * (SCORING_WEIGHTS["location"] / 100)
        + salary_score * (SCORING_WEIGHTS["salary"] / 100)
        + seniority_score * (SCORING_WEIGHTS["seniority"] / 100)
        + role_score * (SCORING_WEIGHTS["role"] / 100)
        - suspicion_penalty
    )
    breakdown = {
        "matched_keywords": skill_hits,
        "penalty_keywords": penalties,
        "coding_risk_keywords": coding_hits,
        "application_effort_flags": effort_hits,
        "salary_source": text(job.get("salary_source")) or "missing",
        "salary_confidence": clamp_int(job.get("salary_confidence"), 0, 100),
        "salary_range": {
            "min": clamp_int(job.get("salary_min"), 0, 1_000_000),
            "max": clamp_int(job.get("salary_max"), 0, 1_000_000),
            "currency": text(job.get("salary_currency")) or "CAD",
            "interval": text(job.get("salary_interval")),
        },
        "warnings": warnings,
        "rejection_reasons": rejections,
        "weights": SCORING_WEIGHTS,
        "previous_formula": "salary 30%, location 30%, role 15%, skills 15%, simple seniority 10%, minus suspicious-posting penalty",
        "new_formula": "required/preferred skills 30%, responsibilities/experience 20%, location/work arrangement 15%, salary 10%, target seniority and years 15%, role/title relevance 10%, minus visible risk penalties",
        "semantic_model": semantic_result.get("model", "keyword-fallback"),
        "semantic_model_available": semantic_result.get("model_available", False),
        "semantic_fallback": "Exact keyword and lexical overlap are used when Sentence Transformers is unavailable or not requested.",
        "semantic_scores": semantic_scores,
        "direct_resume_matches": semantic_result.get("direct_matches", [])[:5],
        "transferable_resume_matches": semantic_result.get("transferable_matches", [])[:5],
        "missing_requirements": semantic_result.get("missing_requirements", [])[:8],
        "unsupported_requirements": semantic_result.get("unsupported_requirements", [])[:8],
        "seniority_analysis": seniority_analysis,
        "seniority_fit": seniority_fit,
        "notes": score_notes(skill_hits, penalties, coding_hits, effort_hits, suspicion_penalty, seniority_fit),
    }
    return {
        "skills_match_score": skills_score,
        "role_match_score": role_score,
        "location_score": location_score,
        "remote_score": remote_score,
        "salary_score": salary_score,
        "seniority_score": seniority_score,
        "responsibility_match_score": responsibility_score,
        "coding_risk_score": coding_risk_score,
        "application_effort_score": effort_score,
        "fit_score": clamp_int(overall, 0, 100),
        "breakdown": breakdown,
    }


def score_location(content: str, profile: dict[str, str], job: dict[str, Any] | None = None) -> int:
    prefs = profile.get("preferred_locations", "").lower()
    job = job or {}
    remote_type = text(job.get("remote_type")).lower()
    location = text(job.get("location")).lower()
    if prefs and location and "remote" not in remote_type and not any(part in location for part in preferred_location_terms(prefs)):
        return 35
    if "remote" in content:
        return 96
    if "toronto" in content or "gta" in content:
        return 94
    if "hybrid" in content and any(term in prefs for term in ["toronto", "ontario", "hybrid"]):
        return 88
    if "ontario" in content or "canada" in content:
        return 78
    return 55


def preferred_location_terms(prefs: str) -> list[str]:
    terms = [term.strip() for term in re.split(r"[,/]| or | and ", prefs.lower()) if len(term.strip()) >= 4]
    expanded = []
    for term in terms:
        expanded.extend([part for part in re.split(r"\s+", term) if len(part) >= 4])
    return list(dict.fromkeys([*terms, *expanded]))


def score_remote(content: str) -> int:
    if "remote" in content:
        return 96
    if "hybrid" in content:
        return 88
    if "on-site" in content or "onsite" in content:
        return 55
    return 70


def score_salary(job: dict[str, Any], profile: dict[str, str], content: str) -> int:
    salary = text(job.get("salary"))
    lowered = f"{salary} {content}".lower()
    if "unpaid" in lowered or "commission only" in lowered or "commission-only" in lowered:
        return 5
    maximum = clamp_int(job.get("salary_max"), 0, 1_000_000)
    minimum = clamp_int(job.get("salary_min"), 0, 1_000_000)
    source = text(job.get("salary_source"))
    confidence = clamp_int(job.get("salary_confidence"), 0, 100)
    if not maximum and salary:
        parsed = parse_salary_text(salary)
        maximum = parsed["salary_max"]
        minimum = parsed["salary_min"]
        source = parsed["salary_source"]
        confidence = parsed["salary_confidence"]
    if not maximum:
        return 58
    target_min = desired_min_salary(profile)
    if target_min and maximum < target_min:
        return 18 if source != "estimated" else 34
    score = 70
    if target_min and minimum >= target_min:
        score += 12
    if maximum >= max(70000, target_min or 0):
        score += 8
    if maximum >= max(90000, (target_min or 0) + 15000):
        score += 8
    if source == "estimated":
        score -= 14
    if confidence < 60:
        score -= 8
    return clamp_int(score, 0, 100)


def desired_min_salary(profile: dict[str, str]) -> int:
    content = " ".join([profile.get("resume_text", ""), profile.get("preferred_roles", ""), profile.get("cover_letter_template", "")])
    match = re.search(r"(?:minimum|min|target|salary expectations?)[^\d$]{0,25}\$?\s*(\d{2,3}(?:,\d{3})?|\d{2,3}k)", content, re.I)
    if not match:
        return 60000
    number = money_number(match.group(1))
    return int(number or 60000)


def score_seniority(content: str) -> int:
    return score_seniority_fit({}, analyze_job_seniority({"job_description": content}))["score"]


def suspicious_job(content: str, company: str, salary: str) -> bool:
    return (not company and not salary) or "vague company" in content or "commission only" in content


def score_notes(
    matches: list[str],
    penalties: list[str],
    coding_hits: list[str],
    effort_hits: list[str],
    suspicion_penalty: int,
    seniority_fit: dict[str, Any] | None = None,
) -> list[str]:
    notes = []
    if matches:
        notes.append(f"Rewarded matches: {', '.join(matches[:8])}")
    if penalties:
        notes.append(f"Penalized risk terms: {', '.join(penalties[:5])}")
    if coding_hits:
        notes.append(f"Coding assessment risk: {', '.join(coding_hits[:5])}")
    if effort_hits:
        notes.append(f"Application effort flags: {', '.join(effort_hits[:5])}")
    if suspicion_penalty:
        notes.append("Penalized vague company or suspicious compensation signals")
    if seniority_fit and seniority_fit.get("explanation"):
        notes.append(f"Seniority: {seniority_fit['explanation']}")
    if seniority_fit and seniority_fit.get("stretch_role"):
        notes.append("Stretch-role warning: this posting is above saved target seniority or experience settings.")
    if seniority_fit and seniority_fit.get("management_role"):
        notes.append("Management warning: the posting includes people-management signals.")
    return notes


def semantic_cache_dir() -> Path:
    path = DATA_DIR / SEMANTIC_CACHE_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def generate_application_materials(
    job: dict[str, Any],
    profile: dict[str, str],
    raise_on_validation: bool = True,
) -> dict[str, Any]:
    job_id = clamp_int(job.get("id"), 0, 10**9) or None
    approved_evidence_records = (
        [] if profile.get("_candidate_profile_id") else load_approved_evidence_records(job_id) if has_app_context() else []
    )
    ranked_approved_evidence = rank_approved_evidence_records(job, approved_evidence_records)
    selected_approved_evidence = select_approved_evidence_records(job, approved_evidence_records, limit=6)
    approved_sections = [
        {
            "id": record.get("id"),
            "field": "approved_evidence",
            "source_kind": text(record.get("source_kind")) or "evidence_library",
            "source_field": text(record.get("source_field")),
            "text": text(record.get("content")),
            "approved": True,
        }
        for record in selected_approved_evidence
        if text(record.get("content"))
    ]
    candidate_evidence = build_candidate_evidence(profile, extra_sections=approved_sections)
    if not evidence_has_generation_source(candidate_evidence):
        raise ValueError("Complete the Profile page with resume, project, or work-experience details before generating documents.")
    job_text = " ".join([text(job.get("title")), text(job.get("job_description")), text(job.get("required_skills"))])
    semantic = analyze_resume_match(job, profile, cache_dir=semantic_cache_dir(), use_semantic=False)
    semantic["candidate_evidence"] = candidate_evidence
    semantic["approved_evidence_records"] = approved_evidence_records
    semantic["selected_approved_evidence"] = selected_approved_evidence
    seniority_analysis = analyze_job_seniority(job)
    seniority_fit = score_seniority_fit(profile, seniority_analysis)
    scoring = score_job(job, profile, semantic)
    tailored = generate_tailored_resume_draft(job, profile, semantic, seniority_fit)
    tailoring_plan = tailored.get("tailoring_plan") or build_tailoring_plan(job, profile, semantic)
    tailoring_plan["candidate_evidence"] = candidate_evidence
    skill_groups = classify_supported_skills(job, candidate_evidence)
    matched = job_keywords(job)
    supported = skill_groups["supported_relevant"]
    unsupported = skill_groups["unsupported_job_keywords"]
    transferable = skill_groups["transferable_supported"]
    focus = supported[:4]
    resume_lines = [item["proposed_bullet"] for item in tailored["rewrite_suggestions"]]
    if not resume_lines:
        resume_lines = [
            item["text"]
            for item in semantic.get("evidence", [])
            if item.get("evidence_type") in {"professional experience", "project"}
        ]
    grounded_resume_lines = [block["proposed_text"] for block in tailoring_plan.get("resume_change_blocks", []) if block.get("grounded")]
    summary = build_summary(profile, job, focus, candidate_evidence)
    skills_section = format_skills_guidance(skill_groups)
    refreshed_cover_letter_paragraphs = build_cover_letter_paragraphs(
        job,
        profile,
        tailoring_plan.get("selected_cover_letter_blocks", []),
        candidate_evidence,
    )
    if refreshed_cover_letter_paragraphs:
        tailoring_plan["cover_letter_paragraphs"] = refreshed_cover_letter_paragraphs
        tailoring_plan["cover_letter_text"] = "\n\n".join(refreshed_cover_letter_paragraphs)
    cover_letter = tailoring_plan.get("cover_letter_text") or build_cover_letter(profile, job, focus, candidate_evidence)
    tailoring_plan["cover_letter_text"] = cover_letter
    tailoring_plan["cover_letter_paragraphs"] = [paragraph for paragraph in cover_letter.split("\n\n") if paragraph]
    cover_validation = validate_cover_letter_output(cover_letter, candidate_evidence, job)
    ollama_config = OllamaConfig.from_mapping(profile)
    ollama_debug: dict[str, Any] = {
        "enabled": ollama_config.enabled,
        "called": False,
        "model": ollama_config.model,
        "used_fallback": True,
        "status": "disabled" if not ollama_config.enabled else "not_called",
        "error": "",
        "suggestion_ok": False,
        "validation_error": "",
        "raw_length": 0,
    }
    if ollama_config.enabled:
        ollama_debug["called"] = True
        prompt_payload = {
            "max_output_tokens": ollama_config.max_output_tokens,
            "selected_evidence_ids": [text(item.get("id")) for item in selected_approved_evidence if item.get("id") is not None],
        }
        ollama_response = request_json_completion(
            ollama_config,
            build_ollama_prompt("cover_letter", job, candidate_evidence, prompt_payload),
            system="Return strict JSON only.",
        )
        ollama_debug["status"] = "ok" if ollama_response.get("ok") else "error"
        ollama_debug["error"] = text(ollama_response.get("error"))
        ollama_debug["raw_length"] = len(text(ollama_response.get("raw")))
        if ollama_response.get("ok"):
            ollama_validation = validate_ollama_suggestion("cover_letter", ollama_response.get("data", {}), job, candidate_evidence)
            ollama_debug["suggestion_ok"] = bool(ollama_validation.get("ok"))
            ollama_debug["validation_error"] = text(ollama_validation.get("error"))
            ollama_debug["used_fallback"] = not bool(ollama_validation.get("ok"))
            if ollama_validation.get("ok"):
                suggestion = text(ollama_validation.get("suggestion"))
                if suggestion:
                    cover_letter = suggestion
                    cover_validation = validate_cover_letter_output(cover_letter, candidate_evidence, job)
    if str(profile.get("cover_letter_no_dashes", "true")).strip().lower() not in {"0", "false", "no", "off"}:
        cover_letter = re.sub(r"(?<=\d)[-–—](?=\d)", " to ", cover_letter)
        cover_letter = re.sub(r"[-–—]", " ", cover_letter)
        cover_letter = re.sub(r"[ \t]+", " ", cover_letter)
        cover_letter = re.sub(r" +\n", "\n", cover_letter)
        tailoring_plan["cover_letter_text"] = cover_letter
        tailoring_plan["cover_letter_paragraphs"] = [paragraph for paragraph in cover_letter.split("\n\n") if paragraph]
    answers = build_answers(profile, job, focus, candidate_evidence)
    resume_text = (
        f"Suggested summary\n{summary}\n\n"
        f"Suggested skills guidance\n{skills_section}\n\n"
        f"Suggested bullet rewrites\n" + "\n".join([f"- {line}" for line in (grounded_resume_lines or resume_lines)]) + "\n\n"
        f"Unsupported job keywords - do not add\n{', '.join(unsupported) or 'None from the current posting.'}"
    )
    local_tailored_text = tailored["text"]
    resume_validation = validate_generated_content("\n\n".join([resume_text, answers_to_text(answers)]), candidate_evidence, job)
    validation = {
        "ok": resume_validation["ok"] and cover_validation["ok"],
        "conflicting_phrases": list(dict.fromkeys([*resume_validation["conflicting_phrases"], *cover_validation["conflicting_phrases"]])),
        "empty_or_corrupted_evidence": resume_validation["empty_or_corrupted_evidence"] or cover_validation["empty_or_corrupted_evidence"],
        "resume_ok": resume_validation["ok"],
        "cover_letter_ok": cover_validation["ok"],
    }
    keyword_coverage = build_keyword_coverage_report(job, profile, semantic, tailoring_plan)
    keywords_score = build_keywords_score_report(job, profile)
    keyword_coverage["keywords_score"] = keywords_score
    if raise_on_validation:
        if not resume_validation["ok"]:
            conflicts = ", ".join(resume_validation["conflicting_phrases"]) or "empty or corrupted candidate evidence"
            raise ValueError(f"Generated resume failed grounding validation. Unsupported or conflicting phrases: {conflicts}")
    return {
        "fit_score": scoring["fit_score"],
        "score_breakdown": scoring,
        "matched_keywords": matched,
        "supported_keywords": supported,
        "missing_keywords": transferable,
        "unsupported_keywords": unsupported,
        "skill_guidance": skill_groups,
        "candidate_evidence_hash": candidate_evidence["hash"],
        "candidate_evidence": candidate_evidence,
        "approved_evidence_records": approved_evidence_records,
        "selected_approved_evidence_records": selected_approved_evidence,
        "ranked_approved_evidence_records": ranked_approved_evidence,
        "job_hash": generation_job_hash(job),
        "validation": validation,
        "keyword_coverage": keyword_coverage,
        "keywords_score": keywords_score,
        "summary": summary,
        "skills_section": skills_section,
        "resume_bullets": grounded_resume_lines or resume_lines,
        "resume_text": resume_text,
        "local_tailored_draft": tailored,
        "local_tailored_text": local_tailored_text,
        "semantic_match": semantic,
        "seniority_analysis": seniority_analysis,
        "seniority_fit": seniority_fit,
        "cover_letter": cover_letter,
        "cover_validation": cover_validation,
        "resume_validation": resume_validation,
        "ollama_debug": ollama_debug,
        "short_answers": answers,
        "tailoring_plan": tailoring_plan,
        "tailoring_review": {
            "extracted_job_phrases": tailoring_plan.get("extracted_job_phrases", []),
            "matching_resume_evidence": tailoring_plan.get("phrase_to_evidence_matches", []),
            "proposed_resume_changes": tailoring_plan.get("resume_change_blocks", []),
            "applied_resume_changes": tailoring_plan.get("change_log", {}).get("applied_changes", []),
            "skipped_resume_changes": tailoring_plan.get("change_log", {}).get("skipped_changes", []),
            "cover_letter_evidence_blocks": tailoring_plan.get("selected_cover_letter_blocks", []),
            "final_cover_letter_preview": tailoring_plan.get("cover_letter_text", ""),
        },
    }


def build_keyword_coverage_report(
    job: dict[str, Any],
    profile: dict[str, Any],
    semantic_result: dict[str, Any],
    tailoring_plan: dict[str, Any] | None = None,
    final_resume_text: str | None = None,
) -> dict[str, Any]:
    """Return baseline and final-DOCX coverage as transparent review heuristics."""
    matches = semantic_result.get("matches", []) or []
    required_categories = {"required_skill", "responsibility", "role_title"}
    preferred_categories = {"preferred_skill"}
    aliases = {
        "nodejs": "node.js",
        "java script": "javascript",
        "postgres": "postgresql",
        "restful apis": "rest apis",
    }

    def normalize_requirement(value: Any) -> str:
        result = normalize_space(str(value or "")).lower()
        for source, target in aliases.items():
            result = re.sub(rf"\b{re.escape(source)}\b", target, result)
        return result

    def dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        output: list[dict[str, Any]] = []
        for item in items:
            key = normalize_requirement(item.get("job_requirement"))
            if not key or key in seen:
                continue
            if any(key in existing or existing in key for existing in seen):
                continue
            seen.add(key)
            output.append(item)
        return output

    title = normalize_requirement(job.get("title"))
    company = normalize_requirement(job.get("company"))
    location = normalize_requirement(job.get("location"))

    def meaningful_requirement(item: dict[str, Any]) -> bool:
        requirement = normalize_requirement(item.get("job_requirement"))
        if not requirement or len(requirement) > 80:
            return False
        if requirement in {company, location, "full-time", "apply now", "job details"}:
            return False
        if any(term in requirement for term in [
            "paid time off", "vision care", "dental care", "life insurance",
            "employee assistance", "disability insurance", "$",
        ]):
            return False
        if re.search(r"\b\d{3,}\b", requirement) and not re.search(r"\b(?:api|sql|python|java|c\+\+|years?)\b", requirement):
            return False
        important_technical_terms = {
            *(term.lower() for term in TECHNICAL_TERMS),
            "kubernetes", "jira", "rmq", "gps", "figma", "windows", "linux",
            "java", "c++", "c#", ".net", "video analytics", "thermal cameras",
        }
        known_technical = any(term in requirement for term in important_technical_terms)
        if item.get("category") == "required_skill" and classify_phrase(requirement) == "domain terminology" and requirement != title and not known_technical:
            return False
        return True

    def raw_description_field(field: str) -> bool:
        value = normalize_requirement(job.get(field))
        description = normalize_requirement(job.get("job_description"))
        return bool(value and description and value == description)

    def description_classification(requirement: str) -> str:
        """Only classify explicit JD requirements; incidental prose is not mandatory."""
        description = text(job.get("job_description"))
        lowered = description.lower()
        needle = normalize_requirement(requirement)
        index = lowered.find(needle)
        if index < 0:
            return "mentioned"
        # Include the labelled phrase itself: a heading such as
        # "Requirements: Node.js experience" begins at the same position as
        # the extracted phrase, not before it.
        context = lowered[max(0, index - 260):index + len(needle)]
        if re.search(r"\b(preferred|nice to have|bonus|asset)\b", context):
            return "preferred_skill"
        if re.search(r"\b(required|requirements|must have|minimum qualifications|qualifications)\b", context):
            return "required_skill"
        return "mentioned"

    ranked = (tailoring_plan or {}).get("ranked_requirements") or rank_job_requirements(job)
    requirement_items: list[dict[str, Any]] = []
    for item in ranked:
        source_field = item.get("source_field")
        if source_field == "preferred_skills" and not raw_description_field("preferred_skills"):
            category = "preferred_skill"
        elif source_field in {"required_skills", "responsibilities"} and not raw_description_field(source_field):
            category = "required_skill"
        elif source_field == "title":
            category = "required_skill"
        else:
            category = description_classification(str(item.get("phrase") or ""))
        if category == "mentioned":
            continue
        requirement_items.append({
            "job_requirement": item.get("phrase", ""),
            "category": category,
            "source_field": source_field,
        })
    known_requirements = {normalize_requirement(item.get("job_requirement")) for item in requirement_items}
    requirement_items.extend(
        item for item in matches
        if normalize_requirement(item.get("job_requirement")) not in known_requirements
    )

    required = dedupe([item for item in requirement_items if item.get("category") in required_categories and meaningful_requirement(item)])
    preferred = dedupe([item for item in requirement_items if item.get("category") in preferred_categories and meaningful_requirement(item)])

    match_by_requirement = {normalize_requirement(item.get("job_requirement")): item for item in matches}

    def evidence_for_text(source_text: str) -> tuple[str, list[str]]:
        normalized = normalize_requirement(source_text)
        # Keep short skill lines such as "SQL, Node.js".  The general sentence
        # splitter intentionally drops short prose fragments, but doing so here
        # would under-report what is visibly present in the final DOCX.
        paragraph_lines = [normalize_space(line) for line in source_text.splitlines() if normalize_space(line)]
        lines = list(dict.fromkeys([*paragraph_lines, *split_sentences(source_text)])) or ([normalize_space(source_text)] if source_text else [])
        return normalized, lines

    baseline_text = " ".join(text(profile.get(field)) for field in ["work_experience", "key_skills", "education", "projects", "resume_text"])

    def enrich(items: list[dict[str, Any]], source_text: str, permit_semantic_evidence: bool) -> list[dict[str, Any]]:
        profile_text, evidence_lines = evidence_for_text(source_text)
        enriched: list[dict[str, Any]] = []
        for item in items:
            requirement = item.get("job_requirement", "")
            normalized = normalize_requirement(requirement)
            source_match = match_by_requirement.get(normalized, {})
            evidence = ""
            direct_lexical_match = False
            if normalized and normalized in profile_text:
                evidence = next((line for line in evidence_lines if normalized in normalize_requirement(line)), "")
                direct_lexical_match = bool(evidence)
            # Requirement sentences often include a generic suffix such as
            # "experience".  Count an exact supported technical term in that
            # sentence without requiring the entire sentence to appear in a
            # résumé.
            if not evidence:
                technical_terms = sorted({normalize_requirement(term) for term in TECHNICAL_TERMS} | set(aliases.values()), key=len, reverse=True)
                direct_term = next((term for term in technical_terms if term and term in normalized and term in profile_text), "")
                if direct_term:
                    evidence = next((line for line in evidence_lines if direct_term in normalize_requirement(line)), "")
                    direct_lexical_match = bool(evidence)
            if not evidence and permit_semantic_evidence:
                evidence = normalize_space(source_match.get("matched_resume_evidence"))
            enriched.append({
                **item,
                "matched_resume_evidence": evidence,
                "confidence": 100 if direct_lexical_match else source_match.get("confidence", 0),
                "match_type": "direct" if direct_lexical_match else source_match.get("match_type", "missing"),
            })
        return enriched

    def snapshot(source_text: str, permit_semantic_evidence: bool) -> dict[str, Any]:
        required_items = enrich(required, source_text, permit_semantic_evidence)
        preferred_items = enrich(preferred, source_text, permit_semantic_evidence)
        required_covered, required_potential, required_unsupported = classify(required_items)
        preferred_covered, preferred_potential, preferred_unsupported = classify(preferred_items)
        required_total = len(required_items)
        required_coverage = round((len(required_covered) / required_total) * 100) if required_total else 100
        return {
            "required": {
                "covered": required_covered,
                "potential_safe_substitutions": required_potential,
                "unsupported": required_unsupported,
                "coverage_percent": required_coverage,
                "total": required_total,
            },
            "preferred": {
                "covered": preferred_covered,
                "potential_safe_substitutions": preferred_potential,
                "unsupported": preferred_unsupported,
                "coverage_percent": round((len(preferred_covered) / len(preferred_items)) * 100) if preferred_items else 100,
                "total": len(preferred_items),
            },
        }

    def classify(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        covered: list[dict[str, Any]] = []
        potential: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []
        for item in items:
            evidence = normalize_space(item.get("matched_resume_evidence"))
            confidence = int(item.get("confidence") or 0)
            record = {
                "requirement": item.get("job_requirement", ""),
                "evidence": evidence,
                "confidence": confidence,
                "match_type": item.get("match_type", "missing"),
                "category": item.get("category", ""),
                "group": classify_phrase(str(item.get("job_requirement") or "")),
            }
            if evidence and item.get("match_type") == "direct" and confidence >= 40:
                covered.append(record)
            elif evidence and confidence >= 40:
                potential.append(record)
            else:
                unsupported.append(record)
        return covered, potential, unsupported

    before = snapshot(baseline_text, True)
    after = snapshot(final_resume_text or baseline_text, not bool(final_resume_text))
    required_unsupported = after["required"]["unsupported"]
    critical_groups = {item["group"] for item in required_unsupported if item.get("group")}
    warnings: list[str] = []
    if after["required"]["total"] and after["required"]["coverage_percent"] < 60:
        warnings.append("Review job fit: required-skill coverage is below 60%.")
    if len(critical_groups) >= 3:
        warnings.append("Review job fit: at least 3 critical required-skill groups are unsupported.")

    job_text = normalize_requirement(" ".join(text(job.get(field)) for field in ["title", "required_skills", "preferred_skills", "responsibilities", "job_description"]))
    profile_text = normalize_requirement(final_resume_text or baseline_text)
    eligibility: list[dict[str, str]] = []
    if any(term in job_text for term in ["in person", "commute", "relocate", "on-site", "onsite"]):
        if not any(term in profile_text for term in ["toronto", "abbotsford", "relocate", "commute"]):
            eligibility.append({"type": "location", "message": "Confirm commute, relocation, or in-person availability."})
    if any(term in job_text for term in ["authorized to work", "work authorization", "legally authorized"]):
        if not any(term in profile_text for term in ["authorized", "authorization"]):
            eligibility.append({"type": "authorization", "message": "Work authorization is not established in the résumé."})
    if re.search(r"\b(?:3|4|5|7|10)\+?\s+years?", job_text) and not re.search(r"\b(?:3|4|5|7|10)\+?\s+years?", profile_text):
        eligibility.append({"type": "experience", "message": "Required years of experience are not explicitly established in the résumé."})

    return {
        # Top-level fields remain the final rendered-DOCX view for existing API clients.
        **after,
        "before": before,
        "after": after,
        "warnings": warnings,
        "review_job_fit": bool(warnings),
        "critical_unsupported_groups": sorted(critical_groups),
        "eligibility_concerns": eligibility,
        "heuristic_note": "Coverage is a review heuristic, not an ATS score or hiring decision.",
    }


def source_backed_bullets(profile: dict[str, str], focus: list[str]) -> list[str]:
    source = normalize_space(" ".join([profile.get("projects", ""), profile.get("work_experience", ""), profile.get("resume_text", "")]))
    snippets = split_sentences(source)
    if not snippets:
        return ["Add project or work-experience detail in Profile first so rewrites stay grounded in your real experience."]
    bullets = []
    for snippet in snippets[:5]:
        if focus:
            keyword = next((item for item in focus if contains_phrase(snippet, item)), focus[0])
            bullets.append(f"Reframe existing experience around {keyword}: {snippet}")
        else:
            bullets.append(snippet)
    return bullets


def split_sentences(value: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", value)
    return [part.strip(" -") for part in parts if len(part.strip()) > 30]


def build_summary(profile: dict[str, str], job: dict[str, Any], focus: list[str], candidate_evidence: dict[str, Any]) -> str:
    source_summary = normalize_space(text(profile.get("_source_summary")))
    if source_summary:
        return source_summary
    return source_backed_summary_fallback(profile)


def source_backed_summary_fallback(profile: dict[str, str]) -> str:
    for field in ("work_experience", "projects", "education"):
        sentence = first_meaningful_sentence(text(profile.get(field)))
        if sentence:
            return sentence
    return ""


def first_meaningful_sentence(value: str) -> str:
    for sentence in split_sentences(value):
        clean = normalize_space(sentence)
        if clean and not is_resume_role_heading(clean) and not contains_contact_details(clean) and not contains_resume_section_heading(clean):
            return clean if clean.endswith((".", "!", "?")) else f"{clean}."
    return ""


def infer_documented_role(candidate_evidence: dict[str, Any]) -> str:
    for section in candidate_evidence.get("sections", []):
        if section.get("field") != "work_experience":
            continue
        for line in str(section.get("text") or "").splitlines():
            clean = normalize_space(line)
            if "—" in clean or "|" in clean:
                parts = [normalize_space(part) for part in re.split(r"—|\|", clean) if normalize_space(part)]
                if len(parts) >= 2 and len(parts[-1].split()) <= 6:
                    return parts[-1]
    return ""


def first_narrative_evidence_sentence(candidate_evidence: dict[str, Any]) -> str:
    for field in ("work_experience", "projects"):
        for section in candidate_evidence.get("sections", []):
            if section.get("field") != field:
                continue
            for sentence in split_sentences(section.get("text", "")):
                clean = normalize_space(sentence)
                if clean and not is_resume_role_heading(clean) and not contains_contact_details(clean) and not contains_resume_section_heading(clean):
                    return clean if clean.endswith((".", "!", "?")) else f"{clean}."
    return ""


def is_resume_role_heading(value: str) -> bool:
    clean = normalize_space(value)
    return len(clean.split()) <= 10 and ("—" in clean or "|" in clean) and not any(char in clean for char in "!?;")


def matching_evidence_terms(job: dict[str, Any], candidate_evidence: dict[str, Any], limit: int = 3) -> list[str]:
    job_lower = normalize_space(" ".join(text(job.get(field)) for field in ["title", "required_skills", "preferred_skills", "responsibilities", "job_description"])).lower()
    evidence_lower = text(candidate_evidence.get("full_text")).lower()
    terms: list[str] = []
    for term in ["Python", "Flask", "PostgreSQL", "SQL", "JavaScript", "React", "API", "testing", "validation", "documentation", "reporting", "automation"]:
        if term.lower() in job_lower and term.lower() in evidence_lower and term.lower() not in {item.lower() for item in terms}:
            terms.append(term)
        if len(terms) >= limit:
            break
    return terms


def format_skills_guidance(skill_groups: dict[str, list[str]]) -> str:
    return "\n".join(
        [
            "Supported and relevant skills",
            ", ".join(skill_groups["supported_relevant"]) or "None found in both the posting and saved profile.",
            "",
            "Transferable supported skills",
            ", ".join(skill_groups["transferable_supported"]) or "None found.",
            "",
            "Unsupported job keywords - do not add",
            ", ".join(skill_groups["unsupported_job_keywords"]) or "None found.",
        ]
    )


def first_supported_role(profile: dict[str, str], candidate_evidence: dict[str, Any]) -> str:
    roles = [role for role in str(profile.get("preferred_roles") or "").split(",") if role.strip()]
    for role in roles:
        clean = role.strip()
        if clean and clean.lower() in str(candidate_evidence.get("full_text") or "").lower():
            return clean
    return roles[0].strip() if roles else ""


def generation_job_hash(job: dict[str, Any]) -> str:
    relevant = {
        field: text(job.get(field))
        for field in ["company", "title", "required_skills", "preferred_skills", "responsibilities", "job_description"]
    }
    return grounding_hash(json.dumps(relevant, sort_keys=True))


def build_cover_letter(profile: dict[str, str], job: dict[str, Any], focus: list[str], candidate_evidence: dict[str, Any]) -> str:
    return "\n\n".join(build_cover_letter_sections(profile, job, focus, candidate_evidence))


def build_cover_letter_sections(
    profile: dict[str, str],
    job: dict[str, Any],
    focus: list[str],
    candidate_evidence: dict[str, Any],
) -> list[str]:
    section_map = build_cover_letter_section_map(profile, job, focus, candidate_evidence)
    employer_line = section_map["company"] if not section_map["location"] else f"{section_map['company']}, {section_map['location']}"
    sections = [
        section_map["date"],
        employer_line,
        section_map["greeting"],
        section_map["subject"],
        section_map["opening"],
        section_map["experience"],
        section_map["fit"],
        section_map["closing"],
        section_map["signoff"],
        section_map["signature"],
    ]
    return [section for section in sections if normalize_space(section)]


def select_cover_letter_evidence(
    profile: dict[str, str],
    job: dict[str, Any],
    focus: list[str],
    candidate_evidence: dict[str, Any],
) -> list[str]:
    terms = list(dict.fromkeys([*focus, *matching_evidence_terms(job, candidate_evidence, limit=5)]))[:8]
    scored_snippets: list[tuple[int, int, str]] = []
    fallback_snippets: list[str] = []
    order = 0
    for section in candidate_evidence.get("sections", []):
        if section.get("field") == "resume_text":
            continue
        for sentence in split_sentences(section["text"]):
            clean = clean_cover_letter_evidence_sentence(sentence)
            if not clean or len(clean) > 400:
                continue
            if contains_resume_section_heading(clean) or contains_contact_details(clean) or is_resume_role_heading(clean):
                continue
            if classify_keyword_dump_reason(clean) is not None:
                continue
            fallback_snippets.append(trim_cover_letter_evidence(clean))
            score = 0
            lowered = clean.lower()
            if any(term in lowered for term in ["database", "data model", "data models", "schema"]):
                score += 4
            if any(term in lowered for term in ["validation", "testing", "logging", "quality", "reliability"]):
                score += 4
            if any(term in lowered for term in ["workflow", "automation", "integration", "integrations", "report", "reporting"]):
                score += 3
            if "documentation" in lowered or "documented" in lowered:
                score += 2
            if terms and any(contains_phrase(clean, term) or contains_phrase(term, clean) for term in terms):
                score += 3
            if section.get("field") == "projects":
                score += 2
            if any(char.isdigit() for char in clean):
                score += 2
            if 8 <= len(clean.split()) <= 30:
                score += 1
            scored_snippets.append((score, order, trim_cover_letter_evidence(clean)))
            order += 1
    if scored_snippets:
        ranked = [item[2] for item in sorted(scored_snippets, key=lambda item: (-item[0], item[1])) if item[0] > 0]
        if ranked:
            return ranked[:3]
    if fallback_snippets:
        return fallback_snippets[:3]
    if profile.get("projects"):
        project = text(profile.get("projects"))
        if project:
            return [trim_cover_letter_evidence(trim(project, 180))]
    return []


def trim_cover_letter_evidence(value: str, limit: int = 260) -> str:
    clean = normalize_space(value)
    if len(clean) <= limit:
        return clean
    boundary = max(clean.rfind(".", 0, limit), clean.rfind("!", 0, limit), clean.rfind("?", 0, limit))
    if boundary >= 80:
        return clean[: boundary + 1]
    return clean[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "."


def truncate_text(value: str, limit: int) -> str:
    value = normalize_space(value)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 3)].rstrip() + "..."


def first_job_responsibility(job: dict[str, Any]) -> str:
    for field in ["responsibilities", "job_description"]:
        snippets = split_sentences(text(job.get(field)))
        if snippets:
            return trim(snippets[0], 140)
    return ""


def build_answers(profile: dict[str, str], job: dict[str, Any], focus: list[str], candidate_evidence: dict[str, Any]) -> list[dict[str, str]]:
    company = text(job.get("company")) or "the company"
    title = text(job.get("title")) or "this role"
    auth = profile.get("work_authorization") or "Yes, I am legally authorized to work in Canada."
    role = first_supported_role(profile, candidate_evidence) or "background"
    skill_phrase = ", ".join(focus[:3]) if focus else "my saved experience"
    snippets = supporting_snippets(focus, candidate_evidence, limit=1)
    evidence_line = snippets[0] if snippets else "My saved profile contains the supporting details for this application."
    return [
        {"question": COMMON_QUESTIONS[0], "answer": f"I am interested in {title} because it connects with my {role} experience and {skill_phrase}."},
        {"question": COMMON_QUESTIONS[1], "answer": f"{company} stood out because the role responsibilities appear aligned with the experience and skills saved in my profile."},
        {"question": COMMON_QUESTIONS[2], "answer": f"My relevant experience includes: {evidence_line}"},
        {"question": COMMON_QUESTIONS[3], "answer": auth},
        {"question": COMMON_QUESTIONS[4], "answer": "I am open to discussing compensation based on the scope of the role, growth expectations, and total package."},
        {"question": COMMON_QUESTIONS[5], "answer": "I can discuss a start date based on the interview timeline and team needs."},
        {"question": COMMON_QUESTIONS[6], "answer": "I would be glad to provide any additional details that help confirm fit for the role."},
    ]


def extract_quantified_tokens(value: str) -> Counter[str]:
    """Extract factual numeric tokens without treating ordinary word digits as claims."""
    normalized = text(value).replace("−", "-").replace("–", "-").replace("—", "-")
    tokens = re.findall(r"(?<![A-Za-z0-9])\d+(?:[.,]\d+)?(?:\s*[%+])?(?![A-Za-z0-9])", normalized)
    return Counter(re.sub(r"\s+", "", token).lower() for token in tokens)


AI_CLAIM_TERMS = tuple(dict.fromkeys([
    *TECHNICAL_TERMS,
    "oauth", "google docs", "amazon", "idempotent", "idempotency", "real-time synchronization",
    "external platforms", "product pricing", "inventory systems", "relational data models",
    "role-based access", "tenant isolation", "audit trails", "database migrations",
]))
TAILORING_ALREADY_SUITABLE = "The existing bullet is already suitable."
TAILORING_GRAMMAR_WARNING = "The suggestion degraded grammar or readability."


def _claim_term_present(value: str, term: str) -> bool:
    normalized_value = normalize_keyword(value)
    normalized_term = normalize_keyword(term)
    return bool(normalized_term and re.search(rf"(?<![a-z0-9]){re.escape(normalized_term)}(?![a-z0-9])", normalized_value))


def _resume_claim_terms(value: str) -> set[str]:
    return {term for term in AI_CLAIM_TERMS if _claim_term_present(value, term)}


def _has_article_drop(original: str, proposed: str) -> bool:
    original_lower = normalize_space(original).lower()
    proposed_lower = normalize_space(proposed).lower()
    for match in re.finditer(r"\b(a|an|the)\s+([a-z][a-z0-9+#.-]+)", original_lower):
        article, noun = match.groups()
        if re.search(rf"\b{re.escape(noun)}\b", proposed_lower) and not re.search(rf"\b{re.escape(article)}\s+{re.escape(noun)}\b", proposed_lower):
            return True
    return False


def _has_meaningful_word_change(original: str, proposed: str) -> bool:
    original_words = re.findall(r"[a-z0-9+#.-]+", normalize_space(original).lower())
    proposed_words = re.findall(r"[a-z0-9+#.-]+", normalize_space(proposed).lower())
    stop_words = {"a", "an", "the", "and", "or", "of", "to", "in", "for", "with", "on", "by", "as"}
    matcher = difflib.SequenceMatcher(a=original_words, b=proposed_words)
    for tag, left_start, left_end, right_start, right_end in matcher.get_opcodes():
        if tag != "equal" and any(word not in stop_words for word in original_words[left_start:left_end] + proposed_words[right_start:right_end]):
            return True
    return False


def validate_tailoring_bullet_suggestion(original: str, proposed: str) -> str:
    if not proposed:
        return "The AI assistant returned no proposed bullet."
    if extract_quantified_tokens(original) != extract_quantified_tokens(proposed):
        return "The suggestion changed quantified facts, versions, ranges, or percentages."
    original_terms = _resume_claim_terms(original)
    proposed_terms = _resume_claim_terms(proposed)
    omitted = sorted(term for term in original_terms if not _claim_term_present(proposed, term))
    introduced = sorted(term for term in proposed_terms if term not in original_terms)
    fact_errors = []
    if omitted:
        fact_errors.append(f"The suggestion omitted supported résumé facts: {', '.join(omitted[:4])}.")
    if introduced:
        fact_errors.append(f"The suggestion introduced unsupported résumé claims: {', '.join(introduced[:4])}.")
    if fact_errors:
        return " ".join(fact_errors)
    if contains_contact_details(proposed):
        return "The suggestion included contact details that do not belong in a résumé bullet."
    if normalize_space(original).lower() == normalize_space(proposed).lower() or not _has_meaningful_word_change(original, proposed):
        return TAILORING_ALREADY_SUITABLE
    if _has_article_drop(original, proposed):
        return TAILORING_GRAMMAR_WARNING
    target_length = max(120, round(len(original) * 1.2))
    if len(proposed) > target_length:
        return f"The suggestion exceeded the target length budget of {target_length} characters."
    return ""


def tailoring_ai_config(config: OllamaConfig) -> OllamaConfig:
    """Use a short, separately configurable budget for one-bullet editing."""
    try: timeout = max(5, int(os.environ.get("OLLAMA_TAILORING_TIMEOUT_SECONDS", "30")))
    except ValueError: timeout = 30
    try: tokens = max(96, int(os.environ.get("OLLAMA_TAILORING_MAX_OUTPUT_TOKENS", "256")))
    except ValueError: tokens = 256
    return OllamaConfig(config.enabled, config.base_url, config.model, min(config.timeout_seconds, timeout), min(config.max_output_tokens, tokens), min(config.max_prompt_chars, 8000))


def cleanup_tailoring_ai_jobs() -> None:
    now = time.monotonic()
    with TAILORING_AI_JOBS_LOCK:
        expired = [
            job_id
            for job_id, job in TAILORING_AI_JOBS.items()
            if job.get("status") != "running"
            and now - float(job.get("finished_monotonic", now)) >= TAILORING_AI_JOB_RETENTION_SECONDS
        ]
        for job_id in expired:
            TAILORING_AI_JOBS.pop(job_id, None)


def _tailoring_ai_config_for_deadline(config: OllamaConfig, deadline: float) -> OllamaConfig | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return OllamaConfig(
        config.enabled,
        config.base_url,
        config.model,
        min(float(config.timeout_seconds), max(0.1, remaining)),
        config.max_output_tokens,
        config.max_prompt_chars,
    )


def run_tailoring_ai_job(job_id: str, config: OllamaConfig, prompt: str, original: str, deadline: float) -> None:
    with TAILORING_AI_JOBS_LOCK:
        job = TAILORING_AI_JOBS.get(job_id)
    if not job:
        TAILORING_AI_INFERENCE_SLOT.release()
        return
    cancel_event = job["cancel_event"]
    started = job["started_at"]
    result: dict[str, Any]
    try:
        if cancel_event.is_set():
            result = {"status": "cancelled", "error": "AI improvement was cancelled before inference started.", "original_text": original, "proposed_text": original, "retry_attempted": False}
        else:
            request_config = _tailoring_ai_config_for_deadline(config, deadline)
            if request_config is None:
                result = {"status": "unavailable", "error": "AI improvement exceeded its total time limit before inference started.", "original_text": original, "proposed_text": original, "retry_attempted": False}
            else:
                response = request_json_completion(
                    request_config,
                    prompt,
                    system="Return exactly one valid JSON object with a proposed_bullet string. Do not include reasoning, markdown, or commentary.",
                    max_attempts=1,
                    cancel_event=cancel_event,
                    keep_alive=0,
                    deadline=deadline,
                )
                if response.get("cancelled") or cancel_event.is_set():
                    result = {"status": "cancelled", "error": response.get("error") or "AI improvement was cancelled.", "original_text": original, "proposed_text": original, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                elif time.monotonic() >= deadline:
                    result = {"status": "unavailable", "error": "AI improvement exceeded its total time limit.", "original_text": original, "proposed_text": original, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                elif not response.get("ok"):
                    result = {"status": "unavailable", "error": response.get("error") or "The local AI assistant did not return a usable suggestion.", "original_text": original, "proposed_text": original, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                else:
                    raw_data = response.get("data") or {}
                    proposed = text(raw_data.get("proposed_bullet") or raw_data.get("proposed_text")) if isinstance(raw_data, dict) else text(raw_data)
                    validation_error = validate_tailoring_bullet_suggestion(original, proposed) if proposed else "The local AI assistant returned JSON without a proposed_bullet string."
                    if validation_error == TAILORING_ALREADY_SUITABLE:
                        result = {"status": "unchanged", "message": TAILORING_ALREADY_SUITABLE, "original_text": original, "proposed_text": original, "meaningful_improvement": False, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                    elif not validation_error:
                        result = {"status": "completed", "message": "AI suggestion is ready for review and has not been applied.", "original_text": original, "proposed_text": proposed, "meaningful_improvement": True, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                    else:
                        retry_config = _tailoring_ai_config_for_deadline(config, deadline)
                        if retry_config is None:
                            result = {"status": "rejected", "error": f"AI suggestion rejected: {validation_error}. The total AI time limit was reached before a safety retry.", "original_text": original, "proposed_text": original, "retry_attempted": False, "attempts": response.get("attempts", 1)}
                        else:
                            retry_prompt = prompt + f"\n\nThe first proposal failed this quality or safety check: {validation_error} Retry once only. Preserve all selected-bullet facts and grammar. If no meaningful safe improvement is possible, return the original bullet unchanged. Original bullet: {original}"
                            retry = request_json_completion(
                                retry_config,
                                retry_prompt,
                                system="Return exactly one valid JSON object with a proposed_bullet string. Preserve all factual and quantified content exactly. Do not include reasoning, markdown, or commentary.",
                                max_attempts=1,
                                cancel_event=cancel_event,
                                keep_alive=0,
                                deadline=deadline,
                            )
                            attempts = response.get("attempts", 1) + retry.get("attempts", 1)
                            retry_data = retry.get("data") if retry.get("ok") else None
                            retry_proposed = text(retry_data.get("proposed_bullet") or retry_data.get("proposed_text")) if isinstance(retry_data, dict) else text(retry_data)
                            retry_error = validate_tailoring_bullet_suggestion(original, retry_proposed) if retry_proposed else (retry.get("error") or "The retry returned no usable suggestion.")
                            if retry.get("cancelled") or cancel_event.is_set():
                                result = {"status": "cancelled", "error": retry.get("error") or "AI improvement was cancelled.", "original_text": original, "proposed_text": original, "retry_attempted": True, "attempts": attempts}
                            elif time.monotonic() >= deadline:
                                result = {"status": "rejected", "error": "AI suggestion retry exceeded the total time limit and was not accepted.", "original_text": original, "proposed_text": original, "retry_attempted": True, "attempts": attempts}
                            elif retry_error == TAILORING_ALREADY_SUITABLE or retry_error == TAILORING_GRAMMAR_WARNING:
                                result = {"status": "unchanged", "message": TAILORING_ALREADY_SUITABLE, "original_text": original, "proposed_text": original, "meaningful_improvement": False, "retry_attempted": True, "attempts": attempts}
                            elif not retry_error:
                                result = {"status": "completed", "message": "AI suggestion is ready for review and has not been applied.", "original_text": original, "proposed_text": retry_proposed, "meaningful_improvement": True, "retry_attempted": True, "attempts": attempts}
                            else:
                                result = {"status": "rejected", "error": f"AI suggestion rejected after one safety retry: {retry_error}", "original_text": original, "proposed_text": original, "retry_attempted": True, "attempts": attempts}
    except Exception as exc:
        if cancel_event.is_set():
            result = {"status": "cancelled", "error": "AI improvement was cancelled.", "original_text": original, "proposed_text": original, "retry_attempted": False}
        else:
            result = {"status": "unavailable", "error": f"AI improvement failed: {exc}", "original_text": original, "proposed_text": original, "retry_attempted": False}
    result["elapsed_seconds"] = round(time.monotonic() - started, 2)
    with TAILORING_AI_JOBS_LOCK:
        if job_id in TAILORING_AI_JOBS:
            TAILORING_AI_JOBS[job_id].update(result)
            TAILORING_AI_JOBS[job_id]["finished_at"] = datetime.now().isoformat(timespec="seconds")
            TAILORING_AI_JOBS[job_id]["finished_monotonic"] = time.monotonic()
    TAILORING_AI_INFERENCE_SLOT.release()

def build_ollama_prompt(kind: str, job: dict[str, Any], evidence: dict[str, Any], payload: dict[str, Any]) -> str:
    return json.dumps(
        {
            "kind": kind,
            "job": {
                "company": text(job.get("company")),
                "title": text(job.get("title")),
                "location": text(job.get("location")),
                "required_skills": text(job.get("required_skills")),
                "responsibilities": text(job.get("responsibilities")),
            },
            "evidence": [item.get("text", "") for item in evidence.get("sections", [])][:8],
            "constraints": {
                "no_new_facts": True,
                "json_only": True,
                "max_output_tokens": payload.get("max_output_tokens", 1200),
            },
        },
        indent=2,
    )


def validate_ollama_suggestion(kind: str, data: dict[str, Any], job: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    suggestion = text(data.get("suggestion") or data.get("text") or "")
    if not suggestion:
        return {"ok": False, "error": "Ollama returned no suggestion.", "suggestion": ""}
    if classify_keyword_dump_reason(suggestion) is not None:
        return {"ok": False, "error": "Ollama suggestion looked like a keyword dump.", "suggestion": ""}
    if kind == "cover_letter" and not any(term in suggestion.lower() for term in [text(job.get("company")).lower(), text(job.get("title")).lower()]):
        return {"ok": False, "error": "Ollama suggestion missed the job context.", "suggestion": ""}
    if not any(char.isdigit() for char in suggestion) and not any(term in suggestion.lower() for term in ["built", "implemented", "designed", "managed", "maintained", "developed"]):
        return {"ok": False, "error": "Ollama suggestion was not evidence-based enough.", "suggestion": ""}
    if evidence.get("full_text") and len(evidence["full_text"]) > 0 and not any(term in evidence["full_text"].lower() for term in re.findall(r"[a-z0-9+#.-]+", suggestion.lower())[:12]):
        return {"ok": False, "error": "Ollama suggestion introduced unsupported details.", "suggestion": ""}
    return {"ok": True, "error": "", "suggestion": suggestion}


def build_local_ollama_fallback(kind: str, job: dict[str, Any], evidence: dict[str, Any]) -> str:
    if kind == "cover_letter":
        section_map = build_cover_letter_section_map(load_profile(), job, [], evidence)
        return "\n\n".join([section_map["greeting"], section_map["opening"], section_map["experience"], section_map["fit"], section_map["closing"]])
    return build_summary(load_profile(), job, [], evidence)


def answers_to_text(answers: list[dict[str, str]]) -> str:
    return "\n\n".join([f"{item['question']}\n{item['answer']}" for item in answers])


def save_version(job_id: int, kind: str, content: str, profile_hash: str = "", job_hash: str = "") -> int:
    cursor = get_db().execute(
        """
        INSERT INTO generated_versions (job_id, kind, content, profile_hash, job_hash, status)
        VALUES (?, ?, ?, ?, ?, 'current')
        """,
        [job_id, kind, content, profile_hash, job_hash],
    )
    get_db().commit()
    return int(cursor.lastrowid)


def generate_follow_up(company: str, title: str, date_applied: str) -> str:
    date_line = f" I applied on {date_applied}." if date_applied else ""
    return (
        f"Subject: Following up on {title}\n\n"
        f"Hello {company} Hiring Team,\n\n"
        f"I hope you are doing well.{date_line} I wanted to follow up on my application for the "
        f"{title} role and reaffirm my interest. The role looks aligned with the experience and "
        f"skills in my saved profile.\n\n"
        f"Please let me know if there is any additional information I can provide.\n\n"
        f"Best,\n"
    )


def build_dashboard(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    applied = [job for job in jobs if job["status"] == "Applied"]
    interviews = [job for job in jobs if job["status"] == "Interview"]
    rejected = [job for job in jobs if job["status"] == "Rejected"]
    by_role = count_by(jobs, "role_type")
    by_source = count_by(jobs, "source")
    return {
        "jobs_saved": len(jobs),
        "applications_this_week": sum(1 for job in jobs if job["date_applied"] and parse_date(job["date_applied"]) >= week_start),
        "follow_ups_needed": sum(1 for job in applied if job["date_applied"] and parse_date(job["date_applied"]) <= today - timedelta(days=7)),
        "high_fit": sum(1 for job in jobs if int(job["fit_score"] or 0) >= 75),
        "average_fit_score": round(sum(int(job["fit_score"] or 0) for job in jobs) / len(jobs), 1) if jobs else 0,
        "by_role_type": by_role,
        "by_source": by_source,
        "interview_rate": round(len(interviews) / len(applied) * 100, 1) if applied else 0,
        "rejection_rate": round(len(rejected) / len(applied) * 100, 1) if applied else 0,
        "missing_salary": sum(1 for job in jobs if not job["salary"]),
        "high_coding_risk": sum(1 for job in jobs if int(job["coding_risk_score"] or 100) < 60),
        "pending": sum(1 for job in jobs if job["status"] in {"Discovered", "Saved", "Drafting", "Applied", "Interview"}),
    }


def count_by(rows: list[dict[str, Any]], field: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        key = text(row.get(field)) or "Unspecified"
        counts[key] = counts.get(key, 0) + 1
    return counts


def fetch_public_page_text(url: str) -> str:
    if not re.match(r"^https?://", url):
        raise ValueError("Only http and https URLs are supported.")
    blocked_hosts = ["linkedin.com", "indeed.com"]
    if any(host in url.lower() for host in blocked_hosts):
        raise ValueError("Direct scraping of restricted job platforms is intentionally disabled. Paste the job text or import a CSV link instead.")
    request_obj = urllib.request.Request(url, headers={"User-Agent": "LocalJobAssistant/1.0"})
    try:
        with urllib.request.urlopen(request_obj, timeout=8) as response:
            content_type = response.headers.get("Content-Type", "")
            raw = response.read(MAX_FETCH_BYTES)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ValueError(f"Could not read that public URL: {exc}") from exc
    if "text/html" not in content_type and "text/plain" not in content_type:
        raise ValueError("That URL did not return readable text or HTML.")
    html_text = raw.decode("utf-8", errors="replace")
    return html_to_text(html_text)


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>", "\n", markup)
    markup = re.sub(r"(?i)</(p|div|li|h[1-6])>", "\n", markup)
    return normalize_space(html.unescape(re.sub(r"<[^>]+>", " ", markup)))


def source_from_url(url: str) -> str:
    match = re.search(r"https?://(?:www\.)?([^/]+)", url)
    return match.group(1) if match else "Public URL"


def import_csv_jobs(content: str) -> int:
    reader = csv.DictReader(io.StringIO(content))
    imported = 0
    for row in reader:
        if not any(row.values()):
            continue
        payload = {
            "company": row.get("company") or row.get("Company") or "",
            "title": row.get("title") or row.get("Title") or "",
            "location": row.get("location") or row.get("Location") or "",
            "url": row.get("url") or row.get("URL") or row.get("link") or row.get("Link") or "",
            "source": row.get("source") or row.get("Source") or "CSV import",
            "salary": row.get("salary") or row.get("Salary") or "",
            "job_description": row.get("job_description") or row.get("description") or "",
        }
        clean = normalize_job_payload(payload)
        get_db().execute(
            f"INSERT INTO jobs ({', '.join(JOB_COLUMNS.keys())}) VALUES ({', '.join(['?'] * len(JOB_COLUMNS))})",
            tuple(clean[column] for column in JOB_COLUMNS),
        )
        imported += 1
    get_db().commit()
    return imported


def extract_uploaded_text(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".txt":
        return content.decode("utf-8", errors="replace")
    if suffix == ".docx":
        return extract_docx_text(content)
    if suffix == ".pdf":
        return extract_pdf_text(content)
    raise ValueError("Supported uploads are .txt, .docx, and basic text-readable .pdf files.")


def extract_docx_text(content: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            xml = archive.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ValueError("Could not read that .docx file.") from exc
    root = ElementTree.fromstring(xml)
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = []
    for paragraph in root.iter(f"{namespace}p"):
        texts = [node.text or "" for node in paragraph.iter(f"{namespace}t")]
        if texts:
            paragraphs.append("".join(texts))
    return "\n".join(paragraphs)


def extract_docx_profile_sections(path_value: str) -> dict[str, str]:
    """Extract résumé content by section without treating tables as prose."""
    path = safe_local_path(path_value)
    if path is None or not path.is_file():
        return {}
    try:
        document = Document(path)
    except (OSError, ValueError, zipfile.BadZipFile):
        return {}
    sections = {"summary": [], "work_experience": [], "key_skills": [], "projects": [], "education": []}
    heading_map = {
        "summary": "summary", "professional summary": "summary", "profile summary": "summary", "resume summary": "summary",
        "experience": "work_experience", "work experience": "work_experience", "professional experience": "work_experience",
        "skills": "key_skills", "technical skills": "key_skills", "core skills": "key_skills",
        "projects": "projects", "selected projects": "projects", "education": "education",
    }
    current = ""
    for paragraph in document.paragraphs:
        value = normalize_space(paragraph.text)
        if not value:
            continue
        heading = value.lower().rstrip(":")
        style_name = normalize_space(getattr(getattr(paragraph, "style", None), "name", "")).lower()
        if heading in heading_map:
            current = heading_map[heading]
            continue
        if not current or contains_contact_details(value) or value == value.upper() and len(value.split()) <= 5:
            continue
        if current == "work_experience" and not value.endswith((".", "!", "?")) and (style_name.startswith("heading") or "—" in value or "|" in value):
            value = f"{value}."
        sections[current].append(value)
    if current == "key_skills":
        for table in document.tables:
            for row in table.rows:
                values = [normalize_space(cell.text) for cell in row.cells]
                values = [value for value in values if value]
                if not values or all(value.lower() in {"area", "tools and practices", "skill", "skills"} for value in values):
                    continue
                line = ": ".join(values)
                if line not in sections["key_skills"]:
                    sections["key_skills"].append(line)
    cleaned = {key: "\n".join(dict.fromkeys(value for value in values if value)) for key, values in sections.items()}
    ordered = [cleaned[key] for key in ["summary", "work_experience", "key_skills", "projects", "education"] if cleaned[key]]
    cleaned["resume_text"] = "\n".join(ordered)
    return cleaned


def extract_pdf_text(content: bytes) -> str:
    cleaned = extract_pdf_text_with_library(content) or extract_pdf_text_basic(content)
    if not cleaned.strip() or is_corrupted_text(cleaned):
        raise ValueError(PDF_CORRUPTION_MESSAGE)
    return cleaned


def extract_pdf_text_with_library(content: bytes) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except Exception:
            return ""
    try:
        reader = PdfReader(io.BytesIO(content))
        pages = [page.extract_text() or "" for page in reader.pages[:10]]
    except Exception:
        return ""
    return normalize_space("\n".join(pages))


def extract_pdf_text_basic(content: bytes) -> str:
    decoded = content.decode("latin-1", errors="ignore")
    chunks = re.findall(r"\(([^()]{2,})\)\s*Tj", decoded)
    if not chunks:
        chunks = re.findall(r"\[(.*?)\]\s*TJ", decoded, flags=re.S)
    if not chunks:
        chunks = re.findall(r"\(([^()]{2,})\)", decoded)
    cleaned_chunks = []
    for chunk in chunks:
        pieces = re.findall(r"\(([^()]*)\)", chunk) or [chunk]
        cleaned_chunks.extend(
            html.unescape(piece.replace("\\n", "\n").replace("\\(", "(").replace("\\)", ")").replace("\\r", "\n"))
            for piece in pieces
        )
    return normalize_space("\n".join(cleaned_chunks))


def download_response(content: str, filename: str, mimetype: str) -> Response:
    return Response(
        content,
        mimetype=mimetype,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def make_docx(content: str) -> bytes:
    paragraphs = "".join(
        f"<w:p><w:r><w:t xml:space=\"preserve\">{html.escape(line)}</w:t></w:r></w:p>"
        for line in content.splitlines()
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paragraphs}</w:body></w:document>"
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", DOCX_CONTENT_TYPES)
        archive.writestr("_rels/.rels", DOCX_RELS)
        archive.writestr("word/document.xml", document)
    return output.getvalue()


DOCX_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

DOCX_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""


app = create_app()


if __name__ == "__main__":
    app.run(debug=True, use_reloader=False)
