import { trackedFetch, trackedJsonRequest } from "./tdash-activity.js";

const PILLAR_LABELS = Object.freeze({
  availability: "Availability",
  connectivity: "Connectivity",
  delivery: "Delivery",
  resilience: "Resilience",
  externalRouting: "External routing",
});

const PILLAR_TOOLTIPS = Object.freeze({
  availability: "Observed device presence and expected-device coverage.",
  connectivity: "Attachment and relationship evidence showing how devices connect to the mesh.",
  delivery: "Packet delivery and error-counter evidence from observed devices and relationships.",
  resilience: "Router, Border Router, and alternate-path evidence for avoiding single points of failure.",
  externalRouting: "Evidence that the Thread mesh has usable external or Border Router connectivity.",
});

const HEALTH_PRESENTATION_POLICY = Object.freeze({
  visiblePillars: Object.freeze(["availability", "connectivity", "delivery", "resilience"]),
  suppressedRuleIds: new Set(["network.external-routing"]),
});

const COVERAGE_STATUS_TOOLTIPS = Object.freeze({
  sufficient: "Sufficient: the assessment has the evidence required for this pillar.",
  limited: "Limited: some useful evidence is available, but coverage is incomplete.",
  missing: "Missing: the assessment does not have the evidence required for this pillar.",
});

const COVERAGE_STATUS_GLYPHS = Object.freeze({
  sufficient: "\u2713",
  limited: "!",
  missing: "\u00d7",
});

const FINDING_SECTIONS = Object.freeze([
  { id: "needs-work", title: "Needs Work", statuses: new Set(["poor"]) },
  { id: "needs-attention", title: "Needs Attention", statuses: new Set(["moderate", "unknown"]) },
  { id: "going-well", title: "Going Well", statuses: new Set(["strong"]) },
]);

const HEALTH_STATUS_ORDER = Object.freeze({ poor: 0, moderate: 1, unknown: 2, strong: 3 });
const HEALTH_MATERIALITY_ORDER = Object.freeze({ network: 0, relationship: 1, device: 2, informational: 3 });
const HEALTH_CONFIDENCE_ORDER = Object.freeze({ high: 0, medium: 1, low: 2 });
const RELATIONSHIP_TYPE_LABELS = Object.freeze({
  "parent-child": "Parent/child",
  "router-neighbor": "Router/neighbor",
  "router-route": "Router/route",
  "reed-route": "REED/route",
});

function comparisonEvidence(item) {
  const count = `${item.sampleCount} ${item.sampleCount === 1 ? "sample" : "samples"}`;
  if (item.itemKind === "relationship-change") {
    const category = typeof item.relationshipType === "string"
      && Object.hasOwn(RELATIONSHIP_TYPE_LABELS, item.relationshipType)
      ? RELATIONSHIP_TYPE_LABELS[item.relationshipType]
      : "Unknown relationship type";
    return `Relationship change · ${category} · ${count}`;
  }
  return `${item.metric || item.itemKind} · ${count}`;
}

function appendText(parent, tagName, text, className = "") {
  const element = document.createElement(tagName);
  element.textContent = text;
  if (className) element.className = className;
  parent.appendChild(element);
  return element;
}

function appendReadableValue(parent, text, className = "") {
  if (text.length <= 120) {
    appendText(parent, "span", text, className);
    return;
  }
  const preview = `${text.slice(0, 117)}…`;
  const disclosure = appendText(parent, "details", "", "health-value-disclosure");
  const summary = appendText(disclosure, "summary", `${preview} (show full value)`, className);
  summary.setAttribute("aria-label", `Show full value: ${preview}`);
  appendText(disclosure, "pre", text, "health-full-value");
}

