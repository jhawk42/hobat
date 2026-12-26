import assert from "node:assert/strict";
import { DATASET_REGISTRY } from "../../src/js/tdash-dataset-registry.js";

const REQUIRED = [
  "td-otbr-cli-meshdiag-topology.json",
  "td-otbr-cli-meshdiag-router-childtables.json",
];
const AUXILIARY = "td-otbr-cli-thread-network-info.json";
const CACHE_ONLY_SECONDS = 31536000;
const ENTRY = {
  source: "otbr-cli",
  value: "fetch_characterization",
  label: "Fetch characterization",
  files: REQUIRED,
  mergeStrategy: "by-identity",
  rowExtractor: "raw-array",
  adaptor: "otbr-cli",
  defaultLinkFilter: "all",
  estimateActionCostSecs: 5,
};
const row = (name) => [{ extAddress: "0011223344556677", name }];
const response = (data, headers = {}, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Headers(headers),
  json: async () => data,
});
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};

const originalGlobals = Object.fromEntries(
  ["document", "fetch", "setTimeout", "clearTimeout", "setInterval", "clearInterval"]
    .map((key) => [key, globalThis[key]]),
);
const originalNow = Date.now;
let scenarioCount = 0;
let requestCount = 0;
let now = Date.parse("2026-10-01T00:00:00Z");
let timerSequence = 0;
const timers = new Map();
const intervals = new Map();
const elements = new Map();
globalThis.document = {
  getElementById: (id) => {
    assert.ok([
      "fetch-status-line-content", "fetch-timetaken-value",
      "fetch-timetaken-progress", "link-filter",
    ].includes(id), `Unexpected DOM access: ${id}`);
    if (!elements.has(id)) elements.set(id, { textContent: "", value: 0, max: 100 });
    return elements.get(id);
  },
};
Date.now = () => now;
globalThis.setTimeout = (callback, delay) => {
  const id = ++timerSequence;
  timers.set(id, { callback, delay });
  return id;
};
globalThis.clearTimeout = (id) => timers.delete(id);
globalThis.setInterval = (callback, delay) => {
  const id = ++timerSequence;
  intervals.set(id, { callback, delay });
  return id;
};
globalThis.clearInterval = (id) => intervals.delete(id);

async function flush() {
  for (let tick = 0; tick < 40; tick += 1) await Promise.resolve();
}

async function finish(promise) {
  let done = false;
  let result;
  let error;
  promise.then(
    (value) => { done = true; result = value; },
    (reason) => { done = true; error = reason; },
  );
  for (let step = 0; step < 30 && !done; step += 1) {
    await flush();
    if (done) break;
    assert.ok(timers.size > 0, "Fetch stalled without a controlled timer");
    const [id, timer] = timers.entries().next().value;
    timers.delete(id);
    now += timer.delay;
    timer.callback();
  }
  assert.ok(done, "Fetch exceeded controlled timer budget");
  assert.equal(intervals.size, 0, "Elapsed interval leaked");
  assert.equal(timers.size, 0, "Polling timeout leaked");
  if (error) throw error;
  return result;
}

function mockFetch(handler) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const call = { url, ...options, headers: { ...options.headers } };
    calls.push(call);
    requestCount += 1;
    return handler(call, calls);
  };
  return calls;
}

function cachedFetch(headersFor = () => ({})) {
  return mockFetch(({ url }) => response(
    url.endsWith(AUXILIARY) ? { networkName: "Characterization" } : row(url),
    headersFor(url),
  ));
}

async function freshModule() {
  elements.clear();
  assert.equal(intervals.size, 0);
  assert.equal(timers.size, 0);
  scenarioCount += 1;
  return import(`../../src/js/tdash-dataset.js?fetch-scenario=${scenarioCount}`);
}

function assertHeaders(calls, expected) {
  assert.deepEqual(calls.map((call) => call.url), [...REQUIRED, AUXILIARY].map(
    (filename) => `/api/data/${filename}`,
  ));
  calls.forEach((call, index) => {
    assert.deepEqual(call.headers, expected[index], call.url);
  });
}

