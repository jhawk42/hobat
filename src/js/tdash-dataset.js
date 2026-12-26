import { getDatasetCatalog, resolveDataset } from "./tdash-dataset-registry.js";
import { MERGE_STRATEGIES } from "./tdash-constants.js";
import {
  toText,
  isPlainObject,
  canonicalIdText,
  getCanonicalExtaddr,
  getCanonicalOmrIpv6Address,
  getCanonicalRloc16,
  normalizeRowMergeAliases,
  normalizeDatasetPayload,
} from "./tdash-utils.js";
import {
  normalizeRows,
  withRowProvenance,
  mergeRowsByRloc16,
  mergeRowsByIdentity,
} from "./tdash-merge.js";
import { isPlaceholderOmrAddress } from "./tdash-device-fields.js";
import { buildDeviceProjections } from "./tdash-device-projection.js";
import { trackedFetch } from "./tdash-activity.js";

// ── Module-level state ────────────────────────────────────────────────────────

// export let — live binding: reassigning currentDataset inside this module
// is immediately visible to all importers (ES module semantics, not a copy).
export let currentDataset = null;
let acceptedDataset = null;

export function restoreLastKnownGoodDataset() {
  currentDataset = acceptedDataset;
  return currentDataset;
}

// Map<lowercased-extaddr-string, device_label-string> — loaded at startup
let staticExtaddrLabelMap = new Map();
let staticEuiOwners = new Map();

// per-file cache-header store (task 3.3)
// Map<filename, { maxAge: number, fetchedAt: number }>
const fileMaxAgeCache = new Map();

// force-fresh flag (DD-1 / task 3.6)
let _forceFresh = false;
// Only cache mode — send max-age = 365 days to use only cached files
let _onlyCache = false;
const _CACHE_ONLY_MAX_AGE_SECONDS = 365 * 24 * 60 * 60;
// delay after job completion before fetching file (for filesystem sync)
const _JOB_COMPLETION_WAIT_MS = 1000; // 1 second

// Phase 1 contract: cancellation behavior decisions used by UI and polling.
export const FETCH_CANCEL_SCOPE = "all-active-jobs-current-fetch";
export const FETCH_CANCEL_PARTIAL_RESULT_POLICY =
  "ignore-partial-keep-current-view";

const JOB_POLL_STATUS = Object.freeze({
  RUNNING: "running",
  CANCELLING: "cancelling",
  CANCELLED: "cancelled",
  DONE: "done",
  ERROR: "error",
});

// Rollout flag: default off. Enable via URL param ?progressiveFetch=1
// or localStorage key tdash.feature.progressiveFetch=true.
// This flag is used to gate the progressive fetch feature for datasets that support it.
const _FEATURE_PROGRESSIVE_FETCH_DEFAULT = true;

// Progressive mode applies only to datasets containing at least one of these files.
const _PROGRESSIVE_ROLLOUT_FILES = new Set([
  "td-otbr-cli-meshdiag-topology.json",
  "td-otbr-cli-meshdiag-router-neighbortables.json",
  "td-otbr-cli-meshdiag-router-childtables.json",
  "td-otbr-cli-networkdiag-fetch-all.json",
  "td-otbr-cli-networkdiag-multicast-network.json",
  "td-otbr-cli-networkdiag-multicast-nodes.json",
  "td-otbr-restapi-devices-fetch.json",
  "td-otbr-restapi-diagnostics-fetch-all.json",
  "td-otbr-restapi-mesh-diagnostics-fetch-all.json",
  "td-ha-matter-ws-devices-fetch-all.json",
  "td-ha-matter-ws-diagnostics-fetch-all.json",
  "td-ha-matter-ws-mesh-diagnostics-fetch-all.json",
  "td-ha-matter-ws-topology.json",
  "td-ha-matter-ws-dashboard.json",
  "td-mdns-scopes-thread.json",
  "td-mdns-scopes-br.json",
  "td-mdns-scopes-hap.json",
  "td-mdns-scopes-matter.json",
]);

const NORMALIZE_OPTIONS_MERGE_INTERNAL = Object.freeze({
  canonicalizeRouteContainer: false,
  dropLegacyRouteData: false,
});

const NORMALIZE_OPTIONS_CANONICAL_OUTPUT = Object.freeze({
  canonicalizeRouteContainer: true,
  dropLegacyRouteData: true,
});

const MATTER_FIELDS = Object.freeze([
  "deviceLabel", "nodeId", "matterId", "fabricId", "compressedFabricId",
  "fabricIndex", "vendorName", "vendorId", "vendorModel", "productId",
  "productLabel", "vendorSwVersion", "vendorSwVersionNumber",
  "vendorHwVersion", "vendorHwVersionNumber", "available", "isBridge",
  "dateCommissioned",
]);
const THREAD_ROLE_FACT_FIELDS = Object.freeze([
  "isBorderRouter", "isRouter", "isLeader", "isReed",
]);

function extractRawRows(payload) {
  return Array.isArray(payload) ? payload : [];
}

let _datasetLoadGeneration = 0;

function transformThreadWatchRows(payload, transform) {
  if (!Array.isArray(payload)) return payload;
  return payload.map((row) => {
    if (!isPlainObject(row) || !Object.hasOwn(row, "threadWatch")) return transform(row);
    const { threadWatch, ...canonical } = row;
    return { ...transform(canonical), threadWatch };
  });
}

function extractEnvelopeRows(payload, property) {
  if (Array.isArray(payload)) return payload;
  return isPlainObject(payload) && Array.isArray(payload[property])
    ? payload[property]
    : [];
}

function extractHaMatterWsTopology(payload) {
  if (Array.isArray(payload)) return payload;
  return isPlainObject(payload) && Array.isArray(payload.topology)
    ? payload.topology
    : [];
}

