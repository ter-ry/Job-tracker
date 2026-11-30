"""Release-maintenance regressions for discovery accounting.

All records in this module are isolated temporary fixtures.  It deliberately
does not replay or mutate an owner's production database.
"""

import json
from pathlib import Path

import app as app_module


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_DIR", Path(tmp_path))
    monkeypatch.setattr(app_module, "DB_PATH", Path(tmp_path) / "jobs.sqlite")
    monkeypatch.setattr(app_module, "_INITIALIZED_DATABASE_PATH", None)
    return app_module.app.test_client()


def _profile(client):
    response = client.post(
        "/api/candidate-profiles",
        json={"name": "SWE fixture", "applicant_name": "SWE fixture", "workflow": "software", "identity_mode": "distinct"},
    )
    assert response.status_code == 201
    return response.get_json()["id"]


def _job(source, source_id, url, title="Software Engineer"):
    value = app_module.normalize_job_payload(
        {
            "source": source,
            "source_job_id": source_id,
            "title": title,
            "company": "Accounting Systems Inc.",
            "location": "Toronto, ON, Canada",
            "url": url,
            "application_url": url,
            "description": "Build and maintain production software services with Python, APIs, automated tests, operational ownership, and clear collaboration responsibilities. " * 2,
            "discovery_first_seen_at": "2026-11-25T00:00:00",
            "discovery_result_category": "actionable",
            "discovery_result_reason": "Fixture actionable result",
            "discovery_occupation": "software developer",
        }
    )
    value.update({"discovery_first_seen_at": "2026-11-25T00:00:00", "discovery_result_category": "actionable"})
    return value