DATASET_REGISTRY.push(ENTRY);
try {
  // Required and auxiliary metadata seed subsequent normal requests independently.
  {
    const dataset = await freshModule();
    const dates = ["Wed, 30 Sep 2026 00:00:00 GMT", "Tue, 29 Sep 2026 00:00:00 GMT",
      "Mon, 28 Sep 2026 00:00:00 GMT"];
    const files = [...REQUIRED, AUXILIARY];
    let calls = cachedFetch((url) => {
      const index = files.indexOf(url.split("/").at(-1));
      return { "Cache-Control": `public, max-age=${[11, 22, 33][index]}`,
        "Last-Modified": dates[index] };
    });
    const sessionId = dataset.startFetchSession();
    const partials = [];
    const loaded = await finish(dataset.loadDataset(ENTRY.value, {
      sessionId, onFileReady: () => partials.push(dataset.currentDataset),
    }));
    dataset.endFetchSession(sessionId);
    assertHeaders(calls, [{}, {}, {}]);
    assert.equal(loaded, dataset.currentDataset);
    assert.equal(loaded.fileLastModifiedAt, Date.parse(dates[2]));
    assert.deepEqual(loaded.fileCaptureTimes,
      Object.fromEntries(files.map((file, index) => [file, Date.parse(dates[index])])));
    assert.equal(loaded.isPartial, false);
    assert.deepEqual(loaded.loadedFiles, REQUIRED);
    assert.deepEqual(Object.keys(loaded.auxiliaryFiles), [AUXILIARY]);
    assert.equal(loaded.fetchMetrics.completedFileUpdateCount, 2);
    assert.equal(loaded.fetchMetrics.checkpointUpdateCount, 0);
    assert.deepEqual(partials.map((partial) => partial.fileLastModifiedAt),
      [Date.parse(dates[0]), Date.parse(dates[1])]);
    partials.forEach((partial) => {
      assert.equal(partial.isPartial, true);
      assert.deepEqual(partial.auxiliaryFiles, {});
      assert.equal(Object.hasOwn(partial, "fetchMetrics"), false);
    });
    // Missing metadata retains prior values; zero max-age is a real value.
    calls = cachedFetch((url) => url.endsWith(REQUIRED[0])
      ? { "Cache-Control": "max-age=0" } : {});
    assert.equal((await finish(dataset.loadDataset(ENTRY.value))).fileLastModifiedAt,
      Date.parse(dates[2]));
    assertHeaders(calls, [11, 22, 33].map((age) => ({ "Cache-Control": `max-age=${age}` })));
    calls = cachedFetch();
    await finish(dataset.loadDataset(ENTRY.value));
    assertHeaders(calls, [0, 22, 33].map((age) => ({ "Cache-Control": `max-age=${age}` })));
    dataset.setOnlyCache(true);
    calls = cachedFetch();
    await finish(dataset.loadDataset(ENTRY.value));
    assertHeaders(calls, files.map(() => ({
      "Cache-Control": `only-if-cached, max-age=${CACHE_ONLY_SECONDS}`,
    })));
    calls = cachedFetch();
    await finish(dataset.loadDataset(ENTRY.value, { forceFresh: true }));
    assertHeaders(calls, files.map(() => ({ "Cache-Control": "no-cache" })));
    dataset.setForceFresh(true);
    calls = cachedFetch();
    await finish(dataset.loadDataset(ENTRY.value));
    assertHeaders(calls, files.map(() => ({ "Cache-Control": "no-cache" })));
  }
  // Last-Modified alone defaults max-age to zero; invalid dates remain numeric NaN.
  {
    const dataset = await freshModule();
    cachedFetch((url) => url.endsWith(REQUIRED[0])
      ? { "Last-Modified": "invalid date" }
      : url.endsWith(AUXILIARY) ? { "Last-Modified": "Mon, 28 Sep 2026 00:00:00 GMT" } : {});
    const loaded = await finish(dataset.loadDataset(ENTRY.value));
    assert.ok(Number.isNaN(loaded.fileLastModifiedAt));
    assert.deepEqual(loaded.fileCaptureTimes, { [AUXILIARY]: Date.parse("Mon, 28 Sep 2026 00:00:00 GMT") });
    const calls = cachedFetch();
    await finish(dataset.loadDataset(ENTRY.value));
    assertHeaders(calls, [{ "Cache-Control": "max-age=0" }, {}, { "Cache-Control": "max-age=0" }]);
  }
  // A superseded session cannot publish either incremental or final results.
  {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    const pending = deferred();
    mockFetch(() => pending.promise);
    const sessionId = dataset.startFetchSession();
    let publications = 0;
    const loading = dataset.loadDataset(ENTRY.value, {
      sessionId, onFileReady: () => { publications += 1; },
    });
    const rejected = assert.rejects(loading, dataset.isFetchCancelledError);
    const replacement = dataset.startFetchSession();
    dataset.endFetchSession(sessionId);
    assert.equal(dataset.isFetchSessionRunning(), true);
    pending.resolve(response(row("stale")));
    await finish(rejected);
    assert.equal(publications, 0);
    assert.equal(dataset.currentDataset, accepted);
    dataset.endFetchSession(replacement);
  }
  for (const withPartial of [false, true]) {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    const pending = deferred();
    mockFetch(({ url }) => withPartial && url.endsWith(REQUIRED[0])
      ? response(row("partial")) : pending.promise);
    const sessionId = dataset.startFetchSession();
    let publications = 0;
    const loading = dataset.loadDataset(ENTRY.value, {
      sessionId, onFileReady: () => { publications += 1; },
    });
    const rejected = assert.rejects(loading, dataset.isFetchCancelledError);
    await flush();
    const beforeCancel = dataset.currentDataset;
    assert.equal(publications, withPartial ? 1 : 0);
    if (withPartial) {
      assert.equal(beforeCancel.isPartial, true);
      assert.deepEqual(beforeCancel.loadedFiles, [REQUIRED[0]]);
    } else assert.equal(beforeCancel, accepted);
    assert.deepEqual(await dataset.cancelActiveFetchSession(),
      { cancelled: true, cancelledJobIds: [] });
    pending.resolve(response(row("cancelled")));
    await finish(rejected);
    assert.equal(dataset.currentDataset, beforeCancel);
    assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
    dataset.endFetchSession(sessionId);
  }
  // Both complete failure and an incomplete repeat discard attempted partial publication.
  {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    for (const incomplete of [false, true]) {
      mockFetch(({ url }) => incomplete && url.endsWith(REQUIRED[0])
        ? response(row("unaccepted")) : response({}, {}, 500));
      const sessionId = dataset.startFetchSession();
      assert.equal(await finish(dataset.loadDataset(ENTRY.value, {
        sessionId, onFileReady: () => {},
      })), null);
      assert.equal(dataset.currentDataset, accepted);
      assert.equal(document.getElementById("fetch-status-line-content").textContent,
        incomplete
          ? `Incomplete dataset "${ENTRY.label}": 1 of 2 required files loaded.`
          : `Error: could not load any required file for "${ENTRY.label}".`);
      dataset.endFetchSession(sessionId);
    }
  }
  // Terminal polling uses cache-only max-age, never the original force-fresh intent.
  for (const redispatch of [false, true]) {
    const dataset = await freshModule();
    let primaryReads = 0;
    let polls = 0;
    const events = [];
    const calls = mockFetch(({ url }) => {
      if (url === "/api/job/job-1") {
        polls += 1;
        return response(polls === 1 ? {
          status: "running", checkpoint_is_newer_than_final: true,
          checkpoint_last_modified: now / 1000,
          checkpoint_filename: "fetch-checkpoint.partial.json",
        } : {status: "done"});
      }
      if (url.endsWith("fetch-checkpoint.partial.json")) {
        events.push("checkpoint");
        return response(row("checkpoint"));
      }
      if (url.endsWith(REQUIRED[0])) {
        primaryReads += 1;
        if (primaryReads === 1 || redispatch) {
          return response({ job_id: "job-1", filename: REQUIRED[0] }, {}, 202);
        }
        events.push("final");
        return response(row("terminal"), { "Cache-Control": "max-age=7",
          "Last-Modified": "Mon, 28 Sep 2026 00:00:00 GMT" });
      }
      return response(row("other"));
    });
    const sessionId = dataset.startFetchSession();
    const loaded = await finish(dataset.loadDataset(ENTRY.value, {
      sessionId, forceFresh: true, onFileReady: () => events.push("ready"),
    }));
    assert.equal(primaryReads, 2);
    assert.equal(calls.filter((call) => call.url.startsWith("/api/job/")).length, 2);
    const checkpointIndex = events.indexOf("checkpoint");
    assert.ok(checkpointIndex >= 0);
    assert.equal(events[checkpointIndex + 1], "ready");
    if (!redispatch) {
      assert.ok(events.indexOf("final") > checkpointIndex);
      assert.equal(events.at(-1), "ready");
    }
    const primaryCalls = calls.filter((call) => call.url.endsWith(REQUIRED[0]));
    assert.deepEqual(primaryCalls.map((call) => call.headers), [
      { "Cache-Control": "no-cache" },
      { "Cache-Control": `only-if-cached, max-age=${CACHE_ONLY_SECONDS}` },
    ]);
    assert.equal(loaded.isPartial, redispatch);
    assert.deepEqual(loaded.loadedFiles, redispatch ? [REQUIRED[1]] : REQUIRED);
    assert.equal(loaded.fileLastModifiedAt, redispatch ? null
      : Date.parse("Mon, 28 Sep 2026 00:00:00 GMT"));
    assert.equal(calls.every((call) => call.signal === primaryCalls[0].signal), true);
    dataset.endFetchSession(sessionId);
  }
  for (const asyncJob of [false, true]) {
    const unifiedEntry = DATASET_REGISTRY.find((entry) => entry.value === "ha_matter_ws_unified");
    const dataset = await freshModule();
    dataset.setOnlyCache(!asyncJob);
    let reads = 0;
    const calls = mockFetch(({ url }) => {
      if (url.startsWith("/api/job/")) return response({ status: "done" });
      reads += 1;
      if (asyncJob && reads === 1) return response({ job_id: "unified-job", filename: unifiedEntry.files[0] }, {}, 202);
      return response(row("partial-unified"), { "X-TD-Materialization-State": "partial" });
    });
    const loaded = await finish(dataset.loadDataset(unifiedEntry.value));
    assert.equal(loaded.materializationState, "partial");
    assert.equal(loaded.isPartial, true);
    assert.equal(calls.some((call) => /thread-network-info|dataset-active/.test(call.url)), false);
    if (!asyncJob) assert.deepEqual(calls[0].headers, { "Cache-Control": `only-if-cached, max-age=${CACHE_ONLY_SECONDS}` });
    mockFetch(() => response(row("complete-unified"), { "X-TD-Materialization-State": "complete" }));
    const complete = await finish(dataset.loadDataset(unifiedEntry.value));
    assert.equal(complete.isPartial, false);
    assert.equal(complete.materializationState, "complete");
    for (const invalidState of [undefined, "done"]) {
      mockFetch(() => response(row("invalid-state"), invalidState
        ? { "X-TD-Materialization-State": invalidState } : {}));
      assert.equal(await finish(dataset.loadDataset(unifiedEntry.value)), null);
      assert.equal(dataset.currentDataset, complete);
    }
  }
  for (const seed of ["none", "same-dataset", "other-dataset"]) {
    const dataset = await freshModule();
    const unified = DATASET_REGISTRY.find((entry) => entry.value === "ha_matter_ws_unified");
    if (seed !== "none") {
      cachedFetch(() => ({ "X-TD-Materialization-State": "complete" }));
      await finish(dataset.loadDataset(seed === "same-dataset" ? unified.value : ENTRY.value));
    }
    mockFetch(() => response(row("accepted-partial"), {
      "X-TD-Materialization-State": "partial",
      "Last-Modified": "Mon, 28 Sep 2026 00:00:00 GMT",
    }));
    const accepted = await finish(dataset.loadDataset(unified.value));
    const snapshot = JSON.stringify(accepted);
    for (const failure of ["missing-state", "invalid-state", "http", "network"]) {
      mockFetch(() => {
        if (failure === "network") throw new TypeError("Connection lost");
        return response(row("rejected"), failure === "invalid-state"
          ? { "X-TD-Materialization-State": "invalid" } : {},
          failure === "http" ? 503 : 200);
      });
      assert.equal(await finish(dataset.loadDataset(unified.value)), null);
      assert.equal(dataset.currentDataset, accepted, `${seed}: ${failure}`);
      assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
      assert.equal(JSON.stringify(accepted), snapshot);
    }
    mockFetch(() => response(row("complete"), { "X-TD-Materialization-State": "complete" }));
    const complete = await finish(dataset.loadDataset(unified.value));
    assert.equal(complete.isPartial, false);
    assert.equal(dataset.restoreLastKnownGoodDataset(), complete);
  }
  for (const outcome of ["failed-file", "cancelled", "superseded"]) {
    const dataset = await freshModule();
    const unified = DATASET_REGISTRY.find((entry) => entry.value === "ha_matter_ws_unified");
    mockFetch(() => response(row("accepted-partial"), { "X-TD-Materialization-State": "partial" }));
    const accepted = await finish(dataset.loadDataset(unified.value));
    const pending = deferred();
    mockFetch(({ url }) => url.endsWith(REQUIRED[0]) ? response(row("preview")) : pending.promise);
    const sessionId = dataset.startFetchSession();
    const loading = dataset.loadDataset(ENTRY.value, { sessionId, onFileReady: () => {} });
    const completion = outcome === "failed-file" ? loading
      : assert.rejects(loading, dataset.isFetchCancelledError);
    await flush();
    assert.notEqual(dataset.currentDataset, accepted);
    assert.equal(dataset.currentDataset.isPartial, true);
    let replacement;
    if (outcome === "cancelled") await dataset.cancelActiveFetchSession();
    if (outcome === "superseded") replacement = dataset.startFetchSession();
    pending.resolve(response({}, {}, 503));
    if (outcome === "failed-file") assert.equal(await finish(completion), null);
    else await finish(completion);
    assert.equal(dataset.restoreLastKnownGoodDataset(), accepted, outcome);
    dataset.endFetchSession(sessionId);
    if (replacement) dataset.endFetchSession(replacement);
  }
  {
    const dataset = await freshModule();
    mockFetch(({ url }) => url.endsWith(REQUIRED[0])
      ? response(row("bootstrap")) : response({}, {}, 503));
    const bootstrap = await finish(dataset.loadDataset(ENTRY.value));
    assert.equal(bootstrap.isPartial, true);
    assert.deepEqual(bootstrap.loadedFiles, [REQUIRED[0]]);
    assert.equal(dataset.restoreLastKnownGoodDataset(), null);
  }
  for (const baseline of ["none", "complete", "partial"]) {
    const dataset = await freshModule();
    let accepted = null;
    if (baseline === "complete") {
      cachedFetch();
      accepted = await finish(dataset.loadDataset(ENTRY.value));
    } else if (baseline === "partial") {
      mockFetch(() => response(row("accepted"), { "X-TD-Materialization-State": "partial" }));
      accepted = await finish(dataset.loadDataset("ha_matter_ws_unified"));
    }
    let reads = 0;
    const calls = mockFetch(({ url, headers }) => {
      if (url === "/api/job/missing-final") return response({ status: "done" });
      if (url.endsWith(REQUIRED[0])) {
        reads++;
        if (reads === 1) return response({ job_id: "missing-final", filename: REQUIRED[0] }, {}, 202);
        assert.deepEqual(headers, { "Cache-Control": `only-if-cached, max-age=${CACHE_ONLY_SECONDS}` });
        return response({}, {}, 404);
      }
      return response(row("other"));
    });
    const sessionId = dataset.startFetchSession();
    const loaded = await finish(dataset.loadDataset(ENTRY.value, { sessionId, forceFresh: true }));
    assert.equal(reads, 2);
    assert.equal(calls.filter(({ url }) => url.startsWith("/api/job/")).length, 1);
    assert.equal(calls[0].headers["Cache-Control"], "no-cache");
    if (accepted) {
      assert.equal(loaded, null);
      assert.equal(dataset.currentDataset, accepted);
    } else {
      assert.equal(loaded.isPartial, true);
      assert.deepEqual(loaded.loadedFiles, [REQUIRED[1]]);
    }
    assert.deepEqual(await dataset.cancelActiveFetchSession(),
      { cancelled: true, cancelledJobIds: [] });
    assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
    dataset.endFetchSession(sessionId);
  }
  {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    let reads = 0, finalSignal;
    const calls = mockFetch(({ url, method, signal }) => {
      if (url === "/api/job/cancel-final") {
        return response({ status: method === "DELETE" ? "cancelled" : "done" });
      }
      if (url.endsWith(REQUIRED[0])) {
        if (++reads === 1) return response({ job_id: "cancel-final", filename: REQUIRED[0] }, {}, 202);
        finalSignal = signal;
        return new Promise((_, reject) => {
          signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
          queueMicrotask(() => void dataset.cancelActiveFetchSession());
        });
      }
      return response(row("other"));
    });
    const sessionId = dataset.startFetchSession();
    await finish(assert.rejects(dataset.loadDataset(ENTRY.value, { sessionId }),
      dataset.isFetchCancelledError));
    assert.equal(finalSignal.aborted, true);
    assert.equal(reads, 2);
    assert.equal(calls.filter(({ method }) => method === "DELETE").length, 1);
    assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
    dataset.endFetchSession(sessionId);
  }
  for (const replaceSession of [false, true]) {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    const pendingDelete = deferred();
    const warnings = [], originalWarn = console.warn;
    console.warn = (...args) => warnings.push(args);
    try {
      const calls = mockFetch(({url, method, signal}) => {
        if (method === "DELETE") {
          if (url.endsWith("job-1")) throw new TypeError("cancel transport unavailable");
          return pendingDelete.promise;
        }
        if (url.startsWith("/api/job/")) {
          if (signal.aborted) throw new DOMException("Aborted", "AbortError");
          return response({status: "running"});
        }
        const index = REQUIRED.findIndex(file => url.endsWith(file));
        return index < 0 ? response({}) : response({job_id: `job-${index}`, filename: REQUIRED[index]}, {}, 202);
      });
      const sessionId = dataset.startFetchSession();
      let publications = 0;
      const loading = assert.rejects(dataset.loadDataset(ENTRY.value, {
        sessionId, onFileReady: () => { publications++; },
      }), dataset.isFetchCancelledError);
      await flush();
      const cancellation = dataset.cancelActiveFetchSession();
      const repeated = await dataset.cancelActiveFetchSession();
      assert.deepEqual(repeated.cancelledJobIds, ["job-0", "job-1"]);
      const replacement = replaceSession ? dataset.startFetchSession() : null;
      pendingDelete.resolve(response({status: "cancelled"}));
      assert.deepEqual(await cancellation, {cancelled: true, cancelledJobIds: ["job-0", "job-1"]});
      await finish(loading);
      assert.equal(calls.filter(call => call.method === "DELETE").length, 2);
      assert.ok(calls.filter(call => call.method !== "DELETE" && call.signal)
        .every(call => call.signal.aborted));
      assert.equal(publications, 0);
      assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
      assert.equal(warnings.length, 1);
      assert.match(warnings[0][0], /Failed to cancel job job-1/);
      dataset.endFetchSession(sessionId);
      if (replacement) {
        assert.equal(dataset.isFetchSessionRunning(), true);
        dataset.endFetchSession(replacement);
      }
    } finally {
      console.warn = originalWarn;
    }
  }
  for (const failure of ["http", "transport", "json", "cancelled", "error", "missing", "unknown", "deadline"]) {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    let reads = 0, polls = 0;
    const states = [];
    dataset.setDatasetActivityObserver(event => states.push(event));
    const started = now;
    mockFetch(({url, signal}) => {
      if (!url.startsWith("/api/job/")) {
        if (!url.endsWith(REQUIRED[0])) return response(row("other"));
        reads++;
        return response({job_id: "failure-job", filename: REQUIRED[0]}, {}, 202);
      }
      polls++;
      assert.equal(signal.aborted, false);
      if (failure === "transport") throw new TypeError("poll disconnected");
      if (failure === "json") return {...response({}), json: async () => { throw new SyntaxError("bad poll JSON"); }};
      if (failure === "http") return response({}, {}, 503);
      if (failure === "deadline") {
        if (polls === 1) now = started + 900_000;
        else now = started + 901_000;
        assert.ok(polls <= 2, "deadline failed to stop polling");
        return response({status: "running"});
      }
      return response({status: failure === "unknown" ? "surprise" : failure === "missing" ? undefined : failure,
        detail: "failure context"});
    });
    const sessionId = dataset.startFetchSession();
    const loading = dataset.loadDataset(ENTRY.value, {sessionId});
    if (failure === "cancelled") await finish(assert.rejects(loading, dataset.isFetchCancelledError));
    else {
      assert.equal(await finish(loading), null, failure);
      assert.match(document.getElementById("fetch-status-line-content").textContent, /Incomplete dataset/);
    }
    assert.equal(reads, 1, "failed polls never redispatch a dataset");
    assert.equal(polls, failure === "deadline" ? 2 : 1);
    if (["cancelled", "error", "missing", "unknown"].includes(failure)) {
      assert.ok(states.some(event => event.type === "job-status"
        && event.metadata.jobId === "failure-job" && event.metadata.filename === REQUIRED[0]));
    }
    assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
    dataset.endFetchSession(sessionId);
  }
  for (const checkpointFailure of ["transport", "json", "http", "repeated", "cancel-body"]) {
    const dataset = await freshModule();
    cachedFetch();
    const accepted = await finish(dataset.loadDataset(ENTRY.value));
    const body = deferred();
    let reads = 0, polls = 0, checkpoints = 0, publications = 0;
    const warnings = [], originalWarn = console.warn;
    console.warn = (...args) => warnings.push(args);
    try {
      mockFetch(({url, signal}) => {
        if (url.endsWith("checkpoint.partial.json")) {
          checkpoints++;
          if (checkpointFailure === "transport") throw new TypeError("checkpoint disconnected");
          if (checkpointFailure === "json") return {...response({}), json: async () => { throw new SyntaxError("bad checkpoint JSON"); }};
          if (checkpointFailure === "http") return response({}, {}, 503);
          if (checkpointFailure === "cancel-body") return {...response({}), json: () => body.promise};
          return response(row("checkpoint"));
        }
        if (url.startsWith("/api/job/")) {
          polls++;
          return response(polls <= 2 ? {status: polls === 1 ? "cancelling" : "running",
            checkpoint_is_newer_than_final: true, checkpoint_last_modified: 1,
            checkpoint_filename: "checkpoint.partial.json"} : {status: "done"});
        }
        if (url.endsWith(REQUIRED[0])) {
          reads++;
          if (reads === 1) return response({job_id: "checkpoint-job", filename: REQUIRED[0]}, {}, 202);
          if (signal.aborted) throw new DOMException("Aborted", "AbortError");
          return response(row("final"));
        }
        return response(row("other"));
      });
      const sessionId = dataset.startFetchSession();
      const loading = dataset.loadDataset(ENTRY.value, {sessionId, onFileReady: () => { publications++; }});
      if (checkpointFailure === "cancel-body") {
        const rejected = assert.rejects(loading, dataset.isFetchCancelledError);
        await flush();
        const [id, timer] = timers.entries().next().value;
        timers.delete(id); now += timer.delay; timer.callback();
        await flush();
        assert.equal(checkpoints, 1);
        const beforeCancel = publications;
        await dataset.cancelActiveFetchSession();
        body.resolve(row("stale-checkpoint"));
        await finish(rejected);
        assert.equal(publications, beforeCancel);
        assert.equal(dataset.restoreLastKnownGoodDataset(), accepted);
      } else {
        const loaded = await finish(loading);
        assert.equal(loaded.isPartial, false);
        assert.ok(loaded.rows.some(record => record.name === "final"));
        assert.equal(checkpoints, checkpointFailure === "repeated" ? 1 : 2);
        assert.equal(warnings.length, ["transport", "json"].includes(checkpointFailure) ? 2 : 0);
        assert.equal(publications, checkpointFailure === "repeated" ? 3 : 2);
      }
      dataset.endFetchSession(sessionId);
    } finally {
      console.warn = originalWarn;
    }
  }
  {
    const dataset = await freshModule();
    const standalone = DATASET_REGISTRY.find((item) => item.value === "otbr_cli_diagnostics_nodes_multicast");
    const combined = DATASET_REGISTRY.find((item) => item.value === "otbr_cli_mesh_diagnostics_multicast");
    const [ftdFile, nodesFile] = combined.files;
    const checkpoint = nodesFile.replace(/\.json$/, ".partial.json");
    let reads = 0, polls = 0;
    const calls = mockFetch(({ url }) => {
      if (url.endsWith(AUXILIARY)) return response({ networkName: "Characterization" });
      if (url.endsWith(checkpoint)) return response(row("preview"));
      if (url === "/api/job/multicast") return response(++polls === 1 ? {
        status: "running", checkpoint_is_newer_than_final: true,
        checkpoint_filename: checkpoint, checkpoint_last_modified: 1,
      } : { status: "done" });
      assert.ok(url.endsWith(nodesFile));
      return ++reads === 1 ? response({ job_id: "multicast", filename: nodesFile }, {}, 202)
        : response(row("final"));
    });
    const sessionId = dataset.startFetchSession();
    const accepted = await finish(dataset.loadDataset(standalone.value, { sessionId, onFileReady() {} }));
    assert.equal(accepted.fetchMetrics.checkpointUpdateCount, 1);
    assert.equal(accepted.rows[0].name, "final");
    assert.equal(accepted.isPartial, false);
    assert.deepEqual(calls.filter(({ url }) => url.endsWith(nodesFile)).at(-1).headers,
      { "Cache-Control": `only-if-cached, max-age=${CACHE_ONLY_SECONDS}` });
    dataset.endFetchSession(sessionId);

    for (const first of [ftdFile, nodesFile]) {
      const pending = deferred();
      const calls = mockFetch(({ url }) => {
        if (url.endsWith(AUXILIARY)) return response({ networkName: "Characterization" });
        return url.endsWith(first) ? response(row("one")) : pending.promise;
      });
      const combinedSession = dataset.startFetchSession();
      const loading = dataset.loadDataset(combined.value, { sessionId: combinedSession, onFileReady() {} });
      await flush();
      assert.equal(dataset.currentDataset.isPartial, true);
      assert.deepEqual(dataset.currentDataset.loadedFiles, [first]);
      pending.resolve(response({}, {}, 404));
      assert.equal(await finish(loading), null);
      assert.equal(dataset.currentDataset, accepted);
      assert.deepEqual(calls.map(({ url }) => url),
        [...combined.files, AUXILIARY, ...combined.optionalFiles].map((file) => `/api/data/${file}`));
      dataset.endFetchSession(combinedSession);
    }
    // A missing optional file neither blocks nor marks the dataset partial.
    const [meshFile] = combined.optionalFiles;
    mockFetch(({ url }) => {
      if (url.endsWith(meshFile)) return response({}, {}, 404);
      if (url.endsWith(AUXILIARY)) return response({ networkName: "Characterization" });
      return response(row("both"), { "Last-Modified": "Wed, 30 Sep 2026 00:00:00 GMT" });
    });
    const withoutMesh = await finish(dataset.loadDataset(combined.value));
    assert.equal(withoutMesh.isPartial, false);
    assert.deepEqual(withoutMesh.loadedFiles, combined.files);
    assert.equal(Object.hasOwn(withoutMesh.auxiliaryFiles, meshFile), false);
    mockFetch(({ url }) => response(url.endsWith(meshFile) ? [] : url.endsWith(AUXILIARY)
      ? { networkName: "Characterization" } : row("both"), { "Last-Modified": "Wed, 30 Sep 2026 00:00:00 GMT" }));
    const withMesh = await finish(dataset.loadDataset(combined.value));
    assert.deepEqual(withMesh.auxiliaryFiles[meshFile], []);
    assert.equal(withMesh.fileCaptureTimes[meshFile], Date.parse("Wed, 30 Sep 2026 00:00:00 GMT"));
  }
  console.log(JSON.stringify({ scenarioCount, requestCount, controlledTimers: true }));
} finally {
  DATASET_REGISTRY.pop();
  Object.assign(globalThis, originalGlobals);
  Date.now = originalNow;
}