function addMatterProjection(row) {
  if (!isPlainObject(row)) return row;
  const matter = isPlainObject(row.matter) ? { ...row.matter } : {};
  const thread = isPlainObject(row.thread) ? row.thread : {};
  MATTER_FIELDS.forEach((field) => {
    if (matter[field] === undefined && row[field] !== undefined) {
      matter[field] = row[field];
    }
  });
  const projected = { ...row, matter };
  THREAD_ROLE_FACT_FIELDS.forEach((field) => {
    if (typeof row[field] !== "boolean" && typeof thread[field] === "boolean") {
      projected[field] = thread[field];
    }
  });
  return projected;
}

function extractProcessedEveRows(payload) {
  if (Array.isArray(payload)) {
    return payload.filter(isPlainObject).map((row) => ({ ...row }));
  }
  if (!isPlainObject(payload)) return [];

  return Object.entries(payload).flatMap(([key, value]) => {
    if (!isPlainObject(value)) return [];
    const row = { ...value };
    const keyIsRloc16 = /^0x[0-9a-f]{4}$/i.test(key);
    const omrIpv6Address = getCanonicalOmrIpv6Address(row);
    const hasCanonicalIdentity = getCanonicalRloc16(row)
      || getCanonicalExtaddr(row)
      || (omrIpv6Address && !isPlaceholderOmrAddress(omrIpv6Address));
    const keyMatchesEveId = canonicalIdText(row.id) === canonicalIdText(key);
    if (!keyIsRloc16 && !hasCanonicalIdentity && !keyMatchesEveId) return [];
    if (!hasCanonicalIdentity && keyIsRloc16) row.rloc16 = key;
    return [row];
  });
}

export function normalizeDatasetFilePayload(entry, _fileIndex, payload, options = {}) {
  if (entry?.source === "thread-watch") {
    return transformThreadWatchRows(payload, (row) =>
      normalizeDatasetPayload(row, { ...options, source: "thread-watch" }));
  }
  return normalizeDatasetPayload(payload, options);
}

export const ROW_EXTRACTORS = Object.freeze({
  "raw-array": extractRawRows,
  "eve-native": (payload) => extractEnvelopeRows(payload, "nodes"),
  "eve-processed": extractProcessedEveRows,
  "thread-tools-native": (payload) => extractEnvelopeRows(payload, "diagnostics"),
  "otbr-restapi": (payload) => extractEnvelopeRows(payload, "data"),
  "ha-matter-ws-diagnostics": (payload) => extractEnvelopeRows(payload, "diagnostics"),
  "ha-matter-ws-mesh-diagnostics": (payload) => extractEnvelopeRows(payload, "meshDiagnostics"),
  "ha-matter-ws-border-routers": (payload) => extractEnvelopeRows(payload, "borderRouters"),
  "ha-matter-ws-network-topology": (payload) => extractEnvelopeRows(payload?.topology, "nodes"),
  "ha-matter-ws-topology": extractHaMatterWsTopology,
});

export const MERGE_STRATEGY_HANDLERS = Object.freeze({
  [MERGE_STRATEGIES.none]: (groups) => groups[0] ?? [],
  [MERGE_STRATEGIES.byRloc16]: mergeRowsByRloc16,
  [MERGE_STRATEGIES.byIdentity]: mergeRowsByIdentity,
});

export function getDatasetAuxiliaryFiles(entry) {
  if (entry?.unified) return [];
  const optionalFiles = Array.isArray(entry?.optionalFiles) ? entry.optionalFiles : [];
  if (!["otbr-cli", "otbr-restapi"].includes(entry?.source)) return [...optionalFiles];
  const profiles = getDatasetCatalog().healthProfiles ?? {};
  const profileNames = entry.healthProfile && profiles[entry.healthProfile]
    ? [entry.healthProfile]
    : Object.keys(profiles).filter((name) => name.startsWith(`${entry.source}-`));
  const identityFiles = new Set(profileNames
    .map((name) => profiles[name]?.identityFile)
    .filter((filename) => typeof filename === "string" && filename));
  optionalFiles.forEach((filename) => identityFiles.add(filename));
  return [...identityFiles].filter((filename) => !(entry.files ?? []).includes(filename));
}

