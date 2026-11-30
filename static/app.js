const state = {
  jobs: [],
  profile: {},
  evidence: [],
  generatedText: "",
  activeJobId: "",
  discoveryResults: [],
  discoveryAllResults: [],
  discoveryExcludedResults: [],
  discoveryPreferences: {},
  discoverySearchKey: "",
  discoveryLastSearchId: "",
  discoveryContinuationIndex: 0,
  discoveryMeta: {},
  discoveryView: "table",
  shortlist: [],
  preparationQueue: [],
  preparationRegenerations: {},
  preparationPreviews: {},
  preparationPreviewRequests: {},
  preparationPreviewEpoch: 0,
  preparationPreviewItemId: null,
  preparationPreviewKind: "resume",
  preparationPreviewZoom: 1,
  candidateProfiles: [],
  generationSelections: {},
  shortlistRegenerations: {},
  selectedCandidateProfileId: (() => { try { return localStorage.getItem("jobTracker.selectedCandidateProfileId") || ""; } catch (_) { return ""; } })(),
  candidateProfilesStatus: "idle",
  candidateProfilesError: "",
  loadToken: 0,
  discoveryInboxJobs: [],
  discoveryInboxCategory: "all_discovered",
  discoveryInboxSearchId: "",
  discoveryInboxPage: 0,
  discoveryInboxQuery: "",
  discoveryInboxReason: "",
  discoveryInboxSource: "",
  discoveryInboxHasMore: false,
  discoveryInboxPageSize: 20,
  discoveryInboxTotal: 0,
  discoveryInboxCounts: {},
  discoveryInboxRuns: [],
  discoveryInboxLoadToken: 0,
  discoveryInboxSelected: new Set(),
  discoveryInboxBulkAction: "",
  discoveryInboxBulkMessage: "",
  fastApplyQueue: [],
  fastApplyIndex: 0,
  fastApplyStatus: "idle",
  fastApplyError: "",
  fastApplyActionError: "",
  fastApplyApplicantId: "",
  fastApplyWorkflow: "software",
  fastApplyLoadToken: 0,
  fastApplyInitialTotal: 0,
  fastApplyProcessedCount: 0,
  fastApplyPendingAction: false,
  discoveryPreferenceLoadToken: 0,
  discoveryPreferenceWriteSuppressed: 0,
  discoveryPreferenceEditGeneration: 0,
  discoveryPreferenceWriteChain: Promise.resolve(),
  applicationsHistoryPage: 0,
  applicationsHistoryPageSize: 50,
  applicationsHistoryTotal: 0,
  advancedFeatures: (() => { try { return localStorage.getItem("jobTracker.advancedFeatures") === "true"; } catch (_) { return false; } })(),
  pendingAppliedJobs: new Set(),
  tailoring: { draftId: null, jobId: null, profileId: null, resumeId: null, data: null, selectedParagraph: null, selectedKeyword: null, aiImproveJobId: null },
  discoveryWorkflow: "software",
  eceWorkflowEnabled: Boolean(window.JOB_TRACKER_ECE_ENABLED),
  appearance: (() => { try { return localStorage.getItem("jobTracker.appearance") || "dark"; } catch (_) { return "dark"; } })(),
};

function applyAppearance() {
  document.body.classList.toggle("theme-light", state.appearance === "light");
  const button = document.getElementById("toggle-theme");
  if (button) { button.textContent = state.appearance === "light" ? "Dark mode" : "Light mode"; button.setAttribute("aria-pressed", state.appearance === "light" ? "true" : "false"); }
}

const jobFields = [
  "company",
  "title",
  "location",
  "url",
  "application-url",
  "source",
  "salary",
  "deadline",
  "remote-type",
  "role-type",
  "seniority-level",
  "status",
  "date-applied",
  "fit-score",
  "skills-match-score",
  "role-match-score",
  "location-score",
  "remote-score",
  "salary-score",
  "seniority-score",
  "coding-risk-score",
  "application-effort-score",
  "required-skills",
  "preferred-skills",
  "responsibilities",
  "notes",
  "job-description",
];

const profileFields = [
  "name",
  "email",
  "phone",
  "location",
  "preferred-roles",
  "preferred-locations",
  "work-authorization",
  "key-skills",
  "projects",
  "education",
  "work-experience",
  "resume-text",
  "cover-letter-template",
  "cover-letter-no-dashes",
  "ollama-enabled",
  "ollama-base-url",
  "ollama-model",
  "ollama-timeout-seconds",
  "ollama-max-output-tokens",
  "ollama-max-prompt-chars",
  "target-seniority-levels",
  "maximum-required-years",
  "willing-to-apply-to-stretch-roles",
  "management-roles-allowed",
];

const api = {
  async get(path) {
    const response = await fetch(path);
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || `Request failed (${response.status})`);
    }
    return response.json();
  },
  async getWithMeta(path) {
    const response = await fetch(path);
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || `Request failed (${response.status})`);
    }
    return {
      data: await response.json(),
      total: Number(response.headers.get("X-Job-Tracker-Total") || 0),
      page: Number(response.headers.get("X-Job-Tracker-Page") || 0),
      pageSize: Number(response.headers.get("X-Job-Tracker-Page-Size") || 0),
    };
  },
  async getOutcome(path) {
    const response = await fetch(path);
    const data = await response.json().catch(() => ({}));
    return { ok: response.ok, status: response.status, data };
  },
  async send(path, method, body) {
    const response = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || "Request failed");
    }
    return response.json();
  },
  async sendOutcome(path, method, body) {
    const response = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    return { ok: response.ok, status: response.status, data };
  },
  async upload(path, formData) {
    const response = await fetch(path, { method: "POST", body: formData });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || "Upload failed");
    }
    return response.json();
  },
};

let historicalApplicationImport = null;

function renderHistoricalApplicationOutcomes(result) {
  const target = document.getElementById("historical-application-outcomes");
  if (!target) return;
  const counts = Object.entries(result.counts || {}).map(([key, count]) => `${key.replaceAll("_", " ")}: ${count}`).join(" · ");
  const details = (result.outcomes || []).map((item) => `${item.outcome}: ${item.title || item.url || "record"}${item.reason ? ` (${item.reason})` : ""}`);
  target.innerHTML = `<strong>${result.preview ? "Preview only" : "Recorded"}</strong>${counts ? ` — ${escapeHtml(counts)}` : ""}<br>${details.map(escapeHtml).join("<br>")}`;
}

async function readHistoricalApplicationCsv() {
  const file = document.getElementById("historical-application-csv")?.files?.[0];
  if (!file) return "";
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("CSV could not be read."));
    reader.readAsText(file);
  });
}

async function previewHistoricalApplications() {
  try {
    const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
    if (!profileId) throw new Error("Select an applicant before importing application history.");
    const record = {
      url: value("historical-application-url"), company: value("historical-application-company"),
      title: value("historical-application-title"), date_applied: value("historical-application-date"),
    };
    const csv = await readHistoricalApplicationCsv();
    if (!csv && !record.url && !record.company && !record.title) throw new Error("Enter a record or choose a CSV file.");
    const records = Object.values(record).some(Boolean) ? [record] : [];
    historicalApplicationImport = { candidate_profile_id: profileId, workflow: state.discoveryWorkflow || "software", records, csv };
    const result = await api.send("/api/applications/import-history", "POST", { ...historicalApplicationImport, preview: true });
    renderHistoricalApplicationOutcomes(result);
    const confirm = document.getElementById("historical-application-confirm");
    if (confirm) confirm.hidden = !Object.keys(result.counts || {}).some((key) => ["matched_existing", "new_imported"].includes(key));
  } catch (error) { toast(error.message); }
}

async function confirmHistoricalApplications() {
  if (!historicalApplicationImport) return;
  try {
    const result = await api.send("/api/applications/import-history", "POST", { ...historicalApplicationImport, preview: false, confirm_apply: true });
    renderHistoricalApplicationOutcomes(result);
    historicalApplicationImport = null;
    const confirm = document.getElementById("historical-application-confirm");
    if (confirm) confirm.hidden = true;
    await Promise.all([loadAll(), loadDiscoveryInbox(true), loadHistoricalDuplicateMatches()]);
  } catch (error) { toast(error.message); }
}

async function loadHistoricalDuplicateMatches() {
  const target = document.getElementById("historical-duplicate-matches");
  const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
  if (!target || !profileId) return;
  try {
    const matches = await api.get(`/api/applications/duplicate-matches?candidate_profile_id=${encodeURIComponent(profileId)}`);
    if (!matches.length) { target.innerHTML = ""; return; }
    target.innerHTML = `<hr><strong>Possible duplicate applications requiring a decision</strong>${matches.map((match) => `
      <div class="duplicate-match" data-duplicate-match="${Number(match.id)}">
        <p>${escapeHtml(match.imported.company)} — ${escapeHtml(match.imported.title)}<br>Imported application: ${escapeHtml(match.application_date)} · <a href="${escapeHtml(match.imported.url)}" target="_blank" rel="noopener">source</a><br>Possible existing vacancy: ${escapeHtml(match.existing.company)} — ${escapeHtml(match.existing.title)} · <a href="${escapeHtml(match.existing.url)}" target="_blank" rel="noopener">source</a></p>
        <button class="button ghost" type="button" data-duplicate-resolution="same_vacancy" data-match-id="${Number(match.id)}">Same vacancy — mark original Applied</button>
        <button class="button ghost" type="button" data-duplicate-resolution="different_vacancy" data-match-id="${Number(match.id)}">Different vacancy — release original</button>
      </div>`).join("")}`;
    target.querySelectorAll("[data-duplicate-resolution]").forEach((button) => button.addEventListener("click", () => resolveHistoricalDuplicateMatch(button.dataset.matchId, button.dataset.duplicateResolution)));
  } catch (error) { target.textContent = error.message; }
}

async function resolveHistoricalDuplicateMatch(matchId, resolution) {
  const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
  try {
    await api.send(`/api/applications/duplicate-matches/${encodeURIComponent(matchId)}/resolve`, "POST", { candidate_profile_id: profileId, resolution });
    toast(resolution === "same_vacancy" ? "Original vacancy marked Applied for this applicant." : "Original vacancy released as a separate vacancy.");
    await Promise.all([loadHistoricalDuplicateMatches(), loadAll({ skipProfiles: true }), loadDiscoveryInbox(true)]);
  } catch (error) { toast(error.message); }
}

document.addEventListener("DOMContentLoaded", () => {
  organizeWorkspaceDom();
  setPrimaryWorkspace("discover");
  applyAppearance();
  document.getElementById("toggle-theme")?.addEventListener("click", () => { state.appearance = state.appearance === "light" ? "dark" : "light"; try { localStorage.setItem("jobTracker.appearance", state.appearance); } catch (_) { /* storage may be disabled */ } applyAppearance(); });
  document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", switchTab));
  document.getElementById("global-applicant-selector")?.addEventListener("change", (event) => {
    const profileId = event.target.value;
    if (!profileId || String(profileId) === String(state.selectedCandidateProfileId || "")) return;
    void selectCandidateProfile(profileId);
  });
  document.querySelectorAll("[data-discovery-view]").forEach((button) => {
    button.addEventListener("click", () => setDiscoverySection(button.dataset.discoveryView));
  });
  document.getElementById("job-form").addEventListener("submit", saveJob);
  document.getElementById("profile-form").addEventListener("submit", saveProfile);
  document.getElementById("discovery-form").addEventListener("submit", searchDiscovery);
  document.getElementById("discovery-stop")?.addEventListener("click", stopProgressiveDiscoverySearch);
  document.getElementById("discovery-workflow")?.addEventListener("change", () => {
    applyDiscoveryWorkflow(value("discovery-workflow"), { reset: true });
    handleDiscoveryControlsChanged();
  });
  document.getElementById("saved-search-form").addEventListener("submit", saveSavedSearch);
  document.getElementById("new-saved-search").addEventListener("click", () => toggleSavedSearchForm(true));
  document.getElementById("cancel-saved-search").addEventListener("click", () => toggleSavedSearchForm(false));
  document.getElementById("refresh-saved-searches").addEventListener("click", loadSavedSearches);
  document.getElementById("refresh-discovery-inbox").addEventListener("click", () => loadDiscoveryInbox(true));
  document.getElementById("inbox-audit-history")?.addEventListener("click", auditDiscoveryHistory);
  document.getElementById("inbox-reassess-history")?.addEventListener("click", reEvaluateDiscoveryHistory);
  ["save", "skip", "applied"].forEach((action) => document.getElementById(`inbox-bulk-${action}`)?.addEventListener("click", () => bulkInboxAction(action)));
  document.getElementById("open-all-discovered")?.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="discovery"]')?.click();
    setDiscoverySection("inbox");
    loadDiscoveryInbox(true);
  });
  document.getElementById("open-all-processed-applications")?.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="tracker"]')?.click();
    setValue("status-filter", "");
    void loadApplicationsHistory({ page: 0 });
  });
  document.getElementById("open-applied-applications")?.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="tracker"]')?.click();
    const filter = document.getElementById("status-filter");
    if (filter) filter.value = "Applied";
    void loadApplicationsHistory({ page: 0 });
  });
  ["saved", "skipped"].forEach((status) => document.getElementById(`open-${status}-applications`)?.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="tracker"]')?.click();
    const filter = document.getElementById("status-filter");
    if (filter) filter.value = status === "skipped" ? "Skipped" : "Saved";
    void loadApplicationsHistory({ page: 0 });
  }));
  document.getElementById("open-ready-applications")?.addEventListener("click", () => {
    document.querySelector('.tab[data-tab="discovery"]')?.click();
    state.discoveryInboxCategory = "ready_to_apply";
    state.discoveryInboxSearchId = "";
    state.discoveryInboxPage = 0;
    state.discoveryInboxJobs = [];
    setDiscoverySection("inbox");
    loadDiscoveryInbox(true);
  });
  document.getElementById("toggle-discovery-scheduler").addEventListener("click", toggleDiscoveryScheduler);
  document.getElementById("refresh-discovery-task-status")?.addEventListener("click", loadDiscoveryTaskStatus);
  document.getElementById("csv-import-form").addEventListener("submit", importCsv);
  document.getElementById("historical-application-preview")?.addEventListener("click", previewHistoricalApplications);
  document.getElementById("historical-application-confirm")?.addEventListener("click", confirmHistoricalApplications);
  document.getElementById("discovery-test-sources").addEventListener("click", testJobSources);
  document.getElementById("discovery-recalculate-distances")?.addEventListener("click", recalculateDiscoveryDistances);
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-find-workplace-job]");
    if (button) findWorkplaceForJob(button.dataset.findWorkplaceJob);
  });
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-confirm-workplace]");
    if (button) confirmWorkplace(button.dataset.confirmWorkplace);
  });
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-inbox-evidence]");
    if (button) openInboxEvidence(button.dataset.inboxEvidence);
  });
  document.getElementById("discovery-re-evaluate")?.addEventListener("click", reEvaluateDiscoveryHistory);
  document.getElementById("qa-reset")?.addEventListener("click", resetQASession);
  document.getElementById("save-current-discovery-search").addEventListener("click", saveCurrentDiscoverySearch);
  document.getElementById("refresh-shortlist").addEventListener("click", loadAll);
  document.getElementById("toggle-advanced-features")?.addEventListener("click", toggleAdvancedFeatures);
  document.getElementById("refresh-preparation-queue")?.addEventListener("click", loadPreparationQueue);
  document.getElementById("close-tailoring-studio")?.addEventListener("click", closeTailoringStudio);
  document.getElementById("tailoring-new-revision")?.addEventListener("click", createTailoringRevision);
  document.getElementById("tailoring-apply")?.addEventListener("click", applyTailoringEdit);
  document.getElementById("tailoring-leave-unchanged")?.addEventListener("click", leaveTailoringUnchanged);
  document.getElementById("tailoring-ai-improve")?.addEventListener("click", improveTailoringEdit);
  document.getElementById("tailoring-ai-cancel")?.addEventListener("click", cancelTailoringImprove);
  document.getElementById("tailoring-approve")?.addEventListener("click", approveTailoringDraft);
  document.getElementById("tailoring-revert-original")?.addEventListener("click", revertTailoringOriginal);
  document.getElementById("refresh-keyword-memory")?.addEventListener("click", loadKeywordMemory);
  document.getElementById("preparation-status-filter")?.addEventListener("change", loadPreparationQueue);
  document.getElementById("generate").addEventListener("click", generateMaterials);
  document.getElementById("analyse-resume-match").addEventListener("click", analyseResumeMatch);
  document.getElementById("generate-local-draft").addEventListener("click", generateLocalDraft);
  document.getElementById("rescore-current").addEventListener("click", rescoreCurrent);
  document.getElementById("rescore-all").addEventListener("click", rescoreAll);
  document.getElementById("reset-form").addEventListener("click", resetForm);
  document.getElementById("copy-output").addEventListener("click", copyOutput);
  document.getElementById("extract-description").addEventListener("click", extractDescription);
  document.getElementById("extract-url").addEventListener("click", extractUrl);
  document.getElementById("edit-job-dialog-form")?.addEventListener("submit", saveEditDialog);
  document.getElementById("copy-follow-up-dialog")?.addEventListener("click", () => copyElement("follow-up-dialog-message"));
  document.querySelectorAll("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => document.getElementById(button.dataset.closeDialog)?.close()));
  document.getElementById("profile-test-location").addEventListener("click", testAndSaveLocation);
  document.getElementById("resume-upload").addEventListener("change", uploadResume);
  document.getElementById("cover-letter-template-upload").addEventListener("change", uploadCoverLetterTemplate);
  document.getElementById("check-for-updates")?.addEventListener("click", checkForUpdates);
  document.getElementById("exit-job-tracker")?.addEventListener("click", exitJobTracker);
  document.getElementById("new-candidate-profile").addEventListener("click", () => showCandidateProfileForm());
  document.getElementById("cancel-candidate-profile").addEventListener("click", hideCandidateProfileForm);
  document.getElementById("candidate-profile-form").addEventListener("submit", saveCandidateProfile);
  document.getElementById("discovery-view-cards").addEventListener("click", () => setDiscoveryView("cards"));
  document.getElementById("discovery-view-table").addEventListener("click", () => setDiscoveryView("table"));
  document.getElementById("discovery-filter-toggle").addEventListener("click", toggleDiscoveryFilters);
  document.getElementById("discovery-clear-filters").addEventListener("click", clearDiscoveryFilters);
  document.getElementById("discovery-filter-show-all")?.addEventListener("click", showAllFetchedDiscoveryJobs);
  document.getElementById("fast-apply-open")?.addEventListener("click", openFastApply);
  document.getElementById("fast-apply-close")?.addEventListener("click", () => { document.querySelector('.primary-nav [data-workspace="discover"]')?.click(); });
  applyAdvancedFeaturesVisibility();
  ["search", "status-filter", "sort-by"].forEach((id) => {
    document.getElementById(id)?.addEventListener("input", () => refreshApplicationsHistory());
    document.getElementById(id)?.addEventListener("change", () => refreshApplicationsHistory());
  });
  document.getElementById("applications-previous")?.addEventListener("click", () => loadApplicationsHistory({ page: Math.max(0, state.applicationsHistoryPage - 1) }));
  document.getElementById("applications-next")?.addEventListener("click", () => loadApplicationsHistory({ page: state.applicationsHistoryPage + 1 }));
  [
    "discovery-sort-mode",
    "discovery-date-window",
    "discovery-per-source-cap",
    "discovery-new-matching-target",
    "discovery-seniority",
    "discovery-maximum-years",
    "discovery-remote-preference",
    "discovery-bypass-cache",
    "discovery-keywords",
    "discovery-location",
    "discovery-distance-origin",
    "discovery-filter-salary-min",
    "discovery-filter-max-distance",
    "discovery-filter-overall-score-min",
    "discovery-filter-posted-within",
    "discovery-filter-remote",
    "discovery-filter-source",
    "discovery-filter-job-field",
    "discovery-filter-seniority",
    "discovery-filter-known-salary",
    "discovery-filter-known-location",
    "discovery-filter-exact-date",
    "discovery-filter-company",
    "discovery-filter-title-keywords",
  ].forEach((id) => {
    const element = document.getElementById(id);
    if (!element) return;
    element.addEventListener("input", handleDiscoveryControlsChanged);
    element.addEventListener("change", handleDiscoveryControlsChanged);
  });
  document.getElementById("discovery-search-depth").addEventListener("change", () => {
    syncDiscoveryDepthDefaults();
    handleDiscoveryControlsChanged();
  });
  applyDiscoverySearchDefaults();
  setDiscoveryControlsEnabled(false);
  // Inbox is the useful first paint.  Do not hydrate every job, document and
  // workspace just to show the first 20 applicant-scoped vacancies.
  void loadCandidateProfiles({ loadDocuments: false }).then(() => loadDiscoveryInbox(true));
  loadQAStatus();
});

async function loadQAStatus() {
  try {
    const status = await api.get("/api/qa/status");
    const banner = document.getElementById("qa-session-banner");
    if (!banner) return;
    banner.hidden = !status.active;
    if (status.active) setText("qa-session-message", `${status.message} Port ${status.port}; database ${status.database_path}`);
  } catch (_) { /* compatibility with older installations */ }
}

async function resetQASession() {
  try {
    const status = await api.get("/api/qa/status");
    if (!status.active || !String(status.data_dir || "").includes("QA Session")) {
      toast("Reset blocked: this server is not running an isolated QA Session.");
      await loadQAStatus();
      return;
    }
    if (!window.confirm("Reset only this disposable QA session? Production data will not be touched.")) return;
    await api.send("/api/qa/reset", "POST", {});
    toast("Disposable QA session reset");
    await loadAll();
  } catch (error) { toast(error.message); }
}

async function exitJobTracker() {
  const button = document.getElementById("exit-job-tracker");
  if (!window.JOB_TRACKER_EXIT_TOKEN || !window.confirm("Exit Job Tracker? Unsaved changes will not be submitted.")) return;
  button.disabled = true;
  try {
    const response = await fetch("/api/app/exit", { method: "POST", headers: { "X-Job-Tracker-Exit-Token": window.JOB_TRACKER_EXIT_TOKEN } });
    if (!response.ok) throw new Error("The local application could not be stopped safely.");
    button.textContent = "Shutdown requested; waiting for exit…";
    window.setTimeout(() => {
      if (document.body.contains(button) && button.textContent.includes("waiting for exit")) {
        button.disabled = false;
        button.textContent = "Exit Job Tracker";
        toast("Shutdown was requested but the application did not confirm exit. Check the Job Tracker window before trying again.");
      }
    }, 5000);
  } catch (error) {
    button.disabled = false;
    toast(error.message);
  }
}

async function checkForUpdates() {
  const button = document.getElementById("check-for-updates");
  if (button) { button.disabled = true; button.textContent = "Checking…"; }
  try {
    const result = await api.get("/api/updates");
    if (result.update_available && result.url) {
      toast(`Update ${result.latest_version} is available. Open GitHub Releases to review and download it.`);
      window.open(result.url, "_blank", "noopener,noreferrer");
    } else if (result.status === "unavailable") {
      toast("Update check is unavailable right now.");
    } else {
      toast(`Job Tracker ${result.current_version} is up to date.`);
    }
  } catch (error) {
    toast(`Update check failed: ${error.message}`);
  } finally {
    if (button) { button.disabled = false; button.textContent = "Check for updates"; }
  }
}

function applyAdvancedFeaturesVisibility() {
  document.querySelectorAll(".advanced-feature").forEach((element) => { element.hidden = !state.advancedFeatures; });
  const toggle = document.getElementById("toggle-advanced-features");
  if (toggle) {
    toggle.setAttribute("aria-pressed", state.advancedFeatures ? "true" : "false");
    toggle.textContent = state.advancedFeatures ? "Hide advanced features" : "Advanced features";
  }
}

function toggleAdvancedFeatures() {
  state.advancedFeatures = !state.advancedFeatures;
  try { localStorage.setItem("jobTracker.advancedFeatures", String(state.advancedFeatures)); } catch (_) { /* storage may be disabled */ }
  applyAdvancedFeaturesVisibility();
  renderPipelineDashboard(state.jobs);
}

function setDiscoverySection(view) {
  const selected = view === "inbox" ? "inbox" : "discover";
  setPrimaryWorkspace(selected);
  if (selected === "inbox") loadDiscoveryInbox(true);
}

async function loadAll({ skipProfiles = false, lightweight = false } = {}) {
  const loadToken = ++state.loadToken;
  const loadStart = performance.now();
  performance.mark("job-tracker-loadAll-start");
  try {
    const profilesPromise = skipProfiles ? Promise.resolve(false) : loadCandidateProfiles({ reloadPanelsOnSelectionChange: !lightweight });
    const profileQuery = state.selectedCandidateProfileId ? `?candidate_profile_id=${encodeURIComponent(state.selectedCandidateProfileId)}${lightweight ? "&lightweight=1" : ""}` : (lightweight ? "?lightweight=1" : "");
    const [jobs, dashboard, profile, systemHealth, evidence] = await Promise.all([
      api.get(`/api/jobs${profileQuery}`),
      api.get(`/api/dashboard${profileQuery}`),
      api.get("/api/profile"),
      api.get("/api/health").catch((error) => ({ status: "error", summary: error.message })),
      api.get("/api/evidence").catch(() => []),
    ]);
    const shortlist = await api.get("/api/shortlist");
    await profilesPromise;
    if (loadToken !== state.loadToken) return;
    state.jobs = jobs;
    state.discoveryInboxJobs = jobs.filter((job) => job.discovery_first_seen_at);
    state.profile = profile;
    state.evidence = evidence;
    state.shortlist = shortlist;
    state.systemHealth = systemHealth;
    renderDashboard(dashboard);
    renderPipelineDashboard(jobs);
    renderDiscoveryInbox(state.discoveryInboxJobs);
    renderProfile(profile);
    renderCandidateProfiles();
    void loadHistoricalDuplicateMatches();
    const selectedProfile = state.candidateProfiles.find((candidate) => String(candidate.id) === String(state.selectedCandidateProfileId));
    const applicantLabel = document.getElementById("applications-selected-applicant");
    if (applicantLabel) applicantLabel.textContent = selectedProfile ? `Applicant: ${selectedProfile.name || selectedProfile.display_name || `Profile ${selectedProfile.id}`}` : "Applicant: legacy shared history";
    const appliedCount = document.getElementById("applications-applied-count");
    if (appliedCount) appliedCount.textContent = String(jobs.filter((job) => (job.applicant_status || job.status) === "Applied").length);
    const readyCount = document.getElementById("applications-ready-count");
    if (readyCount && state.selectedCandidateProfileId) {
      api.get(`/api/discovery/inbox/counts?candidate_profile_id=${encodeURIComponent(state.selectedCandidateProfileId)}`).then((counts) => { readyCount.textContent = String(counts.ready_to_apply ?? 0); }).catch(() => { readyCount.textContent = "—"; });
     }
    renderTemplateStatus(profile);
    renderOllamaHealth({ status: "loading", summary: "Checking local AI status…" });
    renderEvidenceLibrary(evidence);
    renderJobs();
    // Keep the initial beta screen clean. Persisted search history is retained,
    // but a prior applicant's cached results are never shown automatically.
    renderShortlist();
    // These package/memory surfaces are unrelated to the initial Discovery view.
    // Load them after the useful page is painted instead of blocking category access.
    void Promise.all([loadPreparationQueue(), hydrateGenerationSelections(), loadKeywordMemory()]);
    void api.get("/api/ollama/health").then(renderOllamaHealth).catch((error) => renderOllamaHealth({ status: "error", summary: error.message }));
    state.lastLoadAllMs = Math.round(performance.now() - loadStart);
    performance.mark("job-tracker-loadAll-end");
    performance.measure("job-tracker-loadAll", { start: "job-tracker-loadAll-start", end: "job-tracker-loadAll-end" });
  } catch (error) {
    toast(error.message);
  }
}

function workplaceSearchLabel(run) {
  const date = run.created_at ? new Date(run.created_at.replace(" ", "T") + (run.created_at.endsWith("Z") ? "" : "Z")).toLocaleString() : "Saved search";
  const keywords = run.keywords || "saved keywords unavailable";
  const occupation = run.occupation || run.workflow || "occupation unavailable";
  return `${date} · ${run.applicant_name || "Applicant"} · ${keywords} · ${occupation} · ${Number(run.actionable_count || 0)} actionable`;
}

function renderWorkplaceSearchRuns() {
  const wrapper = document.getElementById("workplace-enrichment-selector");
  const select = document.getElementById("workplace-enrichment-search");
  const status = document.getElementById("workplace-enrichment-selection-status");
  if (!wrapper || !select) return;
  const runs = state.workplaceEnrichmentRuns || [];
  wrapper.hidden = !runs.length;
  select.innerHTML = runs.length ? runs.map((run) => `<option value="${escapeAttribute(run.search_id)}">${escapeHtml(workplaceSearchLabel(run))}</option>`).join("") : `<option value="">No completed search runs found</option>`;
  if (state.workplaceEnrichmentSearchId && runs.some((run) => run.search_id === state.workplaceEnrichmentSearchId)) select.value = state.workplaceEnrichmentSearchId;
  const run = runs.find((item) => item.search_id === select.value) || runs[0];
  if (run) {
    state.workplaceEnrichmentSearchId = run.search_id;
    state.workplaceEnrichmentSearch = run;
    select.value = run.search_id;
    if (status) status.textContent = `${run.actionable_count + (run.review_count || 0)} jobs selected · ${run.precise_workplace_count || 0} precise workplaces · ${run.needs_workplace_enrichment || 0} need enrichment.`;
  } else if (status) status.textContent = "Run a search first, or restore a completed search run.";
}

async function loadWorkplaceSearchRuns() {
  const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
  if (!profileId) return;
  const loadToken = ++state.workplaceSearchLoadToken;
  try {
    const runs = await api.get(`/api/discovery/inbox/search-runs?candidate_profile_id=${encodeURIComponent(profileId)}`);
    if (loadToken !== state.workplaceSearchLoadToken || String(profileId) !== String(state.selectedCandidateProfileId || value("discovery-profile") || "")) return;
    state.workplaceEnrichmentRuns = Array.isArray(runs) ? runs : [];
    if (!state.workplaceEnrichmentSearchId || !state.workplaceEnrichmentRuns.some((run) => run.search_id === state.workplaceEnrichmentSearchId)) {
      state.workplaceEnrichmentSearchId = state.workplaceEnrichmentRuns[0]?.search_id || "";
    }
    renderWorkplaceSearchRuns();
  } catch (error) {
    state.workplaceEnrichmentRuns = [];
    const status = document.getElementById("workplace-enrichment-selection-status");
    if (status) status.textContent = `Saved search runs unavailable: ${error.message}`;
  }
}

function selectWorkplaceSearchRun(searchId) {
  const run = (state.workplaceEnrichmentRuns || []).find((item) => item.search_id === String(searchId));
  if (!run) return;
  state.workplaceEnrichmentSearchId = run.search_id;
  state.workplaceEnrichmentSearch = run;
  state.workplaceEnrichmentOffset = 0;
  state.workplaceEnrichmentNextOffset = 0;
  state.workplaceEnrichmentHasMore = false;
  const preview = document.getElementById("workplace-enrichment-preview");
  if (preview) {
    preview.classList.add("empty");
    preview.textContent = "Workplace enrichment preview details will appear here.";
  }
  renderWorkplaceSearchRuns();
}

async function loadCandidateProfiles({ reloadPanelsOnSelectionChange = false, loadDocuments = true } = {}) {
  state.candidateProfilesStatus = "loading";
  state.candidateProfilesError = "";
  renderCandidateProfiles();
  const selectedAtStart = state.selectedCandidateProfileId;
  try {
    const profiles = await api.get("/api/candidate-profiles");
    state.candidateProfiles = Array.isArray(profiles) ? profiles : [];
    // A profile response can complete after the user (or a restoring panel)
    // has selected an applicant.  Only apply the fallback selection when the
    // selection is still the one observed before the request started.
    const selectionChangedWhileLoading = String(state.selectedCandidateProfileId || "") !== String(selectedAtStart || "");
    if (!selectionChangedWhileLoading && !state.candidateProfiles.some((profile) => String(profile.id) === String(state.selectedCandidateProfileId))) {
      const next = state.candidateProfiles[0] ? String(state.candidateProfiles[0].id) : "";
      if (next !== String(state.selectedCandidateProfileId || "")) invalidateFastApplyQueue();
      state.selectedCandidateProfileId = next;
      if (next) {
        try { localStorage.setItem("jobTracker.selectedCandidateProfileId", next); } catch (_) { /* storage may be disabled */ }
      }
    }
    state.candidateProfilesStatus = "ready";
    renderCandidateProfiles();
    const selectedProfile = state.candidateProfiles.find((profile) => String(profile.id) === String(state.selectedCandidateProfileId));
    if (selectedProfile) {
      const selectedWorkflow = selectedProfile.workflow === "ece" ? "ece" : "software";
      applyDiscoveryWorkflow(selectedWorkflow, { reset: selectedAtStart !== state.selectedCandidateProfileId });
      await loadApplicantDiscoveryPreferences(state.selectedCandidateProfileId, selectedWorkflow);
    }
    if (selectedProfile && (selectedAtStart !== state.selectedCandidateProfileId || !String(value("discovery-distance-origin") || "").trim())) {
      setValue("discovery-distance-origin", selectedProfile.commute_origin_input || "");
    }
    if (loadDocuments && state.selectedCandidateProfileId) await renderCandidateProfileDocuments();
    if (reloadPanelsOnSelectionChange && selectedAtStart !== state.selectedCandidateProfileId) {
      void loadAll({ skipProfiles: true });
    }
    return true;
  } catch (error) {
    state.candidateProfilesStatus = "error";
    state.candidateProfilesError = error.message || "Candidate profiles could not be loaded.";
    renderCandidateProfiles();
    return false;
  }
}

async function retryCandidateProfiles() {
  await loadCandidateProfiles({ reloadPanelsOnSelectionChange: true });
}

async function loadPreparationQueue() {
  const target = document.getElementById("preparation-queue");
  if (!target) return;
  state.preparationPreviewEpoch += 1;
  try {
    const status = value("preparation-status-filter");
    state.preparationQueue = await api.get(`/api/preparation/queue${status ? `?status=${encodeURIComponent(status)}` : ""}`);
    // Queue refreshes can replace package artifact paths after regeneration. Do not
    // keep displaying a preview fetched from the previous package version.
    state.preparationPreviews = {};
    renderPreparationQueue();
  } catch (error) { target.textContent = error.message; }
}

function tailoringSelectionSnapshot() {
  return {
    selectedKeywordKey: state.tailoring.selectedKeyword?.key || "",
    selectedParagraphIndex: state.tailoring.selectedParagraph?.paragraph_index ?? null,
  };
}

async function openTailoringStudio(jobId, profileId, resumeId, options = {}) {
  const studio = document.getElementById("tailoring-studio");
  const error = document.getElementById("tailoring-studio-error");
  if (!studio) return;
  const previous = options.preserveSelection ? tailoringSelectionSnapshot() : {};
  studio.hidden = false;
  if (error) { error.hidden = true; error.textContent = ""; }
  document.getElementById("tailoring-studio-subtitle").textContent = "Loading the selected résumé and job requirements…";
  if (!options.preserveSelection) studio.scrollIntoView({ behavior: "smooth", block: "start" });
  const requestStarted = performance.now();
  try {
    const data = await api.get(`/api/tailoring/${jobId}/workspace?candidate_profile_id=${encodeURIComponent(profileId)}&resume_id=${encodeURIComponent(resumeId)}`);
    data.timings_ms = { ...(data.timings_ms || {}), frontend_workspace_request: Number((performance.now() - requestStarted).toFixed(2)) };
    const persistedOperationState = data.draft?.status === "approved" ? "approved" : (options.operationState || "idle");
    state.tailoring = { draftId: data.draft.id, jobId, profileId, resumeId, data, selectedParagraph: null, selectedKeyword: null, aiImproveJobId: null, operationState: persistedOperationState, statusMessage: options.statusMessage || "" };
    const renderStarted = performance.now();
    renderTailoringStudio();
    data.timings_ms.frontend_rerender = Number((performance.now() - renderStarted).toFixed(2));
    console.debug("[Tailoring Studio timing]", data.timings_ms);
    if (previous.selectedKeywordKey) selectTailoringRequirement(previous.selectedKeywordKey);
    if (previous.selectedParagraphIndex !== null && previous.selectedParagraphIndex !== undefined) selectTailoringParagraph(previous.selectedParagraphIndex, { preserveStatus: true });
    if (options.statusMessage) {
      state.tailoring.statusMessage = options.statusMessage;
      document.getElementById("tailoring-edit-status").textContent = options.statusMessage;
    }
    renderTailoringEditor();
  } catch (requestError) {
    if (error) { error.hidden = false; error.textContent = requestError.message; }
  }
}

async function createTailoringRevision() {
  const tailoring = state.tailoring;
  if (!tailoring.draftId || tailoring.data?.draft?.status !== "approved" || tailoring.revisionBusy) return;
  tailoring.revisionBusy = true;
  tailoring.statusMessage = "Creating a new editable revision…";
  renderTailoringStudio();
  try {
    const result = await api.send(`/api/tailoring/drafts/${tailoring.draftId}/new-revision`, "POST", {});
    await openTailoringStudio(tailoring.jobId, tailoring.profileId, tailoring.resumeId, {
      preserveSelection: true,
      statusMessage: result.message || "New editable résumé revision created.",
    });
  } catch (error) {
    tailoring.statusMessage = `Failed to create new revision: ${error.message}`;
    renderTailoringStudio();
    const status = document.getElementById("tailoring-edit-status");
    if (status) status.textContent = tailoring.statusMessage;
  } finally {
    tailoring.revisionBusy = false;
    if (tailoring.data) renderTailoringStudio();
  }
}

function closeTailoringStudio() {
  const studio = document.getElementById("tailoring-studio");
  if (studio) studio.hidden = true;
  state.tailoring = { draftId: null, jobId: null, profileId: null, resumeId: null, data: null, selectedParagraph: null, selectedKeyword: null, aiImproveJobId: null, operationState: "idle", statusMessage: "", revisionBusy: false };
}

function tailoringTitle(value) {
  return String(value || "Requirement").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function buildTailoringRequirementGroups(records) {
  const groups = new Map();
  records.forEach((item, index) => {
    const key = item.parent_normalized || item.parent_keyword || item.normalized || item.keyword || `requirement-${index}`;
    if (!groups.has(key)) groups.set(key, { key, members: [], indices: [], terms: new Set(), suggestions: new Map() });
    const group = groups.get(key);
    group.members.push(item); group.indices.push(index);
    [item.keyword, ...(item.alternative_terms || [])].filter(Boolean).forEach((term) => group.terms.add(term));
    (item.suggested_bullets || []).forEach((bullet) => {
      const existing = group.suggestions.get(bullet.paragraph_index);
      if (!existing || Number(bullet.relevance_score ?? 0) > Number(existing.relevance_score ?? 0)) group.suggestions.set(bullet.paragraph_index, bullet);
    });
  });
  const importanceRank = { required: 4, preferred: 3, responsibility: 2, unclassified: 1 };
  return [...groups.values()].map((group) => {
    const representative = [...group.members].sort((a, b) => {
      const statusRank = { matched: 4, exact: 4, equivalent: 4, partial: 3, related: 3, missing: 1 };
      return (statusRank[b.match_type] || 0) - (statusRank[a.match_type] || 0) || (importanceRank[b.requirement_type] || 0) - (importanceRank[a.requirement_type] || 0);
    })[0];
    const matched = group.members.some((item) => ["matched", "exact", "equivalent"].includes(item.match_type));
    const partial = !matched && (group.members.some((item) => ["partial", "related"].includes(item.match_type)) || group.suggestions.size > 0);
    group.primary = representative;
    group.primaryKeyword = representative?.keyword || [...group.terms][0] || "Requirement";
    group.keyword = group.primaryKeyword;
    group.normalized = representative?.parent_normalized || representative?.normalized || group.key;
    group.parent_keyword = representative?.parent_keyword || representative?.semantic_group || group.primaryKeyword;
    group.match_type = matched ? "matched" : partial ? "partial" : "missing";
    group.statusLabel = matched ? "Matched" : partial ? "Partial" : "Missing";
    group.requirement_type = group.members.reduce((best, item) => (importanceRank[item.requirement_type] || 0) > (importanceRank[best] || 0) ? item.requirement_type : best, "unclassified");
    group.user_override = group.members.find((item) => item.user_override === "not_a_requirement")?.user_override || "";
    group.alternative_terms = [...group.terms];
    group.independentTerms = group.alternative_terms.filter((term) => /messaging|queue|kafka|rabbitmq|kinesis|sqs|pub.?sub|cloud|aws|gcp|azure/i.test(`${group.parent_keyword} ${term}`));
    group.source_evidence = [...new Set(group.members.flatMap((item) => item.source_evidence || []))];
    group.source_sections = [...new Set(group.members.flatMap((item) => item.source_sections || []))];
    group.evidence = [...group.members].sort((a, b) => (b.evidence ? 1 : 0) - (a.evidence ? 1 : 0)).find((item) => item.evidence)?.evidence || "";
    group.source_section = group.members.find((item) => item.evidence)?.source_section || "Résumé";
    group.suggested_bullets = [...group.suggestions.values()].sort((a, b) => Number(b.relevance_score ?? 0) - Number(a.relevance_score ?? 0) || Number(a.paragraph_index ?? 0) - Number(b.paragraph_index ?? 0));
    group.relatedEvidence = group.evidence ? "" : group.suggested_bullets[0]?.text || "";
    group.memory = group.members.find((item) => item.skill_memory?.status && item.skill_memory.status !== "unknown")?.skill_memory || representative?.skill_memory || {};
    return group;
  });
}

function renderTailoringStudio() {
  const data = state.tailoring.data;
  if (!data) return;
  const draft = data.draft || {};
  const approved = draft.status === "approved";
  const versionStatus = document.getElementById("tailoring-version-status");
  if (versionStatus) {
    versionStatus.innerHTML = approved
      ? `<strong>${escapeHtml(draft.version_label || `Version ${draft.revision_number || 1}`)} · Approved and locked</strong><p class="muted helper">This version is immutable and remains in its application package. Create a new revision to make further changes.</p>`
      : `<strong>${escapeHtml(draft.version_label || `Version ${draft.revision_number || 1}`)} · Draft · Not yet approved</strong><p class="muted helper">Edits remain in this draft until you explicitly approve them for the application package.</p>`;
  }
  const newRevision = document.getElementById("tailoring-new-revision");
  if (newRevision) {
    newRevision.hidden = !approved;
    newRevision.disabled = Boolean(state.tailoring.revisionBusy);
    newRevision.textContent = state.tailoring.revisionBusy ? "Creating revision…" : "Create new revision";
  }
  const history = document.getElementById("tailoring-version-history");
  const versions = draft.versions || [];
  if (history) {
    history.hidden = versions.length < 2;
    history.innerHTML = versions.length < 2 ? "" : `<h3>Version history</h3>${versions.map((version) => `<div class="tailoring-version-row"><strong>${escapeHtml(version.version_label || `Version ${version.revision_number}`)}</strong><span>${escapeHtml(version.status === "approved" ? "Approved and locked" : "Draft · editable")}</span></div>`).join("")}`;
  }
  document.getElementById("tailoring-studio-subtitle").textContent = `${data.job.company || "Employer"} · ${data.job.title || "Role"} · ${data.resume.name || "Selected résumé"}`;
  const original = data.original_keywords || {};
  const current = data.keywords || {};
  const summary = document.getElementById("tailoring-score-summary");
  if (current.available === false || original.available === false) {
    summary.innerHTML = `<p class="risk medium"><strong>Keyword coverage unavailable</strong></p><p>${escapeHtml(current.unavailable_reason || original.unavailable_reason || "The complete job description is not available for this posting.")}</p><p class="muted helper">This is not a 0% result. Edit the job and paste or refresh the original posting, then reopen Tailoring Studio.</p>`;
  } else {
    const delta = Number(current.coverage_improvement_count || 0);
    const activeTotal = Number(current.adjusted_total ?? current.total ?? 0);
    summary.innerHTML = `<div class="tailoring-score-metric"><strong>Original extracted coverage</strong><b>${Number(original.score_percent || 0)}%</b><span>${Number(original.matched_count || 0)}/${Number(original.total || 0)} grouped competencies</span></div><div class="tailoring-score-metric"><strong>Active coverage</strong><b>${Number(current.score_percent || 0)}%</b><span>${Number(current.matched_count || 0)}/${activeTotal} after exclusions</span></div><div class="tailoring-score-metric"><strong>Approved résumé improvement</strong><b>${delta > 0 ? "+" : ""}${delta}</b><span>matched competencies</span></div>${Number(current.excluded_count || 0) ? `<p class="muted helper">${Number(current.excluded_count)} competency${Number(current.excluded_count) === 1 ? "" : "ies"} excluded as not a requirement for this application.</p>` : ""}<p class="muted helper">Keyword coverage is transparent document evidence, not a qualification or ATS score. Experience confirmations do not increase coverage until approved evidence is in the résumé.</p>`;
  }
  const records = current.skill_inventory || [...(current.matched || []), ...(current.related || []), ...(current.missing || [])];
  const groups = buildTailoringRequirementGroups(records);
  state.tailoring.requirementGroups = groups;
  const renderSkillList = (filter = "") => {
    const query = document.getElementById("tailoring-requirement-search")?.value.trim().toLowerCase() || "";
    const visible = groups.filter((group) => {
      const text = [group.parent_keyword, group.primaryKeyword, group.requirement_type, ...group.alternative_terms].join(" ").toLowerCase();
      const filterMatch = filter === "matched" ? group.match_type === "matched" : filter === "review" ? group.match_type !== "matched" && group.user_override !== "not_a_requirement" : true;
      return filterMatch && (!query || text.includes(query));
    });
    document.getElementById("tailoring-keywords").innerHTML = visible.map((group) => {
      const importance = group.requirement_type === "required" ? "Required" : group.requirement_type === "preferred" ? "Preferred" : group.requirement_type === "responsibility" ? "Responsibility" : "Unclassified";
      const excluded = group.user_override === "not_a_requirement";
      const statusClass = group.match_type === "matched" ? "matched" : group.match_type === "partial" ? "partial" : "missing";
      const selected = state.tailoring.selectedKeyword === group ? " selected" : "";
      return `<button class="tailoring-skill tailoring-competency ${statusClass}${selected}" type="button" data-group-key="${escapeAttribute(group.key)}"><span class="tailoring-status-dot" aria-hidden="true"></span><span><strong>${escapeHtml(tailoringTitle(group.parent_keyword || group.primaryKeyword))}</strong><small>${escapeHtml(group.alternative_terms.slice(0, 5).join(" · ") || group.primaryKeyword)}</small></span><span class="tailoring-skill-status">${excluded ? "Excluded" : group.statusLabel} · ${importance}</span></button>`;
    }).join("") || `<p class="muted">No grouped requirements match this view.</p>`;
    document.querySelectorAll("[data-group-key]").forEach((button) => button.addEventListener("click", () => selectTailoringRequirement(button.dataset.groupKey)));
  };
  renderSkillList("all");
  document.getElementById("tailoring-requirement-search")?.addEventListener("input", () => renderSkillList(document.querySelector("[data-tailoring-filter].active")?.dataset.tailoringFilter || "all"));
  document.querySelectorAll("[data-tailoring-filter]").forEach((button) => button.addEventListener("click", () => { document.querySelectorAll("[data-tailoring-filter]").forEach((item) => item.classList.toggle("active", item === button)); renderSkillList(button.dataset.tailoringFilter); }));
  if (state.tailoring.selectedKeyword && groups.some((group) => group.key === state.tailoring.selectedKeyword.key)) renderTailoringRequirementDetail();
  else if (groups.length) selectTailoringRequirement(groups[0].key);
  const bullets = data.bullets || [];
  const bulletList = document.getElementById("tailoring-bullets");
  if (bulletList) {
    bulletList.innerHTML = bullets.map((bullet) => `<button class="tailoring-bullet ${bullet.editable ? "editable" : ""}" type="button" ${bullet.editable ? "" : "disabled"} data-paragraph-index="${bullet.paragraph_index}"><span class="muted">${escapeHtml(bullet.section)}</span><span>${escapeHtml(bullet.text)}</span></button>`).join("") || `<p class="muted">No editable résumé bullets were found in this document.</p>`;
    bulletList.querySelectorAll("[data-paragraph-index]").forEach((button) => button.addEventListener("click", () => selectTailoringParagraph(Number(button.dataset.paragraphIndex))));
  }
  document.getElementById("tailoring-preview-text").textContent = data.preview?.text || "";
  const layout = data.preview?.layout || {};
  document.getElementById("tailoring-layout-status").textContent = layout.available ? (layout.verified ? "Word layout check passed: paragraph lines and page count are unchanged." : "Word layout check found a change. Review the draft before approving it.") : "Preview is approximate until Word layout validation is available.";
  const download = document.getElementById("tailoring-download-draft");
  if (download) { download.href = `/api/tailoring/drafts/${state.tailoring.draftId}/download`; download.hidden = !data.draft?.draft_path; }
  document.getElementById("tailoring-open-preview")?.addEventListener("click", openTailoringDocumentPreview);
  renderTailoringEditor();
}

async function openTailoringDocumentPreview() {
  const dialog = document.getElementById("tailoring-document-preview");
  const mode = document.getElementById("tailoring-preview-mode");
  const frame = document.getElementById("tailoring-preview-pdf");
  const textPreview = document.getElementById("tailoring-preview-text");
  if (!dialog) return;
  if (state.tailoring.previewLoading) return;
  state.tailoring.previewLoading = true;
  const previewButton = document.getElementById("tailoring-open-preview");
  if (previewButton) { previewButton.disabled = true; previewButton.innerHTML = '<span class="spinner" aria-hidden="true"></span> Generating Word preview...'; }
  mode.innerHTML = '<span class="spinner" aria-hidden="true"></span> Generating Word preview...';
  frame.hidden = true;
  textPreview.hidden = true;
  dialog.showModal();
  try {
    const preview = await api.get(`/api/tailoring/drafts/${state.tailoring.draftId}/preview`);
    if (preview.pdf_available) {
      frame.src = `${preview.pdf_url}?v=${Date.now()}`;
      frame.hidden = false;
      mode.textContent = "Rendered from the current draft DOCX through Microsoft Word PDF export.";
    } else {
      textPreview.textContent = preview.text || "No extracted preview is available.";
      textPreview.hidden = false;
      mode.textContent = `Accurate Word rendering is unavailable: ${preview.pdf_reason || "download the DOCX for authoritative formatting."}`;
    }
  } catch (error) {
    textPreview.textContent = "The draft preview could not be loaded.";
    textPreview.hidden = false;
    mode.textContent = error.message;
  } finally {
    state.tailoring.previewLoading = false;
    if (previewButton) { previewButton.disabled = false; previewButton.textContent = "Open draft preview"; }
  }
}

function selectTailoringRequirement(key) {
  const group = (state.tailoring.requirementGroups || buildTailoringRequirementGroups(state.tailoring.data?.keywords?.skill_inventory || [])).find((item) => item.key === key);
  if (!group) return;
  state.tailoring.selectedKeyword = group;
  renderTailoringRequirementDetail();
  document.querySelectorAll("[data-group-key]").forEach((entry) => entry.classList.toggle("selected", entry.dataset.groupKey === key));
  renderTailoringKeywordActions();
}

function renderTailoringRequirementDetail() {
  const target = document.getElementById("tailoring-requirement-detail");
  const group = state.tailoring.selectedKeyword;
  if (!target || !group) return;
  const importance = group.requirement_type === "required" ? "Required" : group.requirement_type === "preferred" ? "Preferred" : group.requirement_type === "responsibility" ? "Responsibility derived" : "Unclassified";
  const assessment = group.match_type === "matched" ? "Matched" : group.match_type === "partial" ? "Partially demonstrated" : "Missing or undemonstrated";
  const reason = group.match_type === "matched" ? "The selected résumé contains grounded evidence for this competency." : group.match_type === "partial" ? "Related résumé evidence exists, but it does not establish the complete requirement." : "No supporting wording was found in the selected résumé.";
  const alternatives = group.alternative_terms.map((term) => {
    const member = group.members.find((item) => item.keyword === term || (item.alternative_terms || []).includes(term));
    const memory = member?.skill_memory || {};
    const control = group.independentTerms.includes(term) ? `<select aria-label="Experience status for ${escapeAttribute(term)}" data-skill-status="${escapeAttribute(term)}"><option value="unknown" ${memory.status === "unknown" || !memory.status ? "selected" : ""}>Unknown</option><option value="yes" ${memory.status === "yes" ? "selected" : ""}>Have experience</option><option value="no" ${memory.status === "no" ? "selected" : ""}>No experience</option></select>` : `<small class="tailoring-equivalent-label">Equivalent wording</small>`;
    return `<li class="tailoring-alternative"><span>${escapeHtml(term)}</span>${control}</li>`;
  }).join("");
  const source = group.source_evidence.map((line) => `<li>${escapeHtml(line)}</li>`).join("") || "<li>No source excerpt was captured.</li>";
  const evidence = group.evidence ? `<p><strong>${escapeHtml(group.source_section || "Résumé")}</strong>: ${escapeHtml(group.evidence)}</p>` : group.relatedEvidence ? `<p><strong>Related résumé evidence for review</strong>: ${escapeHtml(group.relatedEvidence)}</p>` : "<p class=\"muted\">No exact résumé evidence for this competency.</p>";
  const suggestions = group.suggested_bullets.map((bullet) => `<button class="tailoring-suggested-bullet" type="button" data-suggested-paragraph="${bullet.paragraph_index}"><span>${escapeHtml(bullet.source_location || bullet.section || "Résumé")}</span><strong>${escapeHtml(bullet.text)}</strong><small>Edit this bullet · overlap: ${escapeHtml((bullet.overlap || []).join(", "))}${bullet.evidence_strength ? ` · ${escapeHtml(bullet.evidence_strength)}` : ""}</small></button>`).join("");
  const suggestionNote = group.suggested_bullets.length ? `<p class="muted helper">The strongest existing evidence is shown first. AI Improve may correctly leave wording unchanged when no safe rewrite is needed.</p>` : `<p class="muted helper">No safe adjacent résumé bullet was found. Confirm the experience only if it is genuine; do not add unsupported claims.</p>`;
  target.innerHTML = `<section><h4>Employer requirement</h4><p><strong>${escapeHtml(tailoringTitle(group.parent_keyword || group.primaryKeyword))}</strong> · ${escapeHtml(importance)}</p><p class="muted">${escapeHtml(group.alternative_terms.join(" · "))}</p></section><section><h4>Acceptable alternatives</h4><ul class="tailoring-alternatives">${alternatives || "<li class=\"muted\">No alternatives listed.</li>"}</ul></section><details><summary>Original job description</summary><p class="job-evidence">${source}</p><p class="muted">Source section: ${escapeHtml(group.source_sections.join(", ") || "Job description")}</p></details><section><h4>Résumé evidence</h4>${evidence}</section><section><h4>Matching assessment</h4><p><strong>${assessment}</strong> · ${escapeHtml(reason)}</p></section><section><h4>Suggested next action</h4>${suggestionNote + suggestions || `<p class="muted">No safe adjacent résumé bullet was found. Confirm the experience only if it is genuine; do not add unsupported claims.</p>`}</section>`;
  target.querySelectorAll("[data-skill-status]").forEach((select) => select.addEventListener("change", () => saveTailoringSkillMemory(select.dataset.skillStatus, select.value)));
  target.querySelectorAll("[data-suggested-paragraph]").forEach((button) => button.addEventListener("click", () => { selectTailoringParagraph(Number(button.dataset.suggestedParagraph)); document.getElementById("tailoring-selected-original")?.scrollIntoView({ block: "nearest" }); }));
}
function selectTailoringParagraph(index, options = {}) {
  const bullet = (state.tailoring.data?.bullets || []).find((item) => Number(item.paragraph_index) === index);
  if (!bullet) return;
  const savedChange = (state.tailoring.data?.draft?.changes || []).find((item) => Number(item.paragraph_index) === index);
  state.tailoring.selectedParagraph = { ...bullet, source_text: savedChange?.original_text || bullet.text, applied_change: savedChange || null };
  document.querySelectorAll(".tailoring-bullet").forEach((entry) => entry.classList.toggle("selected", Number(entry.dataset.paragraphIndex) === index));
  document.getElementById("tailoring-selected-original").textContent = savedChange ? `Original source: ${savedChange.original_text}` : bullet.text;
  document.getElementById("tailoring-original-text").value = savedChange?.original_text || bullet.text;
  document.getElementById("tailoring-proposed-text").value = bullet.text;
  if (!options.preserveStatus) document.getElementById("tailoring-edit-status").textContent = savedChange ? "Applied to draft. Not yet approved." : "This is a copied draft. Apply only wording you approve.";
  renderTailoringEditor();
  renderTailoringKeywordActions();
}

function tailoringDiffTokens(value) {
  return String(value || "").match(/[A-Za-z0-9+#]+|[^A-Za-z0-9+#]+/g) || [];
}

function tailoringDiffMarkup(original, proposed) {
  const before = tailoringDiffTokens(original);
  const after = tailoringDiffTokens(proposed);
  const matrix = Array.from({ length: before.length + 1 }, () => Array(after.length + 1).fill(0));
  for (let i = before.length - 1; i >= 0; i -= 1) for (let j = after.length - 1; j >= 0; j -= 1) matrix[i][j] = before[i] === after[j] ? matrix[i + 1][j + 1] + 1 : Math.max(matrix[i + 1][j], matrix[i][j + 1]);
  let i = 0; let j = 0; let output = "";
  const token = (value) => escapeHtml(value);
  while (i < before.length && j < after.length) {
    if (before[i] === after[j]) { output += token(before[i]); i += 1; j += 1; }
    else if (matrix[i + 1][j] >= matrix[i][j + 1]) { output += `<span class="diff-remove">${token(before[i])}</span>`; i += 1; }
    else { output += `<span class="diff-add">${token(after[j])}</span>`; j += 1; }
  }
  while (i < before.length) output += `<span class="diff-remove">${token(before[i++])}</span>`;
  while (j < after.length) output += `<span class="diff-add">${token(after[j++])}</span>`;
  return output || `<span class="muted">No wording changes.</span>`;
}

function renderTailoringDiff(original, proposed) {
  const target = document.getElementById("tailoring-diff");
  if (target) target.innerHTML = tailoringDiffMarkup(original, proposed);
}

function renderTailoringEditor() {
  const original = document.getElementById("tailoring-original-text");
  const proposed = document.getElementById("tailoring-proposed-text");
  if (!original || !proposed) return;
  const bullet = state.tailoring.selectedParagraph;
  const busy = ["applying", "undoing"].includes(state.tailoring.operationState);
  const approved = state.tailoring.data?.draft?.status === "approved";
  const hasAppliedChange = Boolean(bullet?.applied_change);
  const hasMeaningfulChange = Boolean(bullet) && normalizeClientText(bullet.text) !== normalizeClientText(proposed.value);
  document.getElementById("tailoring-apply")?.toggleAttribute("disabled", !bullet || !hasMeaningfulChange || busy || approved);
  document.getElementById("tailoring-leave-unchanged")?.toggleAttribute("disabled", !bullet || !hasAppliedChange || busy || approved);
  document.getElementById("tailoring-revert-original")?.toggleAttribute("disabled", !bullet || !hasAppliedChange || busy || approved);
  document.getElementById("tailoring-ai-improve")?.toggleAttribute("disabled", !bullet || busy || approved);
  document.getElementById("tailoring-approve")?.toggleAttribute("disabled", approved || busy || !state.tailoring.draftId);
  proposed.disabled = approved || busy;
  proposed.setAttribute("aria-readonly", approved ? "true" : "false");
  original.disabled = false;
  if (!bullet) { renderTailoringDiff("", ""); return; }
  const summary = document.getElementById("tailoring-approval-summary");
  const diffHeading = document.getElementById("tailoring-diff-heading");
  const changes = state.tailoring.data?.draft?.changes || [];
  if (summary) {
    summary.hidden = !changes.length;
    summary.innerHTML = changes.length ? `<strong>Approval review</strong><p class="muted">${changes.length} modified bullet${changes.length === 1 ? "" : "s"} · version ${escapeHtml(state.tailoring.data?.draft?.draft_version || "current draft")}</p>${changes.map((item) => `<article><small>${escapeHtml(item.source_section || "Résumé")} · paragraph ${Number(item.paragraph_index) + 1}</small><div class="tailoring-compact-diff">${tailoringDiffMarkup(item.original_text || "", item.proposed_text || "")}</div><details><summary>View original and proposed wording</summary><p><strong>Original:</strong> ${escapeHtml(item.original_text || "")}</p><p><strong>Proposed:</strong> ${escapeHtml(item.proposed_text || "")}</p></details></article>`).join("")}` : "";
  }
  const hideStandaloneDiff = Boolean(changes.length && hasAppliedChange && !hasMeaningfulChange);
  if (diffHeading) diffHeading.hidden = hideStandaloneDiff;
  document.getElementById("tailoring-diff")?.toggleAttribute("hidden", hideStandaloneDiff);
  renderTailoringDiff(original.value || bullet.text, proposed.value || bullet.text);
  proposed.oninput = () => {
    if (state.tailoring.data?.draft?.status === "approved") return;
    state.tailoring.operationState = hasAppliedChange ? "applied" : "modified";
    state.tailoring.statusMessage = "Modified wording is not applied to the draft yet.";
    renderTailoringDiff(original.value || bullet.text, proposed.value);
    const status = document.getElementById("tailoring-edit-status");
    if (status) status.textContent = state.tailoring.statusMessage;
    renderTailoringEditor();
  };
  const status = document.getElementById("tailoring-edit-status");
  if (status && state.tailoring.statusMessage) status.textContent = state.tailoring.statusMessage;
}

function normalizeClientText(value) {
  return String(value || "").replace(/\s+/g, " ").trim();
}

function renderTailoringKeywordActions() {
  const target = document.getElementById("tailoring-keyword-actions");
  const keyword = state.tailoring.selectedKeyword;
  if (!target || !keyword) return;
  const memory = keyword.memory || {};
  const bullet = state.tailoring.selectedParagraph;
  const suggestion = memory.status === "yes" && memory.approved_replacement ? `<div class="muted helper">Previously approved suggestion: ${escapeHtml(memory.approved_replacement)}</div>` : "";
  const matchNote = memory.status === "yes" && memory.approved_replacement && !memory.source_matches ? '<span class="muted helper">The original source bullet changed; select a matching bullet manually.</span>' : "";
  const excluded = keyword.user_override === "not_a_requirement";
  const controls = (keyword.match_type === "missing" || keyword.match_type === "partial") && !(keyword.independentTerms || []).length ? `<button class="button ghost small" type="button" data-memory-status="yes">Yes, I have this experience</button><button class="button ghost small" type="button" data-memory-status="no">No experience</button><button class="button ghost small" type="button" data-memory-status="unknown">Skip for now</button>` : keyword.match_type === "missing" || keyword.match_type === "partial" ? `<span class="muted helper">Set Have experience, No experience or Unknown beside each alternative above.</span>` : `<span class="muted helper">Matched requirement: inspect the evidence above before editing.</span><button class="button ghost small" type="button" data-memory-status="unknown">Challenge this match</button>`;
  target.innerHTML = `${controls}<button class="button ghost small" type="button" data-requirement-override="${excluded ? "restore" : "not_a_requirement"}">${excluded ? "Restore requirement" : "Not a requirement"}</button>${memory.status === "yes" && memory.approved_replacement && bullet && memory.source_matches ? '<button class="button small" type="button" data-apply-memory>Apply previous edit</button>' : ""}${suggestion}${matchNote}`;
  target.querySelectorAll("[data-memory-status]").forEach((button) => button.addEventListener("click", () => saveTailoringKeywordMemory(button.dataset.memoryStatus)));
  target.querySelector("[data-requirement-override]")?.addEventListener("click", () => saveTailoringRequirementOverride(target.querySelector("[data-requirement-override]").dataset.requirementOverride));
  target.querySelector("[data-apply-memory]")?.addEventListener("click", applyTailoringMemory);
}

async function saveTailoringRequirementOverride(action) {
  const keyword = state.tailoring.selectedKeyword;
  if (!keyword) return;
  try {
    if (action === "restore") {
      await api.send(`/api/tailoring/${state.tailoring.jobId}/requirement-overrides/${encodeURIComponent(keyword.normalized)}`, "DELETE", {});
    } else {
      await api.send(`/api/tailoring/${state.tailoring.jobId}/requirement-overrides`, "POST", { normalized_requirement: keyword.normalized, override: "not_a_requirement" });
    }
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId);
  } catch (error) { document.getElementById("tailoring-edit-status").textContent = error.message; }
}

async function saveTailoringSkillMemory(keyword, status) {
  try {
    await api.send(`/api/candidate-profiles/${state.tailoring.profileId}/skill-memory`, "POST", { keyword, status, notes: "Tailoring Studio confirmation" });
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId);
  } catch (error) { document.getElementById("tailoring-edit-status").textContent = error.message; }
}
async function saveTailoringKeywordMemory(status) {
  const keyword = state.tailoring.selectedKeyword;
  if (!keyword) return;
  const bullet = state.tailoring.selectedParagraph;
  try {
    await api.send(`/api/candidate-profiles/${state.tailoring.profileId}/keyword-memory`, "POST", { keyword: keyword.keyword, status, resume_id: state.tailoring.resumeId, source_paragraph_index: bullet?.paragraph_index, supporting_bullet: bullet?.text || "", source_fingerprint: bullet?.text ? await digestText(bullet.text) : "" });
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId);
    document.getElementById("tailoring-edit-status").textContent = status === "yes" ? "Experience confirmed for this profile. The suggestion is still subject to review." : status === "no" ? "No experience saved for this profile; it will not prompt an addition by default." : "Keyword skipped for now.";
  } catch (error) { document.getElementById("tailoring-edit-status").textContent = error.message; }
}

async function digestText(value) {
  if (!window.crypto?.subtle) return "";
  const bytes = new TextEncoder().encode(value);
  const digest = await window.crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("").slice(0, 24);
}

async function applyTailoringMemory() {
  const keyword = state.tailoring.selectedKeyword;
  const bullet = state.tailoring.selectedParagraph;
  if (!keyword || !bullet) return;
  try {
    await api.send(`/api/tailoring/drafts/${state.tailoring.draftId}/apply-memory`, "POST", { keyword: keyword.keyword, paragraph_index: bullet.paragraph_index });
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId);
  } catch (error) { document.getElementById("tailoring-edit-status").textContent = error.message; }
}

async function applyTailoringEdit() {
  const bullet = state.tailoring.selectedParagraph;
  if (!bullet) return toast("Select an existing résumé bullet first");
  if (["applying", "undoing", "approved"].includes(state.tailoring.operationState)) return;
  const proposed = document.getElementById("tailoring-proposed-text").value.trim();
  if (!proposed) return toast("Enter proposed wording or choose Leave unchanged");
  if (normalizeClientText(proposed) === normalizeClientText(bullet.text)) {
    document.getElementById("tailoring-edit-status").textContent = "The existing bullet is already suitable; no draft change was made.";
    return;
  }
  await submitTailoringChange({ paragraph_index: bullet.paragraph_index, keyword: state.tailoring.selectedKeyword?.keyword || "", original_text: bullet.text, proposed_text: proposed, operation: "edit" });
}

async function leaveTailoringUnchanged() {
  const bullet = state.tailoring.selectedParagraph;
  if (!bullet) return toast("Select an existing résumé bullet first");
  if (!bullet.applied_change) {
    document.getElementById("tailoring-edit-status").textContent = "No applied draft edit exists for this bullet.";
    return;
  }
  if (["applying", "undoing", "approved"].includes(state.tailoring.operationState)) return;
  await submitTailoringChange({ paragraph_index: bullet.paragraph_index, operation: "leave_unchanged" });
}

async function revertTailoringOriginal() {
  const bullet = state.tailoring.selectedParagraph;
  if (!bullet || !bullet.applied_change) return;
  if (["applying", "undoing", "approved"].includes(state.tailoring.operationState)) return;
  await submitTailoringChange({ paragraph_index: bullet.paragraph_index, operation: "revert_original" });
}

async function submitTailoringChange(payload) {
  const undoing = ["leave_unchanged", "revert_original"].includes(payload.operation);
  state.tailoring.operationState = undoing ? "undoing" : "applying";
  state.tailoring.statusMessage = undoing ? "Undoing draft edit…" : "Applying edit to the draft…";
  const status = document.getElementById("tailoring-edit-status");
  if (status) status.textContent = state.tailoring.statusMessage;
  renderTailoringEditor();
  try {
    const result = await api.send(`/api/tailoring/drafts/${state.tailoring.draftId}/apply`, "POST", payload);
    if (!undoing && !(result.applied || []).some((item) => item.applied)) {
      throw new Error((result.skipped || []).map((item) => item.reason).filter(Boolean).join("; ") || "The edit was not applied to the draft.");
    }
    const message = undoing ? (payload.operation === "revert_original" ? "Reverted this bullet to the untouched source wording." : "Latest edit undone. The previous saved revision is restored.") : (result.layout?.pending ? "Applied to draft. Not yet approved. Word layout validation will run when you preview or approve." : "Applied to draft. Not yet approved.");
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId, { preserveSelection: true, operationState: undoing ? "idle" : "applied", statusMessage: message });
  } catch (error) {
    state.tailoring.operationState = "error";
    state.tailoring.statusMessage = `${undoing ? "Failed to undo" : "Failed to apply"}: ${error.message}`;
    document.getElementById("tailoring-edit-status").textContent = state.tailoring.statusMessage;
    renderTailoringEditor();
  }
}

async function approveTailoringDraft() {
  if (!state.tailoring.draftId) return;
  const packageItem = state.preparationQueue.find((item) => Number(item.job_id) === Number(state.tailoring.jobId) && Number(item.candidate_profile_id) === Number(state.tailoring.profileId) && Number(item.resume_id) === Number(state.tailoring.resumeId));
  if (!packageItem) {
    document.getElementById("tailoring-edit-status").textContent = "Queue this job with the selected candidate profile and résumé before approving the tailored résumé.";
    return;
  }
  const button = document.getElementById("tailoring-approve");
  button.disabled = true;
  try {
    const result = await api.send(`/api/tailoring/drafts/${state.tailoring.draftId}/approve`, "POST", { preparation_id: packageItem.id });
    document.getElementById("tailoring-edit-status").textContent = result.preparation?.status === "ready_for_review" ? "Approved tailored résumé is now the package download." : "Tailored résumé approved for this package. Prepare the package to generate its cover letter.";
    await loadPreparationQueue();
    await openTailoringStudio(state.tailoring.jobId, state.tailoring.profileId, state.tailoring.resumeId, { preserveSelection: true, operationState: "approved", statusMessage: "Approved for the application package." });
  } catch (error) { document.getElementById("tailoring-edit-status").textContent = error.message; }
  finally { button.disabled = false; }
}

async function improveTailoringEdit() {
  const bullet = state.tailoring.selectedParagraph;
  if (!bullet) return toast("Select an existing résumé bullet first");
  if (state.tailoring.aiImproveJobId) return;
  const button = document.getElementById("tailoring-ai-improve");
  const cancel = document.getElementById("tailoring-ai-cancel");
  const status = document.getElementById("tailoring-edit-status");
  button.disabled = true;
  cancel.hidden = false;
  const started = performance.now();
  button.textContent = "Improving…";
  status.textContent = "AI improvement started… 0.0s elapsed. Original wording is preserved until review.";
  try {
    const startedJob = await api.send(`/api/tailoring/drafts/${state.tailoring.draftId}/improve`, "POST", { original_text: bullet.text, keyword: state.tailoring.selectedKeyword?.keyword || "" });
    const jobId = startedJob.job_id;
    state.tailoring.aiImproveJobId = jobId;
    const poll = async () => {
      const elapsed = ((performance.now() - started) / 1000).toFixed(1);
      status.textContent = `AI improvement is running… ${elapsed}s elapsed. Original wording is preserved until review.`;
      const outcome = await api.getOutcome("/api/tailoring/improve-jobs/" + jobId);
      const result = outcome.data || {};
      if (result.status === "running") { await new Promise((resolve) => setTimeout(resolve, 250)); return poll(); }
      if (!outcome.ok && result.status !== "completed" && result.status !== "unchanged" && result.status !== "rejected" && result.status !== "cancelled" && result.status !== "unavailable") throw new Error("AI status request failed.");
      if (result.status === "completed" || result.status === "unchanged") {
        document.getElementById("tailoring-proposed-text").value = result.proposed_text || bullet.text;
        renderTailoringDiff(bullet.text, document.getElementById("tailoring-proposed-text").value);
        state.tailoring.operationState = result.meaningful_improvement === false ? "suitable" : "modified";
        const selectedSuggestion = (state.tailoring.selectedKeyword?.suggested_bullets || []).find((item) => Number(item.paragraph_index) === Number(bullet.paragraph_index));
        const selectedRelevance = Number(selectedSuggestion?.relevance_score ?? Number.NEGATIVE_INFINITY);
        const strongerEvidence = (state.tailoring.selectedKeyword?.suggested_bullets || []).some((item) => Number(item.relevance_score ?? Number.NEGATIVE_INFINITY) > selectedRelevance);
        status.textContent = result.status === "unchanged" ? `The selected bullet is already suitable for this requirement. No wording change was made.${strongerEvidence ? " A stronger existing résumé bullet is available in the requirement details for review." : ""}` : `${result.message} It has not been applied.`;
      } else if (result.status === "cancelled") {
        status.textContent = "AI improvement cancelled. Original wording was preserved.";
      } else if (result.status === "rejected") {
        const selectedSuggestion = (state.tailoring.selectedKeyword?.suggested_bullets || []).find((item) => Number(item.paragraph_index) === Number(bullet.paragraph_index));
        const selectedRelevance = Number(selectedSuggestion?.relevance_score ?? Number.NEGATIVE_INFINITY);
        const strongerEvidence = (state.tailoring.selectedKeyword?.suggested_bullets || []).some((item) => Number(item.relevance_score ?? Number.NEGATIVE_INFINITY) > selectedRelevance);
        status.textContent = `AI suggestion rejected: ${result.error || "the safety checks did not pass."} Original wording was preserved.${strongerEvidence ? " Review the stronger existing evidence in the requirement details instead." : ""}`;
      } else if (result.status === "unavailable") {
        status.textContent = `AI model unavailable: ${result.error || "the local model did not complete."} Original wording was preserved.`;
      } else {
        status.textContent = `${result.error || "AI improvement was unavailable."} Original wording was preserved.`;
      }
    };
    await poll();
  } catch (error) {
    status.textContent = `${error.message} Original wording was preserved.`;
  } finally {
    state.tailoring.aiImproveJobId = null;
    cancel.hidden = true;
    button.disabled = false;
    button.textContent = "AI Improve";
  }
}

async function cancelTailoringImprove() {
  const jobId = state.tailoring.aiImproveJobId;
  if (!jobId) return;
  const status = document.getElementById("tailoring-edit-status");
  status.textContent = "Requesting cancellation…";
  try { await api.send(`/api/tailoring/improve-jobs/${jobId}/cancel`, "POST", {}); }
  catch (error) { status.textContent = `Cancellation could not be requested: ${error.message}`; }
}
async function loadKeywordMemory() {
  const target = document.getElementById("keyword-memory-list");
  const profileId = state.selectedCandidateProfileId;
  if (!target || !profileId) return;
  try {
    const [bulletItems, skillItems] = await Promise.all([
      api.get(`/api/candidate-profiles/${profileId}/keyword-memory`),
      api.get(`/api/candidate-profiles/${profileId}/skill-memory`),
    ]);
    const items = [...skillItems.map((item) => ({ ...item, memory_kind: "skill" })), ...bulletItems.filter((item) => item.confirmation_source !== "skill_confirmation").map((item) => ({ ...item, memory_kind: "bullet" }))];
    target.innerHTML = items.length ? items.map((item) => `<div class="memory-row"><strong>${escapeHtml(item.keyword || item.normalized_keyword)}</strong><span class="muted">${item.memory_kind === "skill" ? "Skill confirmation" : "Approved résumé edit"}</span><select aria-label="Memory status for ${escapeAttribute(item.keyword || item.normalized_keyword)}" onchange="${item.memory_kind === "skill" ? `saveSkillMemory('${escapeAttribute(item.normalized_keyword)}', '${escapeAttribute(item.keyword || item.normalized_keyword)}', this.value)` : `saveKeywordMemory('${escapeAttribute(item.normalized_keyword)}', '${escapeAttribute(item.keyword || item.normalized_keyword)}', this.value)`}"><option value="unknown" ${item.status === "unknown" ? "selected" : ""}>Unknown</option><option value="yes" ${item.status === "yes" ? "selected" : ""}>Confirmed experience</option><option value="no" ${item.status === "no" ? "selected" : ""}>No experience</option></select><button class="button ghost small" type="button" onclick="${item.memory_kind === "skill" ? `deleteSkillMemory('${escapeAttribute(item.normalized_keyword)}')` : `deleteKeywordMemory('${escapeAttribute(item.normalized_keyword)}')`}">Clear</button></div>`).join("") : "<p class=\"muted\">No saved skill confirmations or approved edits yet.</p>";
  } catch (error) { target.textContent = error.message; }
}
async function saveSkillMemory(normalized, keyword, status) {
  const profileId = state.selectedCandidateProfileId;
  if (!profileId) return;
  await api.send(`/api/candidate-profiles/${profileId}/skill-memory`, "POST", { keyword, status });
  await loadKeywordMemory();
}

async function deleteSkillMemory(normalized) {
  const profileId = state.selectedCandidateProfileId;
  if (!profileId) return;
  await api.send(`/api/candidate-profiles/${profileId}/skill-memory/${encodeURIComponent(normalized)}`, "DELETE", {});
  await loadKeywordMemory();
}
async function saveKeywordMemory(normalized, keyword, status) {
  const profileId = state.selectedCandidateProfileId;
  if (!profileId) return;
  await api.send(`/api/candidate-profiles/${profileId}/keyword-memory`, "POST", { keyword, status });
  await loadKeywordMemory();
}

async function deleteKeywordMemory(keyword) {
  const profileId = state.selectedCandidateProfileId;
  if (!profileId) return;
  await api.send(`/api/candidate-profiles/${profileId}/keyword-memory/${encodeURIComponent(keyword)}`, "DELETE", {});
  await loadKeywordMemory();
}

function renderPreparationQueue() {
  const target = document.getElementById("preparation-queue");
  if (!target) return;
  const items = Array.isArray(state.preparationQueue) ? state.preparationQueue : [];
  target.classList.toggle("empty", !items.length);
  if (!items.length) { target.textContent = "No application packages queued."; return; }
  target.innerHTML = items.map((item) => {
    const job = item.job || {};
    const regeneration = state.preparationRegenerations[item.id] || {};
    const regenerating = regeneration.status === "preparing";
    const backendPreparing = item.status === "preparing";
    const score = item.keywords_score || {};
    const matched = score.matched_count != null ? `${score.matched_count}/${score.total || 0}` : "not reviewed";
    const error = regeneration.status === "error" ? regeneration.message : item.error || item.resume_error || item.cover_letter_error;
    const preparedAt = item.prepared_at || "";
    const feedback = regenerating
      ? `<section class="generation-feedback" aria-live="polite"><strong><span class="spinner" aria-hidden="true"></span> Regenerating...</strong><p>Generating résumé and cover letter. Please wait.</p></section>`
      : backendPreparing
        ? `<section class="generation-feedback" aria-live="polite"><strong><span class="spinner" aria-hidden="true"></span> Preparing documents...</strong><p>Document generation is in progress. Please wait.</p></section>`
      : regeneration.status === "success"
        ? `<section class="generation-feedback success" aria-live="polite"><strong>New document version ready</strong><p>The new résumé and cover letter are available below.</p>${preparedAt ? `<p class="muted">Completed ${escapeHtml(new Date(preparedAt).toLocaleString())}</p>` : ""}</section>`
        : regeneration.status === "error"
          ? `<section class="generation-feedback error" aria-live="assertive"><strong>Regeneration failed</strong><p>${escapeHtml(regeneration.message || "Document generation failed.")}</p><p class="muted">Retry when the issue is resolved.</p></section>`
          : preparedAt && item.status === "ready_for_review"
            ? `<section class="generation-feedback success"><strong>Package ready for review</strong><p class="muted">Last completed ${escapeHtml(new Date(preparedAt).toLocaleString())}</p></section>`
            : "";
    const actions = item.status === "ready_for_review"
      ? `<button class="button small" type="button" onclick="reviewPreparation(${item.id}, 'approve')">Approve package</button><button class="button ghost small" type="button" onclick="previewPreparation(${item.id})">Preview</button><button class="button ghost small" type="button" ${regenerating ? "disabled" : ""} onclick="regeneratePreparation(${item.id})">${regenerating ? '<span class="spinner" aria-hidden="true"></span> Regenerating...' : "Regenerate"}</button>${item.prepared_resume_path ? `<a class="button ghost small" href="/api/preparation/${item.id}/download/resume">Download résumé</a>` : ""}${item.prepared_cover_letter_path ? `<a class="button ghost small" href="/api/preparation/${item.id}/download/cover-letter">Download cover letter</a>` : ""}`
      : item.status === "queued" || item.status === "failed"
        ? `${item.review_status === "manual_eligibility" ? `<button class="button small" type="button" onclick="reviewEligibility(${item.id})">Confirm Canadian eligibility</button>` : `<button class="button small" type="button" onclick="prepareQueueItem(${item.id})">${item.status === "failed" ? "Retry preparation" : "Prepare package"}</button>`}`
        : "";
    const tailorAction = item.candidate_profile_id && item.resume_id ? `<button class="button ghost small" type="button" onclick="openTailoringStudio(${job.id}, ${item.candidate_profile_id}, ${item.resume_id})">Tailor résumé</button>` : "";
    const preview = renderPreparationPreview(item);
    return `<article class="preparation-row" data-preparation-id="${item.id}"><div class="preparation-main"><h3>${escapeHtml(job.title || "Untitled role")}</h3><p><strong>${escapeHtml(job.company || "Unknown company")}</strong> · ${escapeHtml(job.location || "Location unavailable")}</p><p class="muted">${escapeHtml(job.remote_eligibility || "unknown")} · ${escapeHtml(job.salary || "Salary unavailable")} · Job Priority ${Number(item.job_priority || 0)}</p><p class="muted">Profile ${escapeHtml(String(item.candidate_profile_id || "not selected"))} · Résumé ${escapeHtml(item.resume_status || "pending")} · Cover letter ${escapeHtml(item.cover_letter_status || "pending")}</p>${item.eligibility_note ? `<p class="muted">${escapeHtml(item.eligibility_note)}</p>` : ""}${feedback}${error && regeneration.status !== "error" ? `<p class="risk high">${escapeHtml(error)}</p>` : ""}</div><div class="preparation-meta"><strong>${escapeHtml(item.status.replaceAll("_", " "))}</strong><span>Keywords Score ${escapeHtml(matched)}</span><div class="row-actions">${tailorAction}${actions}${job.url ? `<a class="button ghost small" href="${escapeAttribute(job.url)}" target="_blank" rel="noreferrer">Open application</a>` : ""}<button class="button ghost small" type="button" onclick="reviewPreparation(${item.id}, 'skip')">Skip</button></div></div>${preview}</article>`;
  }).join("");
}

function renderPreparationPreview(item) {
  const preview = state.preparationPreviews[item.id];
  if (!preview || !preview.open) return "";
  if (preview.status === "loading") return `<section class="preparation-preview preparation-preview-inline" aria-live="polite"><strong><span class="spinner" aria-hidden="true"></span> Loading package preview...</strong><p class="muted">Reading the documents recorded for ${escapeHtml(item.job?.company || "this application")} · ${escapeHtml(item.job?.title || "the selected role")}.</p></section>`;
  if (preview.status === "error") return `<section class="preparation-preview preparation-preview-inline error" aria-live="assertive"><div class="preview-heading"><strong>Package preview unavailable</strong><div class="row-actions"><button class="button small" type="button" onclick="previewPreparation(${item.id}, true)">Retry preview</button><button class="button ghost small" type="button" onclick="state.preparationPreviews[${item.id}] = { ...state.preparationPreviews[${item.id}], open: false }; renderPreparationQueue();">Close</button></div></div><p class="risk high">${escapeHtml(preview.message)}</p></section>`;
  const data = preview.data || {};
  const errors = data.errors || {};
  const documents = data.documents || {};
  const renderDocumentPane = (kind, label, downloadKind) => {
    const document = documents[kind] || { available: false, text: data[kind] || "", reason: "Document preview is unavailable." };
    const pdf = document.available
      ? `<iframe class="preparation-preview-pdf" title="${label} PDF preview" src="${escapeAttribute(document.pdf_url)}&viewer=1"></iframe>`
      : `<pre class="preparation-preview-text">${escapeHtml(document.text || data[kind] || document.reason || "No extracted text is available.")}</pre>`;
    const mode = document.available
      ? "Rendered from the exact package DOCX through Microsoft Word PDF export."
      : `Word rendering unavailable for this document: ${document.reason || "download the DOCX for authoritative formatting."}`;
    return `<article class="preparation-preview-pane"><div class="preparation-preview-pane-header"><h4>${label}</h4><span class="muted">${escapeHtml(mode)}</span></div><div class="preparation-preview-document">${pdf}</div><div class="actions compact">${document.available ? `<a class="button ghost small" target="_blank" rel="noreferrer" href="${escapeAttribute(document.pdf_url)}">Open PDF separately</a>` : ""}${item[`prepared_${downloadKind}_path`] ? `<a class="button ghost small" href="/api/preparation/${item.id}/download/${downloadKind === "cover_letter" ? "cover-letter" : "resume"}">Download ${label} DOCX</a>` : ""}</div></article>`;
  };
  return `<section class="preparation-preview preparation-preview-inline"><div class="preview-heading"><strong>${escapeHtml(data.company || item.job?.company || "Application")} · ${escapeHtml(data.title || item.job?.title || "Selected role")}</strong><button class="button ghost small" type="button" onclick="previewPreparation(${item.id})">Close</button></div><p class="muted">These previews are rendered from the exact package DOCX files. Close collapses only this panel.</p><div class="preparation-preview-columns">${renderDocumentPane("resume", "Résumé", "resume")}${renderDocumentPane("cover_letter", "Cover letter", "cover_letter")}</div></section>`;
}

async function queueDiscoveryJob(id) {
  const showError = (message) => {
    const job = state.jobs.find((entry) => Number(entry.id) === Number(id));
    if (!job) return toast(message);
    openPipelineJobDetails(id);
    const panel = document.getElementById("pipeline-job-details");
    const section = document.createElement("section");
    section.className = "pipeline-preparation-state pipeline-preparation-error";
    section.dataset.pipelinePreparationError = "true";
    section.innerHTML = `<h4>Application preparation</h4><p class="pipeline-preparation-status"><strong>Not queued</strong></p><p class="risk high">${escapeHtml(message)}</p><p class="muted">Candidate profile documents are separate from the legacy Profile documents. Configure or upload the candidate profile résumé and cover letter template, then try again.</p><button class="button small" type="button" data-configure-pipeline-profile>Configure candidate profile documents</button>`;
    panel?.querySelector("[data-pipeline-preparation-error]")?.remove();
    panel?.appendChild(section);
    section.querySelector("[data-configure-pipeline-profile]")?.addEventListener("click", () => {
      panel.hidden = true;
      panel.classList.remove("is-open");
      switchTab({ currentTarget: { dataset: { tab: "profile" } } });
    });
  };
  const panel = document.getElementById("pipeline-job-details");
  if (panel && !panel.hidden) {
    panel.querySelector("[data-pipeline-preparation-error]")?.remove();
    const loading = document.createElement("section");
    loading.className = "pipeline-preparation-state";
    loading.dataset.pipelinePreparationLoading = "true";
    loading.innerHTML = `<h4>Application preparation</h4><p class="pipeline-preparation-status"><strong>Checking requirements…</strong></p><p class="muted">Checking candidate profile documents before queueing. Nothing will be generated or submitted yet.</p>`;
    panel.querySelector("[data-pipeline-preparation]")?.remove();
    panel.appendChild(loading);
  }
  try {
    const profiles = await api.get("/api/candidate-profiles");
    if (!profiles.length) throw new Error("Create a candidate profile with a résumé and cover letter template before preparing this job.");
    let profile = profiles.length === 1 ? profiles[0] : null;
    if (!profile) {
      const choices = profiles.map((item, index) => `${index + 1}. ${item.name}`).join("\n");
      const selected = window.prompt(`Choose the candidate profile for this package by number:\n${choices}`);
      const index = Number(selected) - 1;
      profile = Number.isInteger(index) && profiles[index] ? profiles[index] : null;
      if (!profile) throw new Error("Choose a valid candidate profile before preparing this job.");
    }
    const documents = await api.get(`/api/candidate-profiles/${profile.id}/documents`);
    const resume = (documents.resumes || []).find((item) => item.is_default) || documents.resumes?.[0];
    const cover = (documents.cover_letter_templates || []).find((item) => item.is_default) || documents.cover_letter_templates?.[0];
    if (!resume || !cover) throw new Error(`Profile "${profile.name}" must have both a DOCX résumé and a DOCX cover letter template before preparing this job.`);
    const item = await api.send("/api/preparation/queue", "POST", { job_id: id, candidate_profile_id: profile.id, resume_id: resume.id, cover_letter_template_id: cover.id });
    toast("Application package queued for review");
    await loadPreparationQueue();
    await focusPreparationPackage(item.id);
  } catch (error) { showError(error.message); }
}

async function prepareQueueItem(id) {
  try { const result = await api.send(`/api/preparation/${id}/prepare`, "POST", {}); toast(result.status === "ready_for_review" ? "Package ready for review" : "Package preparation failed"); await loadPreparationQueue(); } catch (error) { toast(error.message); }
}

async function regeneratePreparation(id) {
  if (state.preparationRegenerations[id]?.status === "preparing") return;
  state.preparationRegenerations[id] = { status: "preparing", startedAt: new Date().toISOString() };
  renderPreparationQueue();
  try {
    const result = await api.send(`/api/preparation/${id}/regenerate`, "POST", {});
    state.preparationRegenerations[id] = result.status === "ready_for_review"
      ? { status: "success" }
      : { status: "error", message: result.error || "Package regeneration failed." };
  } catch (error) {
    state.preparationRegenerations[id] = { status: "error", message: error.message || "Package regeneration failed." };
  }
  await loadPreparationQueue();
}

async function reviewEligibility(id) {
  if (!window.confirm("Confirm that this opportunity is eligible for work in Canada before preparing documents?")) return;
  try { await api.send(`/api/preparation/${id}/eligibility-review`, "POST", { confirmed: true }); toast("Eligibility confirmed; prepare the package when ready"); await loadPreparationQueue(); } catch (error) { toast(error.message); }
}

async function reviewPreparation(id, action) {
  try { await api.send(`/api/preparation/${id}/review`, "POST", { action }); toast(action === "approve" ? "Package approved for your next manual step" : "Package skipped"); await loadPreparationQueue(); } catch (error) { toast(error.message); }
}

async function previewPreparation(id, retry = false) {
  const current = state.preparationPreviews[id];
  if (current?.status === "loading") return;
  if (current?.open && current.status !== "loading" && !retry) {
    state.preparationPreviews[id] = { ...current, open: false };
    renderPreparationQueue();
    return;
  }
  const previewEpoch = state.preparationPreviewEpoch;
  const requestId = (state.preparationPreviewRequests[id] || 0) + 1;
  state.preparationPreviewRequests[id] = requestId;
  state.preparationPreviews[id] = { status: "loading", open: true };
  renderPreparationQueue();
  try {
    const result = await api.get(`/api/preparation/${id}/preview`);
    if (state.preparationPreviewEpoch !== previewEpoch || state.preparationPreviewRequests[id] !== requestId) return;
    state.preparationPreviews[id] = { status: "success", open: true, data: result };
  } catch (error) {
    if (state.preparationPreviewEpoch !== previewEpoch || state.preparationPreviewRequests[id] !== requestId) return;
    state.preparationPreviews[id] = { status: "error", open: true, message: error.message || "The package preview could not be loaded." };
  }
  if (state.preparationPreviewEpoch !== previewEpoch || state.preparationPreviewRequests[id] !== requestId) return;
  renderPreparationQueue();
}

async function loadSavedSearches() {
  const list = document.getElementById("saved-search-list");
  if (!list) return;
  try {
    const searches = await api.get("/api/discovery/searches");
    list.innerHTML = searches.length ? searches.map((search) => `
      <article class="saved-search-row">
        <div class="saved-search-content"><strong>${escapeHtml(search.name)}</strong><span class="muted">${escapeHtml(search.keywords)} · ${escapeHtml(search.location || "Anywhere")}</span><span class="muted">${search.enabled ? "Scheduled" : "Manual only"} · ${escapeHtml((search.enabled_sources || []).map(sourceLabel).join(", "))} · ${Number(search.total_cap || 200)} aggregate / ${Number(search.per_source_cap || 100)} per source · ${search.auto_prepare_enabled ? `Auto preparation at ${Number(search.auto_prepare_min_priority || 75)}+ for new discovery results` : "Preparation manual"}</span></div>
        <div class="actions compact"><button class="button small" type="button" onclick="runSavedSearch(${search.id})">Run now</button><button class="button ghost small" type="button" onclick='editSavedSearch(${JSON.stringify(search).replaceAll("'", "&apos;")} )'>Edit</button></div>
      </article>`).join("") : `<p class="muted">No saved searches yet.</p>`;
  } catch (error) { list.innerHTML = `<p class="muted">${escapeHtml(error.message)}</p>`; }
}

function toggleSavedSearchForm(show) {
  const form = document.getElementById("saved-search-form");
  if (form) form.hidden = !show;
  if (show) document.getElementById("saved-search-name").focus();
}

function editSavedSearch(search) {
  toggleSavedSearchForm(true);
  setValue("saved-search-id", search.id);
  setValue("saved-search-name", search.name);
  setValue("saved-search-keywords", search.keywords);
  setValue("saved-search-location", search.location);
  setValue("saved-search-remote", search.remote_preference);
  setValue("saved-search-distance", search.distance ?? 50);
  setValue("saved-search-seniority", search.seniority);
  setValue("saved-search-minimum-salary", search.minimum_salary || "");
  setValue("saved-search-date-window", search.date_window || "14d");
  setValue("saved-search-depth", search.search_depth || "standard");
  setValue("saved-search-new-target", search.new_matching_target || 50);
  setValue("saved-search-total-cap", search.total_cap || 200);
  setValue("saved-search-per-source-cap", search.per_source_cap || 100);
  setValue("saved-search-interval", search.interval_minutes || 360);
  setChecked("saved-search-enabled", Boolean(search.enabled));
  setChecked("saved-search-include-internships", Boolean(search.include_internships));
  setChecked("saved-search-auto-prepare", Boolean(search.auto_prepare_enabled));
  setValue("saved-search-auto-min-priority", search.auto_prepare_min_priority || 75);
  setValue("saved-search-auto-profile", search.auto_prepare_candidate_profile_id || "");
  document.querySelectorAll('input[name="saved-search-source"]').forEach((input) => { input.checked = (search.enabled_sources || []).includes(input.value); });
}

async function saveSavedSearch(event) {
  event.preventDefault();
  const id = value("saved-search-id");
  const body = {
    name: value("saved-search-name"), keywords: value("saved-search-keywords"), location: value("saved-search-location"),
    remote_preference: value("saved-search-remote"), distance: Number(value("saved-search-distance") || 50), seniority: value("saved-search-seniority"), minimum_salary: Number(value("saved-search-minimum-salary") || 0),
    date_window: value("saved-search-date-window"), search_depth: value("saved-search-depth") || "standard",
    new_matching_target: Number(value("saved-search-new-target") || 50), total_cap: Math.max(200, Number(value("saved-search-new-target") || 50) * 4), per_source_cap: Number(value("saved-search-per-source-cap") || 100),
    interval_minutes: Number(value("saved-search-interval") || 360), enabled: checked("saved-search-enabled"), include_internships: checked("saved-search-include-internships"),
    auto_prepare_enabled: checked("saved-search-auto-prepare"), auto_prepare_min_priority: Number(value("saved-search-auto-min-priority") || 75),
    auto_prepare_candidate_profile_id: Number(value("saved-search-auto-profile") || 0),
    enabled_sources: [...document.querySelectorAll('input[name="saved-search-source"]:checked')].map((input) => input.value),
  };
  try {
    await api.send(id ? `/api/discovery/searches/${id}` : "/api/discovery/searches", id ? "PUT" : "POST", body);
    toast(id ? "Saved search updated" : "Search saved. It is ready under Saved searches and was not run."); toggleSavedSearchForm(false); await loadSavedSearches();
  } catch (error) { toast(error.message); }
}

function saveCurrentDiscoverySearch() {
  const criteria = discoverySearchCriteriaFromControls();
  toggleSavedSearchForm(true);
  document.querySelector('.primary-nav [data-workspace="settings"]')?.click();
  setValue("saved-search-id", "");
  setValue("saved-search-name", criteria.keywords ? `${criteria.keywords} search` : "New job search");
  setValue("saved-search-keywords", criteria.keywords);
  setValue("saved-search-location", criteria.location);
  setValue("saved-search-remote", criteria.remote_preference);
  setValue("saved-search-distance", criteria.distance || 50);
  setValue("saved-search-seniority", "");
  setValue("saved-search-minimum-salary", "");
  setValue("saved-search-date-window", criteria.date_window);
  setValue("saved-search-depth", criteria.search_depth);
  setValue("saved-search-new-target", criteria.new_matching_target || criteria.requested_target || 50);
  setValue("saved-search-total-cap", criteria.total_cap);
  setValue("saved-search-per-source-cap", criteria.per_source_cap);
  setValue("saved-search-interval", 360);
  setChecked("saved-search-enabled", false);
  setChecked("saved-search-include-internships", Boolean(criteria.include_internships));
  setChecked("saved-search-auto-prepare", false);
  setValue("saved-search-auto-min-priority", 75);
  setValue("saved-search-auto-profile", criteria.candidate_profile_id || "");
  document.querySelectorAll('input[name="saved-search-source"]').forEach((input) => { input.checked = criteria.enabled_sources.includes(input.value); });
}

async function runSavedSearch(id) {
  try {
    const result = await api.send(`/api/discovery/searches/${id}/run`, "POST", {});
    toast(`Search snapshot: ${Number(result.total || 0)} fetched, ${Number(result.visible_total || 0)} visible. Saved jobs: ${Number(result.persisted?.new || 0)} new, ${Number(result.persisted?.duplicate || 0)} already saved.`);
    await Promise.all([loadSavedSearches(), loadDiscoveryInbox()]);
  }
  catch (error) { toast(error.message); }
}

function discoveryInboxCategory(job) {
  if (String(job.discovery_archived_at || "")) return "archived";
  if (String(job.discovery_inbox_category || "") === "requalified") return "requalified";
  if (String(job.status || "") === "Applied" || String(job.discovery_state || "") === "applied") return "applied";
  if (["ignored", "skipped"].includes(String(job.discovery_state || ""))) return "skipped";
  if (String(job.discovery_state || "") === "saved") return "saved";
  if (String(job.discovery_result_category || "") === "excluded") return "excluded";
  if (String(job.discovery_result_category || "") === "review_required") return "review_required";
  return "new_actionable";
}

function inboxPaginationMarkup(position) {
  const size = Number(state.discoveryInboxPageSize || 20);
  const total = Number(state.discoveryInboxTotal || 0);
  const page = Number(state.discoveryInboxPage || 0);
  const pages = Math.max(1, Math.ceil(total / size));
  return `<nav class="inbox-pagination ${position}" aria-label="Inbox pagination" data-inbox-pagination>
    <label>Results per page <select data-inbox-page-size aria-label="Results per page"><option value="20" ${size === 20 ? "selected" : ""}>20</option><option value="50" ${size === 50 ? "selected" : ""}>50</option><option value="100" ${size === 100 ? "selected" : ""}>100</option></select></label>
    <button class="button ghost small" type="button" data-inbox-prev ${page <= 0 ? "disabled" : ""}>Previous</button>
    <span class="muted" data-inbox-page-status>Page ${Math.min(page + 1, pages)} of ${pages} · ${total} results</span>
    <button class="button ghost small" type="button" data-inbox-next ${page + 1 >= pages ? "disabled" : ""}>Next</button>
  </nav>`;
}

function bindInboxPagination(root) {
  root?.querySelectorAll("[data-inbox-page-size]").forEach((select) => select.addEventListener("change", async (event) => {
    state.discoveryInboxPageSize = Number(event.target.value) || 20;
    state.discoveryInboxPage = 0;
    state.discoveryInboxJobs = [];
    await loadDiscoveryInbox(true);
  }));
  root?.querySelectorAll("[data-inbox-prev]").forEach((button) => button.addEventListener("click", async () => {
    if (state.discoveryInboxPage <= 0) return;
    state.discoveryInboxPage -= 1;
    state.discoveryInboxJobs = [];
    await loadDiscoveryInbox(true);
  }));
  root?.querySelectorAll("[data-inbox-next]").forEach((button) => button.addEventListener("click", async () => {
    const pages = Math.max(1, Math.ceil(Number(state.discoveryInboxTotal || 0) / Number(state.discoveryInboxPageSize || 50)));
    if (state.discoveryInboxPage + 1 >= pages) return;
    state.discoveryInboxPage += 1;
    state.discoveryInboxJobs = [];
    await loadDiscoveryInbox(true);
  }));
}

function renderDiscoveryInbox(jobs) {
  const target = document.getElementById("discovery-inbox");
  if (!target) return;
  ["save", "skip", "applied"].forEach((action) => {
    const button = document.getElementById(`inbox-bulk-${action}`);
    if (button) button.disabled = Boolean(state.discoveryInboxBulkAction);
  });
  const labels = { all_relevant: "All Relevant", new_actionable: "New Opportunities", ready_to_apply: "Ready to Apply", review_required: "Needs Review", presented: "Presented / Seen", excluded: "Excluded Jobs", requalified: "Requalified Since Update", archived: "Archived", saved: "Saved", applied: "Applied", skipped: "Skipped", all_discovered: "All Discovered" };
  const primaryViews = { ready_to_apply: "Ready to Apply", new_actionable: "New", saved: "Saved", review_required: "Needs Review", applied: "Applied", skipped: "Skipped", all_discovered: "All Discovered" };
  const historyViews = ["saved", "applied", "skipped", "archived", "all_discovered"];
  const pagedCategory = ["new", "new_actionable", "review", "review_required", "ready_to_apply", "requalified", "presented", "saved", "applied", "skipped", "excluded", "archived", "all_relevant", "all_discovered"].includes(state.discoveryInboxCategory);
  const counts = jobs.reduce((result, job) => {
    const category = job.discovery_inbox_category || discoveryInboxCategory(job);
    result[category] = (result[category] || 0) + 1;
    return result;
  }, {});
  counts.all_discovered = jobs.length;
  counts.all_relevant = jobs.filter((job) => ["new_actionable", "review_required", "requalified", "saved", "applied"].includes(job.discovery_inbox_category || discoveryInboxCategory(job))).length;
  const filters = document.getElementById("discovery-inbox-filters");
  if (filters) {
    const countLabel = (category) => { const scoped = Boolean(state.discoveryInboxSearchId); const countValue = scoped ? (category === state.discoveryInboxCategory ? jobs.length : "—") : (state.discoveryInboxCounts[category] ?? counts[category] ?? 0); const partial = !scoped && state.discoveryInboxHasMore && ["requalified", "presented", "excluded", "all_discovered"].includes(category); return `${countValue}${partial ? "+" : ""}`; };
    filters.innerHTML = `<div class="inbox-primary-views" role="tablist" aria-label="Primary Jobs Inbox views">${Object.entries(primaryViews).map(([category, label]) => `<button class="button ${state.discoveryInboxCategory === category || (category === "all_discovered" && historyViews.includes(state.discoveryInboxCategory)) ? "" : "ghost"} small ${state.discoveryInboxCategory === category || (category === "all_discovered" && historyViews.includes(state.discoveryInboxCategory)) ? "active" : ""}" type="button" role="tab" aria-selected="${state.discoveryInboxCategory === category || (category === "all_discovered" && historyViews.includes(state.discoveryInboxCategory))}" data-inbox-primary="${category}" ${state.discoveryInboxBulkAction ? "disabled" : ""}>${label} <span class="muted">${countLabel(category)}</span></button>`).join("")}</div>`;
    const showHistoryControls = Boolean(state.discoveryInboxSearchId) || historyViews.includes(state.discoveryInboxCategory);
    const showInboxSearch = showHistoryControls || ["ready_to_apply", "new_actionable", "review_required"].includes(state.discoveryInboxCategory);
    const readyCount = Number(state.discoveryInboxCounts.ready_to_apply ?? 0);
    const newCount = Number(state.discoveryInboxCounts.new_actionable ?? 0);
    const readyNotNew = Number.isFinite(readyCount) && Number.isFinite(newCount) ? Math.max(0, readyCount - newCount) : 0;
    const countExplanation = !state.discoveryInboxSearchId && (state.discoveryInboxCounts.ready_to_apply != null || state.discoveryInboxCounts.new_actionable != null)
      ? `<p class="muted inbox-count-explanation" role="note">Ready to Apply includes ${readyNotNew} eligible ${readyNotNew === 1 ? "vacancy" : "vacancies"} already presented in an earlier search; New counts only unpresented opportunities. All Discovered includes the complete canonical history.</p>`
      : "";
    if (countExplanation) filters.insertAdjacentHTML("beforeend", countExplanation);
    if (showHistoryControls) {
      filters.insertAdjacentHTML("beforeend", `<div class="inbox-history-views" role="tablist" aria-label="History filters">${historyViews.map((category) => `<button class="button ghost small ${state.discoveryInboxCategory === category ? "active" : ""}" type="button" data-inbox-category="${category}" ${state.discoveryInboxBulkAction ? "disabled" : ""}>${labels[category]} <span class="muted">${countLabel(category)}</span></button>`).join("")}</div>`);
    }
    const runOptions = state.discoveryInboxRuns.filter((run) => run && run.search_id).map((run) => `<option value="${escapeAttribute(run.search_id)}" ${state.discoveryInboxSearchId === run.search_id ? "selected" : ""}>${escapeHtml(String(run.search_id).slice(0, 12))} · ${Number(run.review_count || 0)} review · ${Number(run.excluded_count || 0)} excluded</option>`).join("");
    if (showInboxSearch) filters.insertAdjacentHTML("beforeend", `<div class="inbox-history-search"><label>Search title or company<input type="search" data-inbox-history-search value="${escapeAttribute(state.discoveryInboxQuery)}" placeholder="Search title or company"></label>${showHistoryControls ? `<label>Reason filter<input type="search" data-inbox-reason-filter value="${escapeAttribute(state.discoveryInboxReason)}" placeholder="Reason"></label><label>Source filter<input type="search" data-inbox-source-filter value="${escapeAttribute(state.discoveryInboxSource)}" placeholder="Provider"></label>` : ""}</div>`);
    if (runOptions && showHistoryControls) filters.insertAdjacentHTML("beforeend", `<label class="inbox-search-run">Search run <select data-inbox-search-run><option value="">All runs</option>${runOptions}</select></label>`);
    filters.querySelectorAll("[data-inbox-primary]").forEach((button) => button.addEventListener("click", async () => {
      state.discoveryInboxSearchId = "";
      state.discoveryInboxCategory = button.dataset.inboxPrimary || "all_discovered";
      state.discoveryInboxPage = 0;
      state.discoveryInboxJobs = [];
      await loadDiscoveryInbox(true);
    }));
    filters.querySelector("[data-inbox-search-run]")?.addEventListener("change", async (event) => {
      state.discoveryInboxSearchId = event.target.value || "";
      state.discoveryInboxCategory = state.discoveryInboxSearchId ? "review_required" : "all_discovered";
      state.discoveryInboxPage = 0;
      state.discoveryInboxJobs = [];
      await loadDiscoveryInbox(true);
    });
    const reloadForHistoryFilter = (() => { let timer; return () => { clearTimeout(timer); timer = setTimeout(async () => { state.discoveryInboxPage = 0; state.discoveryInboxJobs = []; await loadDiscoveryInbox(true); }, 250); }; })();
    filters.querySelector("[data-inbox-history-search]")?.addEventListener("input", (event) => { state.discoveryInboxQuery = event.target.value || ""; reloadForHistoryFilter(); });
    filters.querySelector("[data-inbox-reason-filter]")?.addEventListener("input", (event) => { state.discoveryInboxReason = event.target.value || ""; reloadForHistoryFilter(); });
    filters.querySelector("[data-inbox-source-filter]")?.addEventListener("input", (event) => { state.discoveryInboxSource = event.target.value || ""; reloadForHistoryFilter(); });
    filters.querySelectorAll("[data-inbox-category]").forEach((button) => button.addEventListener("click", async () => {
      state.discoveryInboxCategory = button.dataset.inboxCategory || "new_actionable";
      if (!(state.discoveryInboxSearchId && ["review_required", "excluded", "new_actionable", "all_relevant"].includes(state.discoveryInboxCategory))) state.discoveryInboxSearchId = "";
      state.discoveryInboxPage = 0;
      await loadDiscoveryInbox(true);
    }));
  }
  const categoryFor = (job) => job.discovery_inbox_category || discoveryInboxCategory(job);
  const visibleJobs = jobs.filter((job) => {
    const category = categoryFor(job);
    if (state.discoveryInboxCategory === "all_discovered") return true;
    if (state.discoveryInboxCategory === "all_relevant") return ["new_actionable", "review_required", "presented", "requalified", "saved", "applied"].includes(category);
    return category === state.discoveryInboxCategory;
  });
  const visibleIds = new Set(visibleJobs.map((job) => Number(job.id)));
  if (filters) {
    filters.insertAdjacentHTML("beforeend", `${state.discoveryInboxSearchId ? `<span class="muted" role="status">Showing search ${escapeHtml(state.discoveryInboxSearchId)} only</span><button class="button ghost small" type="button" data-inbox-clear-search>Return to full Inbox</button>` : ""}<button class="button ghost small" type="button" data-inbox-select-visible ${state.discoveryInboxBulkAction ? "disabled" : ""}>Select visible</button><button class="button ghost small" type="button" data-inbox-clear-selection ${state.discoveryInboxBulkAction ? "disabled" : ""}>Clear selection</button>${state.discoveryInboxBulkMessage ? `<span class="muted" role="status">${escapeHtml(state.discoveryInboxBulkMessage)}</span>` : ""}`);
    filters.querySelector("[data-inbox-clear-search]")?.addEventListener("click", async () => {
      state.discoveryInboxSearchId = "";
      state.discoveryInboxCategory = "all_discovered";
      state.discoveryInboxPage = 0;
      state.discoveryInboxJobs = [];
      target.textContent = "Loading full Inbox history…";
      await loadDiscoveryInbox(true);
    });
    filters.querySelector("[data-inbox-select-visible]")?.addEventListener("click", () => { visibleIds.forEach((id) => state.discoveryInboxSelected.add(id)); renderDiscoveryInbox(state.discoveryInboxJobs); });
    filters.querySelector("[data-inbox-clear-selection]")?.addEventListener("click", () => { state.discoveryInboxSelected.clear(); renderDiscoveryInbox(state.discoveryInboxJobs); });
    bindInboxPagination(filters);
  }
  target.classList.toggle("empty", !visibleJobs.length);
  const renderInboxCard = (job) => {
    const category = categoryFor(job);
    const selectedProfile = state.candidateProfiles.find((profile) => String(profile.id) === String(state.selectedCandidateProfileId || ""));
    const isEce = String(job.workflow || job.discovery_workflow || selectedProfile?.workflow || state.discoveryWorkflow || "").toLowerCase() === "ece";
    const membership = job.search_membership_evidence || {};
    const flag = job.reassessment_flag;
    const label = labels[category] || "Archived";
    // Salary evidence is useful for pay display, but never proves occupation
    // or seniority. Exclusion inspection must use title/description evidence
    // and identify when that evidence is unavailable.
    const excerpt = membership.source_excerpt || job.qualification_evidence_excerpt || job.job_description || "";
    const evidenceLabel = excerpt ? (job.job_description ? "Title/description evidence" : "Qualification evidence") : "Occupation/seniority evidence unavailable";
    const sourceUrl = job.url || membership.url || "";
    const evidenceText = excerpt ? `<p class="muted"><strong>${evidenceLabel}:</strong> ${escapeHtml(excerpt.slice(0, 600))}</p>` : `<p class="muted"><strong>${evidenceLabel}:</strong> Source evidence unverified/missing.</p>`;
    const sourceLink = sourceUrl ? `<a href="${escapeAttribute(sourceUrl)}" target="_blank" rel="noreferrer">Open source evidence</a>` : "";
    const audit = category === "excluded" ? [
      `<p><strong>Why excluded:</strong> ${escapeHtml(job.discovery_result_reason || "Unverified/missing exclusion reason.")}</p>`,
      `<p class="muted"><strong>Supported rule:</strong> ${escapeHtml(membership.rule || job.discovery_exclusion_reason_bucket || "Unverified/missing")}</p>`,
      `<p class="muted"><strong>${evidenceLabel}:</strong> ${escapeHtml(excerpt ? excerpt.slice(0, 600) : "Unverified/missing")}</p>`,
      `<p class="muted"><strong>Evidence confidence:</strong> ${escapeHtml(job.qualification_evidence_confidence || membership.qualification_evidence_confidence || "Unverified/missing")}</p>`,
      `<p class="muted">Reassessment: ${escapeHtml(flag?.status || "not flagged")}${flag?.note ? " — " + escapeHtml(flag.note) : ""}</p>`,
      `<button class="button ghost small" type="button" onclick="flagInboxReassessment(${job.id})">Flag for reassessment</button>`,
      `<button class="button ghost small" type="button" onclick="reassessInboxJob(${job.id})">Reassess now</button>`,
    ].join("") : "";
    const workplaceActions = isEce ? renderEceInboxWorkplaceActions(job) : `${!job.workplace_address && !job.workplace_postal_code ? `<button class="button ghost small" type="button" data-find-workplace-job="${escapeAttribute(job.id)}">Verify workplace</button>` : ""}${renderMapLinks(job)}`;
    const actions = category === "archived"
      ? `<button class="button ghost small" type="button" onclick="restoreInboxArchive(${job.id})">Restore to Inbox</button>`
      : category === "saved"
      ? `<button class="button ghost small" type="button" onclick="restoreInboxJob(${job.id})">Restore to Ready</button>${workplaceActions}`
      : category === "new_actionable" || category === "ready_to_apply" || category === "review_required" || category === "requalified" || category === "presented" || category === "applied"
      ? `<button class="button ghost small" type="button" onclick="saveInboxJob(${job.id})">Save</button><button class="button ghost small" type="button" onclick="applyInboxJob(${job.id})">Confirm Applied</button><button class="button ghost small" type="button" onclick="ignoreInboxJob(${job.id})">Skip</button>${workplaceActions}`
      : category === "skipped" ? `<button class="button ghost small" type="button" onclick="restoreInboxJob(${job.id})">Restore</button>${workplaceActions}` : category !== "excluded" ? workplaceActions : "";
    const employer = job.provider_evidence_employer || job.provider_company || job.company || "Unknown employer";
    const info = isEce
      ? `<div class="inbox-info-grid"><span><strong>Employer:</strong> ${escapeHtml(employer)}</span><span><strong>Employment:</strong> ${escapeHtml(readableEmploymentStatus(job.discovery_employment_status || job.employment_type))}</span><span><strong>Salary:</strong> ${escapeHtml(displaySalary(job))}</span><span><strong>Workplace:</strong> ${escapeHtml(resultWorkplaceLabel(job))}</span><span><strong>Distance:</strong> ${escapeHtml(resultDistanceLabel(job))}</span></div>`
      : `<span>${escapeHtml(job.company || "Unknown company")} · ${escapeHtml(resultWorkplaceLabel(job))}</span><span class="muted">${escapeHtml(job.work_arrangement || job.remote_type || "Unknown arrangement")} · ${escapeHtml(displaySalary(job))} · ${escapeHtml(resultDistanceLabel(job))}</span>${renderExperienceSummary(job)}`;
    const evidenceButton = `<button class="button ghost small" type="button" data-inbox-evidence="${escapeAttribute(job.id)}">${category === "excluded" ? "View exclusion evidence" : "View source evidence"}</button>`;
    return `<article class="inbox-row"><div class="inbox-vacancy"><div class="inbox-heading"><label><input type="checkbox" data-inbox-select="${job.id}" ${state.discoveryInboxSelected.has(Number(job.id)) ? "checked" : ""}><span class="muted">Select</span></label><span class="inbox-badge">${escapeHtml(label)}</span><strong>${escapeHtml(job.title || "Untitled role")}</strong></div>${info}${audit}</div><div class="row-actions">${actions}${evidenceButton}${job.url ? `<a class="button ghost small" href="${escapeAttribute(job.url)}" target="_blank" rel="noreferrer">Open Original</a>` : ""}</div></article>`;
  };
  target.innerHTML = `${pagedCategory ? inboxPaginationMarkup("results") : ""}${visibleJobs.length ? visibleJobs.map(renderInboxCard).join("") : `No ${(labels[state.discoveryInboxCategory] || "discovery").toLowerCase()} discovery records.`}`;
  bindInboxPagination(target);
  target.querySelectorAll("[data-inbox-select]").forEach((box) => box.addEventListener("change", () => { const id = Number(box.dataset.inboxSelect); if (box.checked) state.discoveryInboxSelected.add(id); else state.discoveryInboxSelected.delete(id); }));
  target.querySelectorAll("[data-inbox-evidence]").forEach((button) => button.addEventListener("click", () => openInboxEvidence(button.dataset.inboxEvidence)));
}

async function openInboxEvidence(jobId) {
  const job = state.discoveryInboxJobs.find((item) => Number(item.id) === Number(jobId));
  const dialog = document.getElementById("inbox-evidence-dialog");
  const body = document.getElementById("inbox-evidence-body");
  if (!job || !dialog || !body) return;
  const membership = job.search_membership_evidence || {};
  const excerpt = membership.source_excerpt || job.qualification_evidence_excerpt || job.job_description || "No readable source excerpt is stored.";
  const source = job.source || membership.source || "Source unavailable";
  const url = job.url || membership.url || "";
  const renderEvidence = (evidence) => {
    const currentSource = evidence.source || source;
    const currentUrl = evidence.url || url;
    const currentExcerpt = evidence.excerpt || excerpt;
    body.innerHTML = `<p><strong>${escapeHtml(evidence.company || job.company || "Unknown employer")}</strong> · ${escapeHtml(evidence.title || job.title || "Untitled role")}</p><p><strong>Decision:</strong> ${escapeHtml(evidence.category || job.discovery_result_category || "Unverified")}<br><strong>Reason:</strong> ${escapeHtml(evidence.reason || job.discovery_result_reason || "No persisted reason")}</p><p><strong>Source:</strong> ${escapeHtml(currentSource || "Source unavailable")}${currentUrl ? ` · <a href="${escapeAttribute(currentUrl)}" target="_blank" rel="noreferrer">Open original</a>` : ""}</p><hr><p><strong>Readable evidence</strong></p><p>${escapeHtml(String(currentExcerpt).slice(0, 4000))}</p>`;
  };
  renderEvidence({});
  dialog.showModal();
  try { renderEvidence(await api.get(`/api/discovery/inbox/${encodeURIComponent(jobId)}/evidence`)); }
  catch (_) { /* The persisted card evidence remains available offline. */ }
}

async function findWorkplaceForJob(jobId) {
  const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
  const status = document.getElementById("discovery-status");
  if (!profileId) { toast("Select an applicant before finding a workplace."); return; }
  if (status) status.textContent = "Finding workplace evidence for this job; no changes will be applied…";
  try {
    const result = await api.send("/api/jobs/enrich-workplace-locations", "POST", {
      apply: false, limit: 1, offset: 0, candidate_profile_id: profileId, job_ids: [Number(jobId)],
    });
    const record = result.records?.[0];
    if (status) status.textContent = record
      ? `${record.company || "Job"}: ${record.status === "city_only" || record.status === "blocked" ? (record.reason || "No reliable workplace found.") : "Workplace evidence found; review the preview above."}`
      : (result.error || "No workplace evidence was returned.");
    toast(result.error || (record?.status === "city_only" ? "No reliable workplace found." : "Workplace preview complete."));
  } catch (error) {
    if (status) status.textContent = `Workplace lookup failed: ${error.message}`;
    toast(error.message);
  }
}

async function bulkInboxAction(action) {
  const jobs = state.discoveryInboxJobs.filter((job) => state.discoveryInboxSelected.has(Number(job.id)));
  if (!jobs.length) { toast("Select one or more jobs first."); return; }
  if (action === "applied" && !window.confirm("Confirm these applications were submitted externally?")) return;
  if (state.discoveryInboxBulkAction) return;
  const path = action === "skip" ? "ignore" : action;
  state.discoveryInboxBulkAction = action;
  renderDiscoveryInbox(state.discoveryInboxJobs);
  const profileId = value("discovery-profile") || state.selectedCandidateProfileId || "";
  const outcomes = await Promise.all(jobs.map(async (job) => {
    try { await api.send(`/api/discovery/inbox/${job.id}/${path}`, "POST", discoveryApplicantActionPayload()); return { id: Number(job.id), ok: true }; }
    catch (error) { return { id: Number(job.id), ok: false, error: error.message || "Request failed" }; }
  }));
  outcomes.filter((item) => item.ok).forEach((item) => state.discoveryInboxSelected.delete(item.id));
  const failed = outcomes.filter((item) => !item.ok);
  state.discoveryInboxBulkAction = "";
  state.discoveryInboxBulkMessage = failed.length ? `${outcomes.length - failed.length} updated; ${failed.length} failed. Failed selections remain selected for retry.` : `${outcomes.length} jobs updated.`;
  renderDiscoveryInbox(state.discoveryInboxJobs);
  await loadDiscoveryInbox(true);
}

function discoveryInboxRequestUrl({ profileId = "", category = "all_relevant", searchId = "", page = 0, pageSize = 20, query = "", reason = "", source = "", lightweight = 1 } = {}) {
  const params = new URLSearchParams();
  if (profileId) params.set("candidate_profile_id", String(profileId));
  params.set("include_history", "1");
  if (lightweight) params.set("lightweight", "1");
  if (query) params.set("q", String(query));
  if (reason) params.set("reason", String(reason));
  if (source) params.set("source", String(source));
  if (searchId) {
    if (!["review_required", "excluded", "new_actionable", "all_relevant"].includes(category)) throw new Error("A search-scoped Inbox request must use a supported category.");
    params.set("category", category);
    params.set("search_id", String(searchId));
    params.set("page_size", String(pageSize));
    params.set("page", String(page));
  } else if (["new", "new_actionable", "review", "review_required", "requalified", "ready_to_apply", "presented", "saved", "applied", "skipped", "excluded", "archived", "all_relevant", "all_discovered"].includes(category)) {
    params.set("category", category === "all_discovered" ? "all_discovered" : category);
    params.set("page_size", String(pageSize));
    params.set("page", String(page));
  }
  return `/api/discovery/inbox?${params.toString()}`;
}

async function loadDiscoveryInbox(force = false, append = false) {
  const target = document.getElementById("discovery-inbox");
  if (!target) return;
  if (!state.selectedCandidateProfileId) {
    target.innerHTML = `<div class="empty-state" role="status"><strong>Set up an applicant profile to use Job Inbox.</strong><p class="muted">Create or select a profile in Settings / Profiles, then return here to view discovered vacancies.</p><button class="button small" type="button" data-open-profile-setup>Open Settings / Profiles</button></div>`;
    target.querySelector("[data-open-profile-setup]")?.addEventListener("click", () => document.querySelector('.tab[data-workspace="settings"]')?.click());
    return;
  }
  const loadToken = ++state.discoveryInboxLoadToken;
  if (!force && state.discoveryInboxJobs.length) {
    renderDiscoveryInbox(state.discoveryInboxJobs);
    return;
  }
  try {
    if (force && !append) {
      target.textContent = "Loading Inbox history…";
      const filters = document.getElementById("discovery-inbox-filters");
      if (filters) filters.innerHTML = '<span class="muted" role="status">Loading applicant-specific Inbox counts…</span>';
    }
    const pagedCategory = ["new", "new_actionable", "review", "review_required", "ready_to_apply", "requalified", "presented", "saved", "applied", "skipped", "excluded", "archived", "all_relevant", "all_discovered"].includes(state.discoveryInboxCategory);
    const jobsUrl = discoveryInboxRequestUrl({
      profileId: state.selectedCandidateProfileId,
      category: state.discoveryInboxCategory,
      searchId: state.discoveryInboxSearchId,
      page: state.discoveryInboxPage,
      pageSize: state.discoveryInboxPageSize,
      query: state.discoveryInboxQuery,
      reason: state.discoveryInboxReason,
      source: state.discoveryInboxSource,
      lightweight: 1,
    });
    const selectedProfile = state.selectedCandidateProfileId ? String(state.selectedCandidateProfileId) : "";
    const [jobResponse, counts, runs] = await Promise.all([
      api.getWithMeta(jobsUrl),
      selectedProfile ? api.get(`/api/discovery/inbox/counts?candidate_profile_id=${encodeURIComponent(selectedProfile)}`) : Promise.resolve({}),
      selectedProfile ? api.get(`/api/discovery/inbox/search-runs?candidate_profile_id=${encodeURIComponent(selectedProfile)}`) : Promise.resolve([]),
    ]);
    if (loadToken !== state.discoveryInboxLoadToken) return;
    state.discoveryInboxCounts = counts && typeof counts === "object" && !Array.isArray(counts) ? counts : {};
    state.discoveryInboxRuns = Array.isArray(runs) ? runs : [];
    // Shared discovery rows use candidate_profile_id=0; applicant-specific
    // state returned by the API is the ownership signal for those rows.
    const incoming = (Array.isArray(jobResponse.data) ? jobResponse.data : []).filter((job) => {
      if (!selectedProfile) return true;
      const owner = String(job.candidate_profile_id || "");
      return owner === "" || owner === "0" || owner === selectedProfile;
    });
    state.discoveryInboxPageSize = jobResponse.pageSize || state.discoveryInboxPageSize;
    state.discoveryInboxTotal = jobResponse.total ?? (state.discoveryInboxPage * state.discoveryInboxPageSize + incoming.length);
    state.discoveryInboxHasMore = pagedCategory && (state.discoveryInboxPage + 1) * state.discoveryInboxPageSize < state.discoveryInboxTotal;
    state.discoveryInboxJobs = incoming;
    renderDiscoveryInbox(state.discoveryInboxJobs);
  } catch (error) {
    if (loadToken !== state.discoveryInboxLoadToken) return;
    target.innerHTML = `<div class="error-message"><p>${escapeHtml(error.message || "Inbox request failed")}</p><button class="button ghost small" type="button" data-inbox-retry>Retry</button></div>`;
    target.querySelector("[data-inbox-retry]")?.addEventListener("click", () => loadDiscoveryInbox(true));
  }
}

async function flagInboxReassessment(id) {
  const note = window.prompt("Why should this result be reassessed?", "The evidence or classification may be incorrect.");
  if (note === null) return;
  try { await api.send(`/api/discovery/inbox/${id}/flag-reassessment`, "POST", { ...discoveryApplicantActionPayload(), note }); toast("Flagged for evidence reassessment."); }
  catch (error) { toast(error.message); }
}

async function reassessInboxJob(id) {
  try { await api.send(`/api/discovery/inbox/${id}/reassess`, "POST", discoveryApplicantActionPayload()); toast("Evidence reassessed; prior decisions were preserved."); await loadDiscoveryInbox(true); }
  catch (error) { toast(error.message); }
}

async function reEvaluateDiscoveryHistory() {
  try {
    const preview = await api.send("/api/discovery/re-evaluate", "POST", { ...discoveryApplicantActionPayload(), preview: true });
    const changes = (preview.jobs || []).filter((job) => job.current_category !== job.proposed_category);
    const summary = document.getElementById("inbox-audit-summary");
    if (summary) { summary.hidden = false; summary.textContent = `Preview only: ${Number(preview.targeted_count || 0)} evidence-sufficient historical records would change. No decisions or search evidence changed.`; }
    renderDiscoveryReassessmentPreview(changes);
    if (!Number(preview.targeted_count || 0) || !window.confirm(`Preview found ${Number(preview.targeted_count || 0)} evidence-sufficient classification changes. Apply them?`)) return;
    const result = await api.send("/api/discovery/re-evaluate", "POST", { ...discoveryApplicantActionPayload(), preview: false, confirm_apply: true, preview_token: preview.preview_token });
    toast(`${Number(result.count || 0)} historical classification(s) updated; prior decisions were preserved.`);
    state.discoveryInboxCategory = "requalified";
    state.discoveryInboxPage = 0;
    await loadDiscoveryInbox(true);
  } catch (error) { toast(error.message); }
}

function renderDiscoveryReassessmentPreview(changes) {
  const target = document.getElementById("inbox-audit-summary");
  if (!target || !changes.length) return;
  const lines = changes.slice(0, 25).map((job) => `${job.title || "Untitled"}: ${job.current_category || "unclassified"} → ${job.proposed_category || "unclassified"} (${job.evidence_sufficient ? "evidence sufficient" : "review evidence first"})`);
  target.innerHTML = `<strong>Non-destructive reassessment preview</strong><br>${lines.map(escapeHtml).join("<br>")}${changes.length > 25 ? `<br>…and ${changes.length - 25} more` : ""}`;
}

async function auditDiscoveryHistory() {
  try {
    const profileId = value("discovery-profile") || state.selectedCandidateProfileId || "";
    if (!profileId) throw new Error("Select an applicant before auditing history.");
    const report = await api.get(`/api/discovery/inbox/audit?candidate_profile_id=${encodeURIComponent(profileId)}`);
    const target = document.getElementById("inbox-audit-summary");
    if (target) {
      target.hidden = false;
      const counts = Object.entries(report.category_counts || {}).map(([key, count]) => `${key}: ${count}`).join(" · ");
      const gaps = Object.entries(report.evidence_gaps || {}).map(([key, count]) => `${key}: ${count}`).join(" · ") || "none reported";
      target.innerHTML = `<strong>History audit (${Number(report.total || 0)} records)</strong><br>Current classifier: ${escapeHtml(counts)}<br>Evidence gaps: ${escapeHtml(gaps)}<br><span class="muted">This report is read-only; source snapshots and applicant decisions were not changed.</span>`;
    }
  } catch (error) { toast(error.message); }
}

function updateInboxLocalJob(id, updates) {
  const job = state.discoveryInboxJobs.find((item) => Number(item.id) === Number(id));
  if (job) Object.assign(job, updates, { discovery_inbox_category: discoveryInboxCategory({ ...job, ...updates }) });
  renderDiscoveryInbox(state.discoveryInboxJobs);
}
function discoveryApplicantActionPayload() {
  return {
    applicant_profile_id: value("discovery-profile") || state.selectedCandidateProfileId || "",
    workflow: value("discovery-workflow") || state.discoveryWorkflow || "software",
  };
}
async function reviewInboxJob(id) { try { await api.send(`/api/discovery/inbox/${id}/review`, "POST", discoveryApplicantActionPayload()); updateInboxLocalJob(id, { discovery_state: "reviewed" }); } catch (error) { toast(error.message); } }
async function ignoreInboxJob(id) { try { await api.send(`/api/discovery/inbox/${id}/ignore`, "POST", discoveryApplicantActionPayload()); updateInboxLocalJob(id, { discovery_state: "ignored" }); } catch (error) { toast(error.message); } }
async function restoreInboxJob(id) { try { await api.send(`/api/discovery/inbox/${id}/restore`, "POST", discoveryApplicantActionPayload()); updateInboxLocalJob(id, { discovery_state: "new", status: "Discovered" }); await Promise.all([loadDiscoveryInbox(true), loadApplicationsHistory({ page: 0 })]); toast("Job restored to new matches"); } catch (error) { toast(error.message); } }
async function restoreInboxArchive(id) { try { await api.send(`/api/discovery/inbox/${id}/restore-archive`, "POST", discoveryApplicantActionPayload()); await loadDiscoveryInbox(true); toast("Archived vacancy restored to the Inbox."); } catch (error) { toast(error.message); } }
async function applyInboxJob(id) { try { await api.send(`/api/discovery/inbox/${id}/applied`, "POST", discoveryApplicantActionPayload()); toast("Marked applied for the selected applicant."); updateInboxLocalJob(id, { discovery_state: "applied" }); await Promise.all([loadDiscoveryInbox(true), loadApplicationsHistory({ page: 0 })]); } catch (error) { toast(error.message); } }
async function saveInboxJob(id) {
  try { await api.send(`/api/discovery/inbox/${id}/save`, "POST", discoveryApplicantActionPayload()); toast("Saved for the selected applicant"); updateInboxLocalJob(id, { discovery_state: "saved" }); await Promise.all([loadDiscoveryInbox(true), loadApplicationsHistory({ page: 0 })]); }
  catch (error) { toast(error.message); }
}

async function loadDiscoveryScheduler() {
  try { const result = await api.get("/api/discovery/scheduler"); updateDiscoverySchedulerButton(result.enabled); } catch (_) { /* older databases */ }
}
function updateDiscoverySchedulerButton(enabled) { setText("toggle-discovery-scheduler", enabled ? "Disable database scheduler" : "Enable database scheduler"); setText("discovery-scheduler-status", enabled ? "Enabled for due saved searches; Windows task is separate" : "Disabled"); }
async function toggleDiscoveryScheduler() { try { const current = await api.get("/api/discovery/scheduler"); const result = await api.send("/api/discovery/scheduler", "PUT", { enabled: !current.enabled }); updateDiscoverySchedulerButton(result.enabled); } catch (error) { toast(error.message); } }
async function loadDiscoveryTaskStatus() {
  const target = document.getElementById("discovery-task-status");
  if (!target) return;
  try {
    const result = await api.get("/api/discovery/task-status");
    target.textContent = result.message || (result.installed ? "Installed" : "Not installed");
    target.classList.toggle("task-installed", Boolean(result.installed));
  } catch (error) { target.textContent = `Task status unavailable: ${error.message}`; }
}

function showCandidateProfileForm(profile = null) {
  const form = document.getElementById("candidate-profile-form");
  form.hidden = false;
  const error = document.getElementById("candidate-profile-form-error");
  if (error) { error.hidden = true; error.textContent = ""; }
  form.dataset.profileId = profile?.id || "";
  setText("candidate-profile-form-title", profile ? `Edit ${profile.name}` : "Create candidate profile");
  setText("candidate-profile-submit", profile ? "Save candidate profile" : "Create candidate profile");
  document.getElementById("candidate-profile-name").value = profile?.name || "";
  document.getElementById("candidate-profile-name").disabled = Boolean(profile);
  document.getElementById("candidate-profile-identity-mode").value = profile?.identity_mode || "shared";
  document.getElementById("candidate-profile-workflow").value = profile?.workflow || "software";
  document.getElementById("candidate-profile-applicant-name").value = profile?.applicant_name || "";
  document.getElementById("candidate-profile-applicant-email").value = profile?.applicant_email || "";
  document.getElementById("candidate-profile-applicant-phone").value = profile?.applicant_phone || "";
  document.getElementById("candidate-profile-applicant-location").value = profile?.applicant_location || "";
}

function hideCandidateProfileForm() {
  const form = document.getElementById("candidate-profile-form");
  form.hidden = true;
  form.reset();
  form.dataset.profileId = "";
  document.getElementById("candidate-profile-name").disabled = false;
  setText("candidate-profile-submit", "Create candidate profile");
}

function setCandidateProfileFormError(message) {
  const target = document.getElementById("candidate-profile-form-error");
  if (!target) return;
  target.textContent = message || "";
  target.hidden = !message;
}

async function saveCandidateProfile(event) {
  event.preventDefault();
  const form = event.currentTarget;
  if (form.dataset.submitting === "true") return;
  setCandidateProfileFormError("");
  const nameField = document.getElementById("candidate-profile-name");
  if (!nameField.value.trim()) {
    nameField.setCustomValidity("Enter a profile label.");
    nameField.reportValidity();
    nameField.setCustomValidity("");
    setCandidateProfileFormError("Profile label is required.");
    return;
  }
  if (!form.checkValidity()) {
    form.reportValidity();
    setCandidateProfileFormError("Check the highlighted fields and try again.");
    return;
  }
  const payload = {
    name: value("candidate-profile-name"),
    workflow: value("candidate-profile-workflow") || "software",
    identity_mode: value("candidate-profile-identity-mode"),
    applicant_name: value("candidate-profile-applicant-name"),
    applicant_email: value("candidate-profile-applicant-email"),
    applicant_phone: value("candidate-profile-applicant-phone"),
    applicant_location: value("candidate-profile-applicant-location"),
  };
  const submit = document.getElementById("candidate-profile-submit");
  form.dataset.submitting = "true";
  if (submit) { submit.disabled = true; submit.textContent = "Saving candidate profile…"; }
  try {
    const saved = form.dataset.profileId
      ? await api.send(`/api/candidate-profiles/${form.dataset.profileId}`, "PATCH", payload)
      : await api.send("/api/candidate-profiles", "POST", payload);
    const selectedId = String(saved.id || form.dataset.profileId);
    hideCandidateProfileForm();
    try {
      await refreshCandidateProfiles(selectedId);
      toast("Candidate profile saved");
    } catch (error) {
      showCandidateProfileForm({ ...payload, id: selectedId });
      setCandidateProfileFormError(`Profile saved, but the candidate profile list could not be refreshed: ${error.message}. Use Refresh or reload the page.`);
    }
  } catch (error) {
    setCandidateProfileFormError(`Candidate profile was not saved: ${error.message}`);
  } finally {
    form.dataset.submitting = "false";
    if (submit) { submit.disabled = false; submit.textContent = form.dataset.profileId ? "Save candidate profile" : "Create candidate profile"; }
  }
}

async function refreshCandidateProfiles(selectId = "") {
  if (selectId && String(selectId) !== String(state.selectedCandidateProfileId || "")) {
    invalidateApplicantContext();
    state.selectedCandidateProfileId = String(selectId);
  }
  await loadCandidateProfiles({ reloadPanelsOnSelectionChange: true });
}

function renderCandidateProfiles() {
  const list = document.getElementById("candidate-profile-list");
  if (!list) return;
  renderGlobalApplicantContext();
  if (state.candidateProfilesStatus === "loading" || state.candidateProfilesStatus === "idle") {
    list.innerHTML = '<p class="muted" aria-live="polite">Loading candidate profiles…</p>';
    return;
  }
  if (state.candidateProfilesStatus === "error") {
    list.innerHTML = `<div class="empty-state" role="alert"><p>${escapeHtml(state.candidateProfilesError || "Candidate profiles could not be loaded.")}</p><button class="button ghost small" type="button" onclick="retryCandidateProfiles()">Retry</button></div>`;
    return;
  }
  if (!state.candidateProfiles.length) {
    list.innerHTML = '<p class="muted">No reusable candidate profiles yet.</p>';
    document.getElementById("candidate-profile-documents").classList.add("empty");
    document.getElementById("candidate-profile-documents").textContent = "Create a profile to add role-specific documents.";
    return;
  }
  if (!state.selectedCandidateProfileId) {
    state.selectedCandidateProfileId = String(state.candidateProfiles[0].id);
    try { localStorage.setItem("jobTracker.selectedCandidateProfileId", state.selectedCandidateProfileId); } catch (_) { /* storage may be disabled */ }
  }
  renderGlobalApplicantContext();
  const autoProfile = document.getElementById("saved-search-auto-profile");
  if (autoProfile) autoProfile.innerHTML = `<option value="">Choose a profile when available</option>${state.candidateProfiles.map((profile) => `<option value="${escapeAttribute(profile.id)}">${escapeHtml(profile.name)}</option>`).join("")}`;
  const discoveryProfile = document.getElementById("discovery-profile");
  if (discoveryProfile) {
    discoveryProfile.innerHTML = `<option value="">Use active Profile</option>${state.candidateProfiles.map((profile) => `<option value="${escapeAttribute(profile.id)}">${escapeHtml(profile.name)}</option>`).join("")}`;
    discoveryProfile.value = state.selectedCandidateProfileId;
    discoveryProfile.onchange = () => { void selectCandidateProfile(discoveryProfile.value); };
  }
  list.innerHTML = state.candidateProfiles.map((profile) => `
    <article class="candidate-profile-card ${String(profile.id) === state.selectedCandidateProfileId ? "selected" : ""}">
      <div><h3>${escapeHtml(profile.name)}</h3><p class="muted">${profile.workflow === "ece" ? "ECE workflow" : "Software / SWE workflow"} · ${profile.identity_mode === "distinct" ? escapeHtml(profile.applicant_name || "Distinct identity not set") : "Uses active profile identity"}</p></div>
      <div class="actions compact"><button class="button small ghost" type="button" onclick="selectCandidateProfile(${profile.id})">Manage documents</button><button class="button small ghost" type="button" onclick='showCandidateProfileForm(${JSON.stringify(profile).replaceAll("'", "&#39;")})'>Edit identity</button></div>
    </article>`).join("");
  // Documents are a settings-only surface; keep profile switching and Inbox
  // navigation independent of résumé/template payloads.
  if (document.querySelector(".tab.active")?.dataset.workspace === "settings") renderCandidateProfileDocuments();
}

async function selectCandidateProfile(profileId) {
  if (!profileId) return;
  const previousProfileId = String(state.selectedCandidateProfileId || "");
  if (String(profileId) !== previousProfileId) await persistDiscoveryPreferences();
  if (String(profileId) !== previousProfileId) invalidateApplicantContext();
  state.selectedCandidateProfileId = String(profileId);
  const selected = state.candidateProfiles.find((profile) => String(profile.id) === String(profileId));
  const workflow = selected?.workflow === "ece" ? "ece" : "software";
  applyDiscoveryWorkflow(workflow, { reset: true });
  setValue("discovery-distance-origin", selected?.commute_origin_input || "");
  try { localStorage.setItem("jobTracker.selectedCandidateProfileId", state.selectedCandidateProfileId); } catch (_) { /* storage may be disabled */ }
  state.discoveryInboxJobs = [];
  state.discoveryInboxPage = 0;
  state.discoveryInboxHasMore = false;
  state.discoveryInboxSelected.clear();
  state.discoveryInboxBulkMessage = "";
  clearVisibleDiscoveryResults();
  renderCandidateProfiles();
  await loadApplicantDiscoveryPreferences(state.selectedCandidateProfileId, workflow);
  if (String(profileId) !== String(state.selectedCandidateProfileId || "")) return;
  const activeWorkspace = document.querySelector(".tab.active")?.dataset.workspace || "discover";
  if (activeWorkspace === "fastapply") {
    const panel = document.getElementById("fast-apply-panel");
    if (panel) panel.hidden = false;
    await loadFastApplyQueue();
  } else if (activeWorkspace === "applications") {
    // Applications is applicant-scoped and paginated; do not initialize the
    // discovery, inbox, and profile workspaces just to refresh this table.
    await loadApplicationsHistory({ page: 0 });
  } else {
    await loadDiscoveryInbox(true);
  }
}

async function loadApplicantDiscoveryPreferences(profileId, workflow) {
  const token = ++state.discoveryPreferenceLoadToken;
  const editGeneration = state.discoveryPreferenceEditGeneration;
  const expectedProfile = String(profileId || "");
  const expectedWorkflow = workflow === "ece" ? "ece" : "software";
  try {
    const result = await api.get(`/api/discovery/preferences?candidate_profile_id=${encodeURIComponent(expectedProfile)}&workflow=${encodeURIComponent(expectedWorkflow)}`);
    if (token !== state.discoveryPreferenceLoadToken || editGeneration !== state.discoveryPreferenceEditGeneration || expectedProfile !== String(state.selectedCandidateProfileId || "")) return;
    const preferences = result.preferences || {};
    if (preferences.search) {
      applyDiscoverySearchCriteriaToControls({ ...preferences.search, workflow: expectedWorkflow });
    } else {
      applyDiscoveryWorkflow(expectedWorkflow, { reset: true });
      setValue("discovery-distance-origin", (state.candidateProfiles.find((item) => String(item.id) === expectedProfile) || {}).commute_origin_input || "");
    }
    state.discoveryPreferences = preferences;
    applyDiscoveryPreferencesToControls(preferences);
  } catch (_) {
    // A missing preference record leaves the workflow defaults usable.
  }
}

async function renderCandidateProfileDocuments() {
  const target = document.getElementById("candidate-profile-documents");
  if (!target || !state.selectedCandidateProfileId) return;
  const profile = state.candidateProfiles.find((item) => String(item.id) === state.selectedCandidateProfileId);
  if (!profile) return;
  try {
    const documents = await api.get(`/api/candidate-profiles/${profile.id}/documents`);
    const documentRows = (items, kind, label) => items.length ? items.map((item) => `<li><span>${escapeHtml(item.name)}${item.is_default ? " <strong>(default)</strong>" : ""}</span>${item.is_default ? "" : `<button class="button small ghost" type="button" onclick="setCandidateDefault(${profile.id}, '${kind}', ${item.id})">Set default</button>`}</li>`).join("") : `<li class="muted">No ${label} uploaded yet.</li>`;
    target.classList.remove("empty");
    target.innerHTML = `<div class="panel-header"><h3>${escapeHtml(profile.name)} documents</h3><span class="muted">Original DOCX files are kept in the application data directory.</span></div>
      <div class="grid two"><label>Upload base résumé (.docx)<input id="candidate-resume-file" type="file" accept=".docx" onchange="uploadCandidateDocument(${profile.id}, 'resume', this)"></label><label>Upload cover letter template (.docx)<input id="candidate-cover-file" type="file" accept=".docx" onchange="uploadCandidateDocument(${profile.id}, 'cover', this)"></label></div>
      <div class="grid two document-columns"><div><h4>Base résumés</h4><ul class="document-list">${documentRows(documents.resumes || [], "resume", "résumés")}</ul></div><div><h4>Cover letter templates</h4><ul class="document-list">${documentRows(documents.cover_letter_templates || [], "cover", "templates")}</ul></div></div>`;
  } catch (error) { target.textContent = error.message; }
}

async function uploadCandidateDocument(profileId, kind, input) {
  const file = input.files[0];
  if (!file) return;
  const data = new FormData();
  data.append("file", file);
  data.append("is_default", "true");
  try {
    const route = kind === "resume" ? "resumes" : "cover-letter-templates";
    await api.upload(`/api/candidate-profiles/${profileId}/${route}/upload`, data);
    toast("Document uploaded and selected as default");
    await loadAll();
  } catch (error) { toast(error.message); }
}

async function setCandidateDefault(profileId, kind, documentId) {
  try {
    const route = kind === "resume" ? "resumes" : "cover-letter-templates";
    await api.send(`/api/candidate-profiles/${profileId}/${route}/${documentId}/default`, "POST", {});
    toast("Default document updated");
    await loadAll();
  } catch (error) { toast(error.message); }
}

function switchTab(event) {
  const button = event.currentTarget;
  const target = button.dataset.tab;
  const workspace = button.dataset.workspace || (target === "tracker" ? "applications" : target === "profile" ? "settings" : "discover");
  document.querySelectorAll(".tab").forEach((tab) => tab.classList.toggle("active", tab === button));
  document.querySelectorAll(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === target));
  const titles = {
    discover: ["Discover", "Search providers and review the current search batch."],
    inbox: ["Job Inbox", "Review durable opportunities for the selected applicant."],
    fastapply: ["Fast Apply", "Work through eligible opportunities one at a time."],
    applications: ["Applications", "Track submitted applications and historical records."],
    settings: ["Settings / Profiles", "Manage applicants, documents, origins and local configuration."],
  };
  const [title, help] = titles[workspace] || titles.discover;
  setText("workspace-title", title);
  setText("workspace-context-help", help);
  const discovery = document.getElementById("discovery");
  if (target === "discovery") {
    setPrimaryWorkspace(workspace);
    if (workspace === "fastapply") {
      // Keep the focused card visible even when a late startup render finishes
      // while the user is switching workspaces.
      const fastApplyPanel = document.getElementById("fast-apply-panel");
      if (fastApplyPanel) fastApplyPanel.hidden = false;
      loadFastApplyQueue();
    }
    if (workspace === "inbox") loadDiscoveryInbox(true);
  } else if (workspace === "applications") {
    setValue("status-filter", "");
    void loadApplicationsHistory({ page: 0 });
  } else if (workspace === "settings") {
    void Promise.all([
      api.get("/api/profile").then((profile) => { state.profile = profile; renderProfile(profile); }).catch(() => {}),
      renderCandidateProfileDocuments(),
    ]);
  }
}

function organizeWorkspaceDom() {
  const settingsHost = document.querySelector("#profile .candidate-profile-manager");
  if (settingsHost) {
    document.querySelectorAll(".workspace-settings-content").forEach((panel) => settingsHost.appendChild(panel));
  }
  const form = document.getElementById("discovery-form");
  if (!form || document.getElementById("discovery-advanced-settings")) return;
  const controls = [...form.querySelectorAll(".swe-advanced-control")];
  if (!controls.length) return;
  const details = document.createElement("details");
  details.id = "discovery-advanced-settings";
  details.className = "settings-block discovery-advanced-settings";
  details.innerHTML = "<summary>Advanced SWE preferences</summary><p class=\"muted helper\">Apply Broadly keeps genuine technical stretch roles visible; these preferences affect ranking and review, not recall.</p>";
  const content = document.createElement("div");
  content.className = "grid three";
  controls.forEach((control) => content.appendChild(control));
  details.appendChild(content);
  form.querySelector(".source-picker")?.before(details);
  form.querySelectorAll("details.settings-block:not(#discovery-advanced-settings)").forEach((emptyDetails) => {
    if (!emptyDetails.querySelector(".swe-advanced-control")) emptyDetails.remove();
  });
}

function setPrimaryWorkspace(workspace = "discover") {
  const normalized = ["discover", "inbox", "fastapply"].includes(workspace) ? workspace : "discover";
  document.querySelectorAll("#discovery .workspace-discover-content").forEach((panel) => { panel.hidden = normalized !== "discover"; });
  document.querySelectorAll("#discovery .workspace-inbox").forEach((panel) => { panel.hidden = normalized !== "inbox"; });
  document.querySelectorAll("#discovery .workspace-fastapply").forEach((panel) => { panel.hidden = normalized !== "fastapply"; });
  const inbox = document.querySelector("#discovery .workspace-inbox");
  if (normalized === "inbox" && inbox) inbox.hidden = false;
  if (normalized === "fastapply") document.getElementById("fast-apply-current")?.focus?.();
}

async function focusPreparationPackage(itemId) {
  const filter = document.getElementById("preparation-status-filter");
  if (filter && filter.value) {
    filter.value = "";
    await loadPreparationQueue();
  }
  document.querySelector('[data-tab="shortlist"]')?.click();
  const item = document.querySelector(`[data-preparation-id="${itemId}"]`);
  if (!item) return;
  item.classList.add("preparation-row-highlight");
  item.scrollIntoView({ behavior: "smooth", block: "center" });
  window.setTimeout(() => item.classList.remove("preparation-row-highlight"), 4000);
}

function renderDashboard(dashboard) {
  setText("jobs-saved", dashboard.jobs_saved);
  setText("applications-this-week", dashboard.applications_this_week);
  setText("follow-ups-needed", dashboard.follow_ups_needed);
  setText("high-fit-jobs", dashboard.high_fit);
  setText("average-fit-score", dashboard.average_fit_score);
  setText("interview-rate", `${dashboard.interview_rate}%`);
  setText("missing-salary", dashboard.missing_salary);
  setText("high-coding-risk", dashboard.high_coding_risk);
}

let pipelineCategory = "All";
let pipelineSort = "priority";
let pipelineDetailScrollY = 0;

function normalizedPipelineSalary(job) {
  const value = Number(job.salary_midpoint || job.salary_max || job.salary_min || 0);
  if (!value) return null;
  const currency = String(job.salary_currency || "CAD").toUpperCase();
  const toCad = { CAD: 1, USD: 1.36, EUR: 1.48, GBP: 1.74, AUD: 0.9 };
  return value * (toCad[currency] || 1);
}

function jobArrangement(job) {
  return String(job?.work_arrangement || job?.remote_type || "Unknown").trim() || "Unknown";
}

function isRemoteJob(job) {
  return jobArrangement(job).toLowerCase().includes("remote");
}

function jobLocationLabel(job) {
  const location = String(job?.location || "Location not listed");
  return isRemoteJob(job) ? `${location} (geographic eligibility region)` : location;
}

function qualificationEvidenceLabel(job) {
  if (Boolean(job?.discovery_profile_independent)) return "Posting evidence only; no résumé was used";
  const confidence = String(job?.qualification_evidence_confidence || "").toLowerCase();
  const status = String(job?.qualification_match_status || "").toLowerCase();
  if (confidence === "low" || status === "partial_evidence") return "Technical qualification strength is separate from Canadian eligibility. Qualification evidence incomplete — verify résumé evidence";
  return "Technical qualification strength is separate from Canadian eligibility. Qualification match is based on stored résumé evidence";
}

function pipelineSortValue(job, mode) {
  if (mode === "qualification") return Number(job.qualification_fit_score ?? -1);
  if (mode === "priority") return Number(job.application_priority_score ?? -1);
  if (mode === "salary") return normalizedPipelineSalary(job);
  if (mode === "distance") return job.distance_km === "" || job.distance_km == null ? null : Number(job.distance_km);
  if (mode === "posted") return job.posted_date ? Date.parse(job.posted_date) : null;
  if (mode === "discovered") return job.discovery_first_seen_at ? Date.parse(job.discovery_first_seen_at) : null;
  if (mode === "deadline") return job.deadline ? Date.parse(job.deadline) : null;
  return null;
}

function sortPipelineJobs(items, mode) {
  return [...items].sort((a, b) => {
    if (mode === "priority" || mode === "qualification") {
      const categoryRank = (job) => {
        if (!job.discovery_first_seen_at) return 5; // historical/manual record
        if (job.status === "Applied" || job.discovery_state === "applied") return 3;
        if (job.discovery_state === "saved") return 1;
        if (job.discovery_state === "ignored") return 4;
        if (job.discovery_result_category === "actionable") return 0;
        if (job.discovery_result_category === "review_required") return 2;
        return 6; // excluded or otherwise ineligible
      };
      const categoryDifference = categoryRank(a) - categoryRank(b);
      if (categoryDifference) return categoryDifference;
    }
    const left = pipelineSortValue(a, mode);
    const right = pipelineSortValue(b, mode);
    if (left === null && right === null) return Number(a.id || 0) - Number(b.id || 0);
    if (left === null) return 1;
    if (right === null) return -1;
    return mode === "distance" || mode === "deadline" ? left - right : right - left;
  });
}

function renderPipelineDashboard(jobs) {
  const items = Array.isArray(jobs) ? jobs : [];
  const categories = ["All", ...new Set(items.map((job) => String(job.role_type || "").trim()).filter(Boolean))];
  const filters = document.getElementById("pipeline-filters");
  if (!filters) return;
  if (!categories.includes(pipelineCategory)) pipelineCategory = "All";
  filters.innerHTML = categories.map((category) => `<button class="pipeline-filter ${category === pipelineCategory ? "active" : ""}" role="tab" aria-selected="${category === pipelineCategory}" data-category="${escapeHtml(category)}">${escapeHtml(category)}</button>`).join("");
  filters.querySelectorAll("button").forEach((button) => button.addEventListener("click", () => {
    pipelineCategory = button.dataset.category || "All";
    renderPipelineDashboard(items);
  }));
  const sortControl = document.getElementById("pipeline-sort");
  if (sortControl) {
    sortControl.value = pipelineSort;
    sortControl.onchange = (event) => { pipelineSort = event.target.value; renderPipelineDashboard(state.jobs); };
  }
  const filtered = pipelineCategory === "All" ? items : items.filter((job) => String(job.role_type || "") === pipelineCategory);
  const discovered = items.filter((job) => Boolean(job.discovery_first_seen_at));
  const actionable = discovered.filter((job) => job.discovery_result_category === "actionable");
  setText("pipeline-discovered", discovered.length);
  setText("pipeline-matches", actionable.filter((job) => Number(job.qualification_fit_score || 0) >= 75).length);
  setText("pipeline-ready", items.filter((job) => ["ready_for_review"].includes(job.preparation_status)).length);
  const cards = document.getElementById("pipeline-cards");
  if (!filtered.length) {
    cards.innerHTML = `<p class="pipeline-empty">No saved jobs match this category.</p>`;
    return;
  }
  cards.innerHTML = sortPipelineJobs(filtered, pipelineSort).map((job) => {
    const profileFree = Boolean(job.discovery_profile_independent);
    const score = Number(profileFree ? (job.opportunity_score ?? job.application_priority_score ?? 0) : (job.qualification_fit_score ?? job.fit_score ?? 0));
    const applicationPriority = Number(job.application_priority_score || 0);
    const jobPriority = Number(job.overall_score || job.fit_score || 0);
    const categoryLabel = job.discovery_first_seen_at
      ? `Discovered · ${String(job.discovery_result_category || "review_required").replaceAll("_", " ")}`
      : "historical/manual";
    const postingUrl = job.application_url || job.url || "";
    const openPosting = postingUrl
      ? `<a class="button small" href="${escapeAttribute(postingUrl)}" target="_blank" rel="noreferrer">Open job posting</a>`
      : `<button class="button small" type="button" disabled title="No original or application URL was stored.">Open job posting</button>`;
    const applied = job.status === "Applied" || job.discovery_state === "applied";
    const statusActions = `<div class="pipeline-actions" aria-label="Job actions">${openPosting}<button class="button small ghost" type="button" data-pipeline-action="applied" data-job-id="${job.id}" ${applied ? "disabled" : ""}>${applied ? "Applied" : "Mark Applied"}</button><button class="button small ghost" type="button" data-pipeline-action="save" data-job-id="${job.id}" ${applied ? "disabled" : ""}>Save for later</button><button class="button small ghost" type="button" data-pipeline-action="skip" data-job-id="${job.id}">Skip</button><button type="button" data-job-id="${job.id}" class="button small ghost pipeline-action">View details</button></div>`;
    const scoreLabel = profileFree ? "Job Opportunity Score" : "Qualification Match";
    const scoreMeta = profileFree ? "Posting evidence only" : `Application Priority ${applicationPriority} · Job Priority ${jobPriority}`;
    return `<article class="pipeline-card" data-job-id="${job.id}"><div><h3>${escapeHtml(job.title || "Untitled role")}</h3><p>${escapeHtml(job.company || "Unknown company")} · <strong>${escapeHtml(jobArrangement(job))}</strong> · ${escapeHtml(jobLocationLabel(job))}</p><p class="pipeline-subline">${escapeHtml(categoryLabel)}${profileFree ? "" : ` · ${escapeHtml(job.qualification_fit_label || "Qualification fit")}`}</p></div><div class="pipeline-score"><strong>${score}%</strong><span>${scoreLabel}</span><small>${escapeHtml(profileFree ? scoreMeta : `${scoreMeta} · ${qualificationEvidenceLabel(job)}`)}</small></div>${statusActions}</article>`;
  }).join("");
  cards.querySelectorAll(".pipeline-card").forEach((card) => card.addEventListener("click", (event) => {
    if (event.target.closest("button, a")) return;
    openPipelineJobDetails(Number(card.dataset.jobId));
  }));
  cards.querySelectorAll(".pipeline-action").forEach((button) => button.addEventListener("click", () => {
    openPipelineJobDetails(Number(button.dataset.jobId));
  }));
  cards.querySelectorAll("[data-pipeline-action]").forEach((button) => button.addEventListener("click", () => {
    const id = Number(button.dataset.jobId);
    if (button.dataset.pipelineAction === "applied") markPipelineApplied(id);
    else if (button.dataset.pipelineAction === "save") savePipelineJob(id);
    else skipPipelineJob(id);
  }));
}

function todayIsoDate() {
  return new Date().toISOString().slice(0, 10);
}

async function markPipelineApplied(id) {
  const job = state.jobs.find((item) => Number(item.id) === Number(id));
  if (!job || job.status === "Applied" || state.pendingAppliedJobs.has(id)) return;
  const appliedDate = window.prompt("Application date (YYYY-MM-DD)", todayIsoDate());
  if (appliedDate === null) return;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(appliedDate)) return toast("Use an application date in YYYY-MM-DD format.");
  if (!window.confirm(`Mark ${job.title || "this job"} as applied?`)) return;
  state.pendingAppliedJobs.add(id);
  try {
    const applied = await api.send(`/api/jobs/${id}/applied`, "POST", { date_applied: appliedDate, candidate_profile_id: state.selectedCandidateProfileId });
    const index = state.jobs.findIndex((item) => Number(item.id) === Number(id));
    if (index >= 0) state.jobs[index] = { ...state.jobs[index], ...applied };
    toast(`Marked applied on ${applied.date_applied || appliedDate}`);
    renderPipelineDashboard(state.jobs);
    if (!document.getElementById("pipeline-job-details")?.hidden) openPipelineJobDetails(id);
  } catch (error) {
    toast(error.message);
  } finally {
    state.pendingAppliedJobs.delete(id);
  }
}

async function savePipelineJob(id) {
  try {
    const saved = await api.send(`/api/jobs/${id}/save`, "POST", { candidate_profile_id: state.selectedCandidateProfileId });
    const index = state.jobs.findIndex((item) => Number(item.id) === Number(id));
    if (index >= 0) state.jobs[index] = { ...state.jobs[index], ...saved };
    toast("Saved for later");
    renderPipelineDashboard(state.jobs);
  } catch (error) { toast(error.message); }
}

async function skipPipelineJob(id) {
  try {
    await api.send(`/api/jobs/${id}/skip`, "POST", { candidate_profile_id: state.selectedCandidateProfileId });
    const index = state.jobs.findIndex((item) => Number(item.id) === Number(id));
    if (index >= 0) state.jobs[index] = { ...state.jobs[index], discovery_state: "ignored" };
    toast("Skipped; it remains available in history");
    renderPipelineDashboard(state.jobs);
  } catch (error) { toast(error.message); }
}

function openPipelineJobDetails(id) {
  const job = state.jobs.find((item) => Number(item.id) === Number(id));
  const panel = document.getElementById("pipeline-job-details");
  if (!job || !panel) return;
  if (panel.hidden) pipelineDetailScrollY = window.scrollY;
  const requirements = [job.required_skills, job.preferred_skills, job.responsibilities].filter(Boolean).join("\n\n");
  const profileFree = Boolean(job.discovery_profile_independent);
  const reasons = (profileFree ? (job.opportunity_score_reasons || []) : (job.qualification_fit_reasons || [])).map((reason) => `<li>${escapeHtml(reason)}</li>`).join("") || "<li>Review the original posting evidence before applying.</li>";
  const postingUrl = job.application_url || job.url || "";
  const applied = job.status === "Applied" || job.discovery_state === "applied";
  const primaryActions = `<div class="pipeline-detail-actions" aria-label="Job actions">${postingUrl ? `<a class="button" href="${escapeAttribute(postingUrl)}" target="_blank" rel="noreferrer">Open job posting</a>` : `<button class="button" type="button" disabled title="No original or application URL was stored.">Open job posting unavailable</button>`}<button class="button ghost" type="button" data-detail-applied="${job.id}" ${applied ? "disabled" : ""}>${applied ? "Applied" : "Mark Applied"}</button><button class="button ghost" type="button" data-detail-save="${job.id}" ${applied ? "disabled" : ""}>Save for later</button><button class="button ghost" type="button" data-detail-skip="${job.id}">Skip</button>${renderMapLinks(job)}</div>`;
  const advancedActions = state.advancedFeatures ? `<button class="button ghost" type="button" data-prepare-job="${job.id}">Prepare application</button>` : "";
  const detailScoreLabel = profileFree ? "Job Opportunity Score" : "Qualification Match";
  const detailScore = profileFree ? Number(job.opportunity_score ?? job.application_priority_score ?? 0) : Number(job.qualification_fit_score ?? job.fit_score ?? 0);
  const locationDetail = isRemoteJob(job)
    ? `<strong>Eligibility region</strong><p>${escapeHtml(jobLocationLabel(job))}</p>`
    : `<strong>Workplace</strong><p>${escapeHtml(resultWorkplaceLabel(job))}</p><strong>Distance</strong><p>${escapeHtml(resultDistanceLabel(job))}</p>`;
  panel.innerHTML = `<div class="pipeline-detail-header"><div><span class="eyebrow">Job details</span><h3 id="pipeline-detail-title">${escapeHtml(job.title || "Untitled role")}</h3><p>${escapeHtml(job.company || "Unknown company")} · <strong>${escapeHtml(jobArrangement(job))}</strong> · ${escapeHtml(jobLocationLabel(job))}</p></div><button class="button ghost small" type="button" data-close-job-details>Close</button></div>${primaryActions}<div class="pipeline-detail-grid"><div><strong>${detailScoreLabel}</strong><p class="pipeline-detail-score">${detailScore}%</p><p class="muted">${escapeHtml(qualificationEvidenceLabel(job))}</p><ul>${reasons}</ul><div class="experience-summary">${renderExperienceSummary(job)}</div><p class="muted">Source evidence: ${escapeHtml(job.qualification_evidence_source || "Not available")}</p></div><div><strong>Salary</strong><p>${escapeHtml(displaySalary(job))}</p>${locationDetail}<strong>Canada eligibility</strong><p>${escapeHtml(job.canadian_eligibility || "unknown")}</p><strong>Posting status</strong><p>${escapeHtml(job.posting_availability || "unverified")}</p><strong>Posting date</strong><p>${escapeHtml(job.posted_date || "Not listed")}</p><strong>Deadline</strong><p>${escapeHtml(job.deadline || "Not listed")}</p></div></div><details open><summary>Requirements and responsibilities</summary><pre>${escapeHtml(requirements || "No structured requirements were stored.")}</pre></details><details><summary>Full job description</summary><pre>${escapeHtml(job.job_description || "No job description was stored.")}</pre></details><p class="pipeline-detail-links">${job.url ? `<a href="${escapeAttribute(job.url)}" target="_blank" rel="noreferrer">Original posting</a>` : "Original posting unavailable"}${job.application_url && job.application_url !== job.url ? ` · <a href="${escapeAttribute(job.application_url)}" target="_blank" rel="noreferrer">Application page</a>` : ""}</p><div class="actions">${advancedActions}<button class="button ghost" type="button" data-edit-job="${job.id}">Edit job</button></div>`;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "true");
  panel.setAttribute("aria-labelledby", "pipeline-detail-title");
  panel.hidden = false;
  panel.classList.add("is-open");
  panel.querySelector("[data-close-job-details]").addEventListener("click", () => {
    panel.hidden = true;
    panel.classList.remove("is-open");
    window.scrollTo({ top: pipelineDetailScrollY, behavior: "auto" });
  });
  panel.querySelector("[data-detail-applied]")?.addEventListener("click", () => markPipelineApplied(id));
  panel.querySelector("[data-detail-save]")?.addEventListener("click", () => savePipelineJob(id));
  panel.querySelector("[data-detail-skip]")?.addEventListener("click", () => skipPipelineJob(id));
  panel.querySelector("[data-prepare-job]")?.addEventListener("click", () => queueDiscoveryJob(id));
  panel.querySelector("[data-edit-job]").addEventListener("click", () => { panel.hidden = true; switchTab({ currentTarget: { dataset: { tab: "tracker" } } }); loadJob(job); });
  panel.querySelector("[data-close-job-details]").focus();
  const existingPreparation = state.preparationQueue.find((item) => Number(item.job_id) === Number(id));
  if (existingPreparation) renderPipelinePreparationState(job, existingPreparation);
}

function workplaceAlternatives(job) {
  return Array.isArray(job?.workplace_alternatives) ? job.workplace_alternatives.filter((item) => item && (item.address || item.postal_code)) : [];
}

function mapDestination(job, alternative = null) {
  return String(alternative?.address || job?.workplace_address || "").trim();
}

function googleMapsUrl(job, mode = "driving", alternative = null) {
  const destination = mapDestination(job, alternative);
  const arrangement = String(job?.work_arrangement || job?.remote_type || "").toLowerCase();
  if (!destination || arrangement.includes("remote")) return "";
  const origin = String(job?.distance_origin_label || value("discovery-distance-origin") || "").trim();
  const originParam = origin ? `&origin=${encodeURIComponent(origin)}` : "";
  return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(destination)}${originParam}&travelmode=${encodeURIComponent(mode)}`;
}

function workplaceConfirmationButton(job) {
  if (!job?.id || String(job.workplace_precision || "").toLowerCase() === "owner-confirmed") return "";
  return `<button class="button ghost small" type="button" data-confirm-workplace="${escapeAttribute(job.id)}">Verify or enter workplace</button>`;
}

function renderMapLinks(job) {
  const alternatives = workplaceAlternatives(job);
  const candidate = alternatives.find((alternative) => String(alternative.assignment_status || "").toLowerCase() === "candidate_unverified");
  if (candidate) {
    const query = String(candidate.address || candidate.postal_code || job.location || "").trim();
    const verifyUrl = query ? `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(query)}` : "";
    return verifyUrl ? `<span class="map-links" aria-label="Verify workplace"><a class="button ghost small" href="${escapeAttribute(verifyUrl)}" target="_blank" rel="noreferrer">Check in Google Maps</a>${employerMapSearchLink(job)}${workplaceConfirmationButton(job)}</span>` : `${employerMapSearchLink(job)}${workplaceConfirmationButton(job)}`;
  }
  if (alternatives.length > 1) {
    const links = alternatives.map((alternative, index) => {
      const driving = googleMapsUrl(job, "driving", alternative);
      return driving ? `<a class="button ghost small" href="${escapeAttribute(driving)}" target="_blank" rel="noreferrer">Map workplace ${index + 1}</a>` : "";
    }).join("");
    return `${links || areaMapLink(job)}${employerMapSearchLink(job)}${workplaceConfirmationButton(job)}`;
  }
  const driving = googleMapsUrl(job, "driving", alternatives[0] || null);
  if (driving) return `<span class="map-links" aria-label="Map directions"><a class="button ghost small" href="${escapeAttribute(driving)}" target="_blank" rel="noreferrer">Driving directions</a>${employerMapSearchLink(job)}${workplaceConfirmationButton(job)}</span>`;
  return `${workplaceConfirmationButton(job)}${employerMapSearchLink(job)}${areaMapLink(job)}`;
}

function renderEceInboxWorkplaceActions(job) {
  const destination = mapDestination(job) || String(job?.location || "").trim();
  const mapUrl = destination ? (googleMapsUrl(job) || `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(destination)}`) : "";
  const confirmed = String(job?.workplace_precision || "").toLowerCase() === "owner-confirmed";
  return `<span class="map-links ece-workplace-actions" aria-label="ECE workplace actions">${mapUrl ? `<a class="button ghost small" href="${escapeAttribute(mapUrl)}" target="_blank" rel="noreferrer">Open Map</a>` : ""}${confirmed ? "" : `<button class="button ghost small" type="button" data-confirm-workplace="${escapeAttribute(job.id)}">Confirm Workplace</button>`}</span>`;
}

function employerMapSearchLink(job) {
  const employer = String(job?.company || job?.employer || "").trim();
  const location = String(job?.location || "").trim();
  if (!employer) return "";
  const query = [employer, location].filter(Boolean).join(", ");
  return `<a class="button ghost small" href="https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(query)}" target="_blank" rel="noreferrer">Search employer in Google Maps</a>`;
}

async function confirmWorkplace(jobId) {
  const address = window.prompt("Enter the workplace address or postal code after checking the original posting / Google Maps:", "");
  if (address === null) return;
  const profileId = state.selectedCandidateProfileId || value("discovery-profile") || "";
  if (!profileId) { toast("Select an applicant before confirming a workplace."); return; }
  try {
    await api.send(`/api/jobs/${encodeURIComponent(jobId)}/workplace`, "POST", { candidate_profile_id: profileId, address, postal_code: address });
    toast("Workplace saved for this applicant.");
    const updated = { workplace_address: address, workplace_postal_code: address, workplace_precision: "owner-confirmed", workplace_confidence: 100 };
    [state.jobs, state.discoveryInboxJobs, state.fastApplyQueue].forEach((collection) => {
      const item = collection?.find((candidate) => Number(candidate.id) === Number(jobId));
      if (item) Object.assign(item, updated);
    });
    renderJobs();
    renderDiscoveryInbox(state.discoveryInboxJobs);
    renderFastApply();
  } catch (error) { toast(error.message); }
}

function areaMapLink(job) {
  const area = String(job?.location || job?.normalized_location || job?.workplace_postal_code || "").trim();
  if (!area || isRemoteJob(job)) return "";
  const origin = String(job?.distance_origin_label || value("discovery-distance-origin") || "").trim();
  const areaUrl = origin
    ? `https://www.google.com/maps/dir/?api=1&origin=${encodeURIComponent(origin)}&destination=${encodeURIComponent(area)}&travelmode=driving`
    : `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(area)}`;
  const label = origin ? "Approximate driving directions" : "View area on map";
  return `<span class="map-links" aria-label="Area map"><a class="button ghost small" href="${escapeAttribute(areaUrl)}" target="_blank" rel="noreferrer">${label}</a></span>`;
}

function commuteDisplayLabel(job) {
  const arrangement = String(job?.work_arrangement || job?.remote_type || "").toLowerCase();
  if (arrangement.includes("remote")) return "Commute: N/A (remote)";
  if (String(job?.commute_status || "") === "routed" && Number(job?.commute_distance_km) > 0) {
    const duration = Number(job?.commute_duration_minutes) > 0 ? ` · ${Math.round(Number(job.commute_duration_minutes))} min` : "";
    return `Driving: ${Number(job.commute_distance_km).toFixed(1)} km${duration} (routing provider)`;
  }
  if (String(job?.distance_type || "") === "straight_line" && Number(job?.distance_km) < 9999) {
    return `Straight-line only: ${Number(job.distance_km).toFixed(1)} km; driving unavailable`;
  }
  if (String(job?.distance_precision || job?.location_precision || "").toLowerCase().includes("city") || !job?.workplace_address) {
    return "Commute: Exact workplace unknown";
  }
  return "Commute: driving distance unavailable";
}

function renderWorkplaceAlternatives(job) {
  const alternatives = workplaceAlternatives(job);
  if (!alternatives.length) return "";
  const multiple = alternatives.length > 1;
  const rows = alternatives.map((item, index) => {
    const address = [item.address, item.postal_code && !String(item.address || "").includes(item.postal_code) ? item.postal_code : ""].filter(Boolean).join(", ");
    const precision = item.precision ? ` · ${escapeHtml(item.precision)}` : "";
    const distance = item.coordinates_verified && Number(item.distance_km) < 9999 ? ` · ${Number(item.distance_km)} km straight-line` : " · distance unavailable";
    return `<li><strong>${multiple ? `Workplace alternative ${index + 1}` : "Workplace"}:</strong> ${escapeHtml(address || "Address unavailable")}${precision}${distance}</li>`;
  }).join("");
  const warning = multiple ? `<p class="warning-text"><strong>Assigned site not confirmed.</strong> These are advertised alternatives, not the applicant's actual workplace.</p>` : "";
  return `<section class="workplace-alternatives">${warning}<ul>${rows}</ul></section>`;
}

function renderPipelinePreparationState(_job, item) {
  const panel = document.getElementById("pipeline-job-details");
  if (!panel || !item) return;
  const status = String(item.status || "queued").replaceAll("_", " ");
  const preparedAt = item.prepared_at ? `Last successful generation: ${new Date(item.prepared_at).toLocaleString()}` : "";
  const wrapper = document.createElement("section");
  wrapper.className = "pipeline-preparation-state";
  wrapper.dataset.pipelinePreparation = item.id;
  const message = item.status === "approved"
    ? "Approved for your next manual step. Nothing was submitted."
    : item.status === "ready_for_review"
      ? "Documents are ready for review."
      : item.status === "preparing"
        ? "Document generation is in progress."
        : item.status === "failed"
          ? "Preparation needs attention."
          : "Package is queued; generation is managed in the application queue.";
  wrapper.innerHTML = `<h4>Application package</h4><p class="pipeline-preparation-status"><strong>${escapeHtml(status)}</strong></p><p class="muted">${escapeHtml(message)}</p>${preparedAt ? `<p class="success-text">${escapeHtml(preparedAt)}</p>` : ""}<button class="button small" type="button" data-view-application-package>View application package</button>`;
  panel.querySelector("[data-pipeline-preparation]")?.remove();
  panel.appendChild(wrapper);
  wrapper.querySelector("[data-view-application-package]")?.addEventListener("click", () => focusPreparationPackage(item.id));
}

function renderProfile(profile) {
  profileFields.forEach((field) => setValue(`profile-${field}`, profile[toSnake(field)] || ""));
  renderProfileLocationStatus(profile);
}

function renderTemplateStatus(profile) {
  const hasDocx = Boolean(profile.cover_letter_docx_template_path);
  setText(
    "cover-letter-template-status",
    hasDocx
      ? "DOCX template uploaded — formatting-preserving generation available"
      : "No DOCX template uploaded — standard cover-letter formatting will be used"
  );
}

function hasDiscoveryOrigin() {
  const profile = state.profile || {};
  return Boolean(profile.home_location_normalized && profile.home_location_latitude && profile.home_location_longitude && ["saved", "cached"].includes(String(profile.home_location_status || "").toLowerCase()));
}

function renderProfileLocationStatus(profile) {
  const element = document.getElementById("profile-location-status");
  if (!element) return;
  const status = String(profile.home_location_status || "").toLowerCase();
  if (!profile.location) {
    element.textContent = "No home location saved yet.";
    return;
  }
  if (status === "failed") {
    element.textContent = `Location could not be geocoded: ${profile.home_location_error || "unknown error"}`;
    return;
  }
  if (status === "missing") {
    element.textContent = "No home location saved yet.";
    return;
  }
  const precision = profile.home_location_precision || "approximate";
  const normalized = profile.home_location_normalized || profile.location;
  const confidence = profile.home_location_confidence ? `, confidence ${profile.home_location_confidence}%` : "";
  const geocodedAt = profile.home_location_geocoded_at ? ` · checked ${profile.home_location_geocoded_at}` : "";
  element.innerHTML = `Location saved: ${escapeHtml(normalized)} — ${escapeHtml(precision)}${confidence}${geocodedAt}`;
}

function renderOllamaHealth(report) {
  const element = document.getElementById("ollama-health-status");
  if (!element) return;
  if (!report) {
    element.textContent = "Ollama health has not been checked yet.";
    return;
  }
  const parts = [
    report.summary || `Status: ${report.status || "unknown"}`,
    report.enabled ? `Model: ${report.model_name || ""}` : "Disabled",
    report.base_url ? `URL: ${report.base_url}` : "",
    report.reachable ? "Reachable" : "",
    report.model_available ? "Model available" : "",
    report.failure_reason ? `Reason: ${report.failure_reason}` : "",
    report.pull_command ? `Pull: ${report.pull_command}` : "",
  ].filter(Boolean);
  element.textContent = parts.join(" | ");
}

function renderEvidenceLibrary(items) {
  const element = document.getElementById("evidence-library");
  if (!element) return;
  if (!Array.isArray(items) || !items.length) {
    element.classList.add("empty");
    element.textContent = "Saved evidence will appear here.";
    return;
  }
  element.classList.remove("empty");
  element.innerHTML = `
    <div class="review-list">
      ${items
        .slice(0, 12)
        .map(
          (item) => `
            <div class="match-item">
              <strong>${escapeHtml(item.source_label || item.source_field || "Evidence")}</strong>
              <p>${escapeHtml(item.content || "")}</p>
              <div class="actions compact">
                <button class="button small ghost" type="button" onclick="reviewEvidence(${item.id}, true)">Approve</button>
                <button class="button small ghost danger" type="button" onclick="reviewEvidence(${item.id}, false)">Reject</button>
              </div>
              <span class="muted">${item.approved ? "Approved" : "Pending"} · ${escapeHtml(item.review_notes || "")}</span>
            </div>
          `
        )
        .join("")}
    </div>
  `;
}

function applicationsWorkspaceActive() {
  return document.querySelector('.tab.active')?.dataset.workspace === "applications";
}

function refreshApplicationsHistory() {
  if (applicationsWorkspaceActive()) void loadApplicationsHistory({ page: 0 });
  else renderJobs();
}

async function loadApplicationsHistory({ page = state.applicationsHistoryPage || 0 } = {}) {
  const tbody = document.getElementById("jobs-table");
  const profileId = String(state.selectedCandidateProfileId || "");
  if (!tbody || !profileId) return;
  const category = value("status-filter").toLowerCase();
  const query = value("search").trim();
  const sort = value("sort-by") || "date";
  const pageSize = state.applicationsHistoryPageSize || 50;
  tbody.innerHTML = '<tr><td colspan="7" class="muted">Loading this applicant\'s processed applications…</td></tr>';
  try {
    const params = new URLSearchParams({ candidate_profile_id: profileId, application_history: "1", lightweight: "1", page: String(Math.max(0, page)), page_size: String(pageSize), history_category: category, history_q: query, history_sort: sort });
    const response = await api.getWithMeta(`/api/jobs?${params.toString()}`);
    if (profileId !== String(state.selectedCandidateProfileId || "")) return;
    state.applicationsHistoryPage = response.page;
    state.applicationsHistoryPageSize = response.pageSize || pageSize;
    state.applicationsHistoryTotal = response.total || 0;
    state.jobs = Array.isArray(response.data) ? response.data : [];
    const selectedProfile = state.candidateProfiles.find((profile) => String(profile.id) === profileId);
    setText("applications-selected-applicant", selectedProfile ? `Applicant: ${selectedProfile.name || selectedProfile.display_name || `Profile ${profileId}`}` : `Applicant: Profile ${profileId}`);
    const counts = await api.get(`/api/discovery/inbox/counts?candidate_profile_id=${encodeURIComponent(profileId)}`);
    setText("applications-applied-count", counts.applied ?? 0);
    setText("applications-saved-count", counts.saved ?? 0);
    setText("applications-skipped-count", counts.skipped ?? 0);
    const first = state.applicationsHistoryTotal ? state.applicationsHistoryPage * state.applicationsHistoryPageSize + 1 : 0;
    const last = Math.min(state.applicationsHistoryTotal, (state.applicationsHistoryPage + 1) * state.applicationsHistoryPageSize);
    setText("applications-page-status", state.applicationsHistoryTotal ? `${first}–${last} of ${state.applicationsHistoryTotal}` : "0 records");
    const previous = document.getElementById("applications-previous");
    const next = document.getElementById("applications-next");
    if (previous) previous.disabled = state.applicationsHistoryPage <= 0;
    if (next) next.disabled = last >= state.applicationsHistoryTotal;
    renderJobs();
  } catch (error) {
    tbody.innerHTML = `<tr><td colspan="7" class="risk high">Unable to load application history: ${escapeHtml(error.message || "unknown error")}</td></tr>`;
  }
}

function renderJobs() {
  const tbody = document.getElementById("jobs-table");
  const search = value("search").toLowerCase();
  const status = value("status-filter");
  const sortBy = value("sort-by");

  let jobs = state.jobs.filter((job) => {
    const content = `${job.company} ${job.title} ${job.location} ${job.notes} ${job.required_skills}`.toLowerCase();
    const salaryFilter = true;
    return (
      (!search || content.includes(search)) &&
      (applicationsWorkspaceActive() || !status || (job.applicant_status || job.status) === status) &&
      salaryFilter
    );
  });

  // Application history is already filtered and sorted across the complete
  // applicant-scoped relation by the server. Local sorting would only reorder
  // the current page and make pagination appear inconsistent.
  if (!applicationsWorkspaceActive()) jobs = sortJobs(jobs, sortBy);

  if (!jobs.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">No processed applications match this view.</td></tr>`;
    return;
  }

  tbody.innerHTML = jobs
    .map(
      (job) => `
        <tr>
          <td><strong>${escapeHtml(job.company)}</strong><br>${linkFor(job.url || job.application_url)}</td>
          <td>${escapeHtml(job.title)}<br><span class="muted">${escapeHtml(job.role_type || "")}</span></td>
          <td>${escapeHtml(job.location || "")}<br><span class="muted">${escapeHtml(job.remote_type || "")}</span></td>
          <td>${escapeHtml(job.applicant_status || job.status)}</td>
          <td>${escapeHtml(job.salary || "Missing")}</td>
          <td>${escapeHtml(job.date_applied || job.updated_at || job.date_added || "")}</td>
          <td>
            <div class="row-actions">
              ${["Saved", "Skipped"].includes(job.applicant_status) ? `<button class="button small ghost" type="button" onclick="restoreInboxJob(${job.id})">Restore</button>` : ""}
              ${job.applicant_status === "Applied" ? `<button class="button small ghost" type="button" onclick="followUp(${job.id})">Follow-up</button>` : ""}
              <button class="button small ghost" type="button" onclick="editJob(${job.id})">Edit</button>
            </div>
          </td>
        </tr>
      `
    )
    .join("");
}

function sortJobs(jobs, sortBy) {
  const copy = [...jobs];
  const salaryNumber = (job) => Math.max(0, ...String(job.salary || "").match(/\d+/g)?.map(Number) || [0]);
  if (sortBy === "salary") return copy.sort((a, b) => salaryNumber(b) - salaryNumber(a));
  if (sortBy === "distance") return copy.sort((a, b) => Number(a.distance_km || 999999) - Number(b.distance_km || 999999));
  if (sortBy === "posted") return copy.sort((a, b) => String(b.posted_date || "").localeCompare(String(a.posted_date || "")));
  if (sortBy === "discovered") return copy.sort((a, b) => String(b.discovery_first_seen_at || b.date_added || "").localeCompare(String(a.discovery_first_seen_at || a.date_added || "")));
  if (sortBy === "deadline") return copy.sort((a, b) => String(a.deadline || "9999").localeCompare(String(b.deadline || "9999")));
  if (sortBy === "location") return copy.sort((a, b) => String(a.location || "").localeCompare(String(b.location || "")));
  if (sortBy === "date") return copy.sort((a, b) => String(b.date_added || "").localeCompare(String(a.date_added || "")));
  return copy.sort((a, b) => Number(b.fit_score || 0) - Number(a.fit_score || 0));
}

function miniBreakdown(job) {
  const details = [
    `skills ${job.skills_match_score || 0}`,
    `role ${job.role_match_score || 0}`,
    `loc ${job.location_score || 0}`,
    `salary ${job.salary_score || 0}`,
  ].join(" | ");
  return `<details class="score-details"><summary>Legacy Job Priority details</summary><p class="muted">${escapeHtml(details)}</p></details>`;
}

function riskLabel(job) {
  const coding = Number(job.coding_risk_score || 100);
  const effort = Number(job.application_effort_score || 100);
  if (coding < 60) return `<span class="risk high">High coding</span>`;
  if (effort < 70) return `<span class="risk medium">High effort</span>`;
  return `<span class="risk low">Low</span>`;
}

function scorePill(score) {
  return `<span class="score">${Number(score || 0)}</span>`;
}

function linkFor(url) {
  if (!url) return "";
  return `<a href="${escapeAttribute(url)}" target="_blank" rel="noreferrer">Posting</a>`;
}

function getPayload() {
  const pastedDescription = value("paste-description").trim();
  const savedDescription = value("job-description").trim() || pastedDescription;
  return {
    id: value("job-id"),
    company: value("company"),
    title: value("title"),
    location: value("location"),
    url: value("url"),
    application_url: value("application-url"),
    source: value("source"),
    salary: value("salary"),
    deadline: value("deadline"),
    remote_type: value("remote-type"),
    role_type: value("role-type"),
    seniority_level: value("seniority-level"),
    status: value("status"),
    date_applied: value("date-applied"),
    fit_score: value("fit-score"),
    required_skills: value("required-skills"),
    preferred_skills: value("preferred-skills"),
    responsibilities: value("responsibilities"),
    notes: value("notes"),
    job_description: savedDescription,
    paste_description: pastedDescription,
    candidate_profile_id: state.selectedCandidateProfileId || "",
  };
}

function getProfilePayload() {
  const payload = {};
  profileFields.forEach((field) => {
    payload[toSnake(field)] = value(`profile-${field}`);
  });
  return payload;
}

async function saveJob(event) {
  event.preventDefault();
  const errorTarget = document.getElementById("job-form-error");
  if (errorTarget) { errorTarget.hidden = true; errorTarget.textContent = ""; }
  try {
    const id = value("job-id");
    const payload = getPayload();
    const saved = id ? await api.send(`/api/jobs/${id}`, "PUT", payload) : await api.send("/api/jobs", "POST", payload);
    state.activeJobId = saved.id;
    fillJobForm(saved);
    renderScore(saved);
    toast(`${saved.company || "Job"} saved`);
    await loadAll();
  } catch (error) {
    if (errorTarget) { errorTarget.hidden = false; errorTarget.textContent = `Could not save this job: ${error.message}`; }
    toast(error.message);
  }
}

async function submitProfileSave(successMessage = "Profile saved") {
  try {
    state.profile = await api.send("/api/profile", "POST", getProfilePayload());
    try {
      renderOllamaHealth(await api.get("/api/ollama/health"));
    } catch (healthError) {
      renderOllamaHealth({ status: "error", summary: healthError.message, failure_reason: healthError.message });
    }
    state.evidence = await api.get("/api/evidence").catch(() => state.evidence);
    renderEvidenceLibrary(state.evidence);
    renderProfileLocationStatus(state.profile);
    renderDiscoveryResults(state.discoveryMeta || {});
    toast(successMessage);
  } catch (error) {
    toast(error.message);
  }
}

async function saveProfile(event) {
  event.preventDefault();
  await submitProfileSave("Profile saved");
}

async function testAndSaveLocation(event) {
  event.preventDefault();
  await submitProfileSave("Location tested and saved");
}

async function reviewEvidence(id, approved) {
  try {
    await api.send(`/api/evidence/${id}/review`, "POST", { approved, review_notes: approved ? "Approved for matching" : "Rejected for matching" });
    state.evidence = await api.get("/api/evidence");
    renderEvidenceLibrary(state.evidence);
    toast("Evidence updated");
  } catch (error) {
    toast(error.message);
  }
}

async function uploadResume(event) {
  const file = event.target.files[0];
  if (!file) return;
  const data = new FormData();
  data.append("file", file);
  try {
    const result = await api.upload("/api/profile/upload", data);
    setValue("profile-resume-text", result.resume_text);
    toast("Resume text extracted");
  } catch (error) {
    toast(error.message);
  }
}

async function uploadCoverLetterTemplate(event) {
  const file = event.target.files[0];
  if (!file) return;
  const data = new FormData();
  data.append("file", file);
  data.append("template_kind", "cover_letter");
  try {
    const result = await api.upload("/api/profile/upload", data);
    setValue("profile-cover-letter-template", result.cover_letter_template || "");
    if (result.cover_letter_template_status) {
      state.profile.cover_letter_docx_template_path = result.cover_letter_docx_template_path || "";
      state.profile.cover_letter_template_status = result.cover_letter_template_status;
      renderTemplateStatus(state.profile);
    }
    toast(result.status_message || "Cover letter template uploaded");
  } catch (error) {
    toast(error.message);
  }
}

async function extractDescription() {
  const jobDescription = value("paste-description");
  if (!jobDescription) return toast("Paste a job description first");
  try {
    const details = await api.send("/api/jobs/from-description", "POST", { job_description: jobDescription, source: "Pasted description" });
    fillJobForm({ ...details, job_description: jobDescription, status: "Saved" });
    toast("Details extracted");
  } catch (error) {
    toast(error.message);
  }
}

async function extractUrl() {
  const url = value("import-url");
  if (!url) return toast("Enter a public job URL first");
  try {
    const details = await api.send("/api/jobs/from-url", "POST", { url });
    fillJobForm({ ...details, status: "Saved" });
    toast("Public URL fetched");
  } catch (error) {
    toast(error.message);
  }
}

async function generateMaterials() {
  try {
    const output = await api.send("/api/generate", "POST", getPayload());
    setValue("fit-score", output.fit_score);
    renderScore({ ...getPayload(), ...output.score_breakdown });
    state.generatedText = formatGeneratedText(output);
    renderGenerated(output);
  } catch (error) {
    toast(error.message);
  }
}

async function analyseResumeMatch() {
  try {
    const output = await api.send("/api/jobs/analyse-resume-match", "POST", getPayload());
    renderAnalysis(output);
    toast("Resume match analysed");
  } catch (error) {
    toast(error.message);
  }
}

async function generateLocalDraft() {
  const id = value("job-id");
  if (!id) return toast("Save the job first");
  try {
    const output = await api.send(`/api/jobs/${id}/tailored-draft`, "POST", {});
    state.generatedText = output.draft.text;
    document.getElementById("generated-output").classList.remove("empty");
    document.getElementById("generated-output").innerHTML = `
      <section>
        <h3>Diagnostic résumé suggestions (not an application document)</h3>
        <pre>${escapeHtml(output.draft.text)}</pre>
      </section>
    `;
    toast("Local tailored draft generated");
  } catch (error) {
    toast(error.message);
  }
}

async function rescoreCurrent() {
  const id = Number(value("job-id"));
  if (!id) return toast("Save or select a job first");
  try {
    const result = await api.send("/api/jobs/rescore", "POST", { job_ids: [id] });
    toast(`Re-scored ${result.updated} job`);
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

async function rescoreAll() {
  try {
    const result = await api.send("/api/jobs/rescore", "POST", { job_ids: "all" });
    toast(`Re-scored ${result.updated} jobs`);
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

function renderAnalysis(output) {
  const semantic = output.semantic_match || {};
  const seniority = output.seniority_analysis || {};
  const fit = output.seniority_fit || {};
  const direct = semantic.direct_matches || [];
  const transferable = semantic.transferable_matches || [];
  const gaps = semantic.missing_requirements || [];
  document.getElementById("generated-output").classList.remove("empty");
  document.getElementById("generated-output").innerHTML = `
    <section>
      <h3>Local resume match</h3>
      <p><strong>Model:</strong> ${escapeHtml(semantic.model || output.model || "keyword-fallback")} · ${semantic.model_available ? "semantic" : "keyword fallback"} · cache ${semantic.cache_hit ? "hit" : "miss"}</p>
      <p><strong>Seniority:</strong> ${escapeHtml(seniority.detected_level || "unknown")} · score ${Number(fit.score || 0)} · confidence ${Number(fit.confidence || 0)}</p>
      <p>${escapeHtml(fit.explanation || "")}</p>
      ${fit.management_role ? `<p class="risk high">Management warning</p>` : ""}
      ${fit.stretch_role ? `<p class="risk medium">Stretch-role warning</p>` : ""}
    </section>
    <section>
      <h3>Direct matches</h3>
      ${renderMatchList(direct)}
    </section>
    <section>
      <h3>Transferable matches</h3>
      ${renderMatchList(transferable)}
    </section>
    <section>
      <h3>Gaps</h3>
      <p>${escapeHtml(gaps.join(", ") || "No required-skill gaps found.")}</p>
    </section>
  `;
}

function renderMatchList(matches) {
  if (!matches.length) return `<p class="muted">None found.</p>`;
  return matches
    .slice(0, 6)
    .map(
      (match) => `
        <div class="match-item">
          <strong>${escapeHtml(match.job_requirement)}</strong>
          <p>${escapeHtml(match.matched_resume_evidence)}</p>
          <span class="muted">${escapeHtml(match.evidence_source)} · ${Number(match.confidence || 0)} · semantic ${Number(match.semantic_similarity || 0)}</span>
        </div>
      `
    )
    .join("");
}

async function generateForJob(id) {
  const job = state.jobs.find((item) => item.id === id);
  if (!job) return;
  fillJobForm(job);
  await generateMaterials();
}

function renderGenerated(output) {
  const jobId = value("job-id");
  const review = output.tailoring_review || {};
  document.getElementById("generated-output").classList.remove("empty");
  document.getElementById("generated-output").innerHTML = `
    <section>
      <h3>Score breakdown: ${output.fit_score}</h3>
      <div class="score-grid">
        ${scoreItem("Skills", output.score_breakdown.skills_match_score)}
        ${scoreItem("Role", output.score_breakdown.role_match_score)}
        ${scoreItem("Location", output.score_breakdown.location_score)}
        ${scoreItem("Remote", output.score_breakdown.remote_score)}
        ${scoreItem("Salary", output.score_breakdown.salary_score)}
        ${scoreItem("Seniority", output.score_breakdown.seniority_score)}
        ${scoreItem("Coding risk", output.score_breakdown.coding_risk_score)}
        ${scoreItem("Effort", output.score_breakdown.application_effort_score)}
      </div>
    </section>
    <section>
      <h3>Keyword guidance</h3>
      <p><strong>Matched:</strong> ${escapeHtml(output.matched_keywords.join(", ") || "None")}</p>
      <p><strong>Supported by profile:</strong> ${escapeHtml(output.supported_keywords.join(", ") || "Add more profile detail")}</p>
      <p><strong>Truthfully add:</strong> ${escapeHtml(output.missing_keywords.join(", ") || "None found")}</p>
      <p><strong>Do not add unsupported:</strong> ${escapeHtml(output.unsupported_keywords.join(", ") || "None")}</p>
    </section>
    ${renderKeywordCoverage(output.keyword_coverage)}
    <section>
      <h3>Tailoring review</h3>
      <p><strong>Extracted phrases:</strong> ${escapeHtml((review.extracted_job_phrases || []).map((item) => item.phrase || item).join(", ") || "None")}</p>
      <p><strong>Applied resume changes:</strong> ${renderReviewItems(review.applied_resume_changes)}</p>
      <p><strong>Skipped resume changes:</strong> ${renderReviewItems(review.skipped_resume_changes)}</p>
      <p><strong>Cover-letter blocks:</strong> ${renderReviewItems(review.cover_letter_evidence_blocks)}</p>
      <details>
        <summary>Matching evidence</summary>
        ${renderReviewItems(review.matching_resume_evidence, true)}
      </details>
      <details>
        <summary>Cover letter preview</summary>
        <pre>${escapeHtml(review.final_cover_letter_preview || output.cover_letter || "")}</pre>
      </details>
    </section>
    <section>
      <h3>Diagnostic résumé suggestions (not an application document)</h3>
      ${output.local_tailored_text ? `<pre>${escapeHtml(output.local_tailored_text)}</pre>` : ""}
      <pre>${escapeHtml(output.resume_text)}</pre>
    </section>
    <section>
      <h3>Cover letter</h3>
      <textarea id="cover-letter-edit" rows="12">${escapeHtml(output.cover_letter)}</textarea>
      <div class="actions compact">
        <button class="button small ghost" type="button" onclick="copyElement('cover-letter-edit')">Copy cover letter</button>
        <button class="button small ghost" type="button" onclick="saveEditedVersion('cover_letter','cover-letter-edit')">Save version</button>
      </div>
    </section>
    <section>
      <h3>Application answers</h3>
      <textarea id="answers-edit" rows="12">${escapeHtml(answersToText(output.short_answers))}</textarea>
      <div class="actions compact">
        <button class="button small ghost" type="button" onclick="copyElement('answers-edit')">Copy answers</button>
        <button class="button small ghost" type="button" onclick="saveEditedVersion('answers','answers-edit')">Save version</button>
      </div>
    </section>
  `;
}

function scoreItem(label, value) {
  return `<div><span>${Number(value || 0)}</span><p>${escapeHtml(label)}</p></div>`;
}

function renderKeywordCoverage(report) {
  if (!report) return "";
  const score = report.keywords_score || {};
  const list = (items, empty) => Array.isArray(items) && items.length
    ? `<div class="keyword-records">${items.map((item) => {
      const keyword = item.keyword || item.normalized || item.requirement || "Keyword";
      const status = item.match_type === "equivalent" ? "Equivalent" : item.match_type === "exact" ? "Exact" : item.match_type === "related_review" ? "Related" : "Missing";
      const category = item.requirement_type || "unclassified";
      const detail = item.evidence
        ? `<div class="keyword-evidence"><strong>Found as:</strong> ${escapeHtml(item.found_as || keyword)}<br><strong>Source:</strong> ${escapeHtml(item.source_section || "Résumé")}<br><strong>Evidence:</strong> ${escapeHtml(item.evidence)}</div>`
        : `<div class="keyword-evidence muted">No résumé evidence recorded.</div>`;
      return `<details class="keyword-record"><summary><span class="keyword-chip">${escapeHtml(keyword)}</span><span class="keyword-status">${escapeHtml(status)}</span><span class="keyword-category">${escapeHtml(category)}</span></summary>${detail}</details>`;
    }).join("")}</div>`
    : `<p class="muted">${escapeHtml(empty)}</p>`;
  const eligibility = Array.isArray(report.eligibility_concerns) && report.eligibility_concerns.length
    ? `<h4>Eligibility concerns</h4>${list(report.eligibility_concerns, "None")}`
    : `<p class="muted">No nontechnical eligibility concerns.</p>`;
  const preferredScore = score.preferred && score.preferred.status === "assessed"
    ? `${Number(score.preferred.score_percent || 0)}% (${Number(score.preferred.matched || 0)}/${Number(score.preferred.total || 0)})`
    : "Not assessed";
  const scoreSection = score.total != null ? `
    <section class="keywords-score-panel">
      <h3>Keywords Score</h3>
      <p><strong>${Number(score.score_percent || 0)}%</strong> · ${Number(score.matched_count || 0)}/${Number(score.total || 0)} eligible keywords matched</p>
      <p><strong>Required (explicitly classified only):</strong> ${score.required && score.required.status === "assessed" ? `${Number(score.required.score_percent || 0)}% (${Number(score.required.matched || 0)}/${Number(score.required.total || 0)})` : "Not assessed"} · <strong>Preferred:</strong> ${preferredScore}</p>
      <p class="muted">Keywords Score measures coverage in the selected résumé. Overall Fit is a separate job prioritization metric and may use the saved active profile.</p>
      ${score.review_before_applying ? `<p class="risk medium"><strong>Review job fit</strong><br>Coverage is below the configurable ${Number(score.review_threshold_percent || 70)}% review guideline.</p>` : `<p class="muted">No keyword coverage review warning.</p>`}
      <h4>Matched</h4>${list(score.matched, "No exact or equivalent keyword matches.")}
      <h4>Related evidence for review</h4>${list(score.related, "None identified.")}
      <h4>Missing</h4>${list(score.missing, "No eligible keywords missing.")}
      <p class="muted">${escapeHtml(score.heuristic_note || "Keyword coverage is a review heuristic, not a hiring decision.")}</p>
    </section>` : "";
  return `
    ${scoreSection}
    <section>
      <h3>Nontechnical job fit</h3>
      ${eligibility}
    </section>
  `;
}

function renderReviewItems(items, includeMatch = false) {
  if (!Array.isArray(items) || !items.length) return `<span class="muted">None</span>`;
  return `
    <ul class="review-list">
      ${items
        .slice(0, 6)
        .map((item) => {
          const title = item.matched_job_phrase || item.job_phrase || item.original_text || item.section || "Item";
          const detail = includeMatch
            ? `${item.evidence_section || ""} · ${item.exact_original_resume_paragraph || item.supporting_evidence || ""}`
            : item.new_text || item.proposed_text || item.supporting_evidence || "";
          return `<li><strong>${escapeHtml(title)}</strong><div>${escapeHtml(detail)}</div></li>`;
        })
        .join("")}
    </ul>
  `;
}

function formatGeneratedText(output) {
  return [
    `Fit score: ${output.fit_score}`,
    `Matched: ${output.matched_keywords.join(", ")}`,
    `Supported: ${output.supported_keywords.join(", ")}`,
    `Truthfully add: ${output.missing_keywords.join(", ")}`,
    `Unsupported: ${output.unsupported_keywords.join(", ")}`,
    "",
    output.resume_text,
    "",
    "Cover letter:",
    output.cover_letter,
    "",
    "Application answers:",
    answersToText(output.short_answers),
  ].join("\n");
}

function answersToText(answers) {
  return answers.map((item) => `${item.question}\n${item.answer}`).join("\n\n");
}

function fillJobForm(job) {
  state.activeJobId = job.id || "";
  setValue("job-id", job.id || "");
  setValue("company", job.company);
  setValue("title", job.title);
  setValue("location", job.location);
  setValue("url", job.url);
  setValue("application-url", job.application_url);
  setValue("source", job.source);
  setValue("salary", job.salary);
  setValue("deadline", job.deadline);
  setValue("remote-type", job.remote_type);
  setValue("role-type", job.role_type || "other");
  setValue("seniority-level", job.seniority_level);
  setValue("status", job.status || "Saved");
  setValue("date-applied", job.date_applied);
  setValue("fit-score", job.fit_score || 0);
  setValue("required-skills", job.required_skills);
  setValue("preferred-skills", job.preferred_skills);
  setValue("responsibilities", job.responsibilities);
  setValue("notes", job.notes);
  setValue("job-description", job.job_description);
  renderScore(job);
  document.querySelector('[data-tab="tracker"]').click();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function renderScore(job) {
  const scoreFields = [
    "skills_match_score",
    "role_match_score",
    "location_score",
    "remote_score",
    "salary_score",
    "seniority_score",
    "coding_risk_score",
    "application_effort_score",
  ];
  scoreFields.forEach((field) => setValue(toKebab(field), job[field] || 0));
  setValue("fit-score", job.fit_score || 0);
  const breakdown = job.score_breakdown?.breakdown || job.breakdown || job.score_breakdown || {};
  const notes = breakdown.notes || [];
  document.getElementById("score-notes").innerHTML = notes.length
    ? notes.map((note) => `<div>${escapeHtml(note)}</div>`).join("")
    : "No score notes yet.";
}

function editJob(id) {
  const job = state.jobs.find((item) => item.id === id);
  if (!job) return;
  setValue("edit-dialog-job-id", job.id);
  setValue("edit-dialog-company", job.company || "");
  setValue("edit-dialog-title", job.title || "");
  setValue("edit-dialog-status", job.status || "Discovered");
  setValue("edit-dialog-date-applied", job.date_applied || "");
  setValue("edit-dialog-notes", job.notes || "");
  const error = document.getElementById("edit-dialog-error");
  if (error) { error.hidden = true; error.textContent = ""; }
  document.getElementById("edit-job-dialog")?.showModal();
}

async function saveEditDialog(event) {
  event.preventDefault();
  const id = value("edit-dialog-job-id");
  if (!id) return;
  const error = document.getElementById("edit-dialog-error");
  try {
    await api.send(`/api/jobs/${id}`, "PUT", {
      company: value("edit-dialog-company"), title: value("edit-dialog-title"),
      status: value("edit-dialog-status"), date_applied: value("edit-dialog-date-applied"),
      notes: value("edit-dialog-notes"), candidate_profile_id: state.selectedCandidateProfileId || "",
    });
    document.getElementById("edit-job-dialog")?.close();
    if (applicationsWorkspaceActive()) await loadApplicationsHistory({ page: state.applicationsHistoryPage });
    else renderJobs();
    toast("Vacancy updated");
  } catch (requestError) {
    if (error) { error.hidden = false; error.textContent = requestError.message || "Could not update vacancy."; }
  }
}

async function followUp(id) {
  const job = state.jobs.find((item) => item.id === id);
  if (!job) return;
  try {
    const result = await api.send("/api/follow-up", "POST", job);
    state.generatedText = result.message;
    setValue("follow-up-dialog-message", result.message || "");
    document.getElementById("follow-up-dialog")?.showModal();
  } catch (error) {
    toast(error.message);
  }
}

async function deleteJob(id) {
  const job = state.jobs.find((item) => item.id === id);
  if (!job || !confirm(`Delete ${job.company} - ${job.title}?`)) return;
  try {
    await api.send(`/api/jobs/${id}`, "DELETE", {});
    toast("Job deleted");
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

async function saveEditedVersion(kind, elementId) {
  const id = value("job-id");
  if (!id) return toast("Save the job first");
  try {
    await api.send(`/api/jobs/${id}/versions`, "POST", { kind, content: value(elementId) });
    toast("Version saved");
  } catch (error) {
    toast(error.message);
  }
}

function clearVisibleDiscoveryResults() {
  state.discoveryResults = [];
  state.discoveryAllResults = [];
  state.discoveryExcludedResults = [];
  state.discoverySearchKey = "";
  state.discoverySearchCriteria = {};
  state.discoveryMeta = {};
  setDiscoveryControlsEnabled(false);
  const target = document.getElementById("discovery-results");
  if (target) {
    target.classList.add("empty");
    target.textContent = "Search results will appear here.";
  }
  const status = document.getElementById("discovery-status");
  if (status) status.textContent = "";
}

function applyDiscoveryWorkflow(workflow = "software", { reset = false } = {}) {
  const selected = workflow === "ece" ? "ece" : "software";
  state.discoveryWorkflow = selected;
  const advancedSettings = document.getElementById("discovery-advanced-settings");
  if (advancedSettings) advancedSettings.hidden = selected === "ece";
  const initializeControls = reset || !String(value("discovery-keywords") || "").trim();
  setValue("discovery-workflow", selected);
  if (initializeControls) {
    setValue("discovery-search-mode", selected === "software" ? "shortlist" : "title");
    setValue("discovery-title-match-mode", "related");
    setValue("discovery-keywords", selected === "software" ? "software developer; junior software engineer" : "Registered Early Childhood Educator; RECE");
    setValue("discovery-distance", "");
    setValue("discovery-remote-preference", "");
    setValue("discovery-location", "");
    setValue("discovery-seniority", selected === "software" ? "entry_level,junior,intermediate" : "any");
    setValue("discovery-maximum-years", selected === "software" ? 3 : "");
    setValue("discovery-match-policy", selected === "software" ? "apply_broadly" : "strict_matching");
  }
  const policyControl = document.getElementById("discovery-match-policy");
  if (policyControl) policyControl.disabled = selected === "ece";
  setChecked("discovery-include-internships", false);
  const seniorityControl = document.getElementById("discovery-seniority");
  const yearsControl = document.getElementById("discovery-maximum-years");
  if (seniorityControl) seniorityControl.disabled = selected === "ece";
  if (yearsControl) yearsControl.disabled = selected === "ece";
  const locationControl = document.getElementById("discovery-location");
  if (locationControl) {
    const locationLabel = locationControl.closest("label");
    if (locationLabel) locationLabel.hidden = true;
  }
  ["discovery-seniority", "discovery-maximum-years", "discovery-match-policy",
    "discovery-include-provisional", "discovery-include-internships",
    "discovery-geographic-match-mode", "discovery-remote-preference",
    "discovery-title-match-mode", "discovery-keywords"].forEach((id) => {
    const control = document.getElementById(id);
    const label = control && control.closest("label");
    if (label) label.hidden = selected === "ece";
  });
  const seniorityHelp = document.getElementById("discovery-seniority-help");
  if (seniorityHelp) seniorityHelp.textContent = selected === "software"
    ? "Seniority guides ranking; Apply Broadly keeps plausible technical stretch roles visible."
    : "ECE uses its independent title and employment policy; SWE seniority controls are hidden.";
  const targetLabel = document.getElementById("discovery-target-label");
  if (targetLabel) targetLabel.firstChild.textContent = selected === "ece" ? "Target full-time jobs" : "Number of new matching jobs";
  setChecked("discovery-strict-technical", selected === "software");
  const help = document.getElementById("discovery-profile-help");
  if (help) help.textContent = selected === "software"
    ? "The selected SWE résumé is used for technical matching."
    : "The applicant is kept on the search record; ECE matching does not require a résumé.";
  if (reset) {
    withDiscoveryPreferenceWritesSuppressed(() => {
      clearDiscoveryFilters();
      clearVisibleDiscoveryResults();
    });
  }
}

function withDiscoveryPreferenceWritesSuppressed(callback) {
  state.discoveryPreferenceWriteSuppressed += 1;
  try {
    return callback();
  } finally {
    state.discoveryPreferenceWriteSuppressed = Math.max(0, state.discoveryPreferenceWriteSuppressed - 1);
  }
}

function readableEmploymentStatus(value) {
  return {
    permanent_full_time: "Permanent full-time",
    temporary_full_time: "Temporary full-time",
    full_time_unspecified_term: "Full-time (term not stated)",
    supply_or_casual: "Supply / casual",
    provisional: "Employment type unconfirmed",
  }[String(value || "").toLowerCase()] || value || "Employment type unconfirmed";
}

function applyDiscoverySearchDefaults() {
  applyDiscoveryWorkflow("software");
  setValue("discovery-search-depth", "standard");
  setValue("discovery-date-window", "14d");
  setValue("discovery-sort-mode", "best_match");
  setValue("discovery-distance", "");
  setValue("discovery-distance-origin", "");
  setValue("discovery-per-source-cap", 100);
  setValue("discovery-new-matching-target", 50);
  setValue("discovery-seniority", "entry_level,junior,intermediate");
  setValue("discovery-maximum-years", 3);
  setChecked("discovery-bypass-cache", false);
}

function syncDiscoveryDepthDefaults() {
  const depth = value("discovery-search-depth") || "standard";
  const preset = {
    quick: { date_window: "3d", per_source_cap: 25, total_cap: 50 },
    standard: { date_window: "14d", per_source_cap: 100, total_cap: 200 },
    thorough: { date_window: "30d", per_source_cap: 250, total_cap: 500 },
  }[depth] || { date_window: "14d", per_source_cap: 100, total_cap: 200 };
  setValue("discovery-date-window", preset.date_window);
  setValue("discovery-per-source-cap", preset.per_source_cap);
  setValue("discovery-fetch-budget", preset.total_cap);
}

function discoverySearchCriteriaFromControls(continuation = false) {
  const workflow = value("discovery-workflow") || state.discoveryWorkflow || "software";
  const origin = value("discovery-distance-origin");
  const isEce = workflow === "ece";
  return {
    search_mode: isEce ? "title" : "shortlist",
    match_policy: isEce ? "strict_matching" : (value("discovery-match-policy") || "apply_broadly"),
    title_match_mode: isEce ? "related" : (value("discovery-title-match-mode") || "related"),
    keywords: isEce ? "Registered Early Childhood Educator; RECE" : value("discovery-keywords"),
    // Commute From is the single location authority for both workflows. The
    // provider query must never depend on a hidden Search Area field.
    location: origin,
    distance_origin: origin,
    distance_origin_input: origin,
    original_origin: origin,
    enabled_sources: selectedDiscoverySources(),
    remote_preference: value("discovery-remote-preference"),
    distance: value("discovery-distance"),
    search_depth: value("discovery-search-depth") || "standard",
    date_window: value("discovery-date-window") || "14d",
    per_source_cap: value("discovery-per-source-cap") || 100,
    new_matching_target: Number(value("discovery-new-matching-target") || 50),
    total_cap: Math.max(200, Number(value("discovery-new-matching-target") || 50) * Math.max(4, selectedDiscoverySources().length)),
    bypass_cache: checked("discovery-bypass-cache"),
    // Software shortlist scoring needs the selected résumé. ECE title search
    // deliberately stays résumé-independent, but retains the selected
    // applicant ID for durable saved-job/application association.
    candidate_profile_id: workflow === "software" ? (value("discovery-profile") || state.selectedCandidateProfileId || "") : "",
    applicant_profile_id: value("discovery-profile") || state.selectedCandidateProfileId || "",
    shortlist_size: Number(value("discovery-new-matching-target") || 50),
    strict_technical: workflow === "software" ? checked("discovery-strict-technical") : false,
    seniority: workflow === "software" ? value("discovery-seniority") : "",
    maximum_required_years: workflow === "software" ? value("discovery-maximum-years") : "",
    include_provisional_matches: checked("discovery-include-provisional"),
    include_internships: isEce ? false : checked("discovery-include-internships"),
    geographic_match_mode: workflow === "ece" ? "provisional" : (value("discovery-geographic-match-mode") || "provisional"),
    workflow,
    continuation_index: continuation ? Number(state.discoveryContinuationIndex || 0) : 0,
  };
}

function applyDiscoverySearchCriteriaToControls(criteria = {}) {
  const workflow = criteria.workflow || (criteria.search_mode === "shortlist" ? "software" : "ece");
  const isEce = workflow === "ece";
  applyDiscoveryWorkflow(workflow);
  setValue("discovery-search-mode", isEce ? "title" : (criteria.search_mode || "title"));
  setValue("discovery-title-match-mode", isEce ? "related" : (criteria.title_match_mode || "related"));
  setValue("discovery-match-policy", isEce ? "strict_matching" : (criteria.match_policy || "apply_broadly"));
  setValue("discovery-keywords", isEce ? "Registered Early Childhood Educator; RECE" : (criteria.keywords || ""));
  setValue("discovery-location", criteria.location || criteria.discovery_location || "");
  setValue("discovery-distance-origin", criteria.distance_origin_input || criteria.original_origin || "");
  setValue("discovery-distance", criteria.distance ?? 50);
  setValue("discovery-remote-preference", criteria.remote_preference || "");
  setValue("discovery-search-depth", criteria.search_depth || "standard");
  setValue("discovery-date-window", criteria.date_window || "14d");
  setValue("discovery-per-source-cap", criteria.per_source_cap || 100);
  setValue("discovery-new-matching-target", criteria.requested_target || criteria.new_matching_target || criteria.shortlist_size || 50);
  setValue("discovery-seniority", criteria.seniority || "entry_level,junior,intermediate");
  setValue("discovery-maximum-years", criteria.maximum_required_years || 3);
  setChecked("discovery-include-provisional", criteria.include_provisional_matches !== false);
  setChecked("discovery-include-internships", !isEce && criteria.include_internships === true);
  setChecked("discovery-strict-technical", !isEce && criteria.strict_technical === true);
  setChecked("discovery-bypass-cache", criteria.bypass_cache === true);
  setValue("discovery-geographic-match-mode", criteria.geographic_match_mode || "provisional");
  document.querySelectorAll('input[name="discovery-source"]').forEach((input) => { input.checked = (criteria.enabled_sources || []).includes(input.value); });
}

async function restoreLatestDiscoverySearch() {
  try {
    const latest = await api.get("/api/discovery/results/latest");
    if (!latest.found || !Array.isArray(latest.jobs)) return;
    const metadata = latest.metadata || {};
    state.discoveryResults = latest.jobs.filter((job) => job.discovery_result_category === "actionable");
    state.discoverySearchKey = latest.search_key || "";
    state.discoverySearchCriteria = latest.search || {};
    applyDiscoverySearchCriteriaToControls(state.discoverySearchCriteria);
    const savedPreferences = state.discoverySearchKey ? await api.get(`/api/discovery/preferences?search_key=${encodeURIComponent(state.discoverySearchKey)}`).catch(() => ({})) : {};
    state.discoveryPreferences = savedPreferences.preferences || discoveryPreferencesFromControls();
    applyDiscoveryPreferencesToControls(state.discoveryPreferences);
    state.discoveryMeta = { total: Number(metadata.raw_jobs_returned || latest.jobs.length), visible_total: Number(metadata.visible_count || latest.jobs.length), duplicates: Number(metadata.duplicates_in_search || metadata.duplicates_removed || 0), source_counts: metadata.source_counts || {}, errors: metadata.source_errors || {}, diagnostics: metadata, cap_reached: Boolean(metadata.capped_count), restored_at: latest.cache_updated_at || latest.cache_created_at || "" };
    setDiscoveryControlsEnabled(true);
    renderDiscoveryResults(state.discoveryMeta);
    const status = document.getElementById("discovery-status");
    if (status) status.textContent = `Restored last completed search (${latest.cache_updated_at || latest.cache_created_at || "time unavailable"}).`;
  } catch (_) { /* a missing snapshot leaves the normal empty search view usable */ }
}

function setDiscoveryControlsEnabled(enabled) {
  ["discovery-sort-mode", "discovery-filter-toggle", "discovery-clear-filters", "discovery-view-cards", "discovery-view-table"].forEach((id) => {
    const element = document.getElementById(id);
    if (element) element.disabled = !enabled;
  });
  const filterPanel = document.getElementById("discovery-filter-panel");
  if (!enabled && filterPanel) filterPanel.hidden = true;
  updateDiscoveryFilterToggleLabel();
}

function discoverySortPreferencesFromMode(mode) {
  const sortMode = mode || "best_match";
  const sortMap = {
    best_match: { field: "application_priority_score", direction: "desc" },
    overall_score: { field: "overall_score", direction: "desc" },
    salary_desc: { field: "salary", direction: "desc", unknown_salary_position: "last" },
    salary_asc: { field: "salary", direction: "asc", unknown_salary_position: "last" },
    distance: { field: "distance", direction: "asc", remote_rule: "remote_after_local" },
    posted_date: { field: "posted_date", direction: "desc" },
    company: { field: "company", direction: "asc" },
  };
  return {
    field: "application_priority_score",
    direction: "desc",
    secondary_field: "",
    secondary_direction: "asc",
    unknown_salary_position: "last",
    remote_rule: "remote_after_local",
    ...(sortMap[sortMode] || sortMap.best_match),
  };
}

function discoverySortModeFromPreferences(sort = {}) {
  const field = sort.field || "application_priority_score";
  const direction = sort.direction || "desc";
  if (field === "salary" && direction === "asc") return "salary_asc";
  if (field === "salary" && direction === "desc") return "salary_desc";
  if (field === "distance" && direction === "asc") return "distance";
  if (field === "posted_date" && direction === "desc") return "posted_date";
  if (field === "company" && direction === "asc") return "company";
  if (field === "application_priority_score" && direction === "desc") return "best_match";
  if (field === "overall_score" && direction === "desc") return "overall_score";
  return "best_match";
}

function discoveryPreferencesFromControls() {
  return {
    sort: discoverySortPreferencesFromMode(value("discovery-sort-mode")),
    filters: {
      salary_min: value("discovery-filter-salary-min"),
      max_distance: value("discovery-filter-max-distance"),
      overall_score_min: value("discovery-filter-overall-score-min"),
      posted_within: value("discovery-filter-posted-within"),
      remote_type: value("discovery-filter-remote"),
      source: value("discovery-filter-source"),
      job_field: value("discovery-filter-job-field"),
      seniority: value("discovery-filter-seniority"),
      known_salary_only: checked("discovery-filter-known-salary"),
      known_location_only: checked("discovery-filter-known-location"),
      exact_date_only: checked("discovery-filter-exact-date"),
      company: value("discovery-filter-company"),
      title_keywords: value("discovery-filter-title-keywords"),
    },
  };
}

function applyDiscoveryPreferencesToControls(preferences = {}) {
  const sort = preferences.sort || {};
  const filters = preferences.filters || {};
  setValue("discovery-sort-mode", discoverySortModeFromPreferences(sort));
  setValue("discovery-filter-salary-min", filters.salary_min || "");
  setValue("discovery-filter-max-distance", filters.max_distance || "");
  setValue("discovery-filter-overall-score-min", filters.overall_score_min || "");
  setValue("discovery-filter-posted-within", filters.posted_within || "");
  setValue("discovery-filter-remote", filters.remote_type || "");
  setValue("discovery-filter-source", filters.source || "");
  setValue("discovery-filter-job-field", filters.job_field || "");
  setValue("discovery-filter-seniority", filters.seniority || "");
  setChecked("discovery-filter-known-salary", Boolean(filters.known_salary_only));
  setChecked("discovery-filter-known-location", Boolean(filters.known_location_only));
  setChecked("discovery-filter-exact-date", Boolean(filters.exact_date_only));
  setValue("discovery-filter-company", filters.company || "");
  setValue("discovery-filter-title-keywords", filters.title_keywords || "");
  updateDiscoveryFilterToggleLabel();
}

function updateDiscoveryFilterToggleLabel() {
  const button = document.getElementById("discovery-filter-toggle");
  if (!button) return;
  const filters = discoveryPreferencesFromControls().filters || {};
  const count = [
    filters.salary_min,
    filters.max_distance,
    filters.overall_score_min,
    filters.posted_within,
    filters.remote_type,
    filters.source,
    filters.job_field,
    filters.seniority,
    filters.known_salary_only,
    filters.known_location_only,
    filters.exact_date_only,
    filters.company,
    filters.title_keywords,
  ].filter((value) => value !== "" && value !== false && value != null).length;
  button.textContent = count ? `Filter (${count})` : "Filter";
}

function toggleDiscoveryFilters() {
  const panel = document.getElementById("discovery-filter-panel");
  if (!panel) return;
  panel.hidden = !panel.hidden;
  updateDiscoveryFilterToggleLabel();
}

function persistDiscoveryPreferences() {
  const profileId = String(state.selectedCandidateProfileId || value("discovery-profile") || "");
  if (!profileId) return Promise.resolve();
  const preferences = { ...discoveryPreferencesFromControls(), search: discoverySearchCriteriaFromControls() };
  const workflow = state.discoveryWorkflow;
  const searchKey = state.discoverySearchKey;
  const operation = () => {
    const writes = [api.send("/api/discovery/preferences", "POST", {
      candidate_profile_id: profileId,
      workflow,
      preferences,
    })];
    if (searchKey) writes.push(api.send("/api/discovery/preferences", "POST", { search_key: searchKey, preferences }));
    return Promise.all(writes);
  };
  state.discoveryPreferenceWriteChain = state.discoveryPreferenceWriteChain
    .catch(() => null)
    .then(operation)
    .catch(() => null);
  return state.discoveryPreferenceWriteChain;
}

function handleDiscoveryControlsChanged() {
  state.discoveryPreferences = discoveryPreferencesFromControls();
  if (!state.discoveryPreferenceWriteSuppressed) {
    state.discoveryPreferenceEditGeneration += 1;
    if (state.selectedCandidateProfileId || value("discovery-profile")) persistDiscoveryPreferences();
  }
  updateDiscoveryFilterToggleLabel();
  renderDiscoveryResults(state.discoveryMeta || {});
}

function setDiscoveryView(view) {
  state.discoveryView = view === "table" ? "table" : "cards";
  renderDiscoveryResults(state.discoveryMeta || {});
}

function mergeProgressiveDiscoveryJobs(jobs = [], removedIdentities = []) {
  const incoming = Array.isArray(jobs) ? jobs : [];
  const removed = new Set((Array.isArray(removedIdentities) ? removedIdentities : []).map((item) => String(item).toLowerCase()));
  // A provider-normalized event is deliberately replaced by the later,
  // authoritative qualification event for the same vacancy.
  const byIdentity = new Map();
  [...(state.discoveryResults || []), ...incoming].forEach((job) => byIdentity.set(discoveryJobKey(job), job));
  removed.forEach((identity) => byIdentity.delete(identity));
  const merged = [...byIdentity.values()];
  state.discoveryExcludedResults = merged.filter((job) => job.discovery_result_category === "excluded");
  state.discoveryResults = merged.filter((job) => job.discovery_result_category === "actionable");
  state.discoveryAllResults = state.discoveryResults.slice();
}

function acknowledgeRenderedDiscoveryJobs(searchId, jobs = []) {
  const displayed = new Set((state.discoveryResults || []).map((job) => Number(job?.id)).filter(Boolean));
  const jobIds = (Array.isArray(jobs) ? jobs : [])
    .filter((job) => displayed.has(Number(job?.id)) && job?.result_stage === "qualified" && job?.discovery_result_category === "actionable" && Number(job?.id) > 0)
    .map((job) => Number(job.id));
  if (!jobIds.length) return;
  // This acknowledgement follows renderDiscoveryResults().  A worker result
  // alone must not make a vacancy disappear if the tab closes before display.
  void api.sendOutcome(`/api/discovery/searches/${encodeURIComponent(searchId)}/delivered`, "POST", { ...discoveryApplicantActionPayload(), job_ids: jobIds })
    .then((outcome) => { if (!outcome?.ok) { state.discoveryDeliveryPending = jobIds; toast("Results are visible but Seen acknowledgement will retry after refresh."); } })
    .catch(() => { state.discoveryDeliveryPending = jobIds; toast("Results are visible but Seen acknowledgement will retry after refresh."); });
}

function renderProgressiveSearchProgress(payload = {}) {
  const progress = payload.progress || payload.search_progress || {};
  const providers = payload.provider_states || payload.providers || {};
  const target = document.getElementById("discovery-progress");
  if (!target) return;
  const providerText = Object.entries(providers).map(([name, info]) => {
    const status = info?.state || info?.provider_status || info?.status || (info?.error ? "failed" : info?.result_count ? "working" : "not attempted");
    return `${sourceLabel(name)}: ${status}`;
  }).join(" · ");
  target.hidden = false;
  target.innerHTML = `<strong>Search ${escapeHtml(payload.search_id || state.discoveryActiveSearchId || "")}</strong> · ${Number(progress.qualifying_matches ?? progress.new_matching_jobs ?? progress.new_matches ?? 0)} new matches · ${Number(progress.raw_inspected ?? progress.raw_jobs_inspected ?? progress.raw_jobs ?? 0)} raw inspected${providerText ? ` · ${escapeHtml(providerText)}` : ""}${payload.termination_reason ? ` · ${escapeHtml(String(payload.termination_reason).replaceAll("_", " "))}` : ""}`;
}

function progressiveSearchTerminal(payload = {}) {
  const status = String(payload.status || "").toLowerCase();
  const reason = String(payload.termination_reason || payload.progress?.termination_reason || "").toLowerCase();
  return Boolean(payload.terminated || ["paused", "completed", "completed_with_errors", "complete", "cancelled", "canceled", "failed", "error"].includes(status) || ["target_reached", "planned_queries_completed", "cancelled", "canceled", "failed", "error"].includes(reason));
}

async function pollProgressiveDiscoverySearch(searchId, after = 0, contextToken = state.loadToken, applicantId = state.selectedCandidateProfileId) {
  let sequence = Number(after || 0);
  while (state.discoveryActiveSearchId === String(searchId)) {
    const payload = await api.get(`/api/discovery/searches/${encodeURIComponent(searchId)}?after=${sequence}`);
    if (contextToken !== state.loadToken || String(applicantId || "") !== String(state.selectedCandidateProfileId || "")) return;
    const incomingJobs = payload.new_jobs || payload.jobs || payload.results || [];
    mergeProgressiveDiscoveryJobs(incomingJobs, payload.removed_identities || []);
    sequence = Number(payload.next_sequence ?? payload.progress?.next_sequence ?? sequence);
    state.discoveryContinuationIndex = sequence;
    state.discoveryMeta = {
      ...state.discoveryMeta,
      total: Number(payload.progress?.raw_jobs_inspected ?? payload.raw_jobs_inspected ?? state.discoveryResults.length),
      visible_total: state.discoveryResults.length,
      search_progress: payload.progress || payload.search_progress || {},
      diagnostics: payload.diagnostics || state.discoveryMeta.diagnostics || {},
      provider_states: payload.provider_states || payload.providers || {},
      errors: payload.errors || {},
      termination_reason: payload.termination_reason || payload.progress?.termination_reason || "",
    };
    renderProgressiveSearchProgress({ ...payload, search_id: searchId });
    renderDiscoveryResults(state.discoveryMeta);
    acknowledgeRenderedDiscoveryJobs(searchId, incomingJobs);
    if (progressiveSearchTerminal(payload)) break;
    await new Promise((resolve) => window.setTimeout(resolve, 700));
  }
  const stop = document.getElementById("discovery-stop");
  if (stop) stop.hidden = true;
  const status = document.getElementById("discovery-status");
  if (status && state.discoveryActiveSearchId === String(searchId)) {
    const reason = state.discoveryMeta.termination_reason || "completed";
    status.textContent = reason === "cancelled" || reason === "canceled" ? "Search cancelled; results received before cancellation were kept." : `Search ended: ${String(reason).replaceAll("_", " ")}.`;
  }
  state.discoveryActiveSearchId = "";
}

async function tryProgressiveDiscoverySearch(criteria) {
  const contextToken = state.loadToken;
  const applicantId = state.selectedCandidateProfileId || criteria.candidate_profile_id || "";
  const outcome = await api.sendOutcome("/api/discovery/searches", "POST", criteria);
  if (!outcome.ok || !outcome.data?.search_id) return false;
  if (contextToken !== state.loadToken || String(applicantId) !== String(state.selectedCandidateProfileId || "")) return false;
  const searchId = String(outcome.data.search_id);
  state.discoveryActiveSearchId = searchId;
  state.discoveryLastSearchId = searchId;
  state.discoverySearchKey = outcome.data.search_key || state.discoverySearchKey;
  state.discoveryResults = [];
  state.discoveryAllResults = [];
  state.discoveryMeta = { total: 0, visible_total: 0, search_progress: outcome.data.progress || {}, provider_states: outcome.data.provider_states || {}, errors: {} };
  const stop = document.getElementById("discovery-stop");
  if (stop) stop.hidden = false;
  const status = document.getElementById("discovery-status");
  if (status) status.textContent = `Search started (${searchId}); waiting for provider results…`;
  renderProgressiveSearchProgress({ ...outcome.data, search_id: searchId });
  void pollProgressiveDiscoverySearch(searchId, outcome.data.next_sequence || 0, contextToken, applicantId).catch((error) => {
    if (state.discoveryActiveSearchId === searchId) {
      state.discoveryActiveSearchId = "";
      if (status) status.textContent = `Search polling failed: ${error.message}. Retry or run the search again.`;
      if (stop) stop.hidden = true;
    }
  });
  return true;
}

async function stopProgressiveDiscoverySearch() {
  const searchId = state.discoveryActiveSearchId;
  if (!searchId) return;
  const status = document.getElementById("discovery-status");
  if (status) status.textContent = "Cancellation requested; waiting for backend confirmation…";
  try {
    const outcome = await api.sendOutcome(`/api/discovery/searches/${encodeURIComponent(searchId)}/cancel`, "POST", {});
    if (!outcome.ok) throw new Error(outcome.data?.error || `Cancellation request failed (${outcome.status})`);
    if (status) status.textContent = "Cancellation acknowledged; preserving results received so far.";
  } catch (error) {
    if (status) status.textContent = `Cancellation could not be confirmed: ${error.message}`;
  }
}

async function searchDiscovery(event, continuation = false) {
  event.preventDefault();
  const button = document.getElementById("discovery-submit");
  const status = document.getElementById("discovery-status");
  const criteria = discoverySearchCriteriaFromControls(continuation);
  if (criteria.workflow === "software" && !criteria.candidate_profile_id) {
    status.textContent = "Choose an applicant in Profiles before searching.";
    toast("Choose an applicant before searching.");
    return;
  }
  if (!criteria.applicant_profile_id) {
    status.textContent = "Choose an applicant in Profiles before searching.";
    toast("Choose an applicant before searching.");
    return;
  }
  button.disabled = true;
  const startedAt = Date.now();
  const sourceText = criteria.enabled_sources.map(sourceLabel).join(", ");
  status.textContent = `Fetching jobs from ${sourceText}...`;
  const progressTimer = window.setInterval(() => {
    const elapsedSeconds = Math.floor((Date.now() - startedAt) / 1000);
    status.textContent = elapsedSeconds >= 30
      ? `Still fetching from ${sourceText} (${elapsedSeconds}s); processing starts after provider responses return...`
      : `Fetching jobs from ${sourceText} (${elapsedSeconds}s)...`;
  }, 1000);
  try {
    if (!continuation && await tryProgressiveDiscoverySearch(criteria)) return;
    const result = await api.send("/api/discovery/jobspy", "POST", criteria);
    const responseJobs = result.jobs || [...(result.matching_jobs || result.technical_shortlist || []), ...(result.review_required_jobs || [])];
    state.discoveryExcludedResults = responseJobs.filter((job) => job.discovery_result_category === "excluded");
    state.discoveryAllResults = responseJobs.filter((job) => job.discovery_result_category === "actionable");
    state.discoveryResults = state.discoveryAllResults.slice();
    state.discoverySearchKey = result.search_key || "";
    state.discoveryLastSearchId = result.search_id || state.discoveryLastSearchId;
    state.discoveryContinuationIndex = Number(result.search_progress?.continuation_index ?? result.diagnostics?.continuation_index ?? 0);
    state.discoveryPreferences = result.preferences || discoveryPreferencesFromControls();
    state.discoverySearchCriteria = result.search || criteria;
    const backendSearch = result.search || {};
    state.discoveryMeta = {
      ...(state.discoveryMeta || {}),
      unsupportedCriteria: [
        criteria.seniority && !Object.prototype.hasOwnProperty.call(backendSearch, "seniority") ? "Target seniority" : "",
        criteria.maximum_required_years && !Object.prototype.hasOwnProperty.call(backendSearch, "maximum_required_years") ? "maximum required experience" : "",
      ].filter(Boolean),
    };
    applyDiscoveryPreferencesToControls(state.discoveryPreferences);
    state.discoveryMeta = {
      ...state.discoveryMeta,
      total: result.total || 0,
      visible_total: result.visible_total || (result.jobs || []).length,
      duplicates: result.duplicates || 0,
      source_counts: result.source_counts || {},
      errors: result.errors || {},
      diagnostics: result.diagnostics || {},
      cap_reached: Boolean(result.cap_reached),
      search_progress: result.search_progress || {},
      continuation: result.continuation || result.continue_search || null,
    };
    renderDiscoveryResults(state.discoveryMeta);
    if (state.discoveryResults.length) {
      document.getElementById("discovery-results").scrollIntoView({ behavior: "smooth", block: "start" });
    }
    setDiscoveryControlsEnabled(Boolean(state.discoveryResults.length));
    const continueButton = document.getElementById("discovery-continue");
    if (continueButton) continueButton.disabled = !Boolean(result.search_progress?.continuation_available || result.diagnostics?.continuation_available);
    const partialFailure = Object.keys(result.errors || {}).length > 0;
    const progress = result.search_progress || {};
    status.textContent = result.visible_total
      ? `${partialFailure ? "Incomplete search" : "Search completed"}: ${Number(progress.new_matching_jobs || 0)} new matching jobs found of ${Number(progress.requested_target || criteria.new_matching_target || 50)} requested; inspected ${Number(progress.raw_jobs_inspected || result.total || 0)} raw jobs.`
      : result.total
        ? `${partialFailure ? "Completed with provider errors" : "Processing completed"}: fetched ${result.total} jobs; local filters are hiding all of them.`
        : partialFailure ? "Search completed with provider errors; no jobs were returned." : "Search completed; no jobs were fetched from the selected sources.";
  } catch (error) {
    toast(error.message);
    status.textContent = error.message;
  } finally {
    window.clearInterval(progressTimer);
    button.disabled = false;
  }
}

function continuationContract() {
  const progress = state.discoveryMeta?.search_progress || {};
  const contract = state.discoveryMeta?.continuation;
  if (contract && typeof contract === "object" && (contract.url || contract.endpoint)) return contract;
  if (progress.continuation && typeof progress.continuation === "object" && (progress.continuation.url || progress.continuation.endpoint)) return progress.continuation;
  if (progress.continuation_available && state.discoveryLastSearchId) {
    return { url: `/api/discovery/searches/${encodeURIComponent(state.discoveryLastSearchId)}/continue`, method: "POST" };
  }
  return null;
}

async function continueDiscoverySearch() {
  const contract = continuationContract();
  if (!contract) {
    toast("Continue Search is not available for this search response yet.");
    return;
  }
  const button = document.querySelector("[data-discovery-continue]");
  const status = document.getElementById("discovery-status");
  if (button) button.disabled = true;
  if (status) status.textContent = "Continuing with the provider cursor; this will not repeat the same query.";
  try {
    const outcome = await api.sendOutcome(contract.url || contract.endpoint, contract.method || "POST", contract.body || {
      search_key: state.discoverySearchKey,
      search_id: state.discoveryLastSearchId,
      after: state.discoveryContinuationIndex || 0,
      continuation_token: contract.token || contract.continuation_token,
      candidate_profile_id: value("discovery-profile") || state.selectedCandidateProfileId || "",
    });
    if (!outcome.ok) throw new Error(outcome.data?.error || `Continue Search failed (${outcome.status})`);
    const result = outcome.data || {};
    // The durable async endpoint acknowledges a continuation with 202 and a
    // queued status.  It deliberately has no completed job list yet.
    if (outcome.status === 202 && result.search_id) {
      const searchId = String(result.search_id);
      state.discoveryActiveSearchId = searchId;
      state.discoveryLastSearchId = searchId;
      const stop = document.getElementById("discovery-stop");
      if (stop) stop.hidden = false;
      if (status) status.textContent = "Continue Search queued; retaining earlier results while new provider batches arrive…";
      void pollProgressiveDiscoverySearch(searchId, state.discoveryContinuationIndex || 0).catch((error) => {
        if (state.discoveryActiveSearchId === searchId) {
          state.discoveryActiveSearchId = "";
          if (status) status.textContent = `Continue Search polling failed: ${error.message}`;
        }
      });
      return;
    }
    const jobs = result.jobs || [];
    const merged = [...state.discoveryResults, ...jobs].filter((job, index, all) => all.findIndex((candidate) => discoveryJobKey(candidate) === discoveryJobKey(job)) === index);
    state.discoveryResults = merged.filter((job) => job.discovery_result_category === "actionable");
    state.discoveryAllResults = state.discoveryResults.slice();
    state.discoveryMeta = { ...state.discoveryMeta, total: result.total || state.discoveryMeta.total, visible_total: state.discoveryResults.length, diagnostics: result.diagnostics || state.discoveryMeta.diagnostics, search_progress: result.search_progress || state.discoveryMeta.search_progress, errors: result.errors || {}, continuation: result.continuation || result.continue_search || null };
    renderDiscoveryResults(state.discoveryMeta);
    if (status) status.textContent = "Continue Search completed using the provider continuation contract.";
  } catch (error) {
    if (status) status.textContent = `Continue Search failed: ${error.message}`;
    toast(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}

async function testJobSources(event) {
  event.preventDefault();
  const button = document.getElementById("discovery-test-sources");
  const status = document.getElementById("discovery-status");
  const output = document.getElementById("discovery-source-test-output");
  const criteria = {
    keywords: value("discovery-keywords") || "software developer",
    location: value("discovery-location") || "Toronto, ON",
    enabled_sources: selectedDiscoverySources(),
    bypass_cache: checked("discovery-bypass-cache"),
  };
  button.disabled = true;
  status.textContent = `Testing sources: ${criteria.enabled_sources.map(sourceLabel).join(", ")}...`;
  output.textContent = "";
  try {
    const result = await api.send("/api/discovery/jobspy/test-sources", "POST", criteria);
    output.innerHTML = renderSourceTestResult(result);
    status.textContent = "Source smoke test completed.";
  } catch (error) {
    output.textContent = "";
    status.textContent = error.message;
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

async function recalculateDiscoveryDistances(event) {
  event.preventDefault();
  const button = document.getElementById("discovery-recalculate-distances");
  const status = document.getElementById("discovery-status");
  if (!state.discoverySearchKey && !state.discoveryResults.length) {
    toast("Run or restore a discovery search first.");
    return;
  }
  button.disabled = true;
  if (status) status.textContent = "Recalculating distances from the private origin using cached workplace evidence...";
  try {
    const result = await api.send("/api/discovery/recalculate-distances", "POST", {
      search_key: state.discoverySearchKey,
      distance_origin_input: value("discovery-distance-origin"),
    });
    state.discoveryResults = result.jobs || [];
    state.discoverySearchKey = result.search_key || state.discoverySearchKey;
    state.discoverySearchCriteria = { ...(state.discoverySearchCriteria || {}), ...(result.search || {}), distance_origin_input: value("discovery-distance-origin") };
    state.discoveryMeta = { ...(state.discoveryMeta || {}), diagnostics: result.diagnostics || {}, total: state.discoveryResults.length, visible_total: state.discoveryResults.length };
    renderDiscoveryResults(state.discoveryMeta);
    renderDiscoveryOriginSummary();
    if (status) status.textContent = result.diagnostics?.origin_geocode_status === "unresolved"
      ? "Origin could not be resolved; jobs were kept and distances remain unknown."
      : `Distances recalculated for ${state.discoveryResults.length} cached jobs without scraping again.`;
  } catch (error) {
    if (status) status.textContent = error.message;
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

async function previewWorkplaceEnrichment(event, nextBatch = false) {
  event.preventDefault();
  const button = document.getElementById("discovery-enrich-workplaces");
  const status = document.getElementById("discovery-status");
  if (button) button.disabled = true;
  if (status) status.textContent = "Finding workplace evidence; no workplace changes will be made…";
  const contextToken = state.loadToken;
  const applicantId = String(state.selectedCandidateProfileId || value("discovery-profile") || "");
  try {
    const offset = nextBatch ? Number(state.workplaceEnrichmentNextOffset || state.workplaceEnrichmentOffset || 0) : Number(state.workplaceEnrichmentOffset || 0);
    const searchId = state.workplaceEnrichmentSearchId || state.discoveryLastSearchId || "";
    const selectedRun = state.workplaceEnrichmentRuns.find((run) => run.search_id === searchId) || state.workplaceEnrichmentSearch;
    if (!searchId || !selectedRun) throw new Error("Choose a completed search before finding workplaces. The selected search could not be restored.");
    // Durable membership is authoritative after restart; never substitute
    // current in-memory discovery rows from another search.
    const selectedJobIds = Array.isArray(selectedRun.actionable_job_ids) ? selectedRun.actionable_job_ids : [];
    const preview = await api.send("/api/jobs/enrich-workplace-locations", "POST", {
      apply: false,
      limit: 25,
      offset,
      candidate_profile_id: applicantId,
      search_id: searchId,
      job_ids: selectedJobIds,
    });
    if (contextToken !== state.loadToken || applicantId !== String(state.selectedCandidateProfileId || "")) return;
    const records = preview.records || [];
    const found = records.filter((item) => ["candidate_address", "postal_code"].includes(item.status)).length;
    const previewTarget = document.getElementById("workplace-enrichment-preview");
    const previewDetails = document.getElementById("workplace-enrichment-details");
    if (previewDetails) { previewDetails.hidden = false; previewDetails.open = true; }
    if (previewTarget) {
      previewTarget.classList.toggle("empty", !records.length);
      previewTarget.innerHTML = records.length ? `<h3>Workplace preview · ${escapeHtml(String(preview.before_counts?.total || records.length))} selected</h3>${records.map((item) => {
        const proposed = item.alternatives?.map((alternative) => alternative.address || alternative.postal_code).filter(Boolean).join("; ") || "No reliable workplace found";
        const excerpt = item.alternatives?.map((alternative) => alternative.evidence).filter(Boolean).join(" · ") || item.reason || "No supporting excerpt";
        return `<article class="result-details"><strong>${escapeHtml(item.company || "Unknown employer")} · ${escapeHtml(item.title || "Untitled role")}</strong><p>Before: ${escapeHtml(item.before_precision || "city-only")} · After: ${escapeHtml(item.after_precision || "unchanged")}</p><p>Proposed workplace: ${escapeHtml(proposed)}</p><p class="muted">Status: ${escapeHtml(item.status || "unknown")} · Verification: candidate only; owner review required.</p><p class="muted">Evidence: ${escapeHtml(excerpt.slice(0, 500))}</p>${item.url ? `<a href="${escapeAttribute(item.url)}" target="_blank" rel="noreferrer">Open original</a>` : ""}</article>`;
      }).join("")}<p class="muted">This is a preview. Candidate locations are never confirmed automatically.</p>` : "No records were returned for this selected applicant batch.";
    }
    state.workplaceEnrichmentHasMore = Boolean(preview.has_more);
    state.workplaceEnrichmentNextOffset = Number(preview.next_offset || offset + records.length);
    const nextButton = document.getElementById("workplace-enrichment-next");
    if (nextButton) nextButton.hidden = !state.workplaceEnrichmentHasMore;
    const proceed = found > 0 && window.confirm(`${found} records gained workplace evidence in preview. Apply these bounded changes?`);
    if (proceed) {
      const applied = await api.send("/api/jobs/enrich-workplace-locations", "POST", {
        apply: true,
        limit: 25,
        offset: 0,
        job_ids: records.map((item) => item.id).filter(Boolean),
        candidate_profile_id: applicantId,
        search_id: searchId,
      });
      state.workplaceEnrichmentOffset = Number(applied.next_offset || offset + records.length);
      state.workplaceEnrichmentNextOffset = state.workplaceEnrichmentOffset;
      state.workplaceEnrichmentHasMore = Boolean(applied.has_more);
      if (nextButton) nextButton.hidden = !state.workplaceEnrichmentHasMore;
      if (status) status.textContent = `Workplace enrichment applied: ${applied.gained_candidate || 0} records gained evidence; ${applied.remained_city_only || 0} remained city-only; ${applied.failed || 0} failed.`;
      await loadAll({ skipProfiles: true });
    } else if (status) {
      status.textContent = `Workplace preview complete: ${found} candidates found; ${preview.remained_city_only || 0} remain unresolved; ${preview.failed || 0} blocked or failed. No workplace changes were applied.${preview.has_more ? " Select Next workplace batch to continue." : ""}`;
    }
  } catch (error) {
    if (status) status.textContent = `Workplace enrichment failed: ${error.message}`;
    toast(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}

function selectedDiscoverySources() {
  return [...document.querySelectorAll('input[name="discovery-source"]:checked')].map((input) => input.value);
}

function sourceLabel(source) {
  return {
    linkedin: "LinkedIn",
    indeed: "Indeed",
    zip_recruiter: "ZipRecruiter",
    glassdoor: "Glassdoor",
    employer_direct: "Employer Direct",
    google: "Legacy provider",
  }[source] || source;
}

function renderSourceTestResult(result) {
  const diagnostics = result.source_diagnostics || {};
  const snapshots = result.source_snapshots || {};
  const rows = Object.entries(diagnostics).map(([source, info]) => {
    const count = Number(info?.raw_records_row_count || 0);
    const title = snapshots[source]?.[0]?.title || "No title";
    const company = snapshots[source]?.[0]?.company || "Unknown company";
    const location = snapshots[source]?.[0]?.location || "Unknown location";
    const error = info?.error ? ` — ${escapeHtml(info.error)}` : "";
    return `<li><strong>${escapeHtml(sourceLabel(source))}:</strong> ${count} raw rows; ${escapeHtml(title)} / ${escapeHtml(company)} / ${escapeHtml(location)}${error}</li>`;
  });
  return `
    <details class="score-details" open>
      <summary>Source smoke test</summary>
      <ul class="score-breakdown-list">
        <li><strong>Query:</strong> ${escapeHtml(result.keywords || "")} @ ${escapeHtml(result.location_context?.discovery_location || result.input_location || "")}</li>
        <li><strong>Raw results:</strong> ${Number(result.total || 0)}</li>
        ${rows.join("")}
      </ul>
    </details>
  `;
}

function showAllDiscoveryResults() {
  state.discoveryResults = state.discoveryAllResults || [];
  renderDiscoveryResults(state.discoveryMeta || {});
}

function renderDiscoveryResults(result) {
  const container = document.getElementById("discovery-results");
  container.classList.remove("empty");
  const counts = result.source_counts || state.discoveryMeta.source_counts || {};
  const errors = result.errors || state.discoveryMeta.errors || {};
  const diagnostics = result.diagnostics || state.discoveryMeta.diagnostics || {};
  const sourceDiagnostics = diagnostics.source_diagnostics || {};
  const progress = result.search_progress || state.discoveryMeta.search_progress || {};
  const diagnosticCounts = Object.fromEntries(Object.entries(sourceDiagnostics).map(([source, info]) => [source, Number(info?.raw_records_row_count || info?.result_count || 0)]));
  const displayedCounts = Object.keys(counts).length ? counts : diagnosticCounts;
  const countText = Object.keys(displayedCounts).map((source) => `${sourceLabel(source)}: ${displayedCounts[source]}`).join(" | ");
  const errorText = Object.keys(errors).length
    ? `<div class="discovery-errors">${Object.entries(errors).map(([source, message]) => `<p><strong>${escapeHtml(sourceLabel(source))}:</strong> ${escapeHtml(message)}</p>`).join("")}</div>`
    : "";
  const prefs = state.discoveryPreferences || discoveryPreferencesFromControls();
  const jobs = applyDiscoveryClientFiltersAndSort(state.discoveryResults || [], prefs);
  const visibleCount = jobs.length;
  const totalCount = Number(result.total || state.discoveryMeta.total || state.discoveryResults.length || 0);
  const profileFreeResults = jobs.length > 0 && jobs.every((job) => Boolean(job.discovery_profile_independent));
  const evidenceProfileName = jobs[0]?.qualification_evidence_profile_name || state.discoveryResults[0]?.qualification_evidence_profile_name || (value("discovery-profile") ? "Selected candidate profile" : "Active Profile");
  document.getElementById("discovery-active-state").textContent = describeDiscoveryState(prefs, visibleCount, totalCount);
  renderDiscoveryOriginSummary();
  const renderGroup = (title, group, emptyText) => `<section class="discovery-result-group"><div class="discovery-result-group-header"><h3>${escapeHtml(title)}</h3><span class="muted">${group.length}</span></div>${group.length ? (state.discoveryView === "table" ? renderDiscoveryTable(group) : renderDiscoveryCards(group)) : `<p class="muted">${escapeHtml(emptyText)}</p>`}</section>`;
  let body = renderGroup("New Opportunities", jobs, "No new qualifying opportunities were found. Previous discoveries remain in All discovered history.");
  if (visibleCount === 0 && totalCount > 0) {
    body = `<div class="empty-state">
      <p>No jobs are visible with the current filters.</p>
      <p class="muted">Raw fetches were completed, but local filters may be hiding results.</p>
      <ul class="score-breakdown-list">
        <li>Try a broader title keyword.</li>
        <li>Increase the date range.</li>
        <li>Increase the distance limit.</li>
        <li>Use a city or region instead of a postal code.</li>
      </ul>
    </div>${renderSourceDiagnostics(sourceDiagnostics)}`;
  }
  if (!hasDiscoveryOrigin() && Number(prefs.filters?.max_distance || 0) > 0) {
    body = "<p>Distance filter unavailable - save a postal code or location in Profile.</p>" + body;
  }
  const rawSummary = renderDiscoveryDiagnostics(diagnostics, visibleCount, totalCount);
  const requestedTarget = Number(
    diagnostics.requested_target
      || diagnostics.search_criteria?.requested_target
      || state.discoverySearchCriteria?.requested_target
      || value("discovery-new-matching-target")
      || 50
  );
  const noNewReason = progress.no_new_reason || diagnostics.target_unmet_reason || "";
  // Overall 75s search-budget exhaustion is not a failed Indeed/Glassdoor provider.
  const failedSources = new Set(
    Object.entries(sourceDiagnostics).filter(([, info]) => info?.attempted && ["blocked", "timed_out", "unavailable", "unsupported", "failed"].includes(String(info?.state || info?.provider_status))).map(([name]) => name)
  );
  Object.keys(errors).filter((name) => ["linkedin", "indeed", "zip_recruiter", "glassdoor"].includes(name)).forEach((name) => failedSources.add(name));
  const sourceFailureCount = failedSources.size;
  const reviewCount = Number(progress.review_required ?? diagnostics.review_required_count ?? 0);
  const searchBudgetReached = Boolean(errors.overall || errors.budget);
  const continuation = continuationContract();
  const unsupportedCriteria = state.discoveryMeta?.unsupportedCriteria || [];
  const continueButton = continuation && progress.continuation_available
    ? `<button class="button ghost small" type="button" data-discovery-continue>Continue Search</button>`
    : "";
  const fetchedCount = Number(diagnostics.raw_jobs_returned ?? totalCount ?? 0);
  const duplicateCount = Number(diagnostics.duplicates_in_search ?? diagnostics.duplicates_removed ?? result.duplicates ?? 0);
  const savedCount = Number(diagnostics.already_saved_matches ?? result.already_saved_matches ?? 0);
  const excludedCount = Number(diagnostics.excluded_count ?? 0);
  const cappedCount = Number(diagnostics.capped_count ?? 0);
  container.innerHTML = `
    <div class="discovery-summary">
      <p>New matching target: <strong>${requestedTarget}</strong>. Provider inspection continues until the target is met or sources are exhausted.</p>
      <div class="discovery-counts" aria-label="Discovery result counts">
        <div><strong>${fetchedCount}</strong><span>Raw jobs inspected</span></div>
        <div><strong>${Number(progress.unique_jobs_found ?? diagnostics.unique_jobs_found ?? totalCount)}</strong><span>Unique jobs found</span></div>
        <div><strong>${Number(progress.previously_processed ?? diagnostics.processed_count ?? 0)}</strong><span>Previously processed</span></div>
        <div><strong>${Number(diagnostics.newly_acquired_count ?? 0)}</strong><span>New canonical vacancies</span></div>
        <div><strong>${Number(diagnostics.new_source_attachment_count ?? 0)}</strong><span>New source attachments</span></div>
        <div><strong>${Number(diagnostics.previously_acquired_unseen_count ?? 0)}</strong><span>Previously acquired, newly seen</span></div>
        <div><strong>${Number(diagnostics.previously_acquired_newly_presented_count ?? 0)}</strong><span>Previously acquired, newly presented</span></div>
        <div><strong>${Number(diagnostics.reclassified_count ?? 0)}</strong><span>Reclassified</span></div>
        <div><strong>${Number(progress.skipped ?? diagnostics.skipped_count ?? 0)}</strong><span>Previously skipped</span></div>
        <div><strong>${Number(progress.disqualified ?? diagnostics.excluded_count ?? 0)}</strong><span>Disqualified</span></div>
        <div><strong>${Number(progress.verified_matches ?? diagnostics.verified_matches ?? jobs.filter((job) => job.discovery_match_status === "verified").length)}</strong><span>Verified new matches</span></div>
        <div><strong>${Number(progress.provisional_matches ?? diagnostics.provisional_matches ?? jobs.filter((job) => job.discovery_match_status === "provisional").length)}</strong><span>Provisional new matches</span></div>
        <div><strong>${Number(progress.review_required ?? diagnostics.review_required_count ?? 0)}</strong><span>Review required</span></div>
        <div><strong>${Number(progress.qualifying_matches ?? progress.new_matching_jobs ?? diagnostics.new_matching_count ?? jobs.length)}</strong><span>Total new matches</span></div>
        <div><strong>${sourceFailureCount}</strong><span>Source failures</span></div>
        <div><strong>${requestedTarget}</strong><span>Requested target</span></div>
      </div>
      <p class="muted">${escapeHtml(countText || "No source counts returned")}</p>
      <p class="muted">${profileFreeResults ? "Score basis: posting evidence only; no résumé used." : `Qualification evidence: ${escapeHtml(evidenceProfileName)}`}</p>
      ${unsupportedCriteria.length ? `<p class="warning-text">${escapeHtml(unsupportedCriteria.join(" and "))} was requested, but this backend response did not confirm that control. Results were not locally relabeled as filtered.</p>` : ""}
      ${errorText}
      ${searchBudgetReached ? '<p class="warning-text">The overall search time budget was reached. Already fetched Indeed/Glassdoor results were kept. This is a partial search, not a provider failure.</p>' : ""}
      ${noNewReason ? `<p class="warning-text" data-discovery-no-new-reason>Why the requested target was not reached: ${escapeHtml(noNewReason)}</p>` : ""}
      ${reviewCount > 0 ? `<p class="muted">${reviewCount} additional jobs need review (for example, missing posting evidence or uncertain location). They are not counted as verified matches.</p><button class="button ghost small" type="button" data-open-discovery-review>Inspect ${reviewCount} Needs Review jobs</button>` : ""}
      ${continueButton}
    </div>
    ${rawSummary}
    ${body}
  `;
  container.querySelector("[data-dismiss-discovery-diagnostics]")?.addEventListener("click", (event) => {
    event.preventDefault();
    const details = event.currentTarget.closest("details");
    if (details) details.hidden = true;
  });
  container.querySelectorAll("[data-discovery-action]").forEach((button) => {
    button.addEventListener("click", () => {
      if (button.dataset.discoveryAction === "save") saveDiscoveryJob(button.dataset.jobKey);
      else if (button.dataset.discoveryAction === "applied") applyDiscoveryJob(button.dataset.jobKey);
      else if (button.dataset.discoveryAction === "skip") skipDiscoveryJob(button.dataset.jobKey);
      else hideDiscoveryJob(button.dataset.jobKey);
    });
  });
  container.querySelector("[data-open-discovery-review]")?.addEventListener("click", async () => {
    state.discoveryInboxCategory = "review_required";
    state.discoveryInboxSearchId = state.discoveryLastSearchId || "";
    state.discoveryInboxPage = 0;
    setDiscoverySection("inbox");
    await loadDiscoveryInbox(true);
    document.getElementById("discovery-inbox")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  container.querySelector("[data-discovery-continue]")?.addEventListener("click", continueDiscoverySearch);
}

function openFastApply() {
  const workspaceButton = document.querySelector('.tab[data-workspace="fastapply"]');
  if (workspaceButton) {
    workspaceButton.click();
    return;
  }
  const panel = document.getElementById("fast-apply-panel");
  if (!panel) return;
  panel.hidden = false;
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
  if (String(state.fastApplyApplicantId) !== String(state.selectedCandidateProfileId || value("discovery-profile") || "")) loadFastApplyQueue();
  else renderFastApply();
}

function renderGlobalApplicantContext() {
  const selector = document.getElementById("global-applicant-selector");
  if (!selector) return;
  const profiles = state.candidateProfiles || [];
  if (!state.eceWorkflowEnabled) {
    setText("global-workflow-badge", "SOFTWARE");
    setText("global-selection-status", "Selected SWE applicant");
    return;
  }
  selector.innerHTML = profiles.length
    ? profiles.map((profile) => `<option value="${escapeAttribute(profile.id)}">${escapeHtml(profile.name || profile.display_name || `Profile ${profile.id}`)} · ${escapeHtml(String(profile.workflow || "software").toUpperCase())}</option>`).join("")
    : '<option value="">No applicant profiles</option>';
  selector.value = state.selectedCandidateProfileId || "";
  const selected = profiles.find((profile) => String(profile.id) === String(state.selectedCandidateProfileId));
  const workflow = selected?.workflow || state.discoveryWorkflow || "software";
  setText("global-workflow-badge", String(workflow).toUpperCase());
  setText("global-selection-status", selected ? `Selected: ${selected.name || `Profile ${selected.id}`}` : "Select an applicant to begin");
}

function invalidateFastApplyQueue() {
  state.fastApplyLoadToken += 1;
  state.fastApplyQueue = [];
  state.fastApplyIndex = 0;
  state.fastApplyStatus = "idle";
  state.fastApplyError = "";
  state.fastApplyActionError = "";
  state.fastApplyApplicantId = "";
  state.fastApplyInitialTotal = 0;
  state.fastApplyPendingAction = false;
}

function invalidateApplicantContext() {
  // Applicant/workflow data is a transaction boundary for the UI. Invalidate
  // every panel token before changing selection so delayed responses from the
  // previous applicant cannot repopulate the new applicant's view.
  state.loadToken += 1;
  state.discoveryInboxLoadToken += 1;
  state.fastApplyLoadToken += 1;
  state.discoveryActiveSearchId = "";
  state.discoveryLastSearchId = "";
  state.discoverySearchKey = "";
  state.discoverySearchCriteria = null;
  state.discoveryMeta = {};
  state.discoveryResults = [];
  state.discoveryAllResults = [];
  state.discoveryExcludedResults = [];
  state.discoveryInboxJobs = [];
  state.discoveryInboxRuns = [];
  state.discoveryInboxPage = 0;
  state.discoveryInboxTotal = 0;
  state.discoveryInboxHasMore = false;
  state.discoveryInboxSelected.clear();
  state.preparationQueue = [];
  state.preparationPreviews = {};
  state.generationSelections = {};
  state.shortlistRegenerations = {};
  invalidateFastApplyQueue();
  const fastApplyTarget = document.getElementById("fast-apply-current");
  if (fastApplyTarget) {
    fastApplyTarget.classList.add("empty");
    fastApplyTarget.textContent = "Loading the selected applicant's queue…";
  }
  clearVisibleDiscoveryResults();
  const inbox = document.getElementById("discovery-inbox");
  if (inbox) inbox.textContent = "Loading this applicant's Inbox…";
  const workplace = document.getElementById("workplace-enrichment-preview");
  if (workplace) { workplace.classList.add("empty"); workplace.textContent = "Workplace enrichment preview details will appear here."; }
  renderWorkplaceSearchRuns();
}

async function loadFastApplyQueue({ append = false } = {}) {
  const target = document.getElementById("fast-apply-current");
  if (!target) return;
  const profileId = String(state.selectedCandidateProfileId || value("discovery-profile") || "");
  const profile = (state.candidateProfiles || []).find((item) => String(item.id) === profileId);
  const workflow = String(profile?.workflow || state.discoveryWorkflow || "software");
  const loadToken = ++state.fastApplyLoadToken;
  if (!profileId) {
    state.fastApplyStatus = "error";
    state.fastApplyError = "Select an applicant profile to load its Ready to Apply queue.";
    renderFastApply();
    return;
  }
  state.fastApplyStatus = "loading";
  state.fastApplyError = "";
  state.fastApplyActionError = "";
  state.fastApplyApplicantId = profileId;
  state.fastApplyWorkflow = workflow;
  if (!append) {
    state.fastApplyQueue = [];
    state.fastApplyIndex = 0;
    state.fastApplyInitialTotal = 0;
    state.fastApplyProcessedCount = 0;
  }
  renderFastApply();
  try {
    const pageSize = 10;
    const response = await api.getWithMeta(discoveryInboxRequestUrl({ profileId, category: "ready_to_apply", page: 0, pageSize, lightweight: 1 }));
    if (loadToken !== state.fastApplyLoadToken || profileId !== String(state.selectedCandidateProfileId || "")) return;
    const records = Array.isArray(response.data) ? response.data : [];
    if (!append) state.fastApplyInitialTotal = response.total || 0;
    state.fastApplyQueue = records;
    state.fastApplyIndex = 0;
    state.fastApplyStatus = "ready";
  } catch (error) {
    if (loadToken !== state.fastApplyLoadToken) return;
    state.fastApplyQueue = [];
    state.fastApplyStatus = "error";
    state.fastApplyError = error.message || "Unable to load the persistent application queue.";
  }
  renderFastApply();
}

function renderFastApply() {
  const target = document.getElementById("fast-apply-current");
  if (!target) return;
  if (state.fastApplyStatus === "loading") { target.className = "generated-output"; target.innerHTML = "<p>Loading your persistent Ready to Apply queue…</p>"; return; }
  if (state.fastApplyStatus === "error") { target.className = "generated-output"; target.innerHTML = `<div class="error-message"><p>${escapeHtml(state.fastApplyError)}</p><button class="button ghost small" type="button" data-fast-retry>Retry</button></div>`; target.querySelector("[data-fast-retry]")?.addEventListener("click", loadFastApplyQueue); return; }
  const queue = state.fastApplyQueue || [];
  const job = queue[state.fastApplyIndex];
  target.classList.toggle("empty", !job);
  if (!job) { target.innerHTML = `<p>${state.fastApplyInitialTotal ? "Fast Apply queue completed." : "No eligible opportunities remain for this applicant."}</p><p class="muted">Initial eligible queue: ${state.fastApplyInitialTotal} · Processed: ${state.fastApplyProcessedCount} · Remaining: 0</p>`; return; }
  const key = escapeAttribute(String(job.id));
  const url = job.application_url || job.url || "";
  const seniority = readableSeniority(job.qualification_fit_seniority?.detected_level || job.seniority_level);
  const experience = job.experience_requirements || {};
  const technical = job.technical_compatibility || {};
  const queueApplicantId = String(state.fastApplyApplicantId || "");
  const queueLoadToken = state.fastApplyLoadToken;
  const isEce = String(state.fastApplyWorkflow || "").toLowerCase() === "ece";
  const employment = readableEmploymentStatus(job.discovery_employment_status || job.employment_type);
  const registrationRaw = job.registration_requirements || job.qualification_requirements || "";
  const registration = Array.isArray(registrationRaw) ? registrationRaw.filter((item) => String(item || "").trim()).join(", ") : String(registrationRaw || "").trim();
  const registrationMarkup = registration ? ` · <strong>Registration:</strong> ${escapeHtml(registration)}` : "";
  const requiredExperience = formatExperienceRange(experience.required);
  const preferredExperience = formatExperienceRange(experience.preferred);
  const workplace = isEce
    ? `<p><strong>Workplace:</strong> ${escapeHtml(resultWorkplaceLabel(job))} · <strong>Distance:</strong> ${escapeHtml(resultDistanceLabel(job))}</p><div class="row-actions workplace-actions">${renderMapLinks(job)}</div>`
    : "";
  const relevance = isEce
    ? `<p><strong>Employment:</strong> ${escapeHtml(employment)}${registrationMarkup}</p><p>${escapeHtml((job.discovery_result_reason || job.discovery_employment_evidence || "Educator opportunity retained under the ECE policy.").toString())}</p>`
    : `<p><strong>Detected seniority:</strong> ${escapeHtml(seniority)} · <strong>Required experience:</strong> ${escapeHtml(requiredExperience)} · <strong>Preferred:</strong> ${escapeHtml(preferredExperience)}</p><p><strong>Technical compatibility:</strong> ${escapeHtml(job.qualification_fit_label || "Not fully assessed")} · <strong>Application priority:</strong> ${Number(job.application_priority_score || 0)}/100</p><p>${escapeHtml((job.application_priority_reasons || []).join(" ") || "Priority uses applicant-aware relevance, seniority, experience, technical compatibility and evidence.")}</p><details><summary>Relevant verified skills and missing requirements</summary><p><strong>Verified:</strong> ${escapeHtml((technical.matched || job.qualification_fit_matched_requirements || []).join(", ") || "Not available")}</p><p><strong>Missing / review:</strong> ${escapeHtml((technical.missing || job.qualification_fit_missing_requirements || []).join(", ") || "None recorded")}</p><p><strong>Requirements:</strong> ${escapeHtml((job.qualification_requirements || job.required_skills || "Not fully assessed from the posting.").toString())}</p></details>`;
  const actionDisabled = state.fastApplyPendingAction ? "disabled" : "";
  const queueApplicant = state.candidateProfiles.find((profile) => String(profile.id) === String(queueApplicantId));
  const queueApplicantLabel = queueApplicant?.name || queueApplicant?.display_name || `Profile ${queueApplicantId}`;
  const remaining = Math.max(0, state.fastApplyInitialTotal - state.fastApplyProcessedCount);
  target.innerHTML = `${state.fastApplyActionError ? `<p class="risk high" role="alert">${escapeHtml(state.fastApplyActionError)} Try again; this job remains current.</p>` : ""}<p class="muted">Applicant: ${escapeHtml(queueApplicantLabel)} · Initial eligible queue: ${state.fastApplyInitialTotal} · Processed: ${state.fastApplyProcessedCount} · Remaining: ${remaining}</p><article class="discovery-card"><h3>${escapeHtml(job.title || "Untitled role")}</h3><p><strong>${escapeHtml(job.company || "Unknown company")}</strong> · ${escapeHtml(resultWorkplaceLabel(job))}</p>${relevance}${workplace}<p class="muted">${escapeHtml(displaySalary(job))} · ${escapeHtml(job.work_arrangement || job.remote_type || "Work arrangement unknown")} · ${escapeHtml(commuteDisplayLabel(job))}</p><div class="row-actions">${url ? `<a class="button small" href="${escapeAttribute(url)}" target="_blank" rel="noreferrer">Open Application</a>` : ""}<button class="button small ghost" ${actionDisabled} data-fast-action="applied" data-job-key="${key}">Confirm Applied</button><button class="button small ghost" ${actionDisabled} data-fast-action="save" data-job-key="${key}">Save for later</button><button class="button small ghost" ${actionDisabled} data-fast-action="skip" data-job-key="${key}">Skip</button><button class="button small ghost" data-fast-close>Close</button></div><p class="muted helper">Opening a posting never marks a job applied. Confirm only after submitting externally.</p></article>`;
  target.querySelectorAll("[data-fast-action]").forEach((button) => button.addEventListener("click", async () => {
    const action = button.dataset.fastAction;
    if (state.fastApplyPendingAction) return;
    state.fastApplyPendingAction = true;
    state.fastApplyActionError = "";
    renderFastApply();
    try {
      if (queueLoadToken !== state.fastApplyLoadToken || queueApplicantId !== String(state.fastApplyApplicantId || "") || queueApplicantId !== String(state.selectedCandidateProfileId || "")) return;
      await fastApplyAction(action === "skip" ? "ignore" : action, job, queueApplicantId, queueLoadToken);
      if (queueLoadToken !== state.fastApplyLoadToken || queueApplicantId !== String(state.fastApplyApplicantId || "") || queueApplicantId !== String(state.selectedCandidateProfileId || "")) return;
      state.fastApplyQueue.splice(state.fastApplyIndex, 1);
      state.fastApplyIndex = Math.min(state.fastApplyIndex, state.fastApplyQueue.length);
      state.fastApplyProcessedCount += 1;
      await syncFastApplyCounters();
      if (!state.fastApplyQueue.length) {
        // Requery page 0 after every bounded batch. Decisions shrink the
        // eligible relation, so offset-prefetched pages are never trusted.
        await loadFastApplyQueue({ append: true });
      }
      state.fastApplyPendingAction = false;
      renderFastApply();
    } catch (error) {
      state.fastApplyPendingAction = false;
      state.fastApplyActionError = error.message || "Action failed";
      renderFastApply();
    }
  }));
  target.querySelector("[data-fast-close]")?.addEventListener("click", () => { document.getElementById("fast-apply-panel").hidden = true; });
}

async function fastApplyAction(action, job, applicantId = state.fastApplyApplicantId, loadToken = state.fastApplyLoadToken) {
  if (!job?.id) throw new Error("This queue record has no durable job identity.");
  if (loadToken !== state.fastApplyLoadToken || String(applicantId) !== String(state.selectedCandidateProfileId || "")) throw new Error("Applicant context changed; the queue was refreshed.");
  await api.send(`/api/discovery/inbox/${job.id}/${action}`, "POST", { applicant_profile_id: applicantId, workflow: state.fastApplyWorkflow });
  toast(action === "save" ? "Saved for later" : action === "ignore" ? "Skipped" : "Marked applied");
}

async function syncFastApplyCounters() {
  if (!state.fastApplyApplicantId) return;
  const applicantId = String(state.fastApplyApplicantId);
  const loadToken = state.fastApplyLoadToken;
  try {
    const counts = await api.get(`/api/discovery/inbox/counts?candidate_profile_id=${encodeURIComponent(applicantId)}`);
    if (loadToken !== state.fastApplyLoadToken || applicantId !== String(state.selectedCandidateProfileId || "")) return;
    state.discoveryInboxCounts = counts || {};
    const ready = document.getElementById("applications-ready-count");
    if (ready) ready.textContent = String(counts.ready_to_apply ?? 0);
    if (!document.getElementById("fast-apply-panel")?.hidden && document.querySelector(".discovery-view-inbox:not([hidden])")) await loadDiscoveryInbox(true);
  } catch (_) { /* queue action already succeeded; counters can refresh on next view load */ }
}

function renderDiscoveryOriginSummary() {
  const element = document.getElementById("discovery-distance-origin-summary");
  if (!element) return;
  const diagnostics = state.discoveryMeta?.diagnostics || {};
  const search = diagnostics.search_criteria || state.discoverySearchCriteria || {};
  const fallbackPostal = /^[A-Z]\d[A-Z]\s?\d[A-Z]\d$/i.test(String(search.location || "").trim()) ? String(search.location).trim() : "";
  const origin = diagnostics.saved_origin || diagnostics.distance_origin || diagnostics.distance_origin_input || diagnostics.origin_input_redacted || search.distance_origin || search.distance_origin_input || fallbackPostal || "";
  const status = String(diagnostics.origin_geocode_status || (typeof origin === "object" ? origin.status : "") || "unresolved").toLowerCase();
  if (origin) {
    const label = typeof origin === "object" ? (origin.normalized || origin.input || "requested location") : origin;
    const precision = diagnostics.origin_precision || (typeof origin === "object" ? origin.precision : "") || "approximate";
    if (["saved", "cached", "resolved"].includes(status)) {
      element.textContent = `Distance origin: ${label} (${precision}, verified). Unconfirmed workplaces remain provisional.`;
    } else {
      element.textContent = `Distance origin requested: ${label} (${status}). Radius cannot be verified until geocoding succeeds.`;
    }
    return;
  }
  const profile = state.profile || {};
  if (!hasDiscoveryOrigin()) {
    element.textContent = "Distance origin not resolved. Set a postal-code search origin or save your home location in Profile; distances are unverified.";
    return;
  }
  const precision = profile.home_location_precision || "approximate";
  element.textContent = `Distance origin: configured home location (${precision}).`;
}

function renderDiscoveryDiagnostics(diagnostics, visibleCount, totalCount) {
  if (!diagnostics || !Object.keys(diagnostics).length) return "";
  const details = [];
  const searchCriteria = diagnostics.search_criteria || state.discoverySearchCriteria || {};
  const sourceCounts = diagnostics.source_counts || {};
  const sourceErrors = diagnostics.source_errors || {};
  const sourceDiagnostics = diagnostics.source_diagnostics || {};
  const origin = diagnostics.saved_origin || {};
  const fetched = Number(diagnostics.raw_jobs_returned || totalCount || 0);
  const hiddenByLocalFilters = Math.max(0, Number(totalCount || 0) - Number(visibleCount || 0));
  const capReached = diagnostics.cap_reached ? "Yes" : "No";
  details.push(`<li><strong>Search:</strong> ${escapeHtml([
    searchCriteria.keywords ? `keywords=${searchCriteria.keywords}` : "",
    searchCriteria.location ? `location=${searchCriteria.location}` : "",
    searchCriteria.search_depth ? `depth=${searchCriteria.search_depth}` : "",
    searchCriteria.date_window ? `date=${searchCriteria.date_window}` : "",
    searchCriteria.per_source_cap ? `per-source cap=${searchCriteria.per_source_cap}` : "",
    searchCriteria.total_cap ? `total cap=${searchCriteria.total_cap}` : "",
    searchCriteria.remote_preference ? `remote=${searchCriteria.remote_preference}` : "",
    searchCriteria.distance ? `radius=${searchCriteria.distance}` : "",
  ].filter(Boolean).join("; "))}</li>`);
  details.push(`<li><strong>Cache:</strong> ${escapeHtml([
    diagnostics.cache_hit === true ? "hit" : diagnostics.cache_hit === false ? "miss" : "unknown",
    diagnostics.cache_created_at ? `created=${diagnostics.cache_created_at}` : "",
    diagnostics.cached_raw_result_count !== undefined ? `cached raw=${diagnostics.cached_raw_result_count}` : "",
    diagnostics.bypass_cache ? "bypassed" : "",
    diagnostics.restored_at ? `last fetched=${diagnostics.restored_at}` : "",
  ].filter(Boolean).join("; ") || "not available")}</li>`);
  details.push(`<li><strong>Discovery location:</strong> ${escapeHtml([
    diagnostics.original_location ? `input=${diagnostics.original_location}` : "",
    diagnostics.normalized_location ? `normalized=${diagnostics.normalized_location}` : "",
    diagnostics.discovery_location ? `search=${diagnostics.discovery_location}` : "",
    diagnostics.distance_origin ? `origin=${diagnostics.distance_origin}` : "",
    diagnostics.location_resolution_method ? `method=${diagnostics.location_resolution_method}` : "",
  ].filter(Boolean).join("; ") || "not configured")}</li>`);
  if (Array.isArray(diagnostics.countrywide_region_queries) && diagnostics.countrywide_region_queries.length) {
    details.push(`<li><strong>Country-wide provider regions:</strong> ${escapeHtml(diagnostics.countrywide_region_queries.join(" | "))}</li>`);
  }
  details.push(`<li><strong>Origin:</strong> ${escapeHtml([
    diagnostics.origin_input_redacted ? `input=${diagnostics.origin_input_redacted}` : "",
    diagnostics.origin_geocode_status ? `status=${diagnostics.origin_geocode_status}` : "",
    diagnostics.origin_precision ? `precision=${diagnostics.origin_precision}` : "",
    diagnostics.origin_geocode_provider ? `provider=${diagnostics.origin_geocode_provider}` : "",
  ].filter(Boolean).join("; ") || (origin.status ? "configured" : "not configured"))}</li>`);
  if (diagnostics.origin_geocode_error || (diagnostics.origin_geocode_failure_reasons || []).length) {
    const reasons = diagnostics.origin_geocode_failure_reasons || [];
    const guidance = reasons.includes("invalid_input") || reasons.includes("no_match") || reasons.includes("rejected_result")
      ? "Check the postal-code format or use a city/province origin for an approximate distance."
      : reasons.includes("http_403") || reasons.includes("provider_disabled")
        ? "The geocoding provider is unavailable for this installation; try a city/province origin or retry later."
        : reasons.includes("rate_limited")
          ? "The provider rate limit was reached; cached results remain available and retrying later is safer."
          : reasons.includes("network_error")
            ? "The provider could not be reached; retry when network access is available."
            : reasons.includes("cache_failure")
              ? "The local geocoding cache could not be read or written; distances remain unverified until retry."
              : "The origin could not be verified; distances remain unknown until a trusted result is available.";
    details.push(`<li><strong>Origin diagnostic:</strong> ${escapeHtml([diagnostics.origin_geocode_error || "", reasons.join(", ")].filter(Boolean).join("; "))}</li>`);
    details.push(`<li><strong>Origin next step:</strong> ${escapeHtml(guidance)}</li>`);
  }
  details.push(`<li><strong>Raw fetched:</strong> ${fetched}</li>`);
  if (diagnostics.early_filtered_count !== undefined) {
    const reasons = Object.entries(diagnostics.early_filter_reasons || {}).map(([reason, count]) => `${reason}=${Number(count)}`).join(" | ");
    details.push(`<li><strong>Early reliable filters:</strong> ${Number(diagnostics.early_filtered_count || 0)}${reasons ? ` (${escapeHtml(reasons)})` : ""}</li>`);
  }
  if (diagnostics.eligible_previously_presented_count !== undefined || diagnostics.eligible_already_actioned_count !== undefined) {
    details.push(`<li><strong>Eligible queue state:</strong> previously presented ${Number(diagnostics.eligible_previously_presented_count || 0)} | applicant action ${Number(diagnostics.eligible_already_actioned_count || 0)}</li>`);
  }
  if (diagnostics.review_reason_counts && Object.keys(diagnostics.review_reason_counts).length) {
    const reasons = Object.entries(diagnostics.review_reason_counts).map(([reason, count]) => `${reason.replaceAll("_", " ")}: ${Number(count)}`).join(" | ");
    details.push(`<li><strong>Review-required reasons:</strong> ${escapeHtml(reasons)}</li>`);
  }
  if (diagnostics.exclusion_reason_counts && Object.keys(diagnostics.exclusion_reason_counts).length) {
    const reasons = Object.entries(diagnostics.exclusion_reason_counts).map(([reason, count]) => `${reason.replaceAll("_", " ")}: ${Number(count)}`).join(" | ");
    details.push(`<li><strong>Confirmed exclusion reasons:</strong> ${escapeHtml(reasons)}</li>`);
  }
  details.push(`<li><strong>Visible after local filters:</strong> ${Number(visibleCount || 0)}</li>`);
  details.push(`<li><strong>Hidden by local filters:</strong> ${hiddenByLocalFilters}</li>`);
  details.push(`<li><strong>Duplicates removed:</strong> ${Number(diagnostics.duplicates_removed || 0)}</li>`);
  details.push(`<li><strong>Cap reached:</strong> ${capReached}</li>`);
  details.push(`<li><strong>Geocoding:</strong> success ${Number(diagnostics.jobs_geocoded_successfully || 0)} | cached ${Number(diagnostics.jobs_using_cached_coordinates || 0)} | unknown ${Number(diagnostics.jobs_with_unknown_distance || 0)} | radius excluded ${Number(diagnostics.jobs_excluded_by_radius || 0)} | outside radius ${Number(diagnostics.outside_radius_count || 0)}</li>`);
  if (Object.keys(sourceCounts).length) {
    details.push(`<li><strong>By source:</strong> ${escapeHtml(Object.entries(sourceCounts).map(([source, count]) => `${sourceLabel(source)}=${count}`).join(" | "))}</li>`);
  }
  if (Object.keys(sourceErrors).length) {
    details.push(`<li><strong>Source errors:</strong> ${escapeHtml(Object.entries(sourceErrors).map(([source, message]) => `${sourceLabel(source)}=${message}`).join(" | "))}</li>`);
  }
  if (Object.keys(sourceDiagnostics).length) {
    details.push(`<li>${renderSourceDiagnostics(sourceDiagnostics)}</li>`);
  }
  if (Array.isArray(diagnostics.geocoding_errors) && diagnostics.geocoding_errors.length) {
    const rateLimited = diagnostics.geocoding_errors.some((error) => String(error).toLowerCase().includes("rate limited"));
    details.push(`<li><strong>Location enrichment:</strong> ${rateLimited ? "The public location service is temporarily rate limited. Jobs were kept; distance is unknown until cached data or a later retry is available." : "Some locations could not be enriched. Jobs were kept with unknown distance."}</li>`);
  }
  if (totalCount > 0 && visibleCount === 0) {
    details.push("<li><strong>Local filters:</strong> Jobs were fetched, but the current local filters hide all visible results.</li>");
  }
  return `
    <details class="score-details">
      <summary>Discovery diagnostics <button class="button ghost small" type="button" data-dismiss-discovery-diagnostics>Dismiss</button></summary>
      <ul class="score-breakdown-list">${details.join("")}</ul>
    </details>
  `;
}

function renderSourceDiagnostics(sourceDiagnostics) {
  const entries = Object.entries(sourceDiagnostics || {});
  if (!entries.length) return "";
  return `
    <details class="score-details">
      <summary>Source diagnostics</summary>
      <ul class="score-breakdown-list">
        ${entries
          .map(([source, info]) => {
            const status = sourceDiagnosticStatus(info);
            const pieces = [
              `attempted=${info?.attempted ? "yes" : "no"}`,
              `result_count=${Number(info?.result_count || 0)}`,
              `status=${status}`,
            ];
            if (info?.error) pieces.push(`error=${info.error}`);
            if (info?.duration_ms !== undefined) pieces.push(`duration=${Number(info.duration_ms)}ms`);
            if (info?.effective_country_indeed) pieces.push(`Indeed country=${info.effective_country_indeed}`);
            return `<li><strong>${escapeHtml(sourceLabel(source))}:</strong> ${escapeHtml(pieces.join("; "))}</li>`;
          })
          .join("")}
      </ul>
    </details>
  `;
}

function sourceDiagnosticStatus(info = {}) {
  const error = String(info.error || "").toLowerCase();
  if (info.status) return String(info.status).replaceAll("_", " ");
  if (!info.attempted) return info.skipped_reason ? `unavailable (${info.skipped_reason})` : "unavailable";
  if (/timeout|timed out|deadline exceeded/.test(error)) return "timed out";
  if (/403|blocked|forbidden|captcha|rate limit/.test(error)) return "blocked";
  if (info.success === false || error) return "failed";
  if (Number(info.result_count ?? info.raw_records_row_count ?? 0) === 0) return "no results";
  return "working";
}

function renderDiscoveryCards(jobs) {
  if (!jobs.length) return "<p>No live jobs are available from the selected sources.</p>";
  return jobs.map((job) => renderDiscoveryCard(job)).join("");
}

function renderDiscoveryTable(jobs) {
  if (!jobs.length) return "<p>No live jobs are available from the selected sources.</p>";
  const headers = [
    ["title", "Job"],
    ["location", "Workplace"],
    ["work_arrangement", "Arrangement"],
    ["distance", "Distance"],
    ["salary", "Salary"],
    ["seniority", "Experience / match"],
    ["source", "Source"],
    ["actions", "Actions"],
  ];
  return `
    <div class="table-wrap discovery-table-wrap">
      <table>
        <thead>
          <tr>
            ${headers
              .map(([field, label]) => `<th><button class="table-sort" type="button" onclick="setDiscoverySort('${field}')">${escapeHtml(label)}</button></th>`)
              .join("")}
          </tr>
        </thead>
        <tbody>
          ${jobs.map((job) => renderDiscoveryRow(job)).join("")}
        </tbody>
      </table>
    </div>
  `;
}

function discoveryJobKey(job) {
  const source = String(job.source || job.source_name || "jobspy").trim().toLowerCase();
  const identity = job.source_job_id || job.application_url || job.url || `${job.company || ""}|${job.title || ""}|${job.location || ""}`;
  return `${source}|${identity}`.trim().toLowerCase();
}

function discoveryActionDisabled(job) {
  return !Number(job?.id) || String(job?.result_stage || "qualified") !== "qualified";
}

function renderDiscoveryRow(job) {
  const postingUrl = job.application_url || job.url || "";
  const key = escapeAttribute(discoveryJobKey(job));
  const disabled = discoveryActionDisabled(job) ? "disabled title=\"Waiting for durable qualification\"" : "";
  return `
    <tr>
      <td>
        <strong>${escapeHtml(job.title || "Untitled role")}</strong>
        <br><span class="muted">${escapeHtml(job.company || "Unknown company")}</span>
      </td>
      <td>${escapeHtml(resultWorkplaceLabel(job))}${renderWorkplaceAlternatives(job)}${renderBenefits(job)}</td>
      <td>${escapeHtml(job.work_arrangement || job.remote_type || "Unknown")}</td>
      <td>${escapeHtml(resultDistanceLabel(job))}</td>
      <td>${escapeHtml(displaySalary(job))}</td>
      <td>${renderExperienceSummary(job)}<br>${escapeHtml(resultMatchLabel(job))}</td>
      <td>${escapeHtml(job.source || "JobSpy")}<br><span class="muted">${escapeHtml(job.posted_date || "Date unknown")}</span></td>
      <td><div class="row-actions compact-actions">
        <button class="button small" type="button" data-discovery-action="save" data-job-key="${key}" ${disabled}>Save</button>
        <button class="button small ghost" type="button" data-discovery-action="applied" data-job-key="${key}" ${disabled}>Applied</button>
        <button class="button small ghost" type="button" data-discovery-action="skip" data-job-key="${key}" ${disabled}>Skip</button>
        ${postingUrl ? `<a class="button small ghost" href="${escapeAttribute(postingUrl)}" target="_blank" rel="noreferrer">Open job</a>` : ""}
        ${renderMapLinks(job)}
      </div></td>
    </tr>
  `;
}

function resultWorkplaceLabel(job) {
  // Legacy test compatibility: the user-facing wording is "unconfirmed", not
  // the older "Exact workplace unknown" label.
  if (isRemoteJob(job)) return `Remote · eligibility: ${jobLocationLabel(job) || "hiring region not listed"}`;
  const precision = String(job.location_precision || "").toLowerCase();
  const precise = job.workplace_address || job.workplace_postal_code || (["street address", "postal code", "house"].some((value) => precision.includes(value)) ? job.normalized_location : "");
  return precise || `Exact workplace unconfirmed · ${job.location || "Location unavailable"}`;
}

function resultDistanceLabel(job) {
  if (isRemoteJob(job)) return "N/A";
  if (String(job.commute_status || "") === "routed" && Number(job.commute_distance_km) > 0) {
    const duration = Number(job.commute_duration_minutes) > 0 ? ` · ${Math.round(Number(job.commute_duration_minutes))} min` : "";
    return `Driving ${Number(job.commute_distance_km).toFixed(1)} km${duration}`;
  }
  const precision = String(job.workplace_precision || job.location_precision || "").toLowerCase();
  const verifiedPrecision = precision.includes("street") || precision.includes("postal") || precision.includes("house");
  if (job.city_estimate_km !== undefined && job.city_estimate_km !== null) {
    return verifiedPrecision ? `Approx. ${Number(job.city_estimate_km)} km (verified ${precision})` : "Exact workplace unconfirmed";
  }
  if (Number(job.distance_km) < 9999 && job.distance_label !== "unknown") {
    return precision.includes("postal") ? `Approx. ${Number(job.distance_km)} km (postal centroid)` : `${Number(job.distance_km)} km straight-line`;
  }
  return "Exact workplace unconfirmed";
}

function resultMatchLabel(job) {
  const eligibility = eligibilityAssessment(job);
  if (Number(job.discovery_profile_independent || 0)) return `${eligibility.label} · Title/seniority: ${job.qualification_fit_label || job.discovery_result_category || "Review"}`;
  const compatibility = job.technical_compatibility || {};
  return `${eligibility.label} · Technical match: ${compatibility.decision || job.qualification_fit_label || "Review"}`;
}

function eligibilityAssessment(job) {
  const category = String(job.discovery_result_category || "").toLowerCase();
  const backendStatus = String(job.discovery_match_status || "").toLowerCase();
  const status = category === "excluded" ? "excluded" : category === "review_required" ? "review_required" : backendStatus || "verified";
  const labels = { verified: "Verified", provisional: "Provisional", review_required: "Review required", excluded: "Excluded", ineligible: "Excluded" };
  if (window.JobEligibilityPolicy && !backendStatus && category !== "") {
    const fallback = window.JobEligibilityPolicy.assess(job, { maximum_required_years: value("discovery-maximum-years") || 3 });
    return { status: fallback.status, label: labels[fallback.status] || "Review required", reasons: fallback.reasons || [] };
  }
  return { status, label: labels[status] || "Review required", reasons: [] };
}

function renderBenefits(job) {
  const benefits = Array.isArray(job.benefits)
    ? job.benefits.map((item) => item.value || item.evidence).filter(Boolean)
    : [];
  return benefits.length ? `<details class="result-details"><summary>Benefits</summary><span>${escapeHtml(benefits.join(" · "))}</span></details>` : "";
}

function renderDiscoveryCard(job) {
  const postingUrl = job.application_url || job.url || "";
  const key = escapeAttribute(discoveryJobKey(job));
  const warnings = job.warnings?.length
    ? `<div class="warning-list">${job.warnings.map((warning) => `<span>${escapeHtml(warning)}</span>`).join("")}</div>`
    : "";
  const savedStatus = String(job.saved_job_status || job.status || "").toLowerCase();
  const alreadySaved = Boolean(job.already_saved || savedStatus);
  const buttonLabel = alreadySaved ? "Saved" : "Save";
  const buttonDisabled = alreadySaved && savedStatus === "shortlisted" || discoveryActionDisabled(job) ? "disabled" : "";
  const saved = alreadySaved ? `<span class="risk low">${escapeHtml(job.saved_job_status || job.status || "Saved")}</span>` : "";
  const eligibility = eligibilityAssessment(job);
  const fitLabel = job.discovery_fit_label || (eligibility.status === "verified" ? "Strong fit" : eligibility.status === "provisional" ? "Possible fit" : eligibility.label);
  const category = `<span class="risk ${fitLabel === "Strong fit" ? "low" : fitLabel === "Stretch" ? "high" : "medium"}">${escapeHtml(fitLabel)}</span>`;
  return `
    <section class="discovery-card" data-job-key="${key}">
      <div class="discovery-card-main">
        <div>
          <h3>${escapeHtml(job.title || "Untitled role")}</h3>
          <p><strong>${escapeHtml(job.company || "Unknown company")}</strong> · ${escapeHtml(resultWorkplaceLabel(job))}</p>
          <p class="muted">${escapeHtml(job.source || "JobSpy")} · ${escapeHtml(job.work_arrangement || job.remote_type || "Remote unspecified")} · ${escapeHtml(displaySalary(job))} · Posted ${escapeHtml(job.posted_date || "unknown")}</p>
          <p class="muted">${escapeHtml(resultDistanceLabel(job))}</p>
          <div class="badge-row">
            ${category}
            ${badge("Distance", distanceBadge(job))}
            ${badge("Salary", displaySalary(job))}
            ${badge(Number(job.discovery_profile_independent || 0) ? "Job Opportunity Score" : "Application Priority", Number(job.opportunity_score || job.application_priority_score || 0))}
            ${Number(job.discovery_profile_independent || 0) ? badge("Score basis", "Posting evidence") : badge("Qualification Match", Number(job.qualification_match_score ?? job.qualification_fit_score ?? 0))}
            ${badge("Source", job.source || "JobSpy")}
            ${badge("Posted", job.posted_date || "Unknown")}
            ${badge("Work", job.work_arrangement || job.remote_type || "Unknown")}
          </div>
          ${renderBenefits(job)}
        </div>
        <div><strong>${Number(job.discovery_profile_independent || 0) ? "Job Opportunity Score" : "Application Priority"}</strong><br>${scorePill(job.opportunity_score || job.application_priority_score || 0)}<br><span class="muted">${Number(job.discovery_profile_independent || 0) ? "Posting-evidence score" : `Qualification ${scorePill(job.qualification_match_score ?? job.qualification_fit_score ?? 0)}`}</span>${saved}</div>
      </div>
      ${warnings}
      ${renderWorkplaceAlternatives(job)}
      ${renderExperienceSummary(job)}
      <div class="mini-breakdown">${miniBreakdown(job)}</div>
      ${renderDiscoveryWhy(job)}
      <div class="row-actions">
        <button class="button small" type="button" data-discovery-action="save" data-job-key="${key}" ${buttonDisabled}>${buttonLabel}</button>
        <button class="button small ghost" type="button" data-discovery-action="applied" data-job-key="${key}">Applied</button>
        <button class="button small ghost" type="button" data-discovery-action="skip" data-job-key="${key}">Skip</button>
        ${postingUrl ? `<a class="button small ghost" href="${escapeAttribute(postingUrl)}" target="_blank" rel="noreferrer">Open job</a>` : ""}
        ${renderMapLinks(job)}
      </div>
    </section>
  `;
}

function formatExperienceRange(range) {
  if (!range || range.minimum === undefined || range.minimum === null) return "Not specified";
  const minimum = Number(range.minimum);
  const maximum = range.maximum === undefined || range.maximum === null ? null : Number(range.maximum);
  if (maximum !== null && maximum !== minimum) return `${minimum}–${maximum}${/(?:\+|\\\+)/.test(String(range.text || "")) ? "+" : ""} years`;
  return `${minimum}+ years`;
}

function readableSeniority(value) {
  const labels = { entry_level: "Entry-level", junior: "Junior", intermediate: "Intermediate", senior: "Senior", lead: "Lead", manager: "Manager", director: "Director", internship: "Internship", unknown: "Unknown" };
  const key = String(value || "unknown").toLowerCase().replaceAll("-", "_");
  return labels[key] || String(value || "Unknown");
}

function renderExperienceSummary(job) {
  const experience = job.experience_requirements || {};
  const candidate = experience.candidate_professional_years;
  const independent = Boolean(Number(job.discovery_profile_independent || 0));
  const evidenceSource = job.qualification_evidence_source || job.qualification_evidence_profile_name || "selected résumé evidence was not returned by the matcher";
  const resumeStatus = String(job.resume_evidence_status || "").toLowerCase();
  const candidateText = independent ? "Not assessed — ECE matching is résumé-independent" : resumeStatus === "resume_unavailable" ? `Résumé unavailable — ${evidenceSource}` : resumeStatus === "resume_loaded_years_unquantified" || candidate === undefined || candidate === null ? "Résumé loaded; professional years not explicitly quantified" : `${Number(candidate)} years verified`;
  const fit = experience.fit_status || "Unverified";
  const level = job.qualification_fit_seniority?.detected_level || job.seniority_level || "Unverified";
  const ambiguous = experience.ambiguous || [];
  const requiredLabel = experience.required ? formatExperienceRange(experience.required) : ambiguous.length ? `Experience mentioned (unclassified): ${formatExperienceRange(ambiguous[0])}` : "No minimum years stated";
  const technical = job.technical_compatibility?.decision || "Unverified";
  const verifiedSkills = (job.qualification_fit_matched_requirements || []).slice(0, 6);
  const explanation = (job.qualification_fit_reasons || []).slice(0, 2).join(" ");
  return `<div class="experience-summary"><div><strong>Detected seniority:</strong> ${escapeHtml(level)}</div><div><strong>Required experience:</strong> ${escapeHtml(requiredLabel)}</div><div><strong>Preferred experience:</strong> ${escapeHtml(formatExperienceRange(experience.preferred) || "Not specified")}</div><div><strong>Applicant demonstrated experience:</strong> ${escapeHtml(candidateText)}</div><div><strong>Experience fit:</strong> ${escapeHtml(independent ? "Not assessed" : fit)}</div><div><strong>Technical compatibility:</strong> ${escapeHtml(independent ? "Not assessed — ECE matching is résumé-independent" : technical)}</div>${verifiedSkills.length ? `<details><summary>Verified résumé skills</summary><p class="muted">${escapeHtml(verifiedSkills.join(" · "))}</p></details>` : ""}${explanation ? `<details><summary>Why this result</summary><p class="muted">${escapeHtml(explanation)}</p>${experience.source_evidence ? `<p class="muted">Source excerpt: ${escapeHtml(experience.source_evidence)}</p>` : ""}</details>` : ""}</div>`;
}

function badge(label, value) {
  const rendered = value === undefined || value === null ? "" : String(value);
  return `<span class="badge"><strong>${escapeHtml(label)}:</strong> ${escapeHtml(rendered)}</span>`;
}

function displaySalary(job) {
  if (job?.salary_source === "estimated") return "Pay not verified";
  const raw = String(job?.salary || "").trim();
  if (!raw) return "Pay not listed";
  if (/unit\s+unspecified/i.test(raw)) return raw.replace(/\s*unit\s+unspecified\s*/i, " · Pay period unverified");
  return raw;
}

function distanceBadge(job) {
  if (job.distance_label === "remote") return "Remote";
  if (job.distance_label === "multiple_alternatives" || workplaceAlternatives(job).length > 1) return "Multiple workplaces · assigned site not confirmed";
  const precision = String(job.workplace_precision || job.location_precision || "").toLowerCase();
  if (job.city_estimate_km !== undefined && job.city_estimate_km !== null) return precision.includes("street") || precision.includes("postal") || precision.includes("house") ? `Approx. ${Number(job.city_estimate_km)} km (${precision})` : "Exact workplace unconfirmed";
  if (job.distance_km === undefined || job.distance_km === null) return "Unknown";
  if (Number(job.distance_km) >= 9999) return "Unknown";
  return job.distance_note ? `${job.distance_note} · ${Number(job.distance_km)} km (straight-line)` : `${Number(job.distance_km)} km (straight-line)`;
}

function describeDiscoveryState(preferences, visibleCount, totalCount) {
  const sort = preferences.sort || {};
  const filters = preferences.filters || {};
  const parts = [`Sort: ${labelDiscoveryField(sort.field || "overall_score")} ${sort.direction === "asc" ? "ascending" : "descending"}`];
  if (sort.secondary_field) {
    parts.push(`Then ${labelDiscoveryField(sort.secondary_field)} ${sort.secondary_direction === "desc" ? "descending" : "ascending"}`);
  }
  const activeFilters = [];
  if (filters.salary_min) activeFilters.push(`salary >= ${filters.salary_min}`);
  if (filters.max_distance) activeFilters.push(`distance <= ${filters.max_distance} km`);
  if (filters.overall_score_min) activeFilters.push(`score >= ${filters.overall_score_min}`);
  if (filters.posted_within) activeFilters.push(`posted within ${filters.posted_within} days`);
  if (filters.remote_type) activeFilters.push(filters.remote_type);
  if (filters.source) activeFilters.push(filters.source);
  if (filters.job_field) activeFilters.push(filters.job_field);
  if (filters.seniority) activeFilters.push(filters.seniority);
  if (filters.company) activeFilters.push(filters.company);
  if (filters.title_keywords) activeFilters.push(filters.title_keywords);
  if (filters.known_salary_only) activeFilters.push("known salary only");
  if (filters.known_location_only) activeFilters.push("known location only");
  if (filters.exact_date_only) activeFilters.push("exact date only");
  parts.push(activeFilters.length ? `Filters: ${activeFilters.join("; ")}` : "Filters: none");
  parts.push(`${visibleCount}/${totalCount} visible`);
  return parts.join(" | ");
}

function labelDiscoveryField(field) {
  return {
    overall_score: "Overall score",
    application_priority_score: "Application Priority",
    salary: "Salary",
    distance: "Distance",
    posted_date: "Posted date",
    company: "Company",
    title: "Job title",
    source: "Source",
    work_arrangement: "Work arrangement",
    seniority: "Experience level",
    match_score: "Match score",
    deadline: "Deadline",
  }[field] || field;
}

function discoveryFieldValue(job, field, preferences) {
  const salaryKnown = Number(job.salary_listed || 0) > 0;
  const salaryValue = Number(job.salary_annual_midpoint || job.salary_midpoint || job.salary_max || job.salary_min || 0);
  const distanceValue = Number(job.distance_km || 9999);
  const distanceConfidence = Number(job.distance_confidence || 0);
  const remoteRule = preferences?.sort?.remote_rule || "remote_after_local";
  const unknownSalaryPosition = preferences?.sort?.unknown_salary_position || "last";
  const remoteLabel = job.work_arrangement || job.remote_type || "";
  switch (field) {
    case "salary":
      return salaryKnown ? [0, salaryValue] : [unknownSalaryPosition === "first" ? -1 : 1, 0];
    case "distance":
      if (String(remoteLabel).toLowerCase().includes("remote")) {
        if (remoteRule === "remote_first") return [0, -1, -distanceConfidence];
        if (remoteRule === "remote_zero") return [0, 0, -distanceConfidence];
        return [1, 9999, -distanceConfidence];
      }
      return [distanceValue >= 9999 ? 1 : 0, distanceValue, -distanceConfidence];
    case "posted_date":
      return [job.posted_date || "9999-12-31"];
    case "company":
      return [String(job.company || "").toLowerCase()];
    case "title":
      return [String(job.title || "").toLowerCase()];
    case "source":
      return [String(job.source || "").toLowerCase()];
    case "work_arrangement":
      return [String(job.work_arrangement || job.remote_type || "Unknown").toLowerCase()];
    case "seniority":
      return [String(job.seniority_level || "").toLowerCase()];
    case "match_score":
      return [Number(job.match_score || job.overall_score || 0)];
    case "application_priority_score":
      return [Number(job.application_priority_score || 0)];
    case "deadline":
      return [job.deadline || "9999-12-31"];
    case "overall_score":
    default:
      return [Number(job.overall_score || job.fit_score || 0)];
  }
}

function discoveryEligibilityTier(job) {
  const level = String(job?.qualification_fit_seniority?.detected_level || job?.seniority_level || "").toLowerCase().replaceAll("-", "_");
  if (["entry_level", "junior", "internship"].includes(level)) return 0;
  if (level === "intermediate") return 1;
  return 2;
}

function compareDiscoveryValues(aValue, bValue, direction) {
  const asc = direction !== "desc";
  const maxLength = Math.max(aValue.length, bValue.length);
  for (let i = 0; i < maxLength; i += 1) {
    const a = aValue[i];
    const b = bValue[i];
    if (a === b) continue;
    if (a == null) return asc ? 1 : -1;
    if (b == null) return asc ? -1 : 1;
    if (typeof a === "number" && typeof b === "number") return asc ? a - b : b - a;
    const comparison = String(a).localeCompare(String(b));
    return asc ? comparison : -comparison;
  }
  return 0;
}

function compareDiscoveryJobs(a, b, preferences) {
  const sort = preferences?.sort || {};
  const primary = sort.field || "overall_score";
  const secondary = sort.secondary_field || "";
  const primaryDirection = sort.direction || "desc";
  const secondaryDirection = sort.secondary_direction || "asc";
  if (["application_priority_score", "overall_score", "score"].includes(primary)) {
    const tierDiff = discoveryEligibilityTier(a) - discoveryEligibilityTier(b);
    if (tierDiff !== 0) return tierDiff;
  }
  const primaryDiff = compareDiscoveryValues(discoveryFieldValue(a, primary, preferences), discoveryFieldValue(b, primary, preferences), primaryDirection);
  if (primaryDiff !== 0) return primaryDiff;
  if (secondary) {
    const secondaryDiff = compareDiscoveryValues(discoveryFieldValue(a, secondary, preferences), discoveryFieldValue(b, secondary, preferences), secondaryDirection);
    if (secondaryDiff !== 0) return secondaryDiff;
  }
  return String(a.company || "").localeCompare(String(b.company || "")) || String(a.title || "").localeCompare(String(b.title || ""));
}

function passesDiscoveryFilters(job, filters = {}) {
  if (filters.salary_min && Number(job.salary_max || 0) < Number(filters.salary_min)) return false;
  if (filters.max_distance && Number(job.distance_km || 9999) > Number(filters.max_distance)) return false;
  if (filters.overall_score_min && Number(job.overall_score || 0) < Number(filters.overall_score_min)) return false;
  if (filters.posted_within) {
    const posted = job.posted_date ? new Date(job.posted_date) : null;
    if (!posted || Number.isNaN(posted.getTime())) return false;
    const days = Math.floor((Date.now() - posted.getTime()) / 86400000);
    if (days > Number(filters.posted_within)) return false;
  }
  const remoteFilter = String(filters.remote_type || "").toLowerCase();
  if (remoteFilter && remoteFilter !== "any") {
    const arrangement = String(job.work_arrangement || job.remote_type || "").toLowerCase();
    if (!arrangement.includes(remoteFilter.toLowerCase())) return false;
  }
  const source = String(filters.source || "").toLowerCase();
  if (source && source !== "any" && !String(job.source || "").toLowerCase().includes(source)) return false;
  const jobField = String(filters.job_field || "").toLowerCase();
  if (jobField && !`${job.title || ""} ${job.job_description || ""} ${job.required_skills || ""} ${job.preferred_skills || ""}`.toLowerCase().includes(jobField)) return false;
  const seniority = String(filters.seniority || "").toLowerCase();
  if (seniority && seniority !== "any" && !String(job.seniority_level || "").toLowerCase().includes(seniority)) return false;
  if (filters.known_salary_only && !Number(job.salary_listed || 0)) return false;
  if (filters.known_location_only && !String(job.location || "").trim()) return false;
  if (filters.exact_date_only && !String(job.posted_date || "").trim()) return false;
  const company = String(filters.company || "").toLowerCase();
  if (company && !String(job.company || "").toLowerCase().includes(company)) return false;
  const titleKeywords = String(filters.title_keywords || "").toLowerCase();
  if (titleKeywords && !String(job.title || "").toLowerCase().includes(titleKeywords)) return false;
  return true;
}

function applyDiscoveryClientFiltersAndSort(jobs, preferences = {}) {
  const filtered = (jobs || []).filter((job) => !job.hidden && passesDiscoveryFilters(job, preferences.filters || {}));
  const categoryRank = { actionable: 0, review_required: 1, excluded: 2 };
  return filtered.sort((a, b) => (categoryRank[a.discovery_result_category] ?? 1) - (categoryRank[b.discovery_result_category] ?? 1) || compareDiscoveryJobs(a, b, preferences));
}

function renderDiscoveryWhy(job) {
  const breakdown = job.score_breakdown || {};
  const components = Array.isArray(breakdown.components) ? breakdown.components : [];
  const penalties = Array.isArray(breakdown.penalties) ? breakdown.penalties : [];
  const qualification = Number(job.qualification_match_score ?? job.qualification_fit_score ?? 0);
  const priority = Number(job.application_priority_score || 0);
  const matched = (job.qualification_fit_matched_requirements || []).slice(0, 5);
  const missing = (job.qualification_fit_missing_requirements || []).slice(0, 5);
  const partial = (job.qualification_fit_partial_requirements || []).slice(0, 5);
  const evidence = (job.qualification_requirements || []).filter((item) => item.evidence_text).slice(0, 4).map((item) => `${item.requirement}: ${item.evidence_text}`);
  const independent = Boolean(Number(job.discovery_profile_independent || 0));
  const opportunityReasons = (job.opportunity_score_reasons || job.application_priority_reasons || []).slice(0, 8);
  if (independent) {
    const opportunity = Number(job.opportunity_score || job.application_priority_score || 0);
    return `
      <details class="score-details">
        <summary>Why this job ranks here</summary>
        <ul>
          <li><strong>Job Opportunity Score:</strong> ${opportunity}/100</li>
          <li><strong>Result:</strong> ${escapeHtml(String(job.discovery_result_category || "review_required").replaceAll("_", " "))} — ${escapeHtml(job.discovery_result_reason || "No categorization reason recorded.")}</li>
          <li><strong>Seniority target:</strong> ${escapeHtml(job.discovery_match_status || "not assessed")} — ${escapeHtml(job.discovery_match_explanation || "No target assessment recorded.")}</li>
          <li><strong>Geographic eligibility:</strong> ${escapeHtml(job.geographic_eligibility || "unknown")} · distance ${escapeHtml(job.distance_radius_status || "unknown")}</li>
          <li><strong>Score basis:</strong> Posting evidence only; candidate documents are not used.</li>
          ${opportunityReasons.map((reason) => `<li>${escapeHtml(reason)}</li>`).join("")}
          <li><strong>Eligibility:</strong> ${escapeHtml(job.canadian_eligibility || "unknown")} · ${escapeHtml(job.work_arrangement || job.remote_type || "unknown arrangement")}</li>
          <li><strong>Evidence source:</strong> ${escapeHtml(job.description_completeness || "description status unknown")}</li>
        </ul>
      </details>`;
  }
  const compatibility = job.technical_compatibility || {};
  const compatibilityItems = (compatibility.items || []).slice(0, 8).map((item) => `${item.requirement}: ${item.state}`).join(" | ");
  const lines = [
    `<li><strong>Result:</strong> ${escapeHtml(String(job.discovery_result_category || "review_required").replaceAll("_", " "))} — ${escapeHtml(job.discovery_result_reason || "No categorization reason recorded.")}</li>`,
    `<li><strong>Seniority target:</strong> ${escapeHtml(job.discovery_match_status || "not assessed")} — ${escapeHtml(job.discovery_match_explanation || "No target assessment recorded.")}</li>`,
    `<li><strong>Geographic eligibility:</strong> ${escapeHtml(job.geographic_eligibility || "unknown")} · distance ${escapeHtml(job.distance_radius_status || "unknown")}</li>`,
    `<li><strong>Qualification Match:</strong> ${qualification}/100</li>`,
    `<li><strong>Application Priority:</strong> ${priority}/100</li>`,
    `<li><strong>Matched:</strong> ${escapeHtml(matched.join(", ") || "None identified")}</li>`,
    `<li><strong>Partial:</strong> ${escapeHtml(partial.join(", ") || "None identified")}</li>`,
    `<li><strong>Missing mandatory or preferred:</strong> ${escapeHtml(missing.join(", ") || "None identified")}</li>`,
    `<li><strong>Résumé evidence:</strong> ${escapeHtml(evidence.join(" | ") || "No bounded evidence was found")}</li>`,
    `<li><strong>Technical compatibility:</strong> ${escapeHtml(compatibility.decision || "Unverified")} · ${escapeHtml(compatibilityItems || compatibility.explanation || "No technical evidence was evaluated")}</li>`,
    `<li><strong>Seniority:</strong> ${escapeHtml(job.qualification_fit_seniority?.explanation || job.qualification_fit_label || "Review required")}</li>`,
    `<li><strong>Eligibility:</strong> ${escapeHtml(job.canadian_eligibility || "unknown")} · ${escapeHtml(job.work_arrangement || job.remote_type || "unknown arrangement")}</li>`,
    `<li><strong>Evidence source:</strong> ${escapeHtml(job.qualification_evidence_profile_name || "Active Profile")} · ${escapeHtml(job.description_completeness || "description status unknown")}</li>`,
    ...components.length ? [`<li class="muted">Legacy Job Priority diagnostic: ${components.map((item) => `${item.label} ${Number(item.score || 0)}/${Number(item.max || 0)}`).join(", ")}</li>`] : [],
    ...penalties.map((item) => `<li class="risk medium">Legacy diagnostic penalty: -${Number(item.points || 0)} (${escapeHtml((item.items || []).join(", ") || "")})</li>`),
  ];
  return `
    <details class="score-details">
        <summary>Why this job ranks here</summary>
      <ul class="score-breakdown-list">${lines.join("")}</ul>
    </details>
  `;
}

function setDiscoverySort(field) {
  const current = value("discovery-sort-mode") || "best_match";
  const next = {
    salary: current === "salary_desc" ? "salary_asc" : "salary_desc",
    distance: "distance",
    posted_date: "posted_date",
    company: "company",
    overall_score: "overall_score",
  }[field] || "best_match";
  setValue("discovery-sort-mode", next);
  handleDiscoveryControlsChanged();
}

function clearDiscoveryFilters() {
  [
    "discovery-filter-salary-min",
    "discovery-filter-max-distance",
    "discovery-filter-overall-score-min",
    "discovery-filter-posted-within",
    "discovery-filter-remote",
    "discovery-filter-source",
    "discovery-filter-job-field",
    "discovery-filter-seniority",
    "discovery-filter-company",
    "discovery-filter-title-keywords",
  ].forEach((id) => setValue(id, ""));
  setChecked("discovery-filter-known-salary", false);
  setChecked("discovery-filter-known-location", false);
  setChecked("discovery-filter-exact-date", false);
  const panel = document.getElementById("discovery-filter-panel");
  if (panel) panel.hidden = true;
  handleDiscoveryControlsChanged();
}

function resetDiscoverySorting() {
  setValue("discovery-sort-mode", "best_match");
  handleDiscoveryControlsChanged();
}

function showAllFetchedDiscoveryJobs() {
  state.discoveryResults = state.discoveryResults.map((job) => ({ ...job, hidden: false }));
  clearDiscoveryFilters();
  resetDiscoverySorting();
  const panel = document.getElementById("discovery-filter-panel");
  if (panel) panel.hidden = true;
  handleDiscoveryControlsChanged();
}

async function saveDiscoveryJob(jobKey) {
  const job = state.discoveryResults.find((item) => discoveryJobKey(item) === String(jobKey));
  if (!job) return;
  if (!job.id) { toast("This result has no durable discovery identity; run the search again."); return; }
  try {
    await api.send(`/api/discovery/inbox/${job.id}/save`, "POST", discoveryApplicantActionPayload());
    removeActiveDiscoveryJob(jobKey, "saved");
    toast(`${job.company || "Job"} saved for later`);
    renderDiscoveryResults(state.discoveryMeta || {});
    await loadDiscoveryInbox();
  } catch (error) {
    toast(error.message);
  }
}

async function applyDiscoveryJob(jobKey) {
  const job = state.discoveryResults.find((item) => discoveryJobKey(item) === String(jobKey));
  if (!job || !job.id) { toast("This result has no durable discovery identity; run the search again."); return; }
  try {
    const applied = await api.send(`/api/discovery/inbox/${job.id}/applied`, "POST", discoveryApplicantActionPayload());
    removeActiveDiscoveryJob(jobKey, "applied");
    toast(`Marked applied on ${applied.date_applied || "today"}`);
    renderDiscoveryResults(state.discoveryMeta || {});
    await loadDiscoveryInbox();
  } catch (error) { toast(error.message); }
}

async function skipDiscoveryJob(jobKey) {
  const job = state.discoveryResults.find((item) => discoveryJobKey(item) === String(jobKey));
  if (!job || !job.id) { toast("This result has no durable discovery identity; run the search again."); return; }
  try {
    await api.send(`/api/discovery/inbox/${job.id}/ignore`, "POST", discoveryApplicantActionPayload());
    removeActiveDiscoveryJob(jobKey, "ignored");
    toast(`${job.company || "Job"} skipped`);
    renderDiscoveryResults(state.discoveryMeta || {});
    await loadDiscoveryInbox(true);
  } catch (error) { toast(error.message); }
}

function removeActiveDiscoveryJob(jobKey, outcome) {
  state.discoveryResults = (state.discoveryResults || []).filter((item) => discoveryJobKey(item) !== String(jobKey));
  state.discoveryAllResults = (state.discoveryAllResults || []).filter((item) => discoveryJobKey(item) !== String(jobKey));
  const diagnostics = state.discoveryMeta?.diagnostics || {};
  const progress = state.discoveryMeta?.search_progress || {};
  const decrement = (field) => Math.max(0, Number(field || 0) - 1);
  diagnostics.new_matching_count = decrement(diagnostics.new_matching_count);
  diagnostics.processed_count = Number(diagnostics.processed_count || 0) + 1;
  if (outcome === "ignored") diagnostics.skipped_count = Number(diagnostics.skipped_count || 0) + 1;
  progress.new_matching_jobs = decrement(progress.new_matching_jobs);
  progress.previously_processed = Number(progress.previously_processed || 0) + 1;
  if (outcome === "ignored") progress.skipped = Number(progress.skipped || 0) + 1;
  state.discoveryMeta = { ...state.discoveryMeta, diagnostics, search_progress: progress, visible_total: state.discoveryResults.length };
}

function renderShortlist() {
  const container = document.getElementById("shortlist-results");
  if (!state.shortlist.length) {
    container.classList.add("empty");
    container.innerHTML = "Shortlisted jobs will appear here.";
    return;
  }
  container.classList.remove("empty");
  container.innerHTML = state.shortlist.map(renderShortlistCard).join("");
}

async function refreshShortlistKeywordScores() {
  await Promise.all(state.shortlist.map(async (job) => {
    const selection = generationSelection(job.id);
    selection.keywordScoreLoading = true;
    selection.keywordScoreError = "";
    try {
      const result = await api.send(`/api/shortlist/${job.id}/keyword-score`, "POST", generationPayload(job.id));
      selection.keywordScore = result.keywords_score || null;
    } catch (error) {
      selection.keywordScore = null;
      selection.keywordScoreError = error.message;
    } finally {
      selection.keywordScoreLoading = false;
    }
  }));
  renderShortlist();
}

async function hydrateGenerationSelections() {
  await Promise.all(state.shortlist.map(async (job) => {
    const selection = generationSelection(job.id);
    if (!selection.profileId || selection.documents.resumes?.length || selection.documents.cover_letter_templates?.length) return;
    try {
      selection.documents = await api.get(`/api/candidate-profiles/${selection.profileId}/documents`);
      selection.resumeId = String(selection.documents.resumes?.find((item) => item.is_default)?.id || selection.documents.resumes?.[0]?.id || "");
      selection.coverLetterTemplateId = String(selection.documents.cover_letter_templates?.find((item) => item.is_default)?.id || selection.documents.cover_letter_templates?.[0]?.id || "");
    } catch (error) {
      // The shortlist remains usable if a candidate profile was removed while it was open.
    }
  }));
}

function renderTailoringChanges(job) {
  const changes = job.tailoring_changes || {};
  const resume = changes.resume || {};
  const cover = changes.cover_letter || {};
  const renderEntries = (label, changeLog) => {
    const applied = Array.isArray(changeLog.applied) ? changeLog.applied : [];
    const summary = changeLog.summary || {};
    const templateMode = changeLog.template_mode ? `<span class="muted">${escapeHtml(changeLog.template_mode)}</span>` : "";
    if (!applied.length) {
      return `<div><strong>${escapeHtml(label)}</strong>${templateMode ? ` ${templateMode}` : ""}<p class="muted">No applied changes recorded yet.</p></div>`;
    }
    const items = applied
      .slice(0, 3)
      .map(
        (item) => `
          <li>
            <strong>${escapeHtml(item.matched_job_requirement || item.kind || "Tailored change")}</strong>
            <div>${escapeHtml(item.replacement || item.original || "")}</div>
            ${item.supporting_evidence ? `<div class="muted">${escapeHtml(item.supporting_evidence)}</div>` : ""}
          </li>
        `,
      )
      .join("");
    const appliedCount = Number(summary.total_applied_changes || applied.length || 0);
    return `
      <div>
        <strong>${escapeHtml(label)}</strong> ${templateMode} <span class="muted">${appliedCount} applied change${appliedCount === 1 ? "" : "s"}</span>
        <ul class="warning-list">${items}</ul>
      </div>
    `;
  };
  return `
    <details class="score-details" open>
      <summary>Tailoring changes</summary>
      <div class="note-list">
        ${renderEntries("Resume", resume)}
        ${renderEntries("Cover letter", cover)}
      </div>
    </details>
  `;
}

async function markShortlistApplied(id) {
  try {
    await api.send(`/api/shortlist/${id}/applied`, "POST", {});
    toast("Marked applied");
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

async function removeShortlist(id) {
  try {
    await api.send(`/api/shortlist/${id}`, "DELETE", {});
    toast("Removed from shortlist");
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

function generationSelection(jobId) {
  if (!state.generationSelections[jobId]) {
    const first = state.candidateProfiles.find((profile) => String(profile.id) === String(state.selectedCandidateProfileId)) || state.candidateProfiles[0];
    state.generationSelections[jobId] = { profileId: first ? String(first.id) : "", resumeId: "", coverLetterTemplateId: "", documents: { resumes: [], cover_letter_templates: [] }, keywordScore: null, keywordScoreError: "", keywordScoreLoading: false };
  }
  return state.generationSelections[jobId];
}

function generationPayload(jobId) {
  const selection = generationSelection(jobId);
  if (!selection.profileId) return {};
  return {
    candidate_profile_id: Number(selection.profileId),
    ...(selection.resumeId ? { resume_id: Number(selection.resumeId) } : {}),
    ...(selection.coverLetterTemplateId ? { cover_letter_template_id: Number(selection.coverLetterTemplateId) } : {}),
  };
}

async function selectGenerationProfile(jobId, profileId) {
  const selection = generationSelection(jobId);
  selection.profileId = String(profileId || "");
  selection.resumeId = "";
  selection.coverLetterTemplateId = "";
  selection.documents = { resumes: [], cover_letter_templates: [] };
  selection.keywordScore = null;
  if (selection.profileId) {
    try {
      selection.documents = await api.get(`/api/candidate-profiles/${selection.profileId}/documents`);
      selection.resumeId = String(selection.documents.resumes?.find((item) => item.is_default)?.id || selection.documents.resumes?.[0]?.id || "");
      selection.coverLetterTemplateId = String(selection.documents.cover_letter_templates?.find((item) => item.is_default)?.id || selection.documents.cover_letter_templates?.[0]?.id || "");
    } catch (error) {
      toast(error.message);
    }
  }
  renderShortlist();
  await refreshShortlistKeywordScores();
}

async function selectGenerationDocument(jobId, kind, value) {
  const selection = generationSelection(jobId);
  if (kind === "resume") selection.resumeId = String(value || "");
  if (kind === "cover") selection.coverLetterTemplateId = String(value || "");
  selection.keywordScore = null;
  selection.keywordScoreError = "";
  renderShortlist();
  await refreshShortlistKeywordScores();
}

async function previewShortlist(id) {
  const target = document.getElementById(`document-preview-${id}`);
  if (!target) return;
  try {
    const preview = await api.get(`/api/shortlist/${id}/preview`);
    target.classList.remove("empty");
    target.innerHTML = `<h4>Generated preview</h4><h5>Résumé</h5><pre>${escapeHtml(preview.resume || "No résumé preview is available.")}</pre><h5>Cover letter</h5><pre>${escapeHtml(preview.cover_letter || "No cover letter preview is available.")}</pre>`;
  } catch (error) {
    target.textContent = error.message;
  }
}

function documentSelectorOptions(items, selectedId, emptyLabel) {
  if (!items.length) return `<option value="">${emptyLabel}</option>`;
  return items.map((item) => `<option value="${escapeAttribute(item.id)}" ${String(item.id) === String(selectedId) ? "selected" : ""}>${escapeHtml(item.name || "Unnamed document")}</option>`).join("");
}

function renderShortlistCard(job) {
  const selection = generationSelection(job.id);
  const regeneration = state.shortlistRegenerations[job.id] || {};
  const regenerating = regeneration.status === "preparing";
  const profileOptions = [`<option value="" ${selection.profileId ? "" : "selected"}>Use active profile</option>`, ...state.candidateProfiles.map((profile) => `<option value="${escapeAttribute(profile.id)}" ${String(profile.id) === String(selection.profileId) ? "selected" : ""}>${escapeHtml(profile.name)}</option>`)].join("");
  const resumeAvailable = Boolean(job.resume_docx_path);
  const coverAvailable = Boolean(job.cover_letter_docx_path);
  const resumeStatus = job.resume_generation_status || "pending";
  const coverStatus = job.cover_letter_generation_status || "pending";
  const resumePrevious = resumeStatus !== "generated" && resumeAvailable ? " · previous résumé available" : "";
  const coverPrevious = coverStatus !== "generated" && coverAvailable ? " · previous cover letter available" : "";
  const resumeError = job.resume_generation_error ? `<p class="risk high">Resume error: ${escapeHtml(job.resume_generation_error)}</p>` : "";
  const coverError = job.cover_letter_generation_error ? `<p class="risk high">Cover letter error: ${escapeHtml(job.cover_letter_generation_error)}</p>` : "";
  const coverWarning = job.cover_letter_generation_warning ? `<p class="warning">Cover letter warning: ${escapeHtml(job.cover_letter_generation_warning)}</p>` : "";
  const backendGeneratedAt = job.generated_at || job.generation_debug?.generated_at || "";
  const generationFeedback = regenerating
    ? `<section class="generation-feedback" aria-live="polite"><strong><span class="spinner" aria-hidden="true"></span> Regenerating...</strong><p>Generating résumé and cover letter. Please wait.</p>${regeneration.startedAt ? `<p class="muted">Started ${escapeHtml(new Date(regeneration.startedAt).toLocaleTimeString())}</p>` : ""}</section>`
    : regeneration.status === "success"
      ? `<section class="generation-feedback success" aria-live="polite"><strong>New document version ready</strong><p>${escapeHtml(regeneration.message || "Résumé and cover letter generated successfully.")}</p>${backendGeneratedAt ? `<p class="muted">Completed ${escapeHtml(new Date(backendGeneratedAt).toLocaleString())}</p>` : ""}</section>`
      : regeneration.status === "error"
        ? `<section class="generation-feedback error" aria-live="assertive"><strong>Regeneration failed</strong><p>${escapeHtml(regeneration.message || "Document generation failed.")}</p><p class="muted">Correct the issue and try again.</p></section>`
        : backendGeneratedAt && resumeStatus === "generated" && coverStatus === "generated"
          ? `<section class="generation-feedback success"><strong>New document version ready</strong><p class="muted">Completed ${escapeHtml(new Date(backendGeneratedAt).toLocaleString())}</p></section>`
          : "";
  const keywordScorePanel = selection.keywordScoreLoading
    ? `<section class="keywords-score-panel"><h3>Keywords Score</h3><p class="muted">Reviewing the selected résumé…</p></section>`
    : selection.keywordScoreError
      ? `<section class="keywords-score-panel"><h3>Keywords Score</h3><p class="risk medium">${escapeHtml(selection.keywordScoreError)}</p></section>`
      : selection.keywordScore
        ? renderKeywordCoverage({ keywords_score: selection.keywordScore, eligibility_concerns: [] })
        : `<section class="keywords-score-panel"><h3>Keywords Score</h3><p class="muted">Select a candidate profile and base résumé to inspect keyword coverage. This does not generate documents.</p></section>`;
  const salaryLabel = displaySalary(job);
  return `
    <section class="discovery-card shortlist-card">
      <div class="discovery-card-main">
        <div>
          <h3>${escapeHtml(job.title || "Untitled role")}</h3>
          <p><strong>${escapeHtml(job.company || "Unknown company")}</strong> · ${escapeHtml(job.location || "Location unavailable")}</p>
          <p class="muted">${escapeHtml(job.source || "")} · ${escapeHtml(salaryLabel)} · Shortlisted ${escapeHtml(job.date_shortlisted || job.date_added || "")}</p>
          <p class="muted">Résumé: ${escapeHtml(resumeStatus)}${resumePrevious}</p>
          ${resumeError}
          <p class="muted">Cover letter: ${escapeHtml(coverStatus)}${coverPrevious}</p>
          ${coverError}${coverWarning}
          ${generationFeedback}
          <div class="document-selection panel nested-panel">
            <h4>Document selection</h4>
            <label>Candidate profile<select onchange="selectGenerationProfile(${job.id}, this.value)">${profileOptions}</select></label>
            <label>Base résumé<select onchange="selectGenerationDocument(${job.id}, 'resume', this.value)">${documentSelectorOptions(selection.documents.resumes || [], selection.resumeId, "Select a profile first")}</select></label>
            <label>Cover letter template<select onchange="selectGenerationDocument(${job.id}, 'cover', this.value)">${documentSelectorOptions(selection.documents.cover_letter_templates || [], selection.coverLetterTemplateId, "Select a profile first")}</select></label>
          </div>
          ${keywordScorePanel}
          <div id="document-preview-${job.id}" class="generated-output empty">Preview is available after generation.</div>
        </div>
      </div>
      <div class="row-actions">
        ${job.url ? `<a class="button small ghost" href="${escapeAttribute(job.url)}" target="_blank" rel="noreferrer">Open job</a>` : ""}
        <a class="button small ghost ${resumeAvailable ? "" : "disabled-link"}" href="/api/shortlist/${job.id}/resume">Download résumé</a>
        <a class="button small ghost ${coverAvailable ? "" : "disabled-link"}" href="/api/shortlist/${job.id}/cover-letter">Download cover letter</a>
        <button class="button small ghost" type="button" onclick="previewShortlist(${job.id})">Preview documents</button>
        <button class="button small ghost" type="button" ${regenerating ? "disabled" : ""} onclick="regenerateShortlistResume(${job.id})">${regenerating ? "Regenerating..." : "Regenerate résumé"}</button>
        <button class="button small ghost" type="button" ${regenerating ? "disabled" : ""} onclick="regenerateShortlistCoverLetter(${job.id})">${regenerating ? "Regenerating..." : "Regenerate cover letter"}</button>
        <button class="button small ghost" type="button" ${regenerating ? "disabled" : ""} onclick="regenerateShortlist(${job.id})">${regenerating ? "Regenerating..." : "Regenerate both"}</button>
        <button class="button small ghost" type="button" onclick="markShortlistApplied(${job.id})">Mark applied</button>
        <button class="button small ghost danger" type="button" onclick="removeShortlist(${job.id})">Remove</button>
      </div>
    </section>
  `;
}

async function regenerateShortlist(id) {
  await runShortlistRegeneration(id, "both", `/api/shortlist/${id}/regenerate`);
}

async function regenerateShortlistResume(id) {
  await runShortlistRegeneration(id, "resume", `/api/shortlist/${id}/regenerate-resume`);
}

async function regenerateShortlistCoverLetter(id) {
  await runShortlistRegeneration(id, "cover_letter", `/api/shortlist/${id}/regenerate-cover-letter`);
}

async function runShortlistRegeneration(id, kind, endpoint) {
  const current = state.shortlistRegenerations[id];
  if (current?.status === "preparing") return;
  state.shortlistRegenerations[id] = { status: "preparing", startedAt: new Date().toISOString(), kind };
  renderShortlist();
  try {
    const result = await api.send(endpoint, "POST", generationPayload(id));
    const payload = result?.generation || result || {};
    const requestedKinds = kind === "both" ? ["resume", "cover_letter"] : [kind];
    const statuses = requestedKinds.map((item) => payload[item] || payload[`${item}_generation_status`] || "failed");
    const generated = statuses.filter((status) => status === "generated").length;
    const generatedAt = result.generated_at || payload.generated_at || result.generation_debug?.generated_at || payload.generation_debug?.generated_at || "";
    if (generated === requestedKinds.length) {
      state.shortlistRegenerations[id] = { status: "success", message: "The new document version was created.", generatedAt, kind };
    } else {
      state.shortlistRegenerations[id] = { status: "error", message: payload.error || result.error || "One or more documents could not be generated.", generatedAt, kind };
    }
    await loadAll();
  } catch (error) {
    state.shortlistRegenerations[id] = { status: "error", message: error.message || "Document generation failed.", kind };
    await loadAll();
  }
}

function showGenerationOutcome(result, requestedKinds) {
  const payload = result?.generation || result || {};
  const statuses = requestedKinds.map((kind) => payload[kind] || payload[`${kind}_generation_status`] || "failed");
  const generated = statuses.filter((status) => status === "generated").length;
  const previous = requestedKinds.some((kind) => Boolean(payload[`${kind === "resume" ? "resume" : "cover_letter"}_docx_path`]));
  if (generated === requestedKinds.length) {
    toast(requestedKinds.length > 1 ? "Résumé and cover letter generated" : `${requestedKinds[0] === "resume" ? "Résumé" : "Cover letter"} generated`);
  } else if (generated > 0) {
    toast(`Partial generation: ${generated}/${requestedKinds.length} document generated${previous ? "; previous successful document remains available" : ""}`);
  } else {
    toast(`Generation failed${previous ? "; previous successful document remains available" : ""}`);
  }
}

async function hideDiscoveryJob(jobKey) {
  const job = state.discoveryResults.find((item) => discoveryJobKey(item) === String(jobKey));
  if (!job || !job.id) { toast("This result has no durable discovery identity; run the search again."); return; }
  try {
    await api.send(`/api/discovery/inbox/${job.id}/ignore`, "POST", discoveryApplicantActionPayload());
    job.hidden = true;
    toast(`${job.company || "Job"} skipped`);
    renderDiscoveryResults({ jobs: state.discoveryResults, total: state.discoveryResults.filter((item) => !item.hidden).length, source_counts: countDiscoverySources(state.discoveryResults), errors: {} });
    await loadDiscoveryInbox();
  } catch (error) { toast(error.message); }
}

function countDiscoverySources(jobs) {
  return jobs.reduce((counts, job) => {
    const key = String(job.source || "jobspy").toLowerCase().replaceAll(" ", "_");
    counts[key] = (counts[key] || 0) + 1;
    return counts;
  }, {});
}

async function importCsv(event) {
  event.preventDefault();
  const file = document.getElementById("csv-file").files[0];
  if (!file) return toast("Choose a CSV file first");
  const data = new FormData();
  data.append("file", file);
  try {
    const result = await api.upload("/api/jobs/import-csv", data);
    toast(`Imported ${result.imported} jobs`);
    await loadAll();
  } catch (error) {
    toast(error.message);
  }
}

function resetForm() {
  setValue("job-id", "");
  jobFields.forEach((id) => setValue(id, ""));
  setValue("fit-score", 0);
  setValue("status", "Saved");
  setValue("role-type", "other");
  document.getElementById("score-notes").textContent = "Save or generate to calculate detailed scoring.";
}

async function copyOutput() {
  if (!state.generatedText) return toast("Nothing to copy yet");
  await navigator.clipboard.writeText(state.generatedText);
  toast("Copied");
}

async function copyElement(id) {
  await navigator.clipboard.writeText(value(id));
  toast("Copied");
}

function value(id) {
  const element = document.getElementById(id);
  if (!element) return "";
  if (element.type === "checkbox") return element.checked;
  if (element.multiple) return Array.from(element.selectedOptions).map((option) => option.value);
  return element.value.trim();
}

function setValue(id, nextValue) {
  const element = document.getElementById(id);
  if (!element) return;
  if (element.type === "checkbox") {
    element.checked = nextValue === true || String(nextValue).toLowerCase() === "true";
    return;
  }
  if (element.multiple) {
    const values = Array.isArray(nextValue) ? nextValue : String(nextValue || "").split(",");
    Array.from(element.options).forEach((option) => {
      option.selected = values.includes(option.value);
    });
    return;
  }
  element.value = nextValue || "";
}

function checked(id) {
  const element = document.getElementById(id);
  return Boolean(element && element.checked);
}

function setChecked(id, nextValue) {
  const element = document.getElementById(id);
  if (!element) return;
  element.checked = Boolean(nextValue);
}

function setText(id, nextValue) {
  document.getElementById(id).textContent = nextValue ?? "";
}

function toSnake(value) {
  return value.replaceAll("-", "_");
}

function toKebab(value) {
  return value.replaceAll("_", "-");
}

function escapeHtml(value) {
  return String(value || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function escapeAttribute(value) {
  return escapeHtml(value).replaceAll("`", "&#096;");
}

function toast(message) {
  const existing = document.querySelector(".toast");
  if (existing) existing.remove();
  const item = document.createElement("div");
  item.className = "toast";
  item.textContent = message;
  document.body.appendChild(item);
  setTimeout(() => item.remove(), 2600);
}