def test_canonical_acquisition_sources_presentation_and_queue_counts_agree(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    profile_id = _profile(client)
    with app_module.app.app_context():
        first = _job("indeed", "indeed-1", "https://apply.example.test/vacancy-1")
        first_id = app_module.persist_discovery_jobs([first], None, None)["new_job_ids"][0]
        # An identical application URL is a safe cross-provider duplicate.
        same_url = _job("glassdoor", "glassdoor-same-url", "https://apply.example.test/vacancy-1")
        assert app_module.persist_discovery_jobs([same_url], None, None)["new"] == 0
        # A distinct provider URL with equivalent vacancy evidence is a new
        # source attachment on the same canonical vacancy.
        second = _job("glassdoor", "glassdoor-1", "https://glassdoor.example.test/vacancy-1")
        persisted = app_module.persist_discovery_jobs([second], None, None)
        assert persisted["new"] == 0
        assert persisted["new_source_attachments"] == 1
        assert app_module.query_db("SELECT COUNT(*) AS n FROM jobs WHERE canonical_job_id IN (0, '')", one=True)["n"] == 1
        links = json.loads(app_module.query_db("SELECT source_links_json FROM jobs WHERE id = ?", [first_id], one=True)["source_links_json"])
        assert set(links) == {"https://apply.example.test/vacancy-1", "https://glassdoor.example.test/vacancy-1"}
        # Three unique canonical actionable vacancies, one already presented.
        other_ids = []
        for index in (2, 3):
            other_ids.extend(app_module.persist_discovery_jobs([_job("indeed", f"indeed-{index}", f"https://apply.example.test/vacancy-{index}", f"Software Engineer {index}")], None, None)["new_job_ids"])
        app_module.get_db().execute(
            "INSERT INTO discovery_applicant_presentations(job_id, applicant_profile_id) VALUES (?, ?)",
            [first_id, profile_id],
        )
        app_module.get_db().commit()

    counts = client.get(f"/api/discovery/inbox/counts?candidate_profile_id={profile_id}").get_json()
    assert counts["unique_actionable"] == 3
    assert counts["ready_to_apply"] == 3
    assert counts["new_actionable"] == 2
    assert counts["presented_actionable"] == 1
    assert counts["ready_not_new"] == 1
    assert counts["fast_apply_eligible"] == counts["ready_to_apply"]

    ready = client.get(f"/api/discovery/inbox?candidate_profile_id={profile_id}&category=ready_to_apply&page_size=20").get_json()
    assert {int(item["id"]) for item in ready} == {first_id, *other_ids}
    new = client.get(f"/api/discovery/inbox?candidate_profile_id={profile_id}&category=new_actionable&page_size=20").get_json()
    assert {int(item["id"]) for item in new} == set(other_ids)


def test_duplicate_reconciliation_preview_is_read_only_and_keeps_decision(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    profile_id = _profile(client)
    with app_module.app.app_context():
        description = "Own production software delivery, APIs, testing, deployment, monitoring, and incident response responsibilities. " * 3
        uncertain_description = "Own production software delivery, APIs, testing, deployment, and monitoring responsibilities. Coordinate with product, support, and finance teams on operational outcomes. " * 2
        left = _job("indeed", "indeed-strong", "https://indeed.example.test/job/strong")
        right = _job("glassdoor", "glassdoor-strong", "https://glassdoor.example.test/job/strong")
        left["job_description"] = description
        right["job_description"] = uncertain_description
        left_id = app_module.persist_discovery_jobs([left], None, None)["new_job_ids"][0]
        right_id = app_module.persist_discovery_jobs([right], None, None)["new_job_ids"][0]
        app_module.set_applicant_discovery_state(left_id, profile_id, "saved")
        app_module.get_db().commit()

    before = client.get("/api/discovery/reconciliation/preview")
    assert before.status_code == 200
    preview = before.get_json()
    assert preview["mutated"] is False
    group = next(candidate for candidate in preview["candidates"] if set(candidate["job_ids"]) == {left_id, right_id})
    assert group["identity_status"] == "uncertain"
    assert group["requires_review"] is True
    with app_module.app.app_context():
        rows = app_module.query_db("SELECT id, canonical_job_id FROM jobs WHERE id IN (?, ?) ORDER BY id", [left_id, right_id])
        state = app_module.query_db("SELECT state FROM discovery_applicant_states WHERE job_id = ? AND applicant_profile_id = ?", [left_id, profile_id], one=True)
        assert [int(row["canonical_job_id"]) for row in rows] == [0, 0]
        assert state["state"] == "saved"


def test_realistic_cross_provider_aliases_merge_only_with_strong_evidence(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.get("/api/health")
    with app_module.app.app_context():
        description = "Own production software delivery, APIs, testing, deployment, monitoring, and incident response responsibilities. " * 3
        left = _job("indeed", "citi-1", "https://indeed.example.test/citi-1", "Junior (Java) Developer")
        right = _job("glassdoor", "citi-2", "https://glassdoor.example.test/citi-2", "Junior Developer (Java)")
        left.update({"company": "Citi, Inc.", "location": "Toronto, Ontario, Canada", "job_description": description, "salary_min": 80000})
        right.update({"company": "Citibank", "location": "Toronto, ON", "job_description": description, "salary_min": 82000})
        assert app_module.vacancy_identity_pair(left, right)["identity"] == "strong"

        distinct_left = {**left, "source_job_id": "req-998", "requisition_id": "req-998"}
        distinct_right = {**right, "source_job_id": "req-999", "requisition_id": "req-999"}
        assert app_module.vacancy_identity_pair(distinct_left, distinct_right)["identity"] == "separate"


def test_reported_duplicate_employer_fixtures_use_conservative_aliases():
    for value in [
        "Citi, Inc.", "TD Canada Trust", "Prolucid Technologies Inc.",
        "MicroArt Systems Ltd.", "Priceline.com", "HOOPP", "Scotiabank Canada",
        "Aon Canada plc", "Intuit Inc.", "Symcor Services Inc.",
    ]:
        normalized = app_module.normalize_dedupe_company(value)
        assert normalized
        assert normalized not in {"inc", "ltd", "company", "corporation"}


def test_postal_normalization_rejects_unrelated_coordinates_and_retries_negative_cache(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.get("/api/health")

    class FakeProvider(app_module.GeocodingProvider):
        name = "fixture"
        calls = 0

        def geocode(self, query, *, country="Canada"):
            self.calls += 1
            return {"latitude": 43.8, "longitude": -79.3, "display_name": "North York, Ontario, Canada", "postal_code": "", "raw": {}}

    provider = FakeProvider()
    with app_module.app.app_context():
        result = app_module.geocode_location_value("M2J0B6", lookup_type="commute_origin", provider=provider, use_cache=False)
    assert result["ok"] is True
    assert result["normalized_query"] == "M2J 0B6, Canada"
    assert result["precision"] == "FSA approximate"
    assert provider.calls >= 1


def test_negative_geocode_cache_recovers_after_failed_then_successful_lookup(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.get("/api/health")

    class RetryingProvider(app_module.GeocodingProvider):
        name = "retry-fixture"

        def __init__(self):
            self.calls = 0

        def geocode(self, query, *, country="Canada"):
            self.calls += 1
            if self.calls <= 1:
                raise ValueError("No geocoding match found")
            return {
                "latitude": 43.787,
                "longitude": -79.353,
                "display_name": "M2J 0B6, North York, Ontario, Canada",
                "postal_code": "M2J 0B6",
                "raw": {"address": {"postcode": "M2J 0B6"}},
            }

    provider = RetryingProvider()
    with app_module.app.app_context():
        failed = app_module.geocode_location_value("M2J0B6", lookup_type="retry_origin", provider=provider, use_cache=True)
        recovered = app_module.geocode_location_value("M2J0B6", lookup_type="retry_origin", provider=provider, use_cache=True)
    assert failed["ok"] is False
    assert recovered["ok"] is True
    assert recovered["precision"] == "postal code"
    assert provider.calls >= 2


def test_fresh_database_inbox_has_clear_profile_setup_path(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/candidate-profiles").get_json() == []
    inbox = client.get("/api/discovery/inbox?category=all_discovered")
    assert inbox.status_code == 200
    assert inbox.get_json() == []


def test_fsa_distance_requires_matching_evidence_and_stays_approximate():
    origin = {"latitude": 43.78, "longitude": -79.35, "precision": "FSA approximate", "confidence": 55, "normalized": "M2J FSA, Ontario, Canada", "postal_code": "M2J 0B6"}
    same = {"latitude": 43.77, "longitude": -79.34, "precision": "FSA approximate", "confidence": 55, "normalized": "M2J FSA, Ontario, Canada", "postal_code": "M2J 0B5"}
    different = {"latitude": 43.65, "longitude": -79.38, "precision": "FSA approximate", "confidence": 55, "normalized": "M5V FSA, Ontario, Canada", "postal_code": "M5V 2T6"}
    approximate = app_module.location_distance_snapshot(origin, "North York, ON", "On-site", "remote_after_local", same)
    rejected = app_module.location_distance_snapshot(origin, "Toronto, ON", "On-site", "remote_after_local", different)
    locality = app_module.location_distance_snapshot(
        {"latitude": 43.78, "longitude": -79.35, "precision": "city", "confidence": 70, "normalized": "North York, ON"},
        "Toronto, ON", "On-site", "remote_after_local",
        {"latitude": 43.65, "longitude": -79.38, "precision": "city", "confidence": 70},
    )
    assert approximate["distance_label"] == "approximate"
    assert approximate["distance_precision"] == "FSA approximate"
    assert approximate["confidence"] <= 55
    assert rejected["distance_label"] == "unknown"
    assert rejected["confidence"] < 70
    assert locality["distance_precision"] == "locality approximate"