export function buildDatasetRows(entry, rawFiles, options = {}) {
  const loadedFileIndexes = [];
  rawFiles.forEach((file, index) => {
    if (file !== null && file !== undefined) loadedFileIndexes.push(index);
  });
  const loadedFiles = loadedFileIndexes.map((index) => entry.files[index]);
  if (loadedFileIndexes.length === 0) {
    return {
      rows: [],
      adaptorRows: [],
      loadedFiles,
      loadedFileIndexes,
    };
  }

  if (entry.source === "thread-watch") {
    const firstIndex = loadedFileIndexes[0];
    const generation = String(options.loadGeneration ?? "standalone");
    const rows = normalizeDatasetFilePayload(
      entry, firstIndex, extractRawRows(rawFiles[firstIndex]), NORMALIZE_OPTIONS_CANONICAL_OUTPUT,
    ).map((row, index) => ({
      ...withRowProvenance(isPlainObject(row) ? row : { row_index: index, value: row }, loadedFiles[0]),
      _threadWatchRowId: `tw:${generation}:${index}`,
    })).filter((row) => !row.threadWatch?.rotated_to);
    return { rows, adaptorRows: rows, loadedFiles, loadedFileIndexes };
  }

  const strategyHandler = MERGE_STRATEGY_HANDLERS[entry.mergeStrategy];
  if (!strategyHandler) {
    throw new Error(`Unknown merge strategy: ${entry.mergeStrategy}`);
  }

  let groups;
  let extraAdaptorRows = [];
  if (entry.mergeStrategy === MERGE_STRATEGIES.none) {
    const firstIndex = loadedFileIndexes[0];
    const extractor = ROW_EXTRACTORS[entry.rowExtractor];
    if (!extractor) throw new Error(`Unknown row extractor: ${entry.rowExtractor}`);
    groups = [normalizeRows(
      extractor(rawFiles[firstIndex]),
      entry.files[firstIndex],
    )];
    if (
      entry.adaptor === "ha-matter-ws"
      && entry.rowExtractor === "ha-matter-ws-mesh-diagnostics"
    ) {
      const relationshipOnlyRows = ROW_EXTRACTORS["ha-matter-ws-topology"](
        rawFiles[firstIndex],
      ).filter((row) => row?.relationshipOnly === true);
      if (relationshipOnlyRows.length > 0) {
        extraAdaptorRows = normalizeRows(
          relationshipOnlyRows,
          entry.files[firstIndex],
        );
      }
    }
  } else {
    groups = loadedFileIndexes.map((index) => {
      const extractorId = entry.mergeRowExtractors?.[index];
      const extractor = extractorId ? ROW_EXTRACTORS[extractorId] : null;
      if (extractorId && !extractor) throw new Error(`Unknown merge row extractor: ${extractorId}`);
      return normalizeRows(
        extractor ? extractor(rawFiles[index]) : rawFiles[index],
        entry.files[index],
      );
    });
  }

  const rows = strategyHandler(groups, options)
    .map((row) => normalizeRowMergeAliases(row, NORMALIZE_OPTIONS_CANONICAL_OUTPUT))
    .map((row) => entry.adaptor === "ha-matter-ws" ? addMatterProjection(row) : row);
  const adaptorRows = [...rows, ...extraAdaptorRows.map(
    (row) => normalizeRowMergeAliases(row, NORMALIZE_OPTIONS_CANONICAL_OUTPUT),
  )];
  return {
    rows,
    adaptorRows,
    loadedFiles,
    loadedFileIndexes,
  };
}

function _isProgressiveFeatureEnabled() {

  return _FEATURE_PROGRESSIVE_FETCH_DEFAULT;

  // try {
  //   const sp = new URLSearchParams(window.location.search);
  //   if (sp.get("progressiveFetch") === "1") return true;
  // } catch {
  //   // Ignore URL parsing issues.
  // }
  // try {
  //   const v = localStorage.getItem("tdash.feature.progressiveFetch");
  //   if (v === "true" || v === "1") return true;
  //   if (v === "false" || v === "0") return false;
  // } catch {
  //   // Ignore localStorage policy errors.
  // }
  // return _FEATURE_PROGRESSIVE_FETCH_DEFAULT;
}

function _datasetSupportsProgressiveFetch(entry) {
  return (entry.files || []).some((f) => _PROGRESSIVE_ROLLOUT_FILES.has(f));
}

class FetchCancelledError extends Error {
  constructor(message) {
    super(message);
    this.name = "FetchCancelledError";
  }
}

let _fetchSessionSeq = 0;
let _activeFetchSession = null;
let _datasetActivityObserver = null;

export function setDatasetActivityObserver(observer) {
  _datasetActivityObserver = typeof observer === "function" ? observer : null;
}

function _emitDatasetActivity(type, metadata = {}) {
  try {
    _datasetActivityObserver?.({ timestamp: Date.now(), type, metadata });
  } catch (err) {
    console.warn("Dataset activity observer failed:", err);
  }
}

function _isAbortError(err) {
  return (
    !!err &&
    typeof err === "object" &&
    "name" in err &&
    err.name === "AbortError"
  );
}

function _isFetchSessionActive(sessionId) {
  return (
    _activeFetchSession !== null &&
    _activeFetchSession.id === sessionId &&
    !_activeFetchSession.cancelRequested
  );
}

function _assertFetchSessionActive(sessionId) {
  if (sessionId == null) return;
  if (!_isFetchSessionActive(sessionId)) {
    throw new FetchCancelledError("Fetch session was cancelled.");
  }
}

function _trackJobForSession(sessionId, jobId) {
  if (_isFetchSessionActive(sessionId)) {
    _activeFetchSession.activeJobIds.add(jobId);
  }
}

function _untrackJobForSession(sessionId, jobId) {
  if (_activeFetchSession !== null && _activeFetchSession.id === sessionId) {
    _activeFetchSession.activeJobIds.delete(jobId);
  }
}

export function startFetchSession() {
  const id = ++_fetchSessionSeq;
  _activeFetchSession = {
    id,
    cancelRequested: false,
    abortController: new AbortController(),
    activeJobIds: new Set(),
  };
  return id;
}

export function endFetchSession(sessionId) {
  if (_activeFetchSession !== null && _activeFetchSession.id === sessionId) {
    _activeFetchSession = null;
  }
}

export function isFetchSessionRunning() {
  return _activeFetchSession !== null;
}

export function isFetchCancelledError(err) {
  return err instanceof FetchCancelledError || _isAbortError(err);
}