async function healthRequest(path, signal) {
  const { response, payload } = await trackedJsonRequest(path, { headers: { Accept: "application/json" }, signal });
  if (!response.ok) {
    const error = new Error(response.status === 404
      ? "No processed health assessment is available for this dataset."
      : `Health service unavailable (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

export function fetchHealthAssessment(datasetId, signal, options = {}) {
  const query = new URLSearchParams({ dataset: datasetId });
  if (options.networkId) query.set("network", options.networkId);
  if (options.assessmentId) query.set("assessment", options.assessmentId);
  return healthRequest(`api/health/summary?${query}`, signal);
}

export async function startHealthProcessing(datasetId, signal) {
  const { response, payload } = await trackedJsonRequest("api/health/process-dataset", {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify({ dataset: datasetId }),
    signal,
  });
  if (!response.ok) {
    const error = new Error(`Health processing unavailable (HTTP ${response.status}).`);
    error.status = response.status;
    throw error;
  }
  if (typeof payload?.job_id !== "string" || !payload.job_id
      || !["running", "cancelling", "done", "error", "cancelled"].includes(payload.status)) {
    throw new Error("Health processing protocol error: invalid job response.");
  }
  return payload;
}

export async function fetchHealthJob(jobId, signal) {
  const { response, payload } = await trackedJsonRequest(`api/job/${encodeURIComponent(jobId)}`, {
    headers: { Accept: "application/json" }, signal,
  }, "silent");
  if (!response.ok) throw new Error(`Health task unavailable (${response.status}).`);
  if ((payload?.job_id !== undefined && payload.job_id !== jobId)
      || !["running", "cancelling", "done", "error", "cancelled"].includes(payload.status)) {
    throw new Error("Health task protocol error: invalid job response.");
  }
  return payload;
}

export async function cancelHealthJob(jobId, signal) {
  const { response, payload } = await trackedJsonRequest(`api/job/${encodeURIComponent(jobId)}`, {
    method: "DELETE", headers: { Accept: "application/json" }, signal,
  });
  if (!response.ok && response.status !== 409) {
    throw new Error(`Health task cancellation unavailable (${response.status}).`);
  }
  return payload;
}

export function fetchHealthDevice(assessmentId, deviceId, signal) {
  const query = new URLSearchParams({ assessment: assessmentId });
  return healthRequest(`api/health/devices/${encodeURIComponent(deviceId)}?${query}`, signal);
}

export function fetchHealthRoster(networkId, assessmentId, view, signal) {
  const query = new URLSearchParams({ network: networkId, assessment: assessmentId,
    limit: String(view.limit ?? 100), offset: String(view.offset), q: view.search, presence: view.presence,
    rosterState: view.rosterState, sort: view.sort.column, direction: view.sort.direction });
  return healthRequest(`api/health/roster?${query}`, signal);
}

export function fetchHealthRosterDevice(networkId, deviceId, signal, assessmentId = null) {
  const query = new URLSearchParams({ network: networkId });
  if (assessmentId) query.set("assessment", assessmentId);
  return healthRequest(`api/health/roster/${encodeURIComponent(deviceId)}?${query}`, signal);
}

export function patchHealthRosterDevice(networkId, deviceId, payload, signal) {
  const query = new URLSearchParams({ network: networkId });
  return trackedFetch(
    `api/health/roster/${encodeURIComponent(deviceId)}?${query}`,
    {
      method: "PATCH",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
  ).then(async (response) => {
    if (!response.ok) {
      const responseText = await response.text();
      let details = responseText.trim();
      try {
        const body = JSON.parse(responseText);
        details = typeof body?.reason === "string" ? body.reason
          : typeof body?.error === "string" ? body.error : details;
      } catch {
        details = details.split(/\r?\n\r?\n/).at(-1)?.trim() || details;
      }
      details = details.replace(/^\d{3}:\s*/, "");
      if (details.startsWith("Conflict\n\n")) details = details.slice("Conflict\n\n".length);
      const code = details.match(/^(stale-revision|reassessment-baseline-unavailable):/)?.[1];
      const error = new Error(details || `Roster action rejected (${response.status}).`);
      error.status = response.status;
      error.code = code;
      throw error;
    }
    return response.json();
  });
}

export function createHealthMutationRequestId(cryptoApi = globalThis.crypto) {
  if (typeof cryptoApi?.randomUUID === "function") return cryptoApi.randomUUID();
  const bytes = new Uint8Array(16);
  if (typeof cryptoApi?.getRandomValues === "function") {
    cryptoApi.getRandomValues(bytes);
  } else {
    for (let index = 0; index < bytes.length; index += 1) {
      bytes[index] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function fetchHealthComparisons(networkId, datasetId, offset = 0, signal) {
  const query = new URLSearchParams({ network: networkId, dataset: datasetId, limit: "25", offset: String(offset) });
  return healthRequest(`api/health/comparisons?${query}`, signal);
}

export function fetchHealthComparison(comparisonId, offset = 0, signal, filters = {}) {
  const query = new URLSearchParams({
    limit: String(filters.limit ?? 100),
    offset: String(offset),
    scope: filters.scope || "all",
    result: filters.result || "changed",
    q: filters.q || "",
    sort: filters.sort || "subject",
    direction: filters.direction || "ascending",
  });
  return healthRequest(`api/health/comparisons/${encodeURIComponent(comparisonId)}?${query}`, signal);
}

export function fetchHealthComparisonEndpoints(
  networkId, datasetId, side, offset = 0, signal, options = {},
) {
  const query = new URLSearchParams({
    network: networkId,
    dataset: datasetId,
    side,
    limit: "25",
    offset: String(offset),
  });
  if (options.afterAssessmentId) query.set("after", options.afterAssessmentId);
  if (options.selectedAssessmentId) query.set("selected", options.selectedAssessmentId);
  return healthRequest(`api/health/comparison-endpoints?${query}`, signal);
}

export function fetchHealthComparisonPair(query, offset = 0, signal) {
  const parameters = new URLSearchParams({
    network: query.networkId,
    dataset: query.datasetId,
    before: query.beforeAssessmentId,
    after: query.afterAssessmentId,
    limit: String(query.limit ?? 100),
    offset: String(offset),
    scope: query.scope || "all",
    result: query.result || "changed",
    q: query.q || "",
    sort: query.sort || "subject",
    direction: query.direction || "ascending",
  });
  return healthRequest(`api/health/comparison?${parameters}`, signal);
}

export function isHealthComparisonEndpointPageForQuery(page, query) {
  const validEndpoint = (endpoint) => !endpoint || (
    endpoint.networkId === query.networkId && endpoint.datasetId === query.datasetId
    && typeof endpoint.assessmentId === "string" && endpoint.assessmentId.length > 0
    && typeof endpoint.observedAt === "string" && Number.isFinite(Date.parse(endpoint.observedAt))
    && typeof endpoint.assessedAt === "string" && Number.isFinite(Date.parse(endpoint.assessedAt))
    && ["complete", "partial", "degraded"].includes(endpoint.completeness)
  );
  const validNavigation = !Object.hasOwn(page || {}, "navigation") || (
    query.side === "after"
    && page.navigation !== null
    && typeof page.navigation === "object"
    && (page.navigation.selectedAssessmentId === null
      || typeof page.navigation.selectedAssessmentId === "string")
    && validEndpoint(page.navigation.older)
    && validEndpoint(page.navigation.newer)
    && page.navigation.selectedAssessmentId
      === (query.selectedAssessmentId || page.defaultAfter?.assessmentId || null)
  );
  const validSelectedRevision = !Object.hasOwn(page || {}, "selectedAfterIsPreferred")
    || page.selectedAfterIsPreferred === null
    || typeof page.selectedAfterIsPreferred === "boolean";
  return page?.schemaVersion === 1 && page.networkId === query.networkId
    && page.datasetId === query.datasetId && page.side === query.side
    && (page.afterAssessmentId || null) === (query.afterAssessmentId || null)
    && page.comparisonVersion === query.comparisonVersion
    && page.comparisonPolicyDigest === query.comparisonPolicyDigest
    && Number.isInteger(page.total) && page.total >= 0
    && page.limit === 25 && page.offset === query.offset
    && Array.isArray(page.items) && page.items.length <= page.limit
    && (page.items.length === 0 || page.offset + page.items.length <= page.total)
    && page.items.every((endpoint) => Boolean(endpoint) && validEndpoint(endpoint))
    && validEndpoint(page.selected)
    && validEndpoint(page.defaultAfter)
    && validEndpoint(page.defaultBefore)
    && validEndpoint(page.predecessor)
    && validNavigation
    && validSelectedRevision
    && Array.isArray(page.shortcuts)
    && page.shortcuts.every((shortcut) => (
      ["1d", "3d", "1w", "1m"].includes(shortcut?.interval)
      && Number.isInteger(shortcut.durationSeconds) && shortcut.durationSeconds > 0
      && validEndpoint(shortcut.candidate)
    ))
    && (!page.selected || page.selected.assessmentId === query.selectedAssessmentId);
}

export function findHealthComparisonEndpointMetadata(
  assessmentId, pages, comparison, pinnedBefore = null,
) {
  if (!assessmentId) return null;
  if (pinnedBefore?.assessmentId === assessmentId) return pinnedBefore;
  for (const side of ["before", "after"]) {
    const page = pages?.[side];
    const match = page?.items.find((item) => item.assessmentId === assessmentId);
    if (match) return match;
    if (page?.selected?.assessmentId === assessmentId) return page.selected;
    for (const key of ["defaultAfter", "defaultBefore", "predecessor"]) {
      if (page?.[key]?.assessmentId === assessmentId) return page[key];
    }
  }
  if (comparison?.beforeAssessmentId === assessmentId) {
    return { assessmentId, observedAt: comparison.beforeObservedAt };
  }
  if (comparison?.afterAssessmentId === assessmentId) {
    return { assessmentId, observedAt: comparison.afterObservedAt };
  }
  return null;
}

export function isHealthComparisonPairForQuery(comparison, query) {
  return comparison?.schemaVersion === 1
    && comparison.networkId === query.networkId
    && comparison.datasetId === query.datasetId
    && comparison.beforeAssessmentId === query.beforeAssessmentId
    && comparison.afterAssessmentId === query.afterAssessmentId
    && comparison.comparisonPolicyDigest === query.comparisonPolicyDigest
    && comparison.comparisonVersion === query.comparisonVersion
    && comparison.search === (query.q || "").trim()
    && comparison.sort === (query.sort || "subject")
    && comparison.direction === (query.direction || "ascending")
    && ["stored", "derived"].includes(comparison.origin)
    && (comparison.origin !== "derived" || comparison.createdAt === null)
    && Number.isInteger(comparison.itemCount) && comparison.itemCount >= 0
    && Number.isInteger(comparison.filteredItemCount)
    && comparison.filteredItemCount >= 0
    && comparison.filteredItemCount <= comparison.itemCount
    && Number.isInteger(comparison.limit)
    && comparison.limit === (query.limit ?? comparison.limit)
    && Number.isInteger(comparison.offset) && comparison.offset === query.offset
    && Array.isArray(comparison.items) && comparison.items.length <= comparison.limit
    && (comparison.items.length === 0
      ? comparison.offset > 0 || comparison.filteredItemCount === 0
      : comparison.offset + comparison.items.length <= comparison.filteredItemCount)
    && comparison.items.every((item) => (
      typeof item.itemId === "string" && typeof item.scope === "string"
      && typeof item.subjectId === "string"
    ));
}

export function isHealthComparisonDetailForQuery(comparison, query) {
  return comparison?.schemaVersion === 1
    && comparison.comparisonId === query.comparisonId
    && comparison.networkId === query.networkId
    && comparison.datasetId === query.datasetId
    && comparison.search === (query.q || "").trim()
    && comparison.sort === (query.sort || "subject")
    && comparison.direction === (query.direction || "ascending")
    && Number.isInteger(comparison.itemCount) && comparison.itemCount >= 0
    && Number.isInteger(comparison.filteredItemCount)
    && comparison.filteredItemCount >= 0
    && comparison.filteredItemCount <= comparison.itemCount
    && Number.isInteger(comparison.limit)
    && comparison.limit === (query.limit ?? comparison.limit)
    && Number.isInteger(comparison.offset) && comparison.offset === query.offset
    && comparison.offset >= 0
    && Array.isArray(comparison.items)
    && comparison.items.length <= comparison.limit
    && comparison.items.length <= comparison.itemCount
    && (comparison.items.length === 0
      ? comparison.offset > 0 || comparison.filteredItemCount === 0
      : comparison.offset + comparison.items.length <= comparison.filteredItemCount
        && comparison.offset + comparison.items.length <= comparison.itemCount);
}

export function isComparisonPageForAssessment(page, assessment, offset) {
  return page?.schemaVersion === 1 && Array.isArray(page.items)
    && Number.isInteger(page.total) && page.total >= 0
    && Number.isInteger(page.limit) && page.limit > 0
    && Number.isInteger(page.offset) && page.offset >= 0
    && page.offset === offset && page.items.length <= page.limit
    && page.offset + page.items.length <= page.total
    && page.items.every((item) => item?.networkId === assessment.networkId
      && item.datasetId === assessment.datasetId && typeof item.comparisonId === "string"
      && item.comparisonId.length > 0);
}

export function isHealthRosterPageForQuery(page, assessmentId, offset, limit) {
  return page?.schemaVersion === 2 && page.assessmentId === assessmentId
    && Array.isArray(page.devices)
    && Number.isInteger(page.total) && page.total >= 0
    && Number.isInteger(page.filteredTotal) && page.filteredTotal >= 0
    && Number.isInteger(page.limit) && page.limit === limit
    && Number.isInteger(page.offset) && page.offset === offset
    && page.devices.length <= limit
    && offset + page.devices.length <= page.filteredTotal;
}

const COMPARISON_HEADER_FIELDS = [
  "comparisonVersion",
  "beforeAssessmentId",
  "afterAssessmentId",
  "beforeObservationId",
  "afterObservationId",
  "baselineState",
  "comparable",
  "itemCount",
];

function comparisonHeaderMatches(left, right) {
  if (!left || !right) return left === right;
  return COMPARISON_HEADER_FIELDS.every((field) => left[field] === right[field]);
}

function comparisonHeaderSnapshot(header) {
  if (!header) return null;
  return Object.fromEntries(COMPARISON_HEADER_FIELDS.map((field) => [field, header[field]]));
}

function sameComparisonQuery(left, right) {
  return Boolean(left && right && left.networkId === right.networkId &&
    left.datasetId === right.datasetId && left.comparisonId === right.comparisonId &&
    left.scope === right.scope && left.result === right.result &&
    left.q === right.q && left.sort === right.sort &&
    left.direction === right.direction && left.limit === right.limit
    && left.offset === right.offset);
}

export function createHealthComparisonDetailController({
  state,
  getAssessment,
  getSelection,
  getSummary,
  getOffset,
  setOffset,
  updateSelection,
  fetchDetail = fetchHealthComparison,
  onChange = () => {},
}) {
  function makeQuery(assessment, selection, offset) {
    return {
      networkId: assessment.networkId,
      datasetId: assessment.datasetId,
      comparisonId: selection.comparisonId,
      scope: selection.scope,
      result: selection.result,
      q: selection.q || "",
      sort: selection.sort || "subject",
      direction: selection.direction || "ascending",
      limit: selection.limit || 100,
      offset,
    };
  }

  function isCurrent(query, version) {
    const assessment = getAssessment();
    const selection = getSelection();
    return version === state.comparisonDetailRequestVersion &&
      assessment?.networkId === query.networkId &&
      assessment?.datasetId === query.datasetId &&
      selection.comparisonId === query.comparisonId &&
      selection.scope === query.scope &&
      selection.result === query.result &&
      (selection.q || "") === query.q &&
      (selection.sort || "subject") === query.sort &&
      (selection.direction || "ascending") === query.direction &&
      (selection.limit || 100) === query.limit;
  }

  async function select(comparisonId, offset = 0, headerRetries = 0) {
    const version = ++state.comparisonDetailRequestVersion;
    state.comparisonDetailError = "";
    if (!comparisonId) {
      state.comparison = null;
      state.comparisonQueryIdentity = null;
      state.comparisonDetailRequestIdentity = null;
      state.comparisonDetailRequestHeader = null;
      state.comparisonDetailLoading = false;
      setOffset(0);
      onChange();
      return;
    }
    const assessment = getAssessment();
    if (!assessment) return;
    const selection = getSelection();
    const query = makeQuery(assessment, { ...selection, comparisonId }, offset);
    const summary = getSummary(comparisonId);
    if (sameComparisonQuery(state.comparisonQueryIdentity, query) &&
        state.comparison?.comparisonId === comparisonId &&
        (!summary || comparisonHeaderMatches(summary, state.comparison))) {
      state.comparisonDetailLoading = false;
      onChange();
      return;
    }

    state.comparison = null;
    state.comparisonQueryIdentity = null;
    state.comparisonDetailRequestIdentity = query;
    state.comparisonDetailRequestHeader = comparisonHeaderSnapshot(summary);
    state.comparisonDetailLoading = true;
    onChange();
    try {
      const comparison = await fetchDetail(comparisonId, offset, undefined, {
        scope: query.scope,
        result: query.result,
        q: query.q,
        sort: query.sort,
        direction: query.direction,
        limit: query.limit,
      });
      if (!isCurrent(query, version)) return;
      if (!isHealthComparisonDetailForQuery(comparison, query)) {
        throw new Error("Invalid stored comparison response.");
      }
      const currentSummary = getSummary(comparisonId);
      if (currentSummary && !comparisonHeaderMatches(currentSummary, comparison)) {
        if (headerRetries < 1) {
          await select(comparisonId, offset, headerRetries + 1);
          return;
        }
        throw new Error("Comparison changed while it was being read. Retry the request.");
      }
      if (offset > 0 && comparison.items.length === 0) {
        setOffset(0);
        await select(comparisonId, 0, headerRetries);
        return;
      }
      state.comparison = comparison;
      state.comparisonQueryIdentity = query;
    } catch (error) {
      if (!isCurrent(query, version)) return;
      state.comparisonDetailError = error.message;
    } finally {
      if (isCurrent(query, version)) {
        state.comparisonDetailLoading = false;
        state.comparisonDetailRequestIdentity = null;
        state.comparisonDetailRequestHeader = null;
        onChange();
      }
    }
  }

  function retrySelected() {
    const selection = getSelection();
    if (!selection.comparisonId) return;
    return select(selection.comparisonId, getOffset());
  }

  function reconcileSummary() {
    const selection = getSelection();
    if (!selection.comparisonId) return;
    const summary = getSummary(selection.comparisonId);
    if (!summary) return;
    const activeRequest = state.comparisonDetailRequestIdentity;
    const activeRequestStale = state.comparisonDetailLoading &&
      activeRequest?.comparisonId === selection.comparisonId &&
      !comparisonHeaderMatches(state.comparisonDetailRequestHeader, summary);
    const cachedDetailStale = state.comparison?.comparisonId === selection.comparisonId &&
      !comparisonHeaderMatches(summary, state.comparison);
    if (activeRequestStale || cachedDetailStale) {
      return select(selection.comparisonId, getOffset());
    }
  }

  function invalidate() {
    state.comparisonDetailRequestVersion += 1;
    state.comparison = null;
    state.comparisonQueryIdentity = null;
    state.comparisonDetailRequestIdentity = null;
    state.comparisonDetailRequestHeader = null;
    state.comparisonDetailLoading = false;
    state.comparisonDetailError = "";
  }

  function cancelPending() {
    state.comparisonDetailRequestVersion += 1;
    state.comparisonDetailRequestIdentity = null;
    state.comparisonDetailRequestHeader = null;
    state.comparisonDetailLoading = false;
  }

  function changeFilter(filter, value) {
    const selection = getSelection();
    if (selection[filter] === value) return;
    updateSelection(filter, value);
    setOffset(0);
    if (selection.comparisonId) {
      return select(selection.comparisonId, 0);
    }
    onChange();
  }

  return { select, retrySelected, reconcileSummary, invalidate, cancelPending, changeFilter };
}

function formatComparisonTime(timestamp, now) {
  if (typeof timestamp !== "string" || !timestamp.trim()) return "unknown";
  const observedAt = Date.parse(timestamp);
  if (!Number.isFinite(observedAt)) return "unknown";
  const totalMinutes = Math.max(0, Math.floor((now - observedAt) / 60_000));
  const days = Math.floor(totalMinutes / 1_440);
  const hours = Math.floor((totalMinutes % 1_440) / 60);
  const minutes = totalMinutes % 60;
  return [days > 0 && `${days}d`, hours > 0 && `${hours}h`, `${minutes}m`].filter(Boolean).join(" ");
}

function formatUtcComparisonTimestamp(timestamp) {
  if (typeof timestamp !== "string" || !timestamp.trim()) return "unknown";
  const observedAt = Date.parse(timestamp);
  if (!Number.isFinite(observedAt)) return "unknown";
  return new Date(observedAt).toISOString().slice(0, 19).replace("T", " ");
}

function formatHealthHistoryTimestamp(timestamp) {
  if (typeof timestamp !== "string" || !timestamp.trim()) return "Unknown";
  const instant = Date.parse(timestamp);
  if (!Number.isFinite(instant)) return "Unknown";
  return `${new Date(instant).toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

export function renderHealthAssessmentHistory(container, state, actions = {}) {
  if (!container) return;
  const active = document.activeElement;
  const focusKey = container.contains(active)
    ? active?.dataset?.healthHistoryFocus
    : (!active || active === document.body ? container.dataset.healthHistoryPendingFocus : null);
  if (active && active !== document.body && !container.contains(active)) {
    delete container.dataset.healthHistoryPendingFocus;
  }
  container.replaceChildren();
  const toolbar = appendText(container, "div", "", "health-assessment-toolbar");
  const toolbarLabel = appendText(toolbar, "strong", "Time", "health-assessment-label");
  toolbarLabel.title = "Choose a retained health assessment by observation time (UTC), "
    + "not the time the assessment was processed. Applies to Findings, Device Roster, and health coloring.";

  const appendButton = (label, focus, action, disabled = false, ariaLabel = label) => {
    const button = appendText(toolbar, "button", label);
    button.type = "button";
    button.dataset.healthHistoryFocus = focus;
    button.setAttribute("aria-label", ariaLabel);
    button.title = ariaLabel;
    button.disabled = disabled;
    button.addEventListener("click", action);
    return button;
  };
  const followButton = appendButton(
    "»", "latest", () => actions.followLatest?.(), false,
    "Follow latest assessment",
  );
  followButton.setAttribute("aria-pressed", String(state.mode === "latest"));
  const navigation = state.navigation;
  const navigationMatches = Boolean(
    navigation && state.assessment
    && navigation.selectedAssessmentId === state.assessment.assessmentId,
  );
  const oldestButton = appendButton(
    "«", "oldest", () => actions.selectOldest?.(),
    state.loading || state.pageLoading || !navigationMatches || !navigation.older,
    "Show oldest retained run",
  );
  const olderButton = appendButton(
    "‹", "older", () => actions.selectAssessment?.(navigation?.older?.assessmentId),
    state.loading || state.pageLoading || !navigationMatches || !navigation.older,
    "Show older retained run",
  );
  const newerButton = appendButton(
    "›", "newer", () => actions.selectAssessment?.(navigation?.newer?.assessmentId),
    state.loading || state.pageLoading || !navigationMatches || !navigation.newer,
    "Show newer retained run",
  );
  if (navigationMatches) {
    const boundaryReasons = [];
    if (!navigation.older) {
      boundaryReasons.push("No older retained runs are available.");
      olderButton.title = "No older retained runs are available.";
      olderButton.setAttribute("aria-describedby", "health-assessment-boundary-note");
      oldestButton.title = "Already showing the oldest retained run.";
      oldestButton.setAttribute("aria-describedby", "health-assessment-boundary-note");
    }
    if (!navigation.newer) {
      boundaryReasons.push("No newer retained runs are available.");
      newerButton.title = "No newer retained runs are available.";
      newerButton.setAttribute("aria-describedby", "health-assessment-boundary-note");
    }
    if (boundaryReasons.length) {
      const boundary = appendText(
        container,
        "p",
        boundaryReasons.join(" "),
        "health-assessment-history-note visually-hidden",
      );
      boundary.id = "health-assessment-boundary-note";
    }
  }

  const chooserBody = document.createElement("div");
  chooserBody.className = "health-assessment-chooser-body";
  chooserBody.id = "health-assessment-chooser-body";
  chooserBody.hidden = state.chooserOpen !== true;
  const chooserButton = appendButton(
    state.assessment ? formatHealthHistoryTimestamp(state.assessment.observedAt) : "Choose assessment",
    "chooser",
    () => {
      chooserBody.hidden = !chooserBody.hidden;
      chooserButton.setAttribute("aria-expanded", String(!chooserBody.hidden));
      actions.chooserToggle?.(!chooserBody.hidden);
    },
    false,
    "Choose retained assessment",
  );
  chooserButton.className = "health-assessment-chooser";
  chooserButton.title = toolbarLabel.title;
  chooserButton.setAttribute("aria-description", toolbarLabel.title);
  chooserButton.setAttribute("aria-expanded", String(!chooserBody.hidden));
  chooserButton.setAttribute("aria-controls", chooserBody.id);
  toolbar.replaceChildren(
    toolbarLabel, oldestButton, olderButton, chooserButton, newerButton, followButton,
  );
  container.appendChild(chooserBody);
  const page = state.page;
  const pickerLabel = appendText(chooserBody, "label", "Retained assessment");
  const picker = document.createElement("select");
  picker.dataset.healthHistoryFocus = "run";
  picker.setAttribute("aria-label", "Choose retained assessment");
  picker.disabled = state.pageLoading || !page || page.total === 0;
  const selectedId = state.mode === "pinned"
    ? state.pinnedAssessmentId
    : state.assessment?.assessmentId;
  const items = page?.items || [];
  const appendOption = (endpoint, selectedRevision = false) => {
    const option = document.createElement("option");
    option.value = endpoint.assessmentId;
    const completeness = {
      complete: "Complete",
      partial: "Partial",
      degraded: "Degraded",
    }[endpoint.completeness];
    option.textContent = `${formatHealthHistoryTimestamp(endpoint.observedAt)} · `
      + `${completeness}`
      + ` · ${endpoint.assessmentId.slice(-12)}`
      + `${selectedRevision ? " · Selected revision" : ""}`;
    option.title = `Observed ${endpoint.observedAt}; assessed ${endpoint.assessedAt}; `
      + `assessment ${endpoint.assessmentId}`;
    picker.appendChild(option);
  };
  items.forEach((endpoint) => appendOption(
    endpoint,
    endpoint.assessmentId === selectedId && page?.selectedAfterIsPreferred === false,
  ));
  const selectedProjection = page?.selected && page.selected.assessmentId === selectedId
    ? page.selected
    : null;
  if (selectedProjection && !items.some(({ assessmentId }) => assessmentId === selectedId)) {
    appendOption(selectedProjection, page?.selectedAfterIsPreferred === false);
  }
  picker.value = selectedId || "";
  picker.addEventListener("change", () => actions.selectAssessment?.(picker.value));
  pickerLabel.appendChild(picker);

  const rangeStart = page && page.items.length ? page.offset + 1 : 0;
  const rangeEnd = page && page.items.length ? page.offset + page.items.length : 0;
  const pager = appendText(chooserBody, "div", "", "health-assessment-pager");
  pager.hidden = !page || page.total <= page.limit;
  appendText(
    pager,
    "p",
    page ? `Runs ${rangeStart}-${rangeEnd} of ${page.total}` : "",
    "health-assessment-run-range",
  );
  const olderPage = appendText(pager, "button", "Older runs");
  olderPage.type = "button";
  olderPage.title = "Show older retained runs page";
  olderPage.dataset.healthHistoryFocus = "older-page";
  olderPage.disabled = state.pageLoading || !page || page.offset + page.limit >= page.total;
  olderPage.addEventListener("click", () => actions.page?.(page.offset + page.limit));
  const newerPage = appendText(pager, "button", "Newer runs");
  newerPage.type = "button";
  newerPage.title = "Show newer retained runs page";
  newerPage.dataset.healthHistoryFocus = "newer-page";
  newerPage.disabled = state.pageLoading || !page || page.offset <= 0;
  newerPage.addEventListener("click", () => actions.page?.(Math.max(0, page.offset - page.limit)));

  const context = appendText(container, "div", "", "health-assessment-context");
  const currentMode = state.mode === "pinned" ? "Pinned assessment" : "Following latest";
  appendText(
    context,
    "p",
    `${currentMode} · Findings / Roster / health coloring`,
    "health-assessment-current",
  );
  if (state.assessment) {
    const exactDetails = appendText(
      context,
      "details",
      "",
      "health-assessment-exact-details",
    );
    exactDetails.open = container.dataset.healthHistoryDetailsOpen === "true";
    exactDetails.addEventListener("toggle", () => {
      container.dataset.healthHistoryDetailsOpen = String(exactDetails.open);
    });
    const detailsSummary = appendText(exactDetails, "summary", "Details");
    detailsSummary.dataset.healthHistoryFocus = "details";
    appendText(
      exactDetails,
      "p",
      `Observed ${state.assessment.observedAt}; assessed ${state.assessment.assessedAt}; assessment ID ${state.assessment.assessmentId}`,
    );
    appendText(
      exactDetails, "p",
      "Findings, roster presence, and health coloring share this assessment; Comparison endpoints are independent.",
      "health-assessment-scope",
    );
    if (state.mode === "pinned") {
      appendText(
        exactDetails, "p",
        "Roster fields/designations are current or last-known. Health coloring overlays the currently loaded topology/table, not a historical layout. Devices unmatched to current data remain uncolored.",
      );
    }
  }
  if (state.assessment && state.mode === "pinned") {
    appendText(
      container,
      "p",
      "Historical presence; current roster facts and layout.",
      "health-assessment-caveat",
    );
  }
  if (state.targetError) {
    appendText(container, "p", state.targetError, "health-assessment-error");
    const retryTarget = appendText(
      container,
      "button",
      state.mode === "pinned" ? "Retry selected assessment" : "Retry latest assessment",
    );
    retryTarget.type = "button";
    retryTarget.dataset.healthHistoryFocus = "retry-target";
    retryTarget.addEventListener("click", () => actions.retryTarget?.());
  }
  if (state.error) {
    appendText(container, "p", state.error, "health-assessment-error");
    const retry = appendText(container, "button", "Retry run list");
    retry.type = "button";
    retry.dataset.healthHistoryFocus = "retry";
    retry.addEventListener("click", () => actions.retry?.());
  } else if (state.unsupported) {
    appendText(
      container,
      "p",
      "Retained assessment history is not supported by this server. Latest findings remain available.",
      "health-assessment-history-note",
    );
  } else if (!state.loading && state.assessment && page?.total === 0) {
    appendText(container, "p", "No retained assessment runs are available.", "health-assessment-history-note");
  } else if (!state.loading && page && page.items.length === 0 && page.total > 0) {
    appendText(
      container,
      "p",
      "No runs are available on this page; retained history may have changed. Choose Newer runs or refresh the list.",
      "health-assessment-history-note",
    );
    const retry = appendText(container, "button", "Refresh run list");
    retry.type = "button";
    retry.dataset.healthHistoryFocus = "retry";
    retry.addEventListener("click", () => actions.retry?.());
  } else if (!state.navigation && !state.loading && page) {
    appendText(
      container,
      "p",
      "Adjacent run navigation is unavailable; choose a retained run or follow Latest.",
      "health-assessment-history-note",
    );
  }
  if (state.loading) {
    appendText(container, "p", "Loading selected assessment…", "health-assessment-history-note");
  } else if (state.pageLoading) {
    appendText(container, "p", "Loading retained run list…", "health-assessment-history-note");
  }
  if (focusKey) {
    const canFocus = isVisibleFocusTarget;
    const target = container.querySelector(`[data-health-history-focus="${focusKey}"]`);
    if (canFocus(target)) {
      delete container.dataset.healthHistoryPendingFocus;
      target.focus({ preventScroll: true });
    } else if ((state.loading || state.pageLoading) && isVisibleFocusTarget(container)) {
      container.dataset.healthHistoryPendingFocus = focusKey;
    } else {
      delete container.dataset.healthHistoryPendingFocus;
      const fallback = ["newer", "older", "oldest", "latest", "chooser", "run", "older-page", "newer-page"]
        .map((key) => container.querySelector(`[data-health-history-focus="${key}"]`))
        .find(canFocus);
      fallback?.focus({ preventScroll: true });
    }
  }
}

export function healthActiveRestrictions(tab, findings, roster) {
  const restrictions = tab === "findings"
    ? [
      ["#health-view-filter", findings.view !== "all"],
      ["#health-status-filter", findings.filters.status !== "all"],
      ["#health-scope-filter", findings.filters.scope !== "all"],
      ["#health-evidence-filter", findings.filters.evidenceKind !== "all"],
    ]
    : tab === "comparison" ? [
      ['[data-comparison-control="search"]', Boolean(findings.comparisonSearch.trim())],
      ['[data-comparison-control="scope"]', findings.comparisonScope !== "all"],
      ['[data-comparison-control="result"]', findings.comparisonResult !== "all"],
    ] : [
      ["#health-roster-search", Boolean(roster.search.trim())],
      ["#health-roster-presence", roster.presence !== "all"],
      ["#health-roster-designation", roster.rosterState !== "all"],
    ];
  return { first: restrictions[0][0], active: restrictions.filter(([, active]) => active).map(([selector]) => selector) };
}

function appendEndpointPicker(controls, side, page, selectedId, selected, loading, actions) {
  const label = appendText(controls, "label", side === "before" ? "Before" : "After",
    "health-comparison-endpoint-control");
  const picker = document.createElement("select");
  picker.setAttribute("aria-label", side === "before" ? "Before assessment" : "After assessment");
  picker.setAttribute("data-comparison-control", `${side}-endpoint`);
  picker.disabled = loading || !page || !page.total;
  const now = Date.now();
  const appendOption = (endpoint, isSelected = false) => {
    const option = document.createElement("option");
    option.value = endpoint.assessmentId;
    const completeness = endpoint.completeness === "complete"
      ? ""
      : ` · ${endpoint.completeness === "partial" ? "Partial" : "Degraded"}`;
    option.textContent = `${formatComparisonTime(endpoint.observedAt, now)} · ${formatUtcComparisonTimestamp(endpoint.observedAt)}`
      + completeness
      + `${isSelected ? " (selected)" : ""}`;
    option.title = `${endpoint.assessmentId} · observed ${endpoint.observedAt}`
      + ` · assessed ${endpoint.assessedAt} · ${endpoint.completeness}`;
    picker.appendChild(option);
  };
  (page?.items || []).forEach((endpoint) => appendOption(endpoint));
  if (selectedId && selected && !page?.items.some((item) => item.assessmentId === selectedId)) {
    appendOption(selected, true);
  }
  picker.value = selectedId || "";
  picker.addEventListener("change", () => actions.endpointSelect?.(side, picker.value));
  label.appendChild(picker);
}

function appendEndpointHistoryNavigation(container, side, page, loading, actions) {
  const navigation = appendText(container, "div", "", "health-comparison-endpoint-navigation");
  const title = side === "before" ? "Before assessments" : "After assessments";
  const previous = appendText(navigation, "button", `Previous ${title}`);
  previous.type = "button";
  previous.setAttribute("data-comparison-control", `${side}-previous`);
  previous.disabled = loading || !page || page.offset === 0;
  previous.addEventListener("click", () => actions.endpointPage?.(
    side, Math.max(0, page.offset - page.limit),
  ));
  const next = appendText(navigation, "button", `Next ${title}`);
  next.type = "button";
  next.setAttribute("data-comparison-control", `${side}-next`);
  next.disabled = loading || !page || page.offset + page.items.length >= page.total;
  next.addEventListener("click", () => actions.endpointPage?.(
    side, page.offset + page.limit,
  ));
  return navigation;
}

function appendComparisonPresets(controls, viewState, actions, liveStatus) {
  const group = appendText(controls, "div", "", "health-comparison-presets");
  appendText(group, "span", "Compare:", "health-comparison-presets-label");
  const shortcuts = viewState.latestPresetPage?.shortcuts || [];
  const loading = viewState.presetLoading || viewState.endpointLoading?.after;
  const labels = [
    ["1d", "1D", "1 day"],
    ["3d", "3D", "3 days"],
    ["1w", "1W", "7 days"],
  ];
  const statusMessages = [];
  labels.forEach(([interval, label, duration]) => {
    const shortcut = shortcuts.find((item) => item.interval === interval);
    const candidate = shortcut?.candidate;
    const unavailable = `Not enough history for ${label}: no retained baseline at least ${duration} before the latest assessment.`;
    const button = appendText(group, "button", label);
    button.type = "button";
    button.setAttribute("data-comparison-control", `preset-${interval}`);
    button.disabled = Boolean(loading || !viewState.afterAssessmentId || !candidate);
    button.setAttribute("aria-pressed", String(viewState.intent === interval));
    button.title = loading
      ? `${label} comparison is resolving against the latest assessment.`
      : candidate
        ? `Compare against the latest assessment at least ${duration} before the latest After.`
        : unavailable;
    button.setAttribute("aria-label", button.disabled && !loading ? unavailable
      : `Compare with the latest assessment at least ${duration} before the latest After`);
    if (!loading && !candidate) statusMessages.push(unavailable);
    button.addEventListener("click", () => {
      if (!button.disabled) actions.preset?.(interval);
    });
  });
  const custom = appendText(group, "button", "Custom");
  custom.type = "button";
  custom.setAttribute("aria-pressed", String(viewState.intent === "custom"));
  custom.setAttribute("aria-expanded", String(viewState.customOpen === true));
  custom.setAttribute("aria-controls", "health-comparison-custom-controls");
  custom.addEventListener("click", () => actions.customOpen?.(viewState.customOpen !== true));
  if (loading) statusMessages.push("Resolving the selected interval against the latest assessment.");
  const message = statusMessages.join(" ");
  if (liveStatus.textContent !== message) liveStatus.textContent = message;
}

function formatElapsedInterval(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "unknown";
  const days = Math.floor(seconds / 86_400);
  const hours = Math.floor((seconds % 86_400) / 3_600);
  const minutes = Math.floor((seconds % 3_600) / 60);
  const parts = [];
  if (days) parts.push(`${days} ${days === 1 ? "day" : "days"}`);
  if (hours) parts.push(`${hours} ${hours === 1 ? "hour" : "hours"}`);
  if (minutes || !parts.length) parts.push(`${minutes} ${minutes === 1 ? "minute" : "minutes"}`);
  return parts.join(" ");
}

export function formatHealthAssessmentObservation(timestamp, now = Date.now()) {
  const formattedTimestamp = formatUtcComparisonTimestamp(timestamp);
  if (formattedTimestamp === "unknown") return "Observed unknown · Age: unknown";
  const observedAt = Date.parse(timestamp);
  const elapsedSeconds = Math.max(0, Math.floor((now - observedAt) / 1000));
  return `Observed ${formattedTimestamp} UTC · Age: ${formatElapsedInterval(elapsedSeconds)}`;
}

export function buildHealthInsightsStatus({ dataset = null, assessment = null, loading = false,
  error = "", mode = "latest", pinnedAssessmentId = null, refreshStatus = "", refreshDetail = "",
  now = Date.now() } = {}) {
  const processing = refreshStatus === "unconfirmed" ? "Health processing outcome unconfirmed"
    : refreshStatus === "error" ? "Health refresh failed"
    : refreshStatus === "cancelled" ? "Health processing cancelled"
      : refreshStatus === "completed" ? "Health processing completed"
        : refreshStatus ? `Health processing: ${refreshStatus}` : "";
  const details = [
    { label: "Scope", value: "Selected health assessment; Comparison endpoints are independent" },
    { label: "History", value: mode === "pinned" ? `Pinned: ${pinnedAssessmentId ?? "Unknown"}` : "Following latest" },
    { label: "Dataset ID", value: dataset?.entry?.value ?? "Unknown" },
  ];
  if (!dataset) return { summary: "No dataset loaded", details, state: "empty" };
  if (dataset.entry?.healthEligible !== true) return { summary: "Network insights", details, state: "ready" };
  if (!assessment) {
    let summary = loading ? "Loading health assessment"
      : error ? `Health assessment failed: ${error}` : "Health assessment unavailable";
    if (error) details.push({ label: "Assessment error", value: String(error) });
    if (refreshStatus || refreshDetail) {
      details.push({ label: "Health processing", value: [refreshStatus, refreshDetail].filter(Boolean).join(" — ") });
      if (processing) summary += ` | ${processing}`;
    }
    return { summary, details, state: loading ? "loading" : error ? "error" : "empty" };
  }
  const age = formatComparisonTime(assessment.observedAt, now);
  details.push(
    { label: "Assessment ID", value: assessment.assessmentId ?? "Unknown" },
    { label: "Network ID", value: assessment.networkId ?? "Unknown" },
    { label: "Status", value: String(assessment.status ?? "Unknown") },
    { label: "Completeness", value: String(assessment.completeness ?? "Unknown") },
    { label: "Confidence", value: String(assessment.confidence ?? "Unknown") },
    { label: "Observation", value: formatHealthAssessmentObservation(assessment.observedAt, now) },
    { label: "Assessed", value: formatHealthHistoryTimestamp(assessment.assessedAt) },
    { label: "Observed devices", value: String(assessment.coverage?.deviceCount ?? "Unknown") },
  );
  if (error) details.push({ label: "Assessment error", value: String(error) });
  if (refreshStatus || refreshDetail) details.push({ label: "Health processing", value: [refreshStatus, refreshDetail].filter(Boolean).join(" — ") });
  const summary = [
    assessment.status ?? "Unknown", assessment.completeness ?? "Unknown",
    age === "unknown" ? "Observed unknown" : `Observed ${age} ago`,
    error && "Health refresh failed",
    processing && !(error && processing === "Health refresh failed") && processing,
  ].filter(Boolean).join(" | ");
  return { summary, details, state: error ? "error" : "ready" };
}

export function formatHealthInsightsTabAccessibleName(label, count, unit) {
  if (count === null) return label;
  return `${label}, ${count} matching ${unit}${count === 1 ? "" : "s"}`;
}

function formatComparisonCount(value) {
  return new Intl.NumberFormat().format(value);
}

function appendComparisonRowPagination(container, comparison, loading, actions) {
  const pageCount = Math.ceil(comparison.filteredItemCount / comparison.limit);
  const currentPage = pageCount ? Math.floor(comparison.offset / comparison.limit) + 1 : 0;
  const navigation = appendText(container, "nav", "", "health-comparison-row-pagination");
  navigation.setAttribute("aria-label", "Comparison result pages");
  const appendPageButton = (label, action, accessibleName, offset, disabled) => {
    const button = appendText(navigation, "button", label);
    button.type = "button";
    button.disabled = loading || disabled;
    button.setAttribute("data-comparison-page-action", action);
    button.setAttribute("aria-label", accessibleName);
    button.title = accessibleName;
    button.addEventListener("click", () => actions.items?.(offset, action));
    return button;
  };
  appendPageButton("«", "first", "First page", 0, currentPage === 1);
  appendPageButton("‹", "previous", "Previous page",
    Math.max(0, comparison.offset - comparison.limit), currentPage === 1);
  const pagePicker = document.createElement("select");
  pagePicker.setAttribute("aria-label", "Comparison result page");
  pagePicker.setAttribute("data-comparison-page-action", "page");
  for (let pageNumber = 1; pageNumber <= Math.max(1, pageCount); pageNumber += 1) {
    const option = document.createElement("option");
    option.value = String(pageNumber);
    option.textContent = pageCount
      ? `Page ${formatComparisonCount(pageNumber)} of ${formatComparisonCount(pageCount)}`
      : "Page 0 of 0";
    pagePicker.appendChild(option);
  }
  pagePicker.value = String(pageCount ? currentPage : 1);
  pagePicker.disabled = loading || pageCount <= 1;
  pagePicker.addEventListener("change", () => {
    const selectedPage = Number(pagePicker.value);
    if (Number.isInteger(selectedPage) && selectedPage >= 1 && selectedPage <= pageCount) {
      actions.items?.((selectedPage - 1) * comparison.limit, "page");
    }
  });
  navigation.appendChild(pagePicker);
  appendPageButton("›", "next", "Next page", comparison.offset + comparison.limit,
    currentPage >= pageCount);
  appendPageButton("»", "last", "Last page", Math.max(0, (pageCount - 1) * comparison.limit),
    currentPage >= pageCount);
  const sizeLabel = appendText(navigation, "label", "Rows Per Page:");
  sizeLabel.htmlFor = "comparison-rows-per-page";
  const sizeSelect = document.createElement("select");
  sizeSelect.id = "comparison-rows-per-page";
  sizeSelect.setAttribute("data-comparison-page-action", "page-size");
  for (const size of [25, 50, 100]) {
    const option = document.createElement("option");
    option.value = String(size);
    option.textContent = String(size);
    sizeSelect.appendChild(option);
  }
  sizeSelect.value = String(comparison.limit);
  sizeSelect.disabled = loading;
  sizeSelect.addEventListener("change", () => actions.pageSize?.(Number(sizeSelect.value)));
  navigation.appendChild(sizeSelect);
}

function isVisibleFocusTarget(element) {
  if (!element || element.disabled) return false;
  for (let parent = element; parent; parent = parent.parentNode) {
    if (parent.hidden) return false;
  }
  return typeof element.getClientRects !== "function" || element.getClientRects().length > 0;
}

export function renderHealthComparison(destinations, page, comparison, viewState = {}, actions = {}) {
  const { controls, results } = destinations || {};
  if (!controls || !results) return;
  const active = document.activeElement;
  const owns = (host, element) => {
    if (typeof host.contains === "function") return host.contains(element);
    for (let node = element; node; node = node.parentNode) {
      if (node === host) return true;
    }
    return false;
  };
  let owner = owns(controls, active) ? controls : owns(results, active) ? results : null;
  if (active && active !== document.body && !owner) {
    controls.comparisonPendingFocus = null;
    results.comparisonPendingFocus = null;
  }
  if (!owner && (!active || active === document.body)) {
    owner = controls.comparisonPendingFocus ? controls : results.comparisonPendingFocus ? results : null;
  }
  const pending = owner?.comparisonPendingFocus;
  const focusedDisclosureId = active?.getAttribute?.("aria-controls") || pending?.disclosure;
  const focusedPageAction = active?.getAttribute?.("data-comparison-page-action") || pending?.page;
  const focusedControl = active?.getAttribute?.("data-comparison-control") || pending?.control;
  const selection = focusedControl === "search" && typeof active.selectionStart === "number"
    ? [active.selectionStart, active.selectionEnd, active.selectionDirection] : null;
  const appendError = (host, message) => {
    const error = appendText(host, "p", message, "error");
    error.setAttribute("role", "alert");
    return error;
  };
  const appendRetry = (host, retryAction = actions.retry) => {
    const retry = appendText(host, "button", "Retry comparison read");
    retry.type = "button";
    retry.addEventListener("click", () => retryAction?.());
  };
  const restoreDisclosureFocus = () => {
    if (!owner || !owner.querySelectorAll) return;
    if (!isVisibleFocusTarget(owner)) {
      owner.comparisonPendingFocus = null;
      return;
    }
    let restored = false;
    const focus = (target) => {
      if (!isVisibleFocusTarget(target)) return false;
      target.focus?.({ preventScroll: true });
      restored = true;
      return true;
    };
    if (focusedDisclosureId) {
      const replacement = Array.from(owner.querySelectorAll("button[aria-controls]"))
        .find((button) => button.getAttribute("aria-controls") === focusedDisclosureId);
      focus(replacement);
    }
    if (owner === results && focusedPageAction && viewState.focusTarget) {
      const pageControls = Array.from(results.querySelectorAll("[data-comparison-page-action]"));
      const replacement = pageControls.find(
        (control) => control.getAttribute("data-comparison-page-action") === viewState.focusTarget,
      );
      const focusTarget = replacement && !replacement.disabled
        ? replacement
        : pageControls.find((control) => control.getAttribute("data-comparison-page-action") === "page"
          && !control.disabled);
      if (focus(focusTarget)) actions.focusRestored?.();
    } else if (focusedPageAction) {
      const pageControls = Array.from(owner.querySelectorAll("[data-comparison-page-action]"));
      const replacement = pageControls.find(
        (control) => control.getAttribute("data-comparison-page-action") === focusedPageAction,
      );
      focus(replacement);
    }
    const controlTarget = owner === controls ? focusedControl : null;
    if (controlTarget) {
      const controlElements = Array.from(controls.querySelectorAll("[data-comparison-control]"));
      const replacement = controlElements.find(
        (control) => control.getAttribute("data-comparison-control") === controlTarget,
      );
      if (focus(replacement)) {
        if (selection && typeof replacement.setSelectionRange === "function") {
          replacement.setSelectionRange(...selection);
        }
        if (viewState.controlFocusTarget === controlTarget) actions.controlFocusRestored?.();
      }
    }
    owner.comparisonPendingFocus = !restored && (focusedDisclosureId || focusedPageAction || focusedControl)
      && (viewState.listLoading || viewState.endpointPairLoading || viewState.detailLoading
        || viewState.presetLoading || viewState.endpointLoading?.before || viewState.endpointLoading?.after)
      ? { disclosure: focusedDisclosureId, page: focusedPageAction, control: focusedControl }
      : null;
  };
  const endpointSelection = viewState.endpointSelection === true;
  const liveStatusClass = "visually-hidden health-comparison-shortcut-status";
  let liveStatus = Array.from(controls.children).find((child) => child.className === liveStatusClass);
  if (!liveStatus) {
    liveStatus = document.createElement("span");
    liveStatus.className = liveStatusClass;
    liveStatus.setAttribute("role", "status");
    liveStatus.setAttribute("aria-live", "polite");
    liveStatus.setAttribute("aria-atomic", "true");
  }
  if (liveStatus.parentNode === controls && typeof liveStatus.remove === "function") {
    Array.from(controls.children).forEach((child) => {
      if (child !== liveStatus) child.remove();
    });
  } else {
    controls.replaceChildren();
    controls.appendChild(liveStatus);
  }
  results.replaceChildren();
  if (viewState.supportLoading) {
    liveStatus.textContent = "";
    const status = appendText(results, "p", "Loading comparison availability…");
    status.setAttribute("role", "status");
    restoreDisclosureFocus();
    return;
  }
  if (viewState.assessmentError && !viewState.assessmentAvailable) {
    liveStatus.textContent = "";
    appendError(results, `The selected assessment is unavailable: ${viewState.assessmentError}`);
    appendRetry(results);
    restoreDisclosureFocus();
    return;
  }
  if (viewState.supportError || viewState.capabilityKnown === false) {
    liveStatus.textContent = "";
    appendError(results, viewState.supportError
      ? `Comparison availability could not be loaded: ${viewState.supportError}`
      : "Comparison availability could not be determined.");
    appendRetry(results);
    restoreDisclosureFocus();
    return;
  }
  if (viewState.capabilityKnown === true && !viewState.comparisonReadModel) {
    liveStatus.textContent = "";
    const status = appendText(
      results,
      "p",
      "Comparison is unavailable because this health service does not support comparison reads.",
    );
    status.setAttribute("role", "status");
    restoreDisclosureFocus();
    return;
  }
  if (endpointSelection && viewState.listLoading
      && !viewState.endpointPages?.after && !viewState.endpointPages?.before) {
    liveStatus.textContent = "";
    appendText(results, "p", "Loading retained assessments…").setAttribute("role", "status");
    restoreDisclosureFocus();
    return;
  }
  if (!endpointSelection && viewState.listLoading && !page) {
    liveStatus.textContent = "";
    appendText(results, "p", "Loading stored comparisons…").setAttribute("role", "status");
    restoreDisclosureFocus();
    return;
  }
  if (!endpointSelection && viewState.listError && !page) {
    liveStatus.textContent = "";
    appendError(controls, `Comparison read failed: ${viewState.listError}`);
    appendRetry(controls);
    appendText(results, "p", "Stored comparison history could not be loaded.");
    restoreDisclosureFocus();
    return;
  }
  if (!endpointSelection && (!page || !Array.isArray(page.items))) {
    liveStatus.textContent = "";
    appendError(controls, "Stored comparison history is unavailable.");
    appendRetry(controls);
    appendText(results, "p", "Stored comparison history is unavailable.");
    restoreDisclosureFocus();
    return;
  }
  if (!endpointSelection && viewState.listError) {
    liveStatus.textContent = "";
    appendError(controls, `Comparison read failed: ${viewState.listError}`);
    appendRetry(controls);
    appendText(results, "p", "Stored comparison history could not be refreshed.");
  }
  if (!endpointSelection && !page.total) {
    liveStatus.textContent = "";
    const status = appendText(results, "p", "Not enough retained history for a comparison yet.");
    status.setAttribute("role", "status");
    restoreDisclosureFocus();
    return;
  }
  const selectedComparisonId = endpointSelection
    ? comparison?.comparisonId || ""
    : viewState.comparisonId || comparison?.comparisonId || "";
  if (!endpointSelection) liveStatus.textContent = "";
  renderHealthComparisonControls(
    controls, results, page, comparison, viewState, actions, liveStatus, selectedComparisonId,
    (message) => appendError(controls, message), () => appendRetry(controls),
  );
  renderSelectedHealthComparison(
    controls, results, comparison, viewState, actions, selectedComparisonId,
    (message) => appendError(results, message), (action) => appendRetry(results, action),
  );
  restoreDisclosureFocus();
}

function renderHealthComparisonControls(
  container, results, page, comparison, viewState, actions, liveStatus, selectedComparisonId,
  appendError, appendRetry,
) {
  const endpointSelection = viewState.endpointSelection === true;
  const controls = appendText(container, "div", "", "health-comparison-controls");
  if (endpointSelection) {
    if (viewState.endpointErrors?.before || viewState.endpointErrors?.after || viewState.presetError) {
      appendText(results, "p", "Comparison endpoint selection could not be fully loaded.");
    }
    renderHealthComparisonEndpointControls(container, controls, viewState, actions, liveStatus);
  } else {
    renderHealthComparisonStoredControls(controls, page, comparison, selectedComparisonId, actions);
  }
  if (endpointSelection) {
    if (viewState.endpointErrors?.before) {
      appendError(`Before assessment history read failed: ${viewState.endpointErrors.before}`);
      appendRetry();
    }
    if (viewState.endpointErrors?.after) {
      appendError(`After assessment history read failed: ${viewState.endpointErrors.after}`);
      appendRetry();
    }
    if (viewState.presetError) {
      appendError(`Comparison preset read failed: ${viewState.presetError}`);
      appendRetry();
    }
    if (viewState.endpointUnavailable) {
      const status = appendText(
        container,
        "p",
        "A selected assessment is no longer retained. Select new endpoints.",
        "health-comparison-endpoint-unavailable",
      );
      status.setAttribute("role", "status");
      appendText(results, "p", status.textContent);
    } else if (viewState.endpointPages?.after?.total === 0) {
      const status = appendText(
        container, "p",
        "Not enough history: no retained assessments are available for this network and dataset.",
      );
      status.setAttribute("role", "status");
      appendText(results, "p", status.textContent);
    } else if (viewState.presetLoading) {
      appendText(results, "p", "Resolving the latest retained After assessment…");
    } else if (!viewState.afterAssessmentId) {
      if (!viewState.presetError && !viewState.listLoading) {
        const status = appendText(container, "p", "Not enough history: no retained After assessment is available.");
        status.setAttribute("role", "status");
        appendText(results, "p", status.textContent);
      }
    } else if (!viewState.beforeAssessmentId) {
      const status = appendText(
        container, "p",
        "Not enough history for the selected interval. Open Custom to choose retained endpoints.",
      );
      status.setAttribute("role", "status");
      appendText(results, "p", status.textContent);
    }
  } else {
    const nav = appendText(container, "div", "", "health-comparison-navigation");
    const previous = appendText(nav, "button", "Previous pairs");
    previous.type = "button";
    previous.setAttribute("data-comparison-control", "stored-previous");
    previous.disabled = page.offset === 0;
    previous.addEventListener("click", () => actions.page?.(Math.max(0, page.offset - page.limit)));
    const next = appendText(nav, "button", "Next pairs");
    next.type = "button";
    next.setAttribute("data-comparison-control", "stored-next");
    next.disabled = page.offset + page.items.length >= page.total;
    next.addEventListener("click", () => actions.page?.(page.offset + page.limit));
  }
}

function renderHealthComparisonEndpointControls(container, controls, viewState, actions, liveStatus) {
  appendComparisonPresets(controls, viewState, actions, liveStatus);
  const customControls = appendText(container, "div", "", "health-comparison-custom");
  customControls.id = "health-comparison-custom-controls";
  customControls.hidden = viewState.customOpen !== true;
  if (!customControls.hidden) {
    for (const side of ["before", "after"]) {
      const endpointGroup = appendText(customControls, "div", "", "health-comparison-endpoint-group");
      appendEndpointPicker(endpointGroup, side, viewState.endpointPages?.[side],
        viewState[`${side}AssessmentId`], viewState[side],
        viewState.endpointLoading?.[side], actions);
      appendEndpointHistoryNavigation(endpointGroup, side, viewState.endpointPages?.[side],
        viewState.endpointLoading?.[side], actions);
    }
  }
}

function renderHealthComparisonStoredControls(controls, page, comparison, selectedComparisonId, actions) {
  const picker = document.createElement("select");
  picker.setAttribute("aria-label", "Stored comparison");
  picker.setAttribute("data-comparison-control", "stored-pair");
  const now = Date.now();
  const comparisonLabel = (item) => `Before: ${formatComparisonTime(item.beforeObservedAt, now)} · After: ${formatComparisonTime(item.afterObservedAt, now)}`;
  const prompt = document.createElement("option");
  prompt.value = "";
  prompt.textContent = "Select a comparison";
  picker.appendChild(prompt);
  page.items.forEach((item) => {
    const option = document.createElement("option");
    option.value = item.comparisonId;
    option.textContent = comparisonLabel(item);
    picker.appendChild(option);
  });
  if (selectedComparisonId && !page.items.some((item) => item.comparisonId === selectedComparisonId)) {
    const pinned = document.createElement("option");
    pinned.value = selectedComparisonId;
    const selectedComparison = comparison?.comparisonId === selectedComparisonId ? comparison : null;
    pinned.textContent = selectedComparison
      ? `${comparisonLabel(selectedComparison)} (selected)`
      : `${selectedComparisonId} (selected)`;
    picker.appendChild(pinned);
  }
  picker.value = selectedComparisonId;
  picker.addEventListener("change", () => actions.select?.(picker.value));
  controls.appendChild(picker);
}

function renderHealthComparisonFilters(controls, viewState, actions, selectedComparisonId) {
  const endpointSelection = viewState.endpointSelection === true;
  const filterRow = appendText(controls, "div", "", "health-comparison-filter-row");
  const searchLabel = appendText(filterRow, "label", "Subject");
  const search = document.createElement("input");
  search.type = "search";
  search.maxLength = 120;
  search.autocomplete = "off";
  search.placeholder = "Name or canonical ID";
  search.setAttribute("aria-label", "Search comparison subjects");
  search.setAttribute("data-comparison-control", "search");
  search.value = viewState.q ?? viewState.search ?? "";
  search.addEventListener("input", () => actions.search?.(search.value));
  searchLabel.appendChild(search);
  const filter = document.createElement("select");
  filter.setAttribute("aria-label", "Comparison scope");
  filter.setAttribute("data-comparison-control", "scope");
  ["all", "network", "device", "relationship"].forEach((scope) => {
    const option = document.createElement("option");
    option.value = scope;
    option.textContent = scope === "all" ? "All scopes" : scope;
    filter.appendChild(option);
  });
  filter.value = viewState.scope || "all";
  filter.addEventListener("change", () => actions.scope?.(filter.value));
  filterRow.appendChild(filter);
  const resultFilter = document.createElement("select");
  resultFilter.setAttribute("aria-label", "Result");
  resultFilter.setAttribute("data-comparison-control", "result");
  [
    ["changed", "Changed"],
    ["unchanged", "Unchanged"],
    ["unknown", "Unknown"],
    ["all", "All results"],
  ].forEach(([value, label]) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    resultFilter.appendChild(option);
  });
  resultFilter.value = viewState.result || "changed";
  resultFilter.disabled = endpointSelection
    ? !viewState.beforeAssessmentId || !viewState.afterAssessmentId
    : !selectedComparisonId;
  resultFilter.addEventListener("change", () => actions.result?.(resultFilter.value));
  filterRow.appendChild(resultFilter);
  const orderLabel = appendText(filterRow, "label", "Order");
  const order = document.createElement("select");
  order.setAttribute("aria-label", "Comparison order");
  order.setAttribute("data-comparison-control", "order");
  [
    ["subject:ascending", "Subject ID (A to Z)"],
    ["subject:descending", "Subject ID (Z to A)"],
    ["evidence:ascending", "Evidence (A to Z)"],
    ["evidence:descending", "Evidence (Z to A)"],
    ["result:ascending", "Result (Changed first)"],
    ["result:descending", "Result (Unknown first)"],
  ].forEach(([value, label]) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    order.appendChild(option);
  });
  order.value = `${viewState.sort || "subject"}:${viewState.direction || "ascending"}`;
  order.addEventListener("change", () => {
    const [sort, direction] = order.value.split(":");
    actions.order?.(sort, direction);
  });
  orderLabel.appendChild(order);
}

function renderSelectedHealthComparison(
  controls, container, comparison, viewState, actions, selectedComparisonId, appendError, appendRetry,
) {
  const endpointSelection = viewState.endpointSelection === true;
  const pairSelected = endpointSelection
    ? viewState.beforeAssessmentId && viewState.afterAssessmentId && !viewState.endpointUnavailable
    : selectedComparisonId;
  if (pairSelected) renderHealthComparisonFilters(controls, viewState, actions, selectedComparisonId);
  if (viewState.endpointPairLoading || viewState.detailLoading) {
    appendText(container, "p", "Loading comparison rows…").setAttribute("role", "status");
    return;
  }
  if (viewState.endpointPairError || viewState.detailError) {
    appendError(`Comparison rows could not be loaded: ${viewState.endpointPairError || viewState.detailError}`);
    appendRetry(endpointSelection ? actions.retry : actions.retryDetail);
    return;
  }
  if (endpointSelection && viewState.endpointUnavailable) return;
  if (!comparison || (!endpointSelection && comparison.comparisonId !== selectedComparisonId)) {
    if (pairSelected) appendText(container, "p", "Comparison results are unavailable for the selected pair.");
    return;
  }
  if (endpointSelection && (
    comparison.beforeAssessmentId !== viewState.beforeAssessmentId
    || comparison.afterAssessmentId !== viewState.afterAssessmentId
  )) {
    if (pairSelected) appendText(container, "p", "Comparison results are unavailable for the selected pair.");
    return;
  }
  const heading = appendText(container, "p",
    `Before ${formatUtcComparisonTimestamp(comparison.beforeObservedAt)}`
    + ` → After ${formatUtcComparisonTimestamp(comparison.afterObservedAt)} UTC`
    + ` · ${formatElapsedInterval(comparison.elapsedSeconds)}`,
    "health-comparison-pair-summary");
  heading.title = `Before ${comparison.beforeObservedAt} · After ${comparison.afterObservedAt}`;
  const status = appendText(container, "p", comparison.comparable ? "Comparable" : "Unknown",
    "health-comparison-primary-status");
  status.setAttribute("role", "status");
  if (comparison.resetState === "unknown") {
    appendText(container, "p", "Reset status unknown.", "health-comparison-caveat");
  }
  if (!comparison.comparable && comparison.reasons?.length) {
    appendText(container, "p", comparison.reasons.join(", "), "health-comparison-caveat");
  }
  const detailsToggle = appendText(container, "button", "Details");
  detailsToggle.type = "button";
  detailsToggle.setAttribute("aria-expanded", String(viewState.detailsOpen === true));
  detailsToggle.setAttribute("aria-controls", "health-comparison-details");
  detailsToggle.addEventListener("click", () => actions.detailsOpen?.(viewState.detailsOpen !== true));
  const details = appendText(container, "div", "", "health-comparison-details");
  details.id = "health-comparison-details";
  details.hidden = viewState.detailsOpen !== true;
  if (!details.hidden) {
    appendText(details, "p", `Baseline: ${comparison.baselineState} · Gap: ${comparison.gapState || "unknown"} · Reset: ${comparison.resetState}`);
    appendText(details, "p", `Reasons: ${comparison.reasons?.join(", ") || "none"}`);
    appendText(details, "p", `Before observed ${comparison.beforeObservedAt} · After observed ${comparison.afterObservedAt}`);
    appendText(
      details,
      "p",
      `Endpoint revisions: Before ${comparison.beforeEndpointRevisionState || "unknown"} · After ${comparison.afterEndpointRevisionState || "unknown"}`,
    );
    [
      ["Before", comparison.beforeEndpointEvaluationContext],
      ["After", comparison.afterEndpointEvaluationContext],
    ].forEach(([label, context]) => {
      if (!context) return;
      const unavailable = Array.isArray(context.unavailableEvaluationDomains)
        ? context.unavailableEvaluationDomains.join(", ")
        : "";
      const roster = context.historicalRosterRevision === null
        || context.historicalRosterRevision === undefined
        ? "roster revision unavailable"
        : `roster revision ${context.historicalRosterRevision}`;
      appendText(
        details,
        "p",
        `${label} context: ${unavailable ? `unavailable inputs ${unavailable}; ` : ""}${roster}`,
        "health-comparison-context",
      );
    });
    if (comparison.origin === "derived") {
      appendText(details, "p", "Derived from retained endpoint evidence; not stored.",
        "health-comparison-origin");
    }
  }
  const count = appendText(
    container, "span",
    comparison.filteredItemCount === 0
      ? "0 matching rows"
      : comparison.items.length
        ? `${formatComparisonCount(comparison.offset + 1)}–${formatComparisonCount(comparison.offset + comparison.items.length)} of ${formatComparisonCount(comparison.filteredItemCount)} matching rows`
        : `No rows on this page · ${formatComparisonCount(comparison.filteredItemCount)} matching rows`,
    "health-comparison-row-count",
  );
  count.setAttribute("role", "status");
  count.setAttribute("aria-live", "polite");
  appendText(
    container, "span",
    `${formatComparisonCount(comparison.itemCount)} total rows`,
    "health-comparison-total-count",
  );
  if (!comparison.items?.length) {
    if (comparison.comparable === false
        && (!viewState.result || viewState.result === "changed")
        && comparison.filteredItemCount === 0) {
      const status = appendText(
        container,
        "p",
        "No comparable changes; this pair has unknown results.",
        "health-comparison-incomparable-empty",
      );
      status.setAttribute("role", "status");
      const showUnknown = appendText(container, "button", "Show Unknown results");
      showUnknown.type = "button";
      showUnknown.addEventListener("click", () => actions.result?.("unknown"));
    } else {
      appendText(container, "p", "No rows match the selected comparison filters.");
    }
  } else {
    appendText(
      container, "p",
      "Device names are current roster annotations; canonical IDs and Before/After values remain the comparison evidence.",
      "health-comparison-identity-note",
    );
    const wrap = appendText(container, "div", "", "health-comparison-table-wrap");
    const table = document.createElement("table");
    const header = document.createElement("tr");
    ["Subject", "Evidence", "Before", "After", "Delta", "Result", "Source / reset"]
      .forEach((label) => {
        const cell = appendText(header, "th", label);
        cell.scope = "col";
      });
    const head = document.createElement("thead");
    head.appendChild(header);
    table.appendChild(head);
    const body = document.createElement("tbody");
    comparison.items.forEach((item) => {
        const row = document.createElement("tr");
        const format = (value) => value == null ? "Unknown" : typeof value === "string" ? value : JSON.stringify(value);
        const subject = appendText(row, "td", "");
        const canonicalSubject = typeof item.subjectId === "string"
          && /^extaddr:[0-9a-f]{16}$/.test(item.subjectId);
        if (item.scope === "device" && canonicalSubject && item.subjectDisplayLabel) {
          appendText(subject, "span", item.subjectDisplayLabel, "health-comparison-device-label");
          appendText(subject, "span", item.subjectId, "health-comparison-device-id");
        } else if (item.scope === "relationship" && typeof item.subjectId === "string") {
          const endpointPattern = /extaddr:[0-9a-f]{16}/g;
          const endpoints = [...item.subjectId.matchAll(endpointPattern)];
          if (endpoints.length === 2) {
            let offset = 0;
            endpoints.forEach((match) => {
              const deviceId = match[0];
              const prefix = item.subjectId.slice(offset, match.index);
              if (prefix) appendText(subject, "span", prefix);
              const label = item.subjectDeviceDisplayLabels?.[deviceId];
              if (label) {
                appendText(subject, "span", label, "health-comparison-device-label");
                appendText(subject, "span", deviceId, "health-comparison-device-id");
              } else {
                appendText(subject, "span", deviceId);
              }
              offset = match.index + deviceId.length;
            });
            const suffix = item.subjectId.slice(offset);
            if (suffix) appendText(subject, "span", suffix);
          } else {
            appendText(subject, "span", item.subjectId);
          }
        } else {
          appendText(subject, "span", item.subjectId);
        }
        if (item.scope === "device" && actions.canInspect?.(item.subjectId)) {
          const inspect = appendText(subject, "button", "Show in table");
          inspect.type = "button";
          inspect.setAttribute("aria-label", `Show ${item.subjectId} in table`);
          inspect.dataset.healthFocusKey = `comparison-device:${item.subjectId}`;
          inspect.addEventListener("click", () => actions.inspect?.(item.subjectId));
        }
        appendReadableValue(row.appendChild(document.createElement("td")), comparisonEvidence(item));
        const appendComparisonValue = (cell, value, label) => {
          if (item.scope === "device" && item.metric === "parent"
              && typeof value === "string" && /^extaddr:[0-9a-f]{16}$/.test(value)
              && label) {
            appendText(cell, "span", label, "health-comparison-device-label");
            appendText(cell, "span", value, "health-comparison-device-id");
          } else {
            appendReadableValue(cell, format(value));
          }
        };
        appendComparisonValue(row.appendChild(document.createElement("td")),
          item.beforeValue, item.beforeDeviceDisplayLabel);
        appendComparisonValue(row.appendChild(document.createElement("td")),
          item.afterValue, item.afterDeviceDisplayLabel);
        const delta = Number.isFinite(item.delta) && !Number.isInteger(item.delta)
          ? item.delta.toFixed(1)
          : item.delta;
        appendText(row, "td", item.delta == null ? "—" : `${delta} ${item.unit || ""}`);
        appendText(row, "td", item.comparable ? `${item.change}${item.direction ? ` · ${item.direction}` : ""}` : `Unknown · ${item.primaryReason || "unqualified"}`);
        appendReadableValue(
          row.appendChild(document.createElement("td")),
          `${item.sourceFiles?.join(", ") || "Unknown"} · ${item.resetState}`,
        );
        body.appendChild(row);
      });
    table.appendChild(body);
    wrap.appendChild(table);
  }
  appendComparisonRowPagination(
    container, comparison, viewState.itemsLoading === true, actions,
  );
}

const ROSTER_COLUMNS = [
  {key: "label", title: "Device", className: "health-roster-device-column"},
  {key: "presence", title: "Presence", className: "health-roster-presence-column"},
  {key: "rosterState", title: "Roster designation"},
  {key: "lastObserved", title: "Last observed"},
  {key: "extAddress", title: "extAddress", field: "extAddress"},
  {key: "rloc16", title: "rloc16", field: "rloc16"},
  {key: "eui", title: "eui", field: "eui"},
  {key: "quality", title: "Data quality"},
  {key: "omrIpv6Address", title: "omrIpv6Address", field: "omrIpv6Address"},
  {key: "isBorderRouter", title: "isBorderRouter", field: "isBorderRouter"},
  {key: "isRouter", title: "isRouter", field: "isRouter"},
  {key: "isLeader", title: "isLeader", field: "isLeader"},
  {key: "leaderData.partitionId", title: "leaderData.partitionId",
    field: "leaderData.partitionId"},
  {key: "threadVersion", title: "threadVersion", field: "threadVersion"},
  {key: "threadStackVersion", title: "threadStackVersion", field: "threadStackVersion"},
  {key: "vendorName", title: "vendorName", field: "vendorName"},
  {key: "vendorModel", title: "vendorModel", field: "vendorModel"},
  {key: "vendorSwVersion", title: "vendorSwVersion", field: "vendorSwVersion"},
];

function rosterLabel(value) {
  return value?.replaceAll("-", " ").replace(/^./, (letter) => letter.toUpperCase()) || "Unknown";
}

export function renderHealthRoster(container, page, view, actions = {}) {
  if (!container) return;
  const focusedSortColumn = view.sortFocusColumn
    || document.activeElement?.dataset?.rosterSortColumn;
  const focusedPageAction = view.pageFocusTarget
    || document.activeElement?.dataset?.rosterPageAction;
  container.replaceChildren();
  if (view.loading && !page) {
    appendText(container, "p", "Loading device roster…");
    return;
  }
  if (view.error) appendText(container, "p", `Device roster unavailable: ${view.error}`, "error");
  if (!page) return;
  const range = page.devices.length
    ? `${page.offset + 1}–${page.offset + page.devices.length}`
    : "no rows";
  const results = appendText(container, "p",
    `Showing ${range} of ${page.filteredTotal} matching devices (${page.total} total roster devices).`,
  "health-roster-results");
  results.setAttribute("role", "status");
  results.setAttribute("aria-live", "polite");
  if (!page.activeExpectedTotal) appendText(container, "p", "No active expected roster is configured.");
  const appendNavigation = () => {
    const pageCount = Math.ceil(page.filteredTotal / page.limit);
    const currentPage = pageCount ? Math.floor(page.offset / page.limit) + 1 : 0;
    const navigation = appendText(container, "nav", "", "health-roster-navigation");
    navigation.setAttribute("aria-label", "Device roster pages");
    const addButton = (text, action, accessibleName, offset, disabled) => {
      const button = appendText(navigation, "button", text);
      button.type = "button";
      button.dataset.rosterPageAction = action;
      button.setAttribute("aria-label", accessibleName);
      button.title = accessibleName;
      button.disabled = view.loading === true || disabled;
      button.addEventListener("click", () => actions.page?.(offset, action));
    };
    addButton("«", "first", "First page", 0, currentPage <= 1);
    addButton("‹", "previous", "Previous page",
      Math.max(0, page.offset - page.limit), currentPage <= 1);
    appendText(navigation, "span", `Page ${currentPage} of ${pageCount}`,
      "health-roster-page-position");
    addButton("›", "next", "Next page", page.offset + page.limit,
      currentPage >= pageCount);
    addButton("»", "last", "Last page", Math.max(0, (pageCount - 1) * page.limit),
      currentPage >= pageCount);
    const sizeLabel = appendText(navigation, "label", "Rows Per Page:");
    sizeLabel.htmlFor = "roster-rows-per-page";
    const sizeSelect = document.createElement("select");
    sizeSelect.id = "roster-rows-per-page";
    sizeSelect.dataset.rosterPageAction = "page-size";
    for (const size of [25, 50, 100]) {
      const option = document.createElement("option");
      option.value = String(size);
      option.textContent = String(size);
      sizeSelect.appendChild(option);
    }
    sizeSelect.value = String(page.limit);
    sizeSelect.disabled = view.loading === true;
    sizeSelect.addEventListener("change", () => actions.pageSize?.(Number(sizeSelect.value)));
    navigation.appendChild(sizeSelect);
  };
  if (!page.filteredTotal) {
    appendText(container, "p", view.presence === "observed" && view.rosterState === "all" && !view.search
      ? "No devices were observed in this assessment; this does not establish network health."
      : "No devices match these roster filters.");
    appendNavigation();
    return;
  }
  const wrap = appendText(container, "div", "", "health-roster-table-wrap");
  const table = document.createElement("table");
  const head = table.createTHead().insertRow();
  ROSTER_COLUMNS.forEach((column) => {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.dataset.column = column.key;
    if (column.className) cell.className = column.className;
    const button = appendText(cell, "button", column.title);
    button.type = "button";
    button.dataset.rosterSortColumn = column.key;
    button.addEventListener("click", () => actions.sort?.(column.key));
    if (view.sort.column === column.key) {
      cell.setAttribute("aria-sort", view.sort.direction);
      appendText(button, "span", view.sort.direction === "ascending" ? " ▲" : " ▼", "health-sort-icon");
    }
    head.appendChild(cell);
  });
  const body = table.createTBody();
  page.devices.forEach((device) => {
    const row = body.insertRow();
    row.classList.toggle("selected", view.selectedDeviceId === device.deviceId);
    row.addEventListener("click", () => actions.select?.(device.deviceId));
    ROSTER_COLUMNS.forEach((column) => {
      const cell = row.insertCell();
      cell.dataset.column = column.key;
      if (column.className) cell.className = column.className;
      if (column.field) {
        const value = device.fields?.[column.field]?.value;
        appendReadableValue(
          cell, value == null ? "Absent"
            : typeof value === "string" ? value : JSON.stringify(value),
        );
      } else if (column.key === "label") {
        const button = appendText(cell, "button", device.displayLabel, "health-roster-device-button");
        button.type = "button";
        button.dataset.deviceId = device.deviceId;
        button.title = device.deviceId;
        button.setAttribute("aria-label", `${device.displayLabel}, ${device.deviceId}, inspect device`);
        button.setAttribute("aria-expanded", String(view.selectedDeviceId === device.deviceId));
        appendText(cell, "small", `${rosterLabel(device.presenceState)} · ${rosterLabel(device.rosterState)} · ${
          device.lastEndpointPresenceAt ? formatAge(device.lastEndpointPresenceAt) : "Never observed"}`,
        "health-roster-mobile-meta");
      } else if (column.key === "presence") {
        appendText(cell, "span", rosterLabel(device.presenceState));
      } else if (column.key === "rosterState") {
        appendText(cell, "span", rosterLabel(device.rosterState));
      } else if (column.key === "lastObserved") {
        appendText(cell, "time", device.lastEndpointPresenceAt
          ? `${formatAge(device.lastEndpointPresenceAt)} · ${device.lastEndpointPresenceAt}` : "Unknown");
      } else {
        const counts = device.fieldCounts;
        appendText(cell, "span", `${counts.fresh} fresh · ${counts.stale} stale · ${counts.conflicted} conflicted`);
      }
    });
  });
  wrap.appendChild(table);
  if (focusedSortColumn) {
    const sortButton = Array.from(container.querySelectorAll("button[data-roster-sort-column]"))
      .find((button) => button.dataset.rosterSortColumn === focusedSortColumn);
    sortButton?.focus?.({ preventScroll: true });
    if (sortButton) actions.focusRestored?.();
  }
  appendNavigation();
  if (focusedPageAction) {
    const replacement = Array.from(container.querySelectorAll("[data-roster-page-action]"))
      .find((control) => control.dataset.rosterPageAction === focusedPageAction);
    if (replacement && !replacement.disabled) {
      replacement.focus?.({ preventScroll: true });
      actions.focusRestored?.();
    }
  }
}

const ROSTER_ACTION_LABELS = Object.freeze({
  enroll: "Add to Roster",
  "mark-offline": "Mark Offline",
  "clear-offline": "Clear Offline",
  retire: "Retire Device",
  unretire: "Unretire Device",
});

export function renderHealthRosterDetail(container, detail, presenceState, actions = {}) {
  if (!container) return;
  container.replaceChildren();
  if (!detail) return;
  const heading = appendText(container, "h3", detail.displayLabel);
  heading.id = "health-roster-device-heading";
  heading.tabIndex = -1;
  appendText(container, "p", detail.deviceId, "health-roster-identity");
  const copy = appendText(container, "button", "Copy ID");
  copy.type = "button";
  copy.addEventListener("click", () => navigator.clipboard.writeText(detail.deviceId));
  appendText(container, "p", `Presence in selected assessment: ${
    rosterLabel(detail.presenceState || presenceState)
  }`);
  appendText(container, "p", `Current roster designation: ${rosterLabel(detail.rosterState)}`);
  appendText(container, "p", `Last endpoint presence: ${detail.lastEndpointPresenceAt || "Unknown"}`);
  if (detail.currentDeviceId && detail.currentDeviceId !== detail.deviceId) {
    appendText(container, "p", `Current address: ${detail.currentDeviceId}`);
  }
  if (detail.previousDeviceIds?.length) {
    appendText(container, "p", `Previous addresses: ${detail.previousDeviceIds.join(", ")}`);
  }
  if (detail.reason) appendText(container, "p", `Reason: ${detail.reason}`);
  if (detail.updatedAt) appendText(container, "p", `Updated: ${detail.updatedAt}`);
  if (detail.expectedSince) appendText(container, "p", `Expected since: ${detail.expectedSince}`);
  if (detail.changeSource) appendText(container, "p", `Change origin: ${detail.changeSource}`);
  if (detail.lastLifecycleEvent) {
    appendText(container, "p", `Last action: ${rosterLabel(detail.lastLifecycleEvent.action)} · ${
      detail.lastLifecycleEvent.actor || detail.lastLifecycleEvent.origin
    } · ${detail.lastLifecycleEvent.occurred_at}`);
  }
  const actionBar = appendText(container, "div", "", "health-roster-action-bar");
  if (actions.mutationAvailable) {
    for (const action of detail.allowedActions || []) {
      const button = appendText(actionBar, "button", ROSTER_ACTION_LABELS[action] || action);
      button.type = "button";
      button.disabled = actions.pending === true;
      button.addEventListener("click", () => actions.action?.(action, detail));
    }
  }
  const unavailableReason = detail.disabledActionReasons?.enroll;
  if (unavailableReason) {
    appendText(container, "p", unavailableReason === "observation-context-required"
      ? "Add to Roster requires a retained assessment context."
      : unavailableReason === "device-not-present-in-context"
        ? "Add to Roster is available only for a device observed in this assessment."
        : "Add to Roster is unavailable in the current context.",
    "health-roster-action-note");
  }
  const table = document.createElement("table");
  const body = table.createTBody();
  Object.entries(detail.fields).forEach(([field, fact]) => {
    const row = body.insertRow();
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = field;
    row.appendChild(heading);
    appendReadableValue(
      row.insertCell(), fact.freshness === "absent" ? "Absent"
        : `${JSON.stringify(fact.value)} · ${fact.freshness} · ${fact.confidence} · ${fact.sourceFile || "unknown source"}`,
    );
  });
  container.appendChild(table);
}

export async function fetchHealthSupport(networkId, signal) {
  const query = new URLSearchParams({ network: networkId, limit: "5", offset: "0" });
  const [capabilities, observations] = await Promise.all([
    healthRequest("api/health/capabilities", signal),
    healthRequest(`api/health/observations?${query}`, signal),
  ]);
  return { capabilities, observations };
}

export function formatAge(timestamp, parsedTimestamp = Date.parse(timestamp)) {
  if (!Number.isFinite(parsedTimestamp)) return "unknown";
  const elapsedSeconds = Math.max(0, Math.floor((Date.now() - parsedTimestamp) / 1000));
  if (elapsedSeconds < 60) return "just now";
  const units = [
    [86400, "day"],
    [3600, "hour"],
    [60, "minute"],
  ];
  const [seconds, label] = units.find(([unitSeconds]) => elapsedSeconds >= unitSeconds);
  const value = Math.floor(elapsedSeconds / seconds);
  return `${value} ${label}${value === 1 ? "" : "s"} ago`;
}

export function renderHealthStatus(container, model) {
  if (!container) return;
  container.replaceChildren();
  const isRefreshing = ["running", "cancelling"].includes(model.refreshStatus);
  const isAvailable = isRefreshing || model.loading || (!model.error && Boolean(model.assessment));
  container.toggleAttribute("hidden", !isAvailable);
  if (!isAvailable) return;
  if (isRefreshing) {
    appendText(container, "span", "Health: refreshing", "health-status-state is-loading");
    return;
  }
  if (model.refreshStatus === "cancelled") {
    appendText(container, "span", "Health: cancelled", "health-status-state");
    return;
  }
  if (model.refreshStatus === "unconfirmed") {
    appendText(container, "span", "Health: unconfirmed", "health-status-state");
    appendText(container, "span", model.refreshDetail, "health-status-detail");
    return;
  }
  if (model.refreshStatus === "error") {
    appendText(container, "span", "Health: failed", "health-status-state state-poor");
    appendText(container, "span", model.refreshDetail, "health-status-detail");
    return;
  }
  if (model.loading) {
    appendText(container, "span", "Health: loading", "health-status-state is-loading");
    return;
  }

  const assessment = model.assessment;
  const status = typeof assessment.status === "string" ? assessment.status.trim() : "";
  if (!status) {
    appendText(container, "span", "Health: unavailable", "health-status-state");
    return;
  }
  appendText(container, "span", "Health:", "health-status-label");
  appendText(
    container,
    "span",
    status,
    `health-status-state state-${status.toLowerCase()}`,
  );
  appendText(container, "span", assessment.completeness, "health-status-detail");
  const displayedAt = model.refreshedAt ?? assessment.observedAt;
  const parsedDisplayedAt = Date.parse(displayedAt);
  const time = appendText(container, "time", formatAge(displayedAt, parsedDisplayedAt), "health-status-detail");
  if (Number.isFinite(parsedDisplayedAt)) {
    time.dateTime = displayedAt;
    const observedAt = Date.parse(assessment.observedAt);
    time.title = model.refreshedAt && Number.isFinite(observedAt)
      ? `Health processed: ${new Date(parsedDisplayedAt).toLocaleString()}; assessment observed: ${new Date(observedAt).toLocaleString()}`
      : new Date(parsedDisplayedAt).toLocaleString();
  }
}

export function findingMatches(group, filters) {
  const effectiveScope = group.scope === "observation" ? "network" : group.scope;
  return (filters.status === "all" || group.status === filters.status) &&
    (filters.scope === "all" || effectiveScope === filters.scope) &&
    (filters.evidenceKind === "all" || group.findings.some(
      (finding) => finding.evidenceKind === filters.evidenceKind,
    ));
}

function uniqueValues(values) {
  return [...new Set(values.filter((value) => value !== null && value !== undefined && value !== ""))];
}

function boundedValueLabel(values) {
  if (values.length === 0) return "Not specified";
  if (values.length === 1) return values[0];
  return "Mixed";
}

function projectAffected(group) {
  if (group.scope === "relationship") {
    const count = uniqueValues(group.relationshipIds || []).length;
    if (count > 0) return { kind: "relationship", count, label: `${count} relationship${count === 1 ? "" : "s"}` };
  }
  if (group.scope === "device") {
    const count = uniqueValues(group.deviceIds || []).length;
    if (count > 0) return { kind: "device", count, label: `${count} device${count === 1 ? "" : "s"}` };
  }
  if (group.scope === "network") return { kind: "network", count: 1, label: "Network" };
  if (group.scope === "observation") return { kind: "observation", count: 1, label: "Observation" };
  const count = Number.isInteger(group.count) ? group.count : (group.findings || []).length;
  return { kind: "finding", count, label: `${count} finding${count === 1 ? "" : "s"}` };
}

function compareText(left, right) {
  return String(left ?? "").localeCompare(String(right ?? ""), undefined, { sensitivity: "base" });
}

function compareNumber(left, right) {
  return Number(left ?? 0) - Number(right ?? 0);
}

function comparePriority(left, right) {
  return compareNumber(HEALTH_STATUS_ORDER[left.status] ?? 99, HEALTH_STATUS_ORDER[right.status] ?? 99)
    || compareNumber(
      Math.min(...left.materialities.map((value) => HEALTH_MATERIALITY_ORDER[value] ?? 99), 99),
      Math.min(...right.materialities.map((value) => HEALTH_MATERIALITY_ORDER[value] ?? 99), 99),
    )
    || compareNumber(right.affected.count, left.affected.count);
}

export function compareHealthSummaryRows(left, right, sort = {}) {
  const column = sort.column ?? "priority";
  const direction = sort.direction === "descending" ? -1 : 1;
  let primary = 0;
  if (column === "priority") primary = comparePriority(left, right);
  else if (column === "status") {
    primary = compareNumber(HEALTH_STATUS_ORDER[left.status] ?? 99, HEALTH_STATUS_ORDER[right.status] ?? 99);
  } else if (column === "affected") primary = compareNumber(left.affected.count, right.affected.count);
  else if (column === "confidence") {
    primary = compareNumber(
      HEALTH_CONFIDENCE_ORDER[left.confidence] ?? 99,
      HEALTH_CONFIDENCE_ORDER[right.confidence] ?? 99,
    );
  } else if (column === "materiality") {
    primary = compareNumber(
      Math.min(...left.materialities.map((value) => HEALTH_MATERIALITY_ORDER[value] ?? 99), 99),
      Math.min(...right.materialities.map((value) => HEALTH_MATERIALITY_ORDER[value] ?? 99), 99),
    );
  } else if (column === "evidence") primary = compareText(left.evidenceLabel, right.evidenceLabel);
  else primary = compareText(left[column], right[column]);
  return (primary * direction)
    || compareNumber(left.catalogOrder, right.catalogOrder)
    || compareText(left.groupId, right.groupId);
}

export function projectVisibleHealthFindingGroups(groups) {
  return (groups || []).filter(
    ({ ruleId }) => !HEALTH_PRESENTATION_POLICY.suppressedRuleIds.has(ruleId),
  );
}

export function projectHealthSummaryRows(groups, options = {}) {
  const filters = {
    status: options.filters?.status ?? "all",
    scope: options.filters?.scope ?? "all",
    evidenceKind: options.filters?.evidenceKind ?? "all",
  };
  const view = options.view ?? "actionable";
  const rows = projectVisibleHealthFindingGroups(groups).map((group, catalogOrder) => {
    const findings = group.findings || [];
    const evidenceKinds = uniqueValues(findings.map((finding) => finding.evidenceKind));
    const materialities = uniqueValues(findings.map((finding) => finding.materiality));
    return {
      groupId: group.groupId,
      ruleId: group.ruleId,
      presentationVariant: group.presentationVariant ?? null,
      status: group.status,
      title: group.title,
      summary: findingSummary(group),
      scope: group.scope,
      confidence: group.confidence,
      evidenceKinds,
      evidenceLabel: boundedValueLabel(evidenceKinds),
      materialities,
      materialityLabel: boundedValueLabel(materialities),
      affected: projectAffected(group),
      rank: Math.max(...findings.map((finding) => Number(finding.rank) || 0), 0),
      catalogOrder,
      group,
    };
  }).filter((row) => {
    const inView = view === "all"
      || (view === "actionable" && ["poor", "moderate", "unknown"].includes(row.status))
      || (view === "going-well" && row.status === "strong");
    return inView && findingMatches(row.group, filters);
  });
  return rows.sort((left, right) => compareHealthSummaryRows(left, right, options.sort));
}

function sharedFindingValue(findings, key) {
  const values = uniqueValues(findings.map((finding) => finding[key]));
  return values.length === 1 ? values[0] : null;
}

function groupDeviceFindingItems(items, scope) {
  if (scope !== "device") return items;
  const grouped = new Map();
  items.forEach((item) => {
    const key = item.endpointId ? `device:${item.endpointId}` : `finding:${item.findingId}`;
    const sourceItems = grouped.get(key) || [];
    sourceItems.push(item);
    grouped.set(key, sourceItems);
  });
  return [...grouped.values()].map((sourceItems) => {
    const selected = sourceItems.find((item) => item.isExpanded);
    return {
      ...(selected || sourceItems[0]),
      sourceItems,
      isExpanded: Boolean(selected),
      ...(sourceItems.length > 1 ? {
        findingContext: sharedFindingValue(sourceItems.map((item) => item.finding), "summary"),
        highlightSummary: null,
      } : {}),
    };
  });
}

export function projectHealthFindingDetail(group, selectedFindingId = null, selectedEndpointId = null) {
  if (!projectVisibleHealthFindingGroups([group]).length) return null;
  const findings = group.findings || [];
  const row = projectHealthSummaryRows([group], { view: "all" })[0];
  const summary = findingSummary(group);
  const findingSummaryCounts = new Map();
  findings.forEach((finding) => {
    const findingSummaryText = typeof finding.summary === "string" ? finding.summary.trim() : "";
    if (findingSummaryText) {
      findingSummaryCounts.set(findingSummaryText, (findingSummaryCounts.get(findingSummaryText) || 0) + 1);
    }
  });
  const deviceFindingCounts = new Map();
  findings.forEach((finding) => {
    uniqueValues([
      ...(finding.deviceIds || []),
      ...(finding.endpoints || []).map(({ deviceId }) => deviceId),
    ]).forEach((deviceId) => {
      deviceFindingCounts.set(deviceId, (deviceFindingCounts.get(deviceId) || 0) + 1);
    });
  });
  const affectedDeviceIds = new Set(findings.flatMap((finding) => [
    ...(finding.deviceIds || []),
    ...(finding.endpoints || []).map(({ deviceId }) => deviceId),
  ]));
  const relatedDevices = new Map();
  const relatedDeviceIds = new Set();
  findings.forEach((finding) => {
    (finding.routerEndpoints || []).forEach((endpoint) => {
      relatedDevices.set(`${finding.findingId}\n${endpoint.deviceId}`, {
        ...endpoint,
        findingId: finding.findingId,
        association: "Router path evidence",
        summary: finding.summary,
      });
      relatedDeviceIds.add(endpoint.deviceId);
    });
  });
  (group.endpoints || []).forEach((endpoint) => {
    if (!affectedDeviceIds.has(endpoint.deviceId) && !relatedDeviceIds.has(endpoint.deviceId)) {
      relatedDevices.set(`\n${endpoint.deviceId}`, {
        ...endpoint,
        findingId: null,
        association: "Group endpoint",
        summary: group.summary,
      });
      relatedDeviceIds.add(endpoint.deviceId);
    }
  });
  return {
    groupId: group.groupId,
    heading: group.title,
    status: group.status,
    summary,
    scope: group.scope,
    confidence: group.confidence,
    evidenceLabel: row.evidenceLabel,
    materialityLabel: row.materialityLabel,
    affected: row.affected,
    sourceFindingCount: findings.length,
    shared: {
      whyItMatters: sharedFindingValue(findings, "whyItMatters"),
      action: sharedFindingValue(findings, "action"),
      verify: sharedFindingValue(findings, "verify"),
      sourceFiles: uniqueValues(findings.flatMap((finding) => finding.sourceFiles || [])).sort(),
    },
    relatedDevices: [...relatedDevices.values()],
    items: groupDeviceFindingItems(findings.flatMap((finding) => {
      const findingSummaryText = typeof finding.summary === "string" ? finding.summary.trim() : "";
      const endpointsById = new Map((finding.endpoints || []).map((endpoint) => [
        endpoint.deviceId, endpoint,
      ]));
      const endpointIds = uniqueValues([
        ...(finding.deviceIds || []),
        ...(finding.endpoints || []).map(({ deviceId }) => deviceId),
      ].filter((deviceId) => typeof deviceId === "string" && deviceId));
      const endpointEntries = endpointIds.map((deviceId) => {
        const endpoint = endpointsById.get(deviceId);
        return {
          findingId: finding.findingId,
          endpointId: deviceId,
          label: endpoint?.displayName || deviceId.replace(/^extaddr:/, ""),
          identityLabel: deviceId.replace(/^extaddr:/, ""),
          findingContext: endpointIds.length > 1 || (deviceFindingCounts.get(deviceId) || 0) > 1
            ? findingSummaryText
            : null,
          highlightSummary: findingSummaryText
            && findingSummaryText !== summary
            && findingSummaryCounts.get(findingSummaryText) === 1
            ? findingSummaryText
            : null,
          endpointIds: [deviceId],
          relationshipIds: [...(finding.relationshipIds || [])],
          evidenceRows: Object.entries(finding.evidence || {})
            .filter(([key]) => !["evidenceKind", "materiality", "presentationVariant"].includes(key)),
          isExpanded: finding.findingId === selectedFindingId
            && (selectedEndpointId === deviceId || (!selectedEndpointId && endpointIds.length === 1)),
          finding,
        };
      });
      if (endpointEntries.length > 0) return endpointEntries;
      return [{
        findingId: finding.findingId,
        endpointId: null,
        label: findingSummaryText,
        identityLabel: "",
        highlightSummary: null,
        endpointIds: [],
        relationshipIds: [...(finding.relationshipIds || [])],
        evidenceRows: Object.entries(finding.evidence || {})
          .filter(([key]) => !["evidenceKind", "materiality", "presentationVariant"].includes(key)),
        isExpanded: finding.findingId === selectedFindingId && !selectedEndpointId,
        finding,
      }];
    }), group.scope),
  };
}

export function toggleHealthFindingSelection(selectedFindingId, findingId) {
  return selectedFindingId === findingId ? null : findingId;
}

export function toggleHealthFindingEndpointSelection(
  selectedFindingId, selectedEndpointId, findingId, endpointId,
) {
  if (selectedFindingId === findingId && selectedEndpointId === endpointId) {
    return { findingId: null, endpointId: null };
  }
  return { findingId, endpointId };
}

export function reconcileHealthInsightsSelection(viewState, assessment) {
  const next = { ...viewState, assessmentId: assessment?.assessmentId ?? null };
  const group = projectVisibleHealthFindingGroups(assessment?.findingGroups).find(
    ({ groupId }) => groupId === viewState.selectedGroupId,
  );
  if (!group) {
    return {
      ...next, selectedGroupId: null, selectedFindingId: null, selectedEndpointId: null,
      detailsOpen: false,
    };
  }
  const selectedFinding = (group.findings || []).find(
    ({ findingId }) => findingId === viewState.selectedFindingId,
  );
  const selectedEndpointId = selectedFinding
    && uniqueValues([
      ...(selectedFinding.deviceIds || []),
      ...(selectedFinding.endpoints || []).map(({ deviceId }) => deviceId),
    ]).includes(viewState.selectedEndpointId)
    ? viewState.selectedEndpointId
    : null;
  return {
    ...next,
    selectedFindingId: selectedFinding ? viewState.selectedFindingId : null,
    selectedEndpointId,
  };
}

export function projectHealthFindingSections(groups, filters = {}) {
  const effectiveFilters = {
    status: filters.status ?? "all",
    scope: filters.scope ?? "all",
    evidenceKind: filters.evidenceKind ?? "all",
  };
  const matched = projectVisibleHealthFindingGroups(groups).filter(
    (group) => findingMatches(group, effectiveFilters),
  );
  return FINDING_SECTIONS.map((section) => ({
    ...section,
    groups: matched.filter((group) => section.statuses.has(group.status)),
  }));
}

function findingSummary(group) {
  if (group.ruleId !== "network.observed-link-quality-ratios") return group.summary;
  const evidence = group.findings[0]?.evidence;
  const lq3Ratio = evidence?.lq3Ratio;
  const lq1Ratio = evidence?.lq1Ratio;
  if (typeof lq3Ratio !== "number" || typeof lq1Ratio !== "number") return group.summary;
  const lq2Ratio = typeof evidence?.lq2Ratio === "number"
    ? evidence.lq2Ratio
    : Math.max(0, 1 - lq3Ratio - lq1Ratio);
  return `LQ3 is ${(lq3Ratio * 100).toFixed(1)}%; LQ2 is ${(lq2Ratio * 100).toFixed(1)}%; `
    + `LQ1 is ${(lq1Ratio * 100).toFixed(1)}% of observed links.`;
}

function numberedEndpointLabel({ deviceId, displayName }) {
  const canonicalAddress = deviceId.replace(/^extaddr:/, "");
  return displayName ? `${canonicalAddress} ${displayName}` : canonicalAddress;
}

function appendEndpointInspection(parent, endpoint, groupId, findingId, actions) {
  const row = document.createElement("li");
  appendText(row, "span", numberedEndpointLabel(endpoint));
  if (actions.canInspectDevice?.(endpoint.deviceId)) {
    const identity = endpoint.deviceId.replace(/^extaddr:/, "");
    appendDetailAction(row, "Inspect device", () => actions.inspectEndpoint?.(
      groupId, findingId, endpoint.deviceId,
    ), true, `Inspect ${endpoint.displayName || identity} (${identity})`);
  }
  parent.appendChild(row);
}

function appendRouterNames(details, group, actions) {
  const routers = group.findings.flatMap((finding) => finding.routerEndpoints || []);
  const uniqueRouters = [...new Map(routers.map((router) => [router.deviceId, router])).values()];
  appendText(details, "summary", `Show ${uniqueRouters.length} Router name${uniqueRouters.length === 1 ? "" : "s"}`);
  const names = document.createElement("ol");
  uniqueRouters.forEach((router) => appendEndpointInspection(
    names, router, group.groupId, null, actions,
  ));
  details.appendChild(names);
}

function appendRedundancyDevices(details, group, deviceType, actions) {
  appendText(
    details,
    "summary",
    `Show ${group.endpoints.length} ${deviceType}${group.endpoints.length === 1 ? "" : "s"}`,
  );
  const devices = document.createElement("ol");
  group.endpoints.forEach((endpoint) => appendEndpointInspection(
    devices, endpoint, group.groupId, null, actions,
  ));
  details.appendChild(devices);
}

function formatEvidenceValue(value) {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(3);
  if (Array.isArray(value)) return value.length > 0 ? value.join(", ") : "None observed";
  if (value && typeof value === "object") return JSON.stringify(value);
  return String(value ?? "Not observed");
}

function evidenceLabel(key) {
  return key.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/^./, (letter) => letter.toUpperCase());
}

function appendFindingEvidence(parent, finding) {
  appendText(parent, "p", finding.whyItMatters, "health-finding-impact");
  const metadata = document.createElement("dl");
  metadata.className = "health-finding-evidence";
  [
    ["Evidence kind", finding.evidenceKind],
    ["Materiality", finding.materiality],
    ["Confidence", finding.confidence],
  ].forEach(([label, value]) => {
    appendText(metadata, "dt", label);
    appendText(metadata, "dd", formatEvidenceValue(value));
  });
  Object.entries(finding.evidence || {})
    .filter(([key]) => !["evidenceKind", "materiality", "presentationVariant"].includes(key))
    .forEach(([key, value]) => {
      appendText(metadata, "dt", evidenceLabel(key));
      appendText(metadata, "dd", formatEvidenceValue(value));
    });
  parent.appendChild(metadata);
  appendText(parent, "p", `Action: ${finding.action}`, "health-finding-action-copy");
  appendText(parent, "p", `Verify: ${finding.verify}`, "health-finding-verify-copy");
  if (finding.sourceFiles?.length > 0) {
    appendText(parent, "p", `Sources: ${finding.sourceFiles.join(", ")}`, "health-finding-sources");
  }
}

function appendAttributedFindings(details, group, actions) {
  appendText(details, "summary", `Show ${group.count} attributed finding${group.count === 1 ? "" : "s"}`);
  const findings = document.createElement("ol");
  group.findings.forEach((finding) => {
    const child = document.createElement("li");
    if (finding.endpoints.length > 0) {
      const endpoints = document.createElement("ol");
      finding.endpoints.forEach((endpoint) => appendEndpointInspection(
        endpoints, endpoint, group.groupId, finding.findingId, actions,
      ));
      child.appendChild(endpoints);
      appendText(child, "span", finding.summary);
    } else {
      appendText(child, "strong", finding.summary);
    }
    appendFindingEvidence(child, finding);
    findings.appendChild(child);
  });
  details.appendChild(findings);
}

function appendFindingActions(item, group, actions) {
  const actionBar = document.createElement("div");
  actionBar.className = "health-finding-actions";
  const addAction = (label, action, enabled) => {
    if (!enabled) return;
    const button = appendText(actionBar, "button", label);
    button.type = "button";
    button.dataset.healthAction = action;
    button.title = label;
    button.addEventListener("click", () => actions[action]?.(group));
  };
  const availableTargets = actions.availableTargets?.(group) ?? group.deviceIds.length;
  const availableTopologyTargets = actions.availableTopologyTargets?.(group) ?? 0;
  addAction("Show in topology", "showTopology", availableTopologyTargets > 0);
  addAction("Show in table", "showTable", availableTargets > 0);
  addAction("Inspect device", "inspectDevice", group.deviceIds.length === 1 && availableTargets === 1);
  addAction("Compare endpoints", "compareEndpoints",
    group.deviceIds.length === 2 && availableTargets === 2 && availableTopologyTargets === 2);
  addAction("Apply related filter", "applyFilter", true);
  if (actionBar.childNodes.length > 0) item.appendChild(actionBar);
}

function renderFindingGroup(group, actions) {
  const item = document.createElement("li");
  item.className = `health-finding-group state-${group.status.toLowerCase()}`;
  appendText(item, "h3", group.title);
  appendText(item, "p", findingSummary(group));
  appendText(item, "p",
    `${group.count} finding${group.count === 1 ? "" : "s"} · ${group.scope} · ${group.confidence} confidence`,
    "health-finding-meta");
  if (group.endpoints.length > 0) {
    const endpoints = document.createElement("ol");
    endpoints.className = "health-finding-endpoints";
    const shownEndpoints = group.endpoints.slice(0, 8);
    shownEndpoints.forEach((endpoint) => appendEndpointInspection(
      endpoints, endpoint, group.groupId, null, actions,
    ));
    if (group.endpoints.length > shownEndpoints.length) {
      appendText(item, "p", `${group.endpoints.length - shownEndpoints.length} more devices not shown.`,
        "health-finding-endpoints-omitted");
    }
    item.appendChild(endpoints);
  }
  appendFindingActions(item, group, actions);
  const details = document.createElement("details");
  details.className = "health-finding-details";
  if (group.ruleId === "network.current-path-redundancy") {
    appendRouterNames(details, group, actions);
    item.appendChild(details);
    return item;
  }
  if (group.ruleId === "network.router-redundancy") {
    appendRedundancyDevices(details, group, "Router", actions);
    item.appendChild(details);
    return item;
  }
  if (group.ruleId === "network.border-router-redundancy") {
    appendRedundancyDevices(details, group, "Border Router", actions);
    item.appendChild(details);
    return item;
  }
  appendAttributedFindings(details, group, actions);
  item.appendChild(details);
  return item;
}

function coverageCount(value) {
  return Number.isInteger(value) && value >= 0 ? String(value) : "unknown";
}

function coverageNoun(value, singular, plural) {
  return value === 1 ? singular : plural;
}

function renderRestDiagnosticCoverage(container, coverage, viewState, actions) {
  const recovery = coverage?.restDiagnostics;
  const crossSource = coverage?.restChildTableCoverage;
  if ((!recovery || typeof recovery !== "object") && (!crossSource || typeof crossSource !== "object")) return;
  const summary = recovery?.summary;
  const details = document.createElement("details");
  details.className = "health-rest-coverage";
  details.open = viewState.restCoverageOpen === true;
  details.addEventListener("toggle", () => actions.restCoverageOpen?.(details.open));
  const counts = summary && typeof summary === "object"
    ? `${coverageCount(summary.recoveredChildren)} recovered ${
      coverageNoun(summary.recoveredChildren, "child", "children")}, ${
      coverageCount(summary.recoveredRouters)} recovered ${
      coverageNoun(summary.recoveredRouters, "router", "routers")} · ${
      coverageCount(summary.notProvidedDevices)} ${
      coverageNoun(summary.notProvidedDevices, "device", "devices")} with fields not provided · ${
      coverageCount(summary.unavailableDevices)} ${
      coverageNoun(summary.unavailableDevices, "device", "devices")} with unavailable fields`
    : "Counts unavailable";
  appendText(details, "summary", `REST diagnostic coverage: ${counts}`);
  appendText(details, "p",
    "Coverage describes returned evidence, not health findings. Not requested does not mean unsupported.");
  const devices = Array.isArray(recovery?.devices) ? recovery.devices : [];
  if (devices.length) {
    const list = document.createElement("ul");
    list.className = "health-rest-coverage-devices";
    devices.forEach((device) => {
      if (!device || typeof device !== "object") return;
      const item = document.createElement("li");
      const identity = typeof device.extAddress === "string" ? device.extAddress : "Unknown device";
      const context = [device.rloc16, device.role, device.recoveryKind]
        .filter((value) => typeof value === "string" && value);
      appendText(item, "strong", [identity, ...context].join(" · "));
      const fields = device.fields && typeof device.fields === "object" && !Array.isArray(device.fields)
        ? Object.entries(device.fields).sort(([left], [right]) => left.localeCompare(right))
        : [];
      const availability = [
        ["present", "Present"], ["not-provided", "Not provided"],
        ["unavailable", "Unavailable"], ["not-requested", "Not requested"],
      ];
      availability.forEach(([state, label]) => {
        const names = fields.filter(([, field]) => field?.availability === state).map(([name, field]) => (
          state === "unavailable" && typeof field.reason === "string" && field.reason
            ? `${name} (${field.reason})` : name
        ));
        if (names.length) appendText(item, "p", `${label}: ${names.join(", ")}`);
      });
      list.appendChild(item);
    });
    details.appendChild(list);
  } else if (recovery) {
    appendText(details, "p", "No per-device recovery details retained.");
  }
  const unresolved = Array.isArray(recovery?.unresolved) ? recovery.unresolved : [];
  if (unresolved.length) {
    appendText(details, "h4", "Unresolved diagnostic targets");
    const list = document.createElement("ul");
    unresolved.forEach((target) => {
      if (!target || typeof target !== "object") return;
      const device = typeof target.deviceId === "string" && target.deviceId ? `${target.deviceId}: ` : "";
      const reason = typeof target.reasonCode === "string" ? target.reasonCode : "unknown reason";
      appendText(list, "li", `${device}${reason}`);
    });
    details.appendChild(list);
  }
  const routers = Array.isArray(crossSource?.routers) ? crossSource.routers : [];
  if (routers.length) {
    appendText(details, "h4", "Multi-source REST child-table coverage");
    if (typeof crossSource.networkInstance === "string") {
      appendText(details, "p", `Network: ${crossSource.networkInstance}`);
    }
    const list = document.createElement("ul");
    list.className = "health-rest-coverage-routers";
    routers.forEach((router) => {
      if (!router || typeof router !== "object") return;
      const item = document.createElement("li");
      const identity = [router.extAddress, router.rloc16]
        .filter((value) => typeof value === "string" && value).join(" · ") || "Unknown router";
      appendText(item, "strong", `${identity} · ${coverageCount(router.childCount)} ${
        coverageNoun(router.childCount, "child", "children")} · ${
        coverageCount(router.resolvedChildCount)} identities matched`);
      const cliFiles = Array.isArray(router.cliFiles)
        ? router.cliFiles.filter((value) => typeof value === "string").join(", ") : "";
      appendText(item, "p", `CLI: ${cliFiles || "unknown file"} · ${
        router.cliSourceObservedAt || "unknown time"} · ${router.cliTimeProvenance || "unknown time provenance"}`);
      appendText(item, "p", `REST: ${router.restFile || "unknown file"} · ${
        router.restDiagnosticId || "unknown diagnostic"} · ${router.restSourceObservedAt || "unknown time"}`);
      for (const [label, digests] of [["Input SHA-256", router.inputDigests], ["Scope SHA-256", router.scopeDigests]]) {
        if (!digests || typeof digests !== "object" || Array.isArray(digests)) continue;
        Object.entries(digests).sort(([left], [right]) => left.localeCompare(right)).forEach(([name, value]) => {
          if (typeof value === "string") appendText(item, "p", `${label} ${name}: ${value}`, "health-rest-coverage-digest");
        });
      }
      list.appendChild(item);
    });
    details.appendChild(list);
  }
  container.appendChild(details);
}

function renderHealthAssessmentSummary(container, model, viewState, actions) {
  container.replaceChildren();
  const assessment = model.assessment;
  const visibleGroups = projectVisibleHealthFindingGroups(assessment.findingGroups);
  const allFindings = visibleGroups.flatMap((group) => group.findings || []);
  const header = document.createElement("div");
  header.className = "health-assessment-header";
  appendText(header, "span",
    `${visibleGroups.length} finding groups · ${allFindings.length} attributed findings`);
  container.appendChild(header);

  const affectedDevices = new Set(allFindings.flatMap((finding) => finding.deviceIds || [])).size;
  const affectedRelationships = new Set(
    allFindings.flatMap((finding) => finding.relationshipIds || []),
  ).size;
  const populations = document.createElement("p");
  populations.className = "health-population-summary";
  const populationParts = [];
  populationParts.push(`${affectedDevices} affected identities`);
  populationParts.push(`${affectedRelationships} affected relationships`);
  populations.textContent = populationParts.join(" · ");
  container.appendChild(populations);

  const pillarHeading = appendText(container, "h3", "Dataset Evidence Pillars", "health-coverage-heading");
  const pillars = document.createElement("dl");
  pillars.className = "health-coverage-pillars";
  pillars.setAttribute("aria-labelledby", pillarHeading.id = "health-coverage-heading");
  HEALTH_PRESENTATION_POLICY.visiblePillars.forEach((pillar) => {
    const label = PILLAR_LABELS[pillar];
    const item = document.createElement("div");
    item.className = "health-coverage-pillar";
    const name = appendText(item, "dt", label);
    name.title = PILLAR_TOOLTIPS[pillar];
    const capability = assessment.coverage?.pillars?.[pillar] ?? "missing";
    const observed = assessment.coverage?.observedPillars?.[pillar];
    const status = observed?.state ?? capability;
    const value = appendText(item, "dd", "", `health-coverage-state state-${status}`);
    appendText(value, "span", COVERAGE_STATUS_GLYPHS[status] ?? "?", "health-coverage-glyph");
    appendText(value, "span", status.replace(/^./, (letter) => letter.toUpperCase()), "health-coverage-state-label");
    if (capability !== status) appendText(value, "small", `Dataset: ${capability}`, "health-coverage-capability");
    const reasons = Array.isArray(observed?.reasons) ? observed.reasons.join(" ") : "";
    value.title = [
      COVERAGE_STATUS_TOOLTIPS[status] ?? `Coverage status: ${status}.`,
      `Dataset capability: ${capability}.`,
      reasons,
    ].filter(Boolean).join(" ");
    pillars.appendChild(item);
  });
  container.appendChild(pillars);
  renderRestDiagnosticCoverage(container, assessment.coverage, viewState, actions);

  if (model.capabilities && model.observations) {
    appendText(container, "p",
      `History: ${model.capabilities.observationCount} observations · ${model.capabilities.expectedRosterCount} expected devices`,
      "health-history-summary");
  }
  if (assessment.evaluationContextComplete === false) {
    const unavailable = Array.isArray(assessment.unavailableEvaluationDomains)
      ? assessment.unavailableEvaluationDomains.join(", ")
      : "";
    appendText(
      container,
      "p",
      `Some evaluation context is unavailable${unavailable ? `: ${unavailable}` : ""}.`,
      "health-context-gap-summary",
    );
  }
  if (assessment.migration) {
    appendText(
      container,
      "p",
      `Replayed from retained history (source ${assessment.migration.sourceAssessmentId}); migration does not certify network health.`,
      "health-migration-summary",
    );
  }
}

const HEALTH_TABLE_COLUMNS = Object.freeze([
  { id: "status", label: "Status", className: "health-col-status" },
  { id: "title", label: "Finding", className: "health-col-finding" },
  { id: "affected", label: "Affected", className: "health-col-affected" },
  { id: "scope", label: "Scope", className: "health-col-secondary" },
  { id: "confidence", label: "Confidence", className: "health-col-secondary" },
  { id: "evidence", label: "Evidence", className: "health-col-secondary" },
]);

function nextSort(currentSort, column) {
  if (currentSort.column !== column) return { column, direction: "ascending" };
  return { column, direction: currentSort.direction === "ascending" ? "descending" : "ascending" };
}

function appendHealthSummaryRow(body, row, viewState, actions) {
  const tableRow = document.createElement("tr");
  tableRow.className = `health-summary-row state-${row.status}`;
  tableRow.dataset.groupId = row.groupId;
  tableRow.classList.toggle("is-selected", row.groupId === viewState.selectedGroupId);
  tableRow.addEventListener("click", () => actions.selectGroup?.(row.groupId));
  appendText(tableRow, "td", row.status.replace(/^./, (letter) => letter.toUpperCase()),
    "health-col-status table-health-status").classList.add(`state-${row.status}`);
  const findingCell = document.createElement("td");
  findingCell.className = "health-col-finding";
  const button = appendText(findingCell, "button", row.title, "health-finding-select");
  button.type = "button";
  button.dataset.groupId = row.groupId;
  button.setAttribute("aria-label", `${row.title}, ${row.status}, ${row.affected.label}`);
  if (row.groupId === viewState.selectedGroupId) button.setAttribute("aria-current", "true");
  if (row.summary) appendText(findingCell, "span", row.summary, "health-finding-row-summary");
  tableRow.appendChild(findingCell);
  appendText(tableRow, "td", row.affected.label, "health-col-affected");
  appendText(tableRow, "td", row.scope, "health-col-secondary");
  appendText(tableRow, "td", row.confidence, "health-col-secondary");
  appendText(tableRow, "td", row.evidenceLabel, "health-col-secondary");
  body.appendChild(tableRow);
}

export function renderHealthInsights(container, model, viewState = {}, actions = {}) {
  if (!container) return;
  const focusedSortColumn = document.activeElement?.dataset?.healthSortColumn;
  const summary = container.querySelector("#health-insights-evidence");
  const table = container.querySelector("#health-finding-table");
  const tableWrap = container.querySelector("#health-finding-table-wrap");
  const empty = container.querySelector("#health-insights-empty");
  if (!summary || !table || !tableWrap || !empty) return;
  summary.replaceChildren();
  table.tHead?.replaceChildren();
  table.tBodies[0]?.replaceChildren();
  tableWrap.hidden = true;
  empty.replaceChildren();
  if (model.loading && !model.assessment) {
    appendText(empty, "p", "Loading processed health assessment…", "network-insights-empty");
    return;
  }
  if (!model.assessment) {
    appendText(empty, "p", model.error || "Health assessment unavailable.", "network-insights-empty");
    return;
  }

  renderHealthAssessmentSummary(summary, model, viewState, actions);
  if (model.error) {
    appendText(empty, "p", `Latest refresh failed: ${model.error}`, "network-insights-empty error");
  }
  const rows = projectHealthSummaryRows(model.assessment.findingGroups || [], viewState);
  const headRow = document.createElement("tr");
  HEALTH_TABLE_COLUMNS.forEach((column) => {
    const heading = document.createElement("th");
    heading.scope = "col";
    heading.className = column.className;
    const button = appendText(heading, "button", column.label, "health-sort-button");
    button.type = "button";
    button.dataset.healthSortColumn = column.id;
    button.addEventListener("click", () => actions.changeSort?.(nextSort(viewState.sort || {}, column.id)));
    if (viewState.sort?.column === column.id) {
      heading.setAttribute("aria-sort", viewState.sort.direction ?? "ascending");
      appendText(button, "span", viewState.sort.direction === "descending" ? "▼" : "▲", "health-sort-icon");
    }
    headRow.appendChild(heading);
  });
  table.tHead.appendChild(headRow);
  rows.forEach((row) => appendHealthSummaryRow(table.tBodies[0], row, viewState, actions));
  if (rows.length === 0) {
    appendText(empty, "p",
      "0 finding groups · 0 attributed findings match the selected health filters.",
      "network-insights-empty");
  } else {
    tableWrap.hidden = false;
    const sortLabel = `${viewState.sort?.column ?? "priority"} ${
      viewState.sort?.direction ?? "ascending"}`;
    const attributedFindings = rows.reduce((total, row) => total
      + (Number.isInteger(row.group?.count) ? row.group.count : (row.group?.findings || []).length), 0);
    appendText(empty, "p",
      `${rows.length} finding group${rows.length === 1 ? "" : "s"} shown · ${
        attributedFindings} attributed finding${attributedFindings === 1 ? "" : "s"} · sorted by ${sortLabel}`,
      "health-table-footer");
  }
  if (focusedSortColumn) {
    const sortButton = Array.from(table.querySelectorAll("button[data-health-sort-column]"))
      .find((button) => button.dataset.healthSortColumn === focusedSortColumn);
    sortButton?.focus?.({ preventScroll: true });
  }
}

function appendDetailAction(parent, label, action, enabled = true, ariaLabel = null, focusKey = null) {
  if (!enabled) return;
  const button = appendText(parent, "button", label);
  button.type = "button";
  if (ariaLabel) button.setAttribute("aria-label", ariaLabel);
  if (focusKey) button.dataset.healthFocusKey = focusKey;
  button.addEventListener("click", action);
  return button;
}

function appendSharedDetailSection(parent, heading, value) {
  if (!value) return;
  const section = document.createElement("section");
  section.className = "health-finding-detail-section";
  appendText(section, "h3", heading);
  appendText(section, "p", value);
  parent.appendChild(section);
}

export function renderHealthFindingDetails(container, model, actions = {}) {
  if (!container) return;
  container.replaceChildren();
  if (!model) {
    appendText(container, "p", "Select a finding group to inspect its evidence.", "network-insights-empty");
    return;
  }

  renderHealthFindingHeader(container, model);
  renderHealthFindingInvestigation(container, model, actions);
  renderHealthFindingAffectedItems(container, model, actions);
  renderHealthFindingRelatedDevices(container, model, actions);
  renderHealthFindingSources(container, model);
}

function renderHealthFindingHeader(container, model) {
  appendText(container, "p", model.summary, "health-finding-detail-summary");
  const priority = document.createElement("div");
  priority.className = "health-finding-detail-priority";
  const statusClass = String(model.status || "").toLowerCase().replace(/[^a-z0-9-]/g, "");
  appendText(priority, "span", model.status, `health-finding-detail-status state-${statusClass}`);
  const affectedLabel = model.scope === "device" && model.sourceFindingCount > model.affected.count
    ? `${model.affected.label} · ${model.sourceFindingCount} source findings`
    : model.affected.label;
  appendText(priority, "span", affectedLabel, "health-finding-detail-count");
  container.appendChild(priority);

  const metadata = document.createElement("div");
  metadata.className = "health-finding-detail-meta";
  [model.scope, `${model.confidence} confidence`, model.evidenceLabel, model.materialityLabel]
    .filter(Boolean)
    .forEach((value) => appendText(metadata, "span", value));
  container.appendChild(metadata);

  appendSharedDetailSection(
    container,
    "Why it matters",
    model.shared.whyItMatters || "Varies by affected item.",
  );

  appendSharedDetailSection(container, "Recommended action", model.shared.action || "Varies by affected item.");
  appendSharedDetailSection(container, "Verify", model.shared.verify || "Varies by affected item.");
}

function renderHealthFindingInvestigation(container, model, actions) {
  const investigation = document.createElement("section");
  investigation.className = "health-finding-detail-section health-finding-investigation";
  appendText(investigation, "h3", "Investigate");
  const actionBar = document.createElement("div");
  actionBar.className = "health-finding-actions";
  if (actions.groupDeviceCount > 1) {
    appendText(investigation, "p",
      `${actions.availableTargets} of ${actions.groupDeviceCount} affected devices are available in the current dataset/network. `
      + `${actions.availableTopologyTargets} of ${actions.groupDeviceCount} are represented in topology. `
      + "Table navigation selects the first available device. "
      + "Stored-only devices are excluded.",
      "health-finding-navigation-note");
  }
  appendDetailAction(actionBar, "Show in topology", () => actions.showTopology?.(model.groupId),
    actions.availableTopologyTargets > 0);
  appendDetailAction(
    actionBar,
    actions.groupDeviceCount > 1 ? "Show first available in table" : "Show in table",
    () => actions.showTable?.(model.groupId),
    actions.availableTargets > 0);
  appendDetailAction(actionBar, "Compare endpoints", () => actions.compareEndpoints?.(model.groupId),
    actions.groupDeviceCount === 2
      && actions.availableTargets === 2
      && actions.availableTopologyTargets === 2);
  appendDetailAction(actionBar, "Apply related filter", () => actions.applyFilter?.(model.groupId));
  if (actionBar.childNodes.length > 0) {
    investigation.appendChild(actionBar);
    container.appendChild(investigation);
  }
}

function renderHealthFindingAffectedItems(container, model, actions) {
  const affectedSection = document.createElement("section");
  affectedSection.className = "health-finding-detail-section";
  appendText(affectedSection, "h3", "Affected items");
  const list = document.createElement("ol");
  list.className = "health-affected-list";
  model.items.forEach((item) => {
    const sourceItems = item.sourceItems || [item];
    const sourceFindingLabel = sourceItems.length > 1 ? `${sourceItems.length} source findings` : "";
    const listItem = document.createElement("li");
    listItem.className = "health-affected-item";
    const selectButton = document.createElement("button");
    selectButton.className = "health-affected-select";
    selectButton.type = "button";
    selectButton.dataset.findingId = item.findingId;
    selectButton.setAttribute("aria-expanded", String(item.isExpanded));
    const endpointId = item.endpointId ?? item.endpointIds[0] ?? null;
    const identityLabel = item.identityLabel || endpointId?.replace(/^extaddr:/, "") || "";
    const entryId = `${item.findingId}-${endpointId ?? "finding"}`;
    const detailId = `health-affected-details-${encodeURIComponent(entryId)}`;
    selectButton.setAttribute("aria-controls", detailId);
    const endpointContext = identityLabel ? `Device ID ${identityLabel}.` : "";
    const findingContext = item.findingContext ? `Finding: ${item.findingContext}.` : "";
    selectButton.setAttribute("aria-label", [
      item.label, endpointContext, sourceFindingLabel, findingContext, item.highlightSummary,
    ].filter(Boolean).join(" "));
    if (endpointId) selectButton.dataset.deviceId = endpointId;
    selectButton.addEventListener("click", () => actions.selectFinding?.(
      item.findingId, endpointId,
    ));

    const buttonCopy = document.createElement("span");
    buttonCopy.className = "health-affected-copy";
    appendText(buttonCopy, "span", item.label, "health-affected-label");
    if (identityLabel) {
      appendText(buttonCopy, "span", `Device ID ${identityLabel}`, "health-affected-identity");
    }
    if (sourceFindingLabel) {
      appendText(buttonCopy, "span", sourceFindingLabel, "health-affected-summary");
    }
    if (item.highlightSummary) {
      appendText(buttonCopy, "span", item.highlightSummary, "health-affected-summary");
    }
    if (item.findingContext) {
      appendText(buttonCopy, "span", `Finding: ${item.findingContext}`, "health-affected-summary");
    }
    selectButton.appendChild(buttonCopy);
    const chevron = appendText(selectButton, "span", "", "health-affected-chevron");
    chevron.setAttribute("aria-hidden", "true");
    listItem.appendChild(selectButton);

    const details = document.createElement("div");
    details.id = detailId;
    details.className = "health-affected-details";
    details.hidden = !item.isExpanded;
    if (item.isExpanded) {
      sourceItems.forEach((sourceItem, index) => {
        let evidenceContainer = details;
        if (sourceItems.length > 1) {
          evidenceContainer = document.createElement("section");
          evidenceContainer.className = "health-source-finding";
          evidenceContainer.dataset.findingId = sourceItem.findingId;
          const sources = sourceItem.finding.sourceFiles || [];
          appendText(evidenceContainer, "h4",
            sources.length > 0 ? `Source: ${sources.join(", ")}` : `Source finding ${index + 1}`);
          if (sourceItem.finding.summary) {
            appendText(evidenceContainer, "p", sourceItem.finding.summary, "health-affected-summary");
          }
          details.appendChild(evidenceContainer);
        }
        const evidence = document.createElement("dl");
        evidence.className = "health-finding-evidence health-affected-evidence";
        sourceItem.evidenceRows.forEach(([key, value]) => {
          appendText(evidence, "dt", evidenceLabel(key));
          appendText(evidence, "dd", formatEvidenceValue(value));
        });
        evidenceContainer.appendChild(evidence);
        if (!model.shared.whyItMatters && sourceItem.finding.whyItMatters) {
          appendText(evidenceContainer, "p", `Why it matters: ${sourceItem.finding.whyItMatters}`);
        }
        if (!model.shared.action && sourceItem.finding.action) {
          appendText(evidenceContainer, "p", `Action: ${sourceItem.finding.action}`);
        }
        if (!model.shared.verify && sourceItem.finding.verify) {
          appendText(evidenceContainer, "p", `Verify: ${sourceItem.finding.verify}`);
        }
      });
      if (endpointId && actions.inspectableDeviceIds?.has(endpointId)) {
        const focusKey = `finding-inspect:${item.findingId}:${endpointId}`;
        appendDetailAction(details, "Inspect device", () => actions.inspectDevice?.(
          endpointId, item.findingId, endpointId, focusKey,
        ), true, `Inspect ${item.label} (${identityLabel})`, focusKey);
      }
      if (actions.mutationAvailable && endpointId
          && item.finding.scope === "device") {
        const deviceId = endpointId;
        const allowedActions = actions.rosterActionsByDevice?.get(deviceId) || [];
        if (allowedActions.includes("enroll")) {
          appendDetailAction(details, "Add to Roster", () => actions.rosterAction?.(
            "enroll", deviceId, item.findingId,
          ));
        }
        if (item.finding.ruleId === "device.offline"
            && allowedActions.includes("mark-offline")) {
          appendDetailAction(details, "Mark Offline", () => actions.rosterAction?.(
            "mark-offline", deviceId, item.findingId,
          ));
        }
        const actionError = actions.rosterActionErrors?.get(deviceId);
        if (actionError) {
          appendText(details, "p", `Stored device actions unavailable: ${actionError}`, "error");
        }
      }
    }
    listItem.appendChild(details);
    list.appendChild(listItem);
  });
  affectedSection.appendChild(list);
  container.appendChild(affectedSection);
}

function renderHealthFindingRelatedDevices(container, model, actions) {
  if ((model.relatedDevices || []).length > 0) {
    const relatedSection = document.createElement("section");
    relatedSection.className = "health-finding-detail-section";
    appendText(relatedSection, "h3", "Related devices");
    const relatedList = document.createElement("ol");
    relatedList.className = "health-related-devices";
    const shownDevices = model.relatedDevices.slice(0, 8);
    shownDevices.forEach((device) => {
      const entry = document.createElement("li");
      const identity = device.deviceId.replace(/^extaddr:/, "");
      const copy = document.createElement("div");
      appendText(copy, "strong", device.displayName || identity);
      appendText(copy, "span", `Device ID ${identity}`, "health-affected-identity");
      appendText(copy, "span", device.association, "health-related-device-association");
      if (device.summary) appendText(copy, "span", device.summary, "health-affected-summary");
      entry.appendChild(copy);
      if (actions.inspectableDeviceIds?.has(device.deviceId)) {
        const focusKey = `related-inspect:${model.groupId}:${device.findingId || "group"}:${device.deviceId}`;
        const inspect = appendDetailAction(
          entry,
          "Inspect device",
          () => actions.inspectRelatedDevice?.(model.groupId, device.findingId, device.deviceId, focusKey),
          true,
          `Inspect ${device.displayName || identity} (${identity})`,
          focusKey,
        );
        inspect.className = "health-related-device-inspect";
        inspect.dataset.deviceId = device.deviceId;
        if (device.findingId) inspect.dataset.findingId = device.findingId;
      }
      relatedList.appendChild(entry);
    });
    relatedSection.appendChild(relatedList);
    if (model.relatedDevices.length > shownDevices.length) {
      appendText(relatedSection, "p",
        `${model.relatedDevices.length - shownDevices.length} more related devices not shown.`,
        "health-finding-endpoints-omitted");
    }
    container.appendChild(relatedSection);
  }
}

function renderHealthFindingSources(container, model) {
  if (model.shared.sourceFiles.length > 0) {
    appendSharedDetailSection(container, "Sources", model.shared.sourceFiles.join(", "));
  }
}

export function projectFindingDeviceAvailability(currentDeviceIds, storedDeviceIds) {
  return {
    availableTargets: currentDeviceIds.size,
    inspectableDeviceIds: new Set([...currentDeviceIds, ...storedDeviceIds]),
  };
}

export function exportHealthAssessment(assessment) {
  if (!assessment) return;
  const blob = new Blob([`${JSON.stringify(assessment, null, 2)}\n`], {
    type: "application/json",
  });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `td-health-${assessment.datasetId}-${assessment.assessmentId.replaceAll(":", "-")}.json`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

export function renderDeviceHealth(container, model, actions = {}) {
  if (!container) return;
  container.replaceChildren();
  if (model.loading) {
    appendText(container, "p", "Loading device health…", "device-insights-empty");
    return;
  }
  if (model.error || !model.device) {
    appendText(container, "p", model.error || "No processed health findings for this device.", "device-insights-empty");
    return;
  }
  appendText(container, "h3", model.device.displayName, "device-insights-title");
  appendText(container, "p",
    `${model.device.role || "Unknown role"}${model.device.isBorderRouter ? " · Border Router" : ""}`,
    "health-finding-meta");
  if (model.assessment) {
    appendText(
      container,
      "p",
      `${model.assessment.completeness} assessment · ${model.assessment.confidence} confidence · ${formatAge(model.assessment.observedAt)}`,
      "health-finding-meta",
    );
  }
  if (model.device.findings.length === 0) {
    appendText(container, "p", "No attributed findings in this assessment.", "device-insights-empty");
    return;
  }
  const groups = model.device.findings.map((finding) => ({
    ...finding,
    count: 1,
    deviceIds: finding.deviceIds || [model.device.deviceId],
    relationshipIds: finding.relationshipIds || [],
    endpoints: finding.endpoints || [],
    findings: [finding],
  }));
  projectHealthFindingSections(groups).forEach((section) => {
    if (section.groups.length === 0) return;
    const sectionElement = document.createElement("section");
    sectionElement.className = `device-health-section health-finding-section-${section.id}`;
    appendText(sectionElement, "h4", section.title);
    const list = document.createElement("ul");
    list.className = "device-insights-list";
    section.groups.forEach((group) => {
      const finding = group.findings[0];
      const item = document.createElement("li");
      item.className = `device-insight-item state-${finding.status.toLowerCase()}`;
      appendText(item, "strong", finding.title);
      appendText(item, "p", finding.summary);
      appendFindingEvidence(item, finding);
      appendFindingActions(item, group, actions);
      list.appendChild(item);
    });
    sectionElement.appendChild(list);
    container.appendChild(sectionElement);
  });
}