import app as app_module


def test_exact_application_url_and_explicit_requisition_identity_dedupe_without_title_guessing():
    common = {
        "company": "Citi",
        "location": "Toronto, ON",
        "url": "https://jobs.example/citi-feed/one",
        "application_url": "https://careers.citi.com/job/apply/12345?utm_source=indeed",
    }
    assert app_module.dedupe_match(
        {**common, "source": "indeed", "source_job_id": "indeed-a", "title": "Junior (Java) Developer"},
        {**common, "source": "indeed", "source_job_id": "indeed-b", "title": "Junior Developer (Java)"},
    )
    assert app_module.dedupe_match(
        {"source": "indeed", "source_job_id": "req-12345", "company": "Citi", "title": "Junior Developer", "location": "Toronto, ON"},
        {"source": "glassdoor", "source_job_id": "requisition-12345", "company": "Citi", "title": "Junior Developer", "location": "Toronto, ON"},
    )
    assert not app_module.dedupe_match(
        {"source": "indeed", "source_job_id": "req-12345", "company": "Citi", "title": "Junior Developer", "location": "Toronto, ON"},
        {"source": "glassdoor", "source_job_id": "req-98765", "company": "Citi", "title": "Junior Developer", "location": "Toronto, ON"},
    )


def test_inbox_title_company_search_filters_before_pagination(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "inbox-search.sqlite")
    monkeypatch.setattr(app_module, "_INITIALIZED_DATABASE_PATH", None)
    client = app_module.app.test_client()
    assert client.get("/api/health").status_code == 200
    profile = client.post("/api/candidate-profiles", json={"name": "Search user", "workflow": "software"}).get_json()
    with app_module.app.app_context():
        db = app_module.get_db()
        db.executemany(
            """INSERT INTO jobs(company, title, location, url, source, source_job_id,
               discovery_first_seen_at, discovery_result_category, canonical_job_id,
               candidate_profile_id, application_priority_score)
               VALUES (?, ?, 'Toronto, ON', ?, 'fixture', ?, '2026-11-28', 'actionable', 0, ?, ?)""",
            [("Citi", title, f"https://example/{index}", f"search-{index}", profile["id"], 10 - index)
             for index, title in enumerate(("Junior Java Developer", "Senior Java Developer", "Frontend Engineer"))],
        )
        db.commit()
    response = client.get(f"/api/discovery/inbox?candidate_profile_id={profile['id']}&category=ready_to_apply&q=java&page=0&page_size=1")
    assert response.status_code == 200
    assert response.headers["X-Job-Tracker-Total"] == "2"
    assert len(response.get_json()) == 1


def test_canadian_postal_provider_falls_back_without_accepting_unrelated_coordinates():
    class FailingCanadian:
        def geocode(self, query, *, country="Canada"):
            raise ValueError("No geocoding match found")

    provider = app_module.CanadianPostalAwareProvider()
    provider.canadian = FailingCanadian()
    provider.nominatim = type("GoodNominatim", (), {"geocode": lambda self, query, country="Canada": {
        "latitude": 43.787, "longitude": -79.353, "display_name": "North York, Ontario, Canada",
        "raw": {"address": {"postcode": "M2J 0B6"}}, "postal_code": "M2J 0B6",
    }})()
    result = app_module.geocode_location_value("m2j0b6", lookup_type="profile", provider=provider, use_cache=False)
    assert result["ok"] is True
    assert result["precision"] == "postal code"
    assert result["normalized_query"] == "M2J 0B6, Canada"


def test_disabled_ece_settings_wording_is_not_rendered(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_TRACKER_ECE_ENABLED", "0")
    monkeypatch.setattr(app_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "settings.sqlite")
    monkeypatch.setattr(app_module, "_INITIALIZED_DATABASE_PATH", None)
    response = app_module.app.test_client().get("/")
    assert response.status_code == 200
    assert b"ECE matching does not require a r\xc3\xa9sum\xc3\xa9" not in response.data