export async function cancelActiveFetchSession() {
  if (_activeFetchSession === null) {
    return { cancelled: false, cancelledJobIds: [] };
  }

  if (_activeFetchSession.cancelRequested) {
    return {
      cancelled: true,
      cancelledJobIds: Array.from(_activeFetchSession.activeJobIds),
    };
  }

  _activeFetchSession.cancelRequested = true;
  _activeFetchSession.abortController.abort();

  const jobIds = Array.from(_activeFetchSession.activeJobIds);
  jobIds.forEach((jobId) => {
    _emitDatasetActivity("job-cancel-requested", { jobId });
  });
  const cancelRequests = await Promise.allSettled(
    jobIds.map((jobId) => trackedFetch(`/api/job/${jobId}`, { method: "DELETE" })),
  );

  cancelRequests.forEach((result, index) => {
    if (result.status === "rejected") {
      console.warn(`Failed to cancel job ${jobIds[index]}:`, result.reason);
    }
  });

  return { cancelled: true, cancelledJobIds: jobIds };
}
/** When true, all subsequent fetchJson calls send Cache-Control: no-cache. */
export function setForceFresh(enabled) {
  _forceFresh = enabled;
}
/** When true, all subsequent fetchJson calls send Cache-Control: max-age=31536000 (365 days). */
export function setOnlyCache(enabled) {
  _onlyCache = enabled;
}

// ── Enrichment helpers (used by Enrich toggle) ───────────────────────────────

// Returns an enriched copy of a single node/row; original is not mutated.
// A static mapping is authoritative when the node has a usable extAddress.
function enrichNodeWithStaticLabel(node) {
  if (!isPlainObject(node)) return node;
  // Restapi rows have shape { id, type, attributes: { extAddress, ... } };
  // extAddress lives in attributes, not at the top level.
  let extaddr = getCanonicalExtaddr(node);
  if (!extaddr && isPlainObject(node.attributes))
    extaddr = getCanonicalExtaddr(node.attributes);
  if (!extaddr) return node;
  const label = staticExtaddrLabelMap.get(extaddr) ?? lookupStaticEuiLabel(node);
  if (!label) return node;
  return { ...node, deviceLabel: label, device_label: label };
}

// Enriches a flat array of normalised rows (used by table renderer path).
export function enrichRows(rows) {
  return rows.map(enrichNodeWithStaticLabel);
}

// Recursively enriches a raw JSON value, targeting node-like objects.
// Handles plain arrays, objects with .nodes[] (eve_native), .data[] (otbr_restapi),
// and plain node objects directly.
function enrichRawValue(value) {
  if (Array.isArray(value)) {
    return value.map(enrichRawValue);
  }
  if (isPlainObject(value)) {
    const enriched = enrichNodeWithStaticLabel(value);
    const result = {};
    Object.keys(enriched).forEach((key) => {
      const child = enriched[key];
      if (Array.isArray(child) || isPlainObject(child)) {
        result[key] = enrichRawValue(child);
      } else {
        result[key] = child;
      }
    });
    return result;
  }
  return value;
}

// Returns a new rawFiles array with enrichment applied to each file's data.
export function enrichRawFiles(rawFiles, entry = null) {
  return rawFiles.map((file) => entry?.source === "thread-watch"
    ? transformThreadWatchRows(file, enrichRawValue)
    : enrichRawValue(file));
}

// ── Core fetch helper ─────────────────────────────────────────────────────────

function _extractResponseCacheMetadata(response) {
  const ccHeader = response.headers.get("Cache-Control") || "";
  const maxAgeMatch = ccHeader.match(/max-age=(\d+)/);
  const responseMaxAge = maxAgeMatch ? parseInt(maxAgeMatch[1], 10) : null;
  const lastModifiedHeader = response.headers.get("Last-Modified");
  const lastModifiedAt = lastModifiedHeader ? Date.parse(lastModifiedHeader) : null;
  const materializationState = response.headers.get("X-TD-Materialization-State");
  return { responseMaxAge, lastModifiedAt, materializationState };
}

function _datasetRequestHeaders(filename, forceFresh) {
  if (forceFresh || _forceFresh) return { "Cache-Control": "no-cache" };
  if (_onlyCache) {
    return {
      "Cache-Control": `only-if-cached, max-age=${_CACHE_ONLY_MAX_AGE_SECONDS}`,
    };
  }
  const cached = fileMaxAgeCache.get(filename);
  return cached ? { "Cache-Control": `max-age=${cached.maxAge}` } : {};
}

function _updateFileCacheMetadata(filename, responseMaxAge, lastModifiedAt) {
  // Response metadata is number-or-null; missing headers retain prior values.
  if (responseMaxAge != null || lastModifiedAt != null) {
    const previous = fileMaxAgeCache.get(filename);
    fileMaxAgeCache.set(filename, {
      maxAge: responseMaxAge ?? previous?.maxAge ?? 0,
      fetchedAt: Date.now(),
      lastModifiedAt: lastModifiedAt ?? previous?.lastModifiedAt ?? null,
    });
  }
}

function _oldestLoadedFileTimestamp(loadedFiles) {
  let oldestLastModifiedAt = null;
  for (const filename of loadedFiles) {
    const cached = fileMaxAgeCache.get(filename);
    if (cached?.lastModifiedAt != null) {
      if (oldestLastModifiedAt === null || cached.lastModifiedAt < oldestLastModifiedAt) {
        oldestLastModifiedAt = cached.lastModifiedAt;
      }
    }
  }
  return oldestLastModifiedAt;
}

// accepts optional request headers; returns { data, responseMaxAge }.
// handles HTTP 202 by delegating to pollJobUntilDone.
export function shouldRetryThreadWatchRepair(url, status, requestHeaders = {}) {
  return (
    status === 409
    && url === "/api/data/td-thread-watch-devices.json"
    && !requestHeaders["Cache-Control"]?.includes("only-if-cached")
  );
}

