import app as app_module
import sources.jobspy_source as jobspy


def test_provider_progress_events_are_scoped_to_the_emitting_provider(monkeypatch):
    def fake_provider(**kwargs):
        source = kwargs["enabled_sources"][0]
        return {
            "jobs": [],
            "errors": {},
            "source_counts": {source: 0},
            "source_snapshots": {},
            "source_diagnostics": {
                source: {"source": source, "state": "working", "provider_status": "working"},
                "indeed": {"source": "indeed", "state": "disabled", "provider_status": "disabled"},
                "glassdoor": {"source": "glassdoor", "state": "disabled", "provider_status": "disabled"},
            },
        }

    events = []
    monkeypatch.setattr(jobspy, "_fetch_jobspy_jobs_serial", fake_provider)
    jobspy.fetch_jobspy_jobs(
        keywords="software developer",
        location="Toronto, ON",
        enabled_sources=["indeed", "glassdoor"],
        on_provider_update=lambda source, payload: events.append((source, payload)),
    )
    assert events
    assert all(set(payload["source_diagnostics"]) == {source} for source, payload in events)


def test_early_career_ranking_deprioritizes_substantial_experience_mismatch():
    junior = {"id": 1, "company": "Good Fit", "title": "Junior Software Developer", "application_priority_score": 70,
              "qualification_fit_seniority": {"detected_level": "junior", "required_experience": {"minimum": 1}}}
    td_stretch = {"id": 2, "company": "TD", "title": "Software Engineer II", "application_priority_score": 98,
                  "qualification_fit_seniority": {"detected_level": "intermediate", "required_experience": {"minimum": 8}}}
    staff_stretch = {"id": 3, "company": "Intuit", "title": "Staff Developer", "application_priority_score": 98,
                     "qualification_fit_seniority": {"detected_level": "lead", "required_experience": {"minimum": 7}}}
    assert sorted([td_stretch, staff_stretch, junior], key=app_module.application_priority_sort_key)[0] is junior


def test_application_developer_titles_are_not_labeled_as_internships():
    assert app_module.guess_role_type_for_job("Applications Developer", "Build business applications.") == "software developer"
    assert app_module.guess_role_type_for_job("Junior Java Developer", "Develop Java services.") == "software developer"