async function fetchJson(url, requestHeaders = {}, sessionId = null, onCheckpointData = null) {
  _assertFetchSessionActive(sessionId);
  const signal =
    sessionId != null && _activeFetchSession?.id === sessionId
      ? _activeFetchSession.abortController.signal
      : undefined;

  let response;
  try {
    response = await trackedFetch(url, { headers: requestHeaders, signal });
  } catch (err) {
    if (_isAbortError(err)) {
      throw new FetchCancelledError(`Fetch cancelled: ${url}`);
    }
    throw err;
  }

  _assertFetchSessionActive(sessionId);
  if (shouldRetryThreadWatchRepair(url, response.status, requestHeaders)) {
    try {
      response = await trackedFetch(url, {
        headers: { ...requestHeaders, "Cache-Control": "no-cache" },
        cache: "no-store",
        signal,
      });
    } catch (err) {
      if (_isAbortError(err)) {
        throw new FetchCancelledError(`Fetch cancelled: ${url}`);
      }
      throw err;
    }
  }
  if (response.status === 202) {
    const job = await response.json();
    _emitDatasetActivity("job-status", {
      jobId: job.job_id,
      filename: job.filename,
      status: JOB_POLL_STATUS.RUNNING,
    });
    _trackJobForSession(sessionId, job.job_id);
    try {
      const result = await pollJobUntilDone(
        job.job_id,
        job.filename,
        sessionId,
        onCheckpointData,
      );
      return result;
    } finally {
      _untrackJobForSession(sessionId, job.job_id);
    }
  }
  if (!response.ok) throw new Error(`${url} returned HTTP ${response.status}`);
  const data = await response.json();
  return { data, ..._extractResponseCacheMetadata(response) };
}

// Polls /api/job/{jobId} every 5 s until done or error.
// On done, fetches /api/data/{filename} (without the original cache-miss headers)
// and returns the JSON payload.
const _JOB_POLL_INTERVAL_MS = 2000;
// Minimum ms between checkpoint-driven re-renders; must be less than poll interval
// to ensure guard passes reliably despite execution overhead and timing jitter.
const _CHECKPOINT_REDRAW_INTERVAL_MS = 1500;
const _JOB_TIMEOUT_MS = 900_000; // 15 minutes

async function pollJobUntilDone(
  jobId,
  filename,
  sessionId = null,
  onCheckpointData = null,
) {
  const statusEl = document.getElementById("fetch-status-line-content");
  const startedAt = Date.now();
  const signal =
    sessionId != null && _activeFetchSession?.id === sessionId
      ? _activeFetchSession.abortController.signal
      : undefined;
  // Monotonic guard: epoch-ms of the last checkpoint rendered; prevents re-rendering unchanged data.
  let lastCheckpointMs = 0;
  // Wall-clock guard: enforces _CHECKPOINT_REDRAW_INTERVAL_MS between renders.
  let lastCheckpointRenderMs = 0;
  let lastObservedStatus = JOB_POLL_STATUS.RUNNING;

  while (true) {
    _assertFetchSessionActive(sessionId);
    const elapsed = Math.round((Date.now() - startedAt) / 1000);

    if (elapsed * 1000 > _JOB_TIMEOUT_MS) {
      throw new Error(
        `Timed out waiting for ${filename} after ${elapsed}s (job ${jobId})`,
      );
    }

    if (statusEl) {
      statusEl.textContent = `Fetching ${filename}… (${elapsed}s)`;
    }

    await new Promise((resolve) => setTimeout(resolve, _JOB_POLL_INTERVAL_MS));

    let pollResponse;
    try {
      pollResponse = await trackedFetch(`/api/job/${jobId}`, { signal }, "silent");
    } catch (err) {
      if (_isAbortError(err)) {
        throw new FetchCancelledError(`Polling cancelled for ${filename}`);
      }
      throw err;
    }
    if (!pollResponse.ok) {
      throw new Error(
        `/api/job/${jobId} returned HTTP ${pollResponse.status}`,
      );
    }
    const pollBody = await pollResponse.json();
    if (pollBody.status !== lastObservedStatus) {
      lastObservedStatus = pollBody.status;
      _emitDatasetActivity("job-status", {
        jobId,
        filename,
        status: pollBody.status,
        elapsedSeconds: elapsed,
        httpStatus: pollResponse.status,
      });
    }

    // Checkpoint render: fetch and render partial data while the job is in progress.
    if (
      onCheckpointData !== null &&
      pollBody.checkpoint_is_newer_than_final === true &&
      typeof pollBody.checkpoint_last_modified === "number" &&
      pollBody.checkpoint_last_modified > lastCheckpointMs &&
      Date.now() - lastCheckpointRenderMs >= _CHECKPOINT_REDRAW_INTERVAL_MS
    ) {
      try {
        let cpResponse;
        try {
          cpResponse = await trackedFetch(
            `/api/data/${pollBody.checkpoint_filename}`,
            { signal },
            "silent",
          );
        } catch (err) {
          if (_isAbortError(err)) throw new FetchCancelledError(`Polling cancelled for ${filename}`);
          throw err;
        }
        if (cpResponse.ok) {
          const cpData = await cpResponse.json();
          lastCheckpointMs = pollBody.checkpoint_last_modified;
          lastCheckpointRenderMs = Date.now();
          onCheckpointData(cpData);
        }
      } catch (err) {
        if (err instanceof FetchCancelledError) throw err;
        console.warn(`Checkpoint fetch failed for ${filename}:`, err);
      }
    }

    if (pollBody.status === JOB_POLL_STATUS.CANCELLING) {
      if (statusEl) {
        statusEl.textContent = `Cancelling ${filename}… (${elapsed}s)`;
      }
      continue;
    }

    if (pollBody.status === JOB_POLL_STATUS.DONE) {
      // Wait briefly for file to be fully written and synced before fetching.
      // This prevents race conditions where the job is marked done but the file
      // hasn't been completely written to disk yet (especially on slower I/O).
      await new Promise((resolve) => setTimeout(resolve, _JOB_COMPLETION_WAIT_MS));

      // Read the snapshot just written by the completed job without dispatching again.
      let finalResponse;
      try {
        finalResponse = await trackedFetch(`/api/data/${filename}`, {
          headers: {
            "Cache-Control": `only-if-cached, max-age=${_CACHE_ONLY_MAX_AGE_SECONDS}`,
          },
          signal,
        });
      } catch (err) {
        if (_isAbortError(err)) {
          throw new FetchCancelledError(
            `Final fetch cancelled for ${filename}`,
          );
        }
        throw err;
      }
      if (!finalResponse.ok) {
        throw new Error(
          `/api/data/${filename} returned HTTP ${finalResponse.status} after job done`,
        );
      }
      if (finalResponse.status === 202) {
        throw new Error(
          `/api/data/${filename} dispatched another job after job done`,
        );
      }
      const data = await finalResponse.json();
      return { data, ..._extractResponseCacheMetadata(finalResponse) };
    }

    if (pollBody.status === JOB_POLL_STATUS.CANCELLED) {
      throw new FetchCancelledError(
        `Server cancelled ${filename}: ${pollBody.detail || "cancelled"}`,
      );
    }

    if (pollBody.status === JOB_POLL_STATUS.ERROR) {
      throw new Error(
        `Server error generating ${filename}: ${pollBody.detail || "unknown"}`,
      );
    }

    if (pollBody.status !== JOB_POLL_STATUS.RUNNING) {
      throw new Error(
        `Unknown job status for ${filename}: ${pollBody.status || "<missing>"}`,
      );
    }
  }
}

// ── Static label map loader ───────────────────────────────────────────────────

export function canonicalLabelEui(value) {
  const key = typeof value === "string" ? value.trim().replace(/[:-]/g, "").toLowerCase() : "";
  return /^[0-9a-f]{16}$/.test(key) && key !== "0000000000000000" ? key : "";
}

function recordLabelEui(record) {
  const fields = [record?.eui, record?.eui64, record?.attributes?.eui, record?.attributes?.eui64]
    .filter((value) => value != null);
  const keys = new Set(fields.map(canonicalLabelEui));
  return keys.size === 1 ? keys.values().next().value : "";
}

function indexEuiOwner(owners, eui, address) {
  if (!eui) return;
  owners.set(eui, owners.has(eui) && owners.get(eui) !== address ? null : address);
}

function lookupStaticEuiLabel(record) {
  return staticExtaddrLabelMap.get(staticEuiOwners.get(recordLabelEui(record)));
}

export function indexStaticLabelMap(entries, euiOwners = new Map()) {
  const primary = new Map(), historical = new Map(), ambiguous = new Set();
  for (const entry of entries) {
    const key = canonicalIdText(entry?.extAddress || entry?.extaddr || entry?.["Extended MAC"]);
    const label = toText(entry?.deviceLabel ?? entry?.device_label);
    if (!key || !label) continue;
    primary.set(key, label);
    if (/^[0-9a-f]{16}$/.test(key) && key !== "0000000000000000") {
      indexEuiOwner(euiOwners, recordLabelEui(entry), key);
    }
    if (!Array.isArray(entry.previousExtAddresses)) continue;
    for (const rawAddress of entry.previousExtAddresses) {
      if (typeof rawAddress !== "string") continue;
      const address = canonicalIdText(rawAddress);
      if (!/^[0-9a-f]{16}$/.test(address)) continue;
      const previousOwner = historical.get(address);
      if (previousOwner && previousOwner !== key) ambiguous.add(address);
      historical.set(address, key);
    }
  }
  for (const [address, key] of historical) {
    if (!primary.has(address) && !ambiguous.has(address)) primary.set(address, primary.get(key));
  }
  return primary;
}

let staticLabelLoadGeneration = 0;

export async function loadStaticLabelMap({ cacheOnly = false } = {}) {
  const generation = ++staticLabelLoadGeneration;
  const url = "/api/data/td-static-extaddr-device-label.json";
  try {
    let data;
    if (cacheOnly) {
      const response = await trackedFetch(url, {
        headers: { "Cache-Control": `only-if-cached, max-age=${_CACHE_ONLY_MAX_AGE_SECONDS}` },
        cache: "no-store",
      });
      if (response.status !== 200) throw new Error(`Label map HTTP ${response.status}`);
      data = await response.json();
    } else {
      ({ data } = await fetchJson(url));
    }
    if (!Array.isArray(data)) throw new Error("Label map must be an array.");
    if (generation !== staticLabelLoadGeneration) return;
    const euiOwners = new Map();
    staticExtaddrLabelMap = indexStaticLabelMap(data, euiOwners);
    staticEuiOwners = euiOwners;
  } catch (err) {
    if (cacheOnly) throw err;
    console.warn(
      "td-static-extaddr-device-label.json could not be loaded:",
      err,
    );
  }
}

export function setStaticDeviceLabel(extaddr, deviceLabel, eui) {
  const key = canonicalIdText(extaddr);
  const label = toText(deviceLabel);
  if (!key || !label) return false;
  staticExtaddrLabelMap.set(key, label);
  indexEuiOwner(staticEuiOwners, canonicalLabelEui(eui), key);
  return true;
}

// ── Dataset load entry-point ──────────────────────────────────────────────────
//
// Pure data function: fetches files, runs merge strategy, updates currentDataset.
// Does NOT call renderCurrentView — the caller (tdash-ui.js) is responsible for
// rendering after awaiting this function.  This avoids a circular import:
//   tdash-ui.js → loadDataset → renderCurrentView → tdash-ui.js (currentView etc.)

// Builds a partial dataset from whichever entries in rawFiles are non-null.
// Returns null when no file has arrived yet. Used for incremental rendering.
function _buildPartialDataset(entry, rawFiles, loadStartTime, loadGeneration) {
  const assembled = buildDatasetRows(entry, rawFiles, { loadGeneration });
  const { rows, loadedFiles } = assembled;
  if (loadedFiles.length === 0) return null;
  const canonicalRawFiles = rawFiles.map((file, index) =>
    file === null || file === undefined
      ? null
      : normalizeDatasetFilePayload(entry, index, file, NORMALIZE_OPTIONS_CANONICAL_OUTPUT),
  );

  const oldestLastModifiedAt = _oldestLoadedFileTimestamp(loadedFiles);

  return {
    entry,
    rawFiles: canonicalRawFiles,
    auxiliaryFiles: {},
    rows,
    adaptorRows: assembled.adaptorRows,
    deviceProjections: buildDeviceProjections(rows),
    loadedFiles,
    fetchDurationMs: Date.now() - loadStartTime,
    fileLastModifiedAt: oldestLastModifiedAt,
    isPartial: true,
  };
}

export async function loadDataset(entryValue, options = {}) {
  const sessionId = options.sessionId ?? null;
  const forceFresh = options.forceFresh === true;
  // Called with no args each time a file completes; lets caller trigger an incremental render.
  const onFileReady = options.onFileReady ?? null;
  _assertFetchSessionActive(sessionId);

  const entry = resolveDataset(entryValue);

  const statusEl = document.getElementById("fetch-status-line-content");
  const timerEl = document.getElementById("fetch-timetaken-value");
  const progressEl = document.getElementById("fetch-timetaken-progress");
  const progressiveEnabled =
    _isProgressiveFeatureEnabled() && _datasetSupportsProgressiveFetch(entry);

  // Phase 7 observability counters.
  let firstIncrementalRenderAtMs = null;
  let checkpointUpdateCount = 0;
  let completedFileUpdateCount = 0;

  const _recordIncrementalUpdate = (kind) => {
    if (firstIncrementalRenderAtMs === null) {
      firstIncrementalRenderAtMs = Date.now() - loadStartTime;
    }
    if (kind === "checkpoint") checkpointUpdateCount += 1;
    if (kind === "file") completedFileUpdateCount += 1;
  };
  const estimateActionCostSecs = entry.estimateActionCostSecs ?? "?";
  const initialLabel = entry.label;
  const loadStartTime = Date.now();
  const loadGeneration = ++_datasetLoadGeneration;
  statusEl.textContent = `Loading ${initialLabel}…`;
  if (progressEl) progressEl.value = 0;

  // Set up an interval to update status bar with elapsed time while loading
  const elapsedUpdateInterval = setInterval(() => {
    const elapsed = Math.round((Date.now() - loadStartTime) / 1000);
    statusEl.textContent = `Loading ${initialLabel}…`;
    if (timerEl) timerEl.textContent = `${elapsed} / ${estimateActionCostSecs}s`;
    // Update progress bar with animated progress (cycles 10-90)
    if (progressEl) {
      const progress = 10 + ((elapsed % 8) * 10);
      progressEl.value = Math.min(progress, 90);
    }
  }, 500); // Update every 500ms for smooth counter

  // Apply default link-filter for this dataset
  const linkFilterEl = document.getElementById("link-filter");
  if (entry.defaultLinkFilter) {
    linkFilterEl.value = entry.defaultLinkFilter;
  }

  // Null-filled array updated as each file resolves; shared with _buildPartialDataset.
  const rawFilesInProgress = entry.files.map(() => null);
  const materializationStates = [];
  const auxiliaryFileNames = getDatasetAuxiliaryFiles(entry);

  let settled;
  let auxiliarySettled;
  try {
    const datasetRequests = Promise.allSettled(
      entry.files.map((f, fileIdx) => {
        const reqHeaders = _datasetRequestHeaders(f, forceFresh);
        // Per-file callback: called by pollJobUntilDone whenever a fresher checkpoint is available.
        const onCheckpointData = onFileReady !== null && progressiveEnabled
          ? (checkpointData) => {
              if (!_isFetchSessionActive(sessionId)) return;
              rawFilesInProgress[fileIdx] = normalizeDatasetFilePayload(
                entry,
                fileIdx,
                checkpointData,
                NORMALIZE_OPTIONS_MERGE_INTERNAL,
              );
              const partialDataset = _buildPartialDataset(
                entry, rawFilesInProgress, loadStartTime, loadGeneration,
              );
              if (partialDataset !== null) {
                currentDataset = partialDataset;
                _recordIncrementalUpdate("checkpoint");
                onFileReady();
              }
            }
          : null;
        return fetchJson(`/api/data/${f}`, reqHeaders, sessionId, onCheckpointData).then(
          ({ data, responseMaxAge, lastModifiedAt, materializationState }) => {
            if (entry.unified && !["complete", "partial"].includes(materializationState)) {
              throw new Error(`Missing or invalid Unified materialization state for ${f}`);
            }
            materializationStates[fileIdx] = materializationState;
            _updateFileCacheMetadata(f, responseMaxAge, lastModifiedAt);
            if (onFileReady !== null && progressiveEnabled && _isFetchSessionActive(sessionId)) {
              rawFilesInProgress[fileIdx] = normalizeDatasetFilePayload(
                entry,
                fileIdx,
                data,
                NORMALIZE_OPTIONS_MERGE_INTERNAL,
              );
              const partialDataset = _buildPartialDataset(
                entry, rawFilesInProgress, loadStartTime, loadGeneration,
              );
              if (partialDataset !== null) {
                currentDataset = partialDataset;
                _recordIncrementalUpdate("file");
                onFileReady();
              }
            }
            return data;
          },
        );
      }),
    );
    const auxiliaryRequests = Promise.allSettled(auxiliaryFileNames.map((filename) => {
      const reqHeaders = _datasetRequestHeaders(filename, forceFresh);
      return fetchJson(`/api/data/${filename}`, reqHeaders, sessionId).then(
        ({ data, responseMaxAge, lastModifiedAt }) => {
          _updateFileCacheMetadata(filename, responseMaxAge, lastModifiedAt);
          return data;
        },
      );
    }));
    [settled, auxiliarySettled] = await Promise.all([datasetRequests, auxiliaryRequests]);
  } finally {
    // Clear the elapsed time update interval on completion or cancellation.
    clearInterval(elapsedUpdateInterval);
  }

  _assertFetchSessionActive(sessionId);

  const cancelledByResult = [...settled, ...auxiliarySettled].some(
    (result) =>
      result.status === "rejected" && isFetchCancelledError(result.reason),
  );
  if (cancelledByResult) {
    throw new FetchCancelledError(
      `Fetch cancelled for dataset "${entry.label}".`,
    );
  }

  const finalElapsed = Math.round((Date.now() - loadStartTime) / 1000);
  if (timerEl) timerEl.textContent = `${finalElapsed}s`;

  const rawFiles = [];
  const loadedFiles = [];
  const failedFiles = [];
  const auxiliaryFiles = {};
  const loadedAuxiliaryFiles = [];

  settled.forEach((result, i) => {
    if (result.status === "fulfilled" && result.value != null) {
      rawFiles.push(normalizeDatasetFilePayload(
        entry,
        i,
        result.value,
        NORMALIZE_OPTIONS_MERGE_INTERNAL,
      ));
      loadedFiles.push(entry.files[i]);
    } else {
      rawFiles.push(null);
      failedFiles.push(entry.files[i]);
    }
  });

  auxiliarySettled.forEach((result, index) => {
    const filename = auxiliaryFileNames[index];
    if (result.status === "fulfilled") {
      auxiliaryFiles[filename] = normalizeDatasetPayload(
        result.value,
        NORMALIZE_OPTIONS_CANONICAL_OUTPUT,
      );
      loadedAuxiliaryFiles.push(filename);
    } else if (isFetchCancelledError(result.reason)) {
      throw new FetchCancelledError(`Fetch cancelled for dataset "${entry.label}".`);
    }
  });

  if (loadedFiles.length === 0) {
    statusEl.textContent = `Error: could not load any required file for "${entry.label}".`;
    currentDataset = acceptedDataset;
    if (progressEl) progressEl.value = 0;
    return null;
  }

  if (failedFiles.length > 0 && acceptedDataset) {
    currentDataset = acceptedDataset;
    statusEl.textContent = `Incomplete dataset "${entry.label}": ${loadedFiles.length} of ${entry.files.length} required files loaded.`;
    if (progressEl) progressEl.value = (loadedFiles.length / entry.files.length) * progressEl.max;
    return null;
  }

  const assembled = buildDatasetRows(entry, rawFiles, { loadGeneration });
  const fetchDurationMs = Date.now() - loadStartTime;
  const canonicalRawFiles = rawFiles.map((file, index) =>
    file === null
      ? null
      : normalizeDatasetFilePayload(entry, index, file, NORMALIZE_OPTIONS_CANONICAL_OUTPUT),
  );

  // Use the oldest lastModifiedAt across all loaded files (most stale piece of the dataset)
  const oldestLastModifiedAt = _oldestLoadedFileTimestamp([
    ...loadedFiles, ...loadedAuxiliaryFiles,
  ]);

  currentDataset = {
    entry,
    rawFiles: canonicalRawFiles,
    auxiliaryFiles,
    rows: assembled.rows,
    adaptorRows: assembled.adaptorRows,
    deviceProjections: buildDeviceProjections(assembled.rows),
    loadedFiles: assembled.loadedFiles,
    fetchDurationMs,
    fileLastModifiedAt: oldestLastModifiedAt,
    fileCaptureTimes: Object.fromEntries([...loadedFiles, ...loadedAuxiliaryFiles].flatMap((filename) => {
      const capturedAt = fileMaxAgeCache.get(filename)?.lastModifiedAt;
      return Number.isFinite(capturedAt) ? [[filename, capturedAt]] : [];
    })),
    isPartial: failedFiles.length > 0 || materializationStates.includes("partial"),
    ...(entry.unified ? {
      materializationState: materializationStates.includes("partial") ? "partial" : "complete",
    } : {}),
    fetchMetrics: {
      progressiveEnabled,
      timeToFirstRenderMs: firstIncrementalRenderAtMs,
      checkpointUpdateCount,
      completedFileUpdateCount,
      timeToFinalRenderMs: fetchDurationMs,
    },
  };

  if (failedFiles.length === 0) acceptedDataset = currentDataset;

  // Set progress bar to 100% when fetch completes
  if (progressEl) {
    progressEl.value = failedFiles.length > 0
      ? (loadedFiles.length / entry.files.length) * progressEl.max
      : progressEl.max;
  }

  // Warn about any files that failed to load but don't hard-fail
  if (failedFiles.length > 0) {
    console.warn("Some dataset files could not be loaded:", failedFiles);
  }
  const failedAuxiliaryFiles = auxiliarySettled.flatMap((result, index) =>
    result.status === "rejected" ? [auxiliaryFileNames[index]] : [],
  );
  if (failedAuxiliaryFiles.length > 0) {
    console.warn("Some auxiliary dataset files could not be loaded:", failedAuxiliaryFiles);
  }
  return currentDataset;
}
