import { trackedFetch, trackedJsonRequest } from "./tdash-activity.js";

export const HEALTH_RATINGS = Object.freeze({
  good: "Good", "needs-attention": "Needs attention", problem: "Problem", "not-checked": "Not checked",
});
const HEALTH_SOURCES = Object.freeze({
  "otbr-cli": "OTBR CLI", "otbr-restapi": "OTBR REST", "ha-matter-ws": "Home Assistant",
});
const PRESENCE_LABELS = Object.freeze({
  observed: "Seen", missing: "Not seen last night", offline: "Offline", "not-assessed": "Not assessed",
});
const INLINE_DEVICE_LIMIT = 6;
const OPEN_CHANGE_LIMIT = 12;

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
    const error = new Error(response.statusText || `Health service unavailable (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function healthQuery(networkId, checkId, extra = {}) {
  const query = new URLSearchParams();
  if (networkId) query.set("network", networkId);
  if (checkId) query.set("check", checkId);
  Object.entries(extra).forEach(([name, value]) => query.set(name, value));
  const text = query.toString();
  return text ? `?${text}` : "";
}

export function fetchNetworkHealth(networkId, checkId, signal) {
  return healthRequest(`api/health${healthQuery(networkId, checkId)}`, signal);
}

export function fetchHealthChanges(networkId, checkId, signal) {
  return healthRequest(`api/health/changes${healthQuery(networkId, checkId)}`, signal);
}

export function fetchHealthChecks(networkId, signal) {
  return healthRequest(`api/health/checks${healthQuery(networkId)}`, signal);
}

export function fetchHealthCapabilities(signal) {
  return healthRequest("api/health/capabilities", signal);
}

export async function startHealthProcessing(signal) {
  const { response, payload } = await trackedJsonRequest("api/health/process", {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: "{}",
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

export function fetchHealthDevice(networkId, checkId, deviceId, signal) {
  return healthRequest(
    `api/health/devices/${encodeURIComponent(deviceId)}${healthQuery(networkId, checkId)}`, signal,
  );
}

export function fetchHealthRoster(networkId, checkId, view, signal) {
  return healthRequest(`api/health/roster${healthQuery(networkId, checkId, {
    limit: String(view.limit ?? 100), offset: String(view.offset), q: view.search, presence: view.presence,
    rosterState: view.rosterState, sort: view.sort.column, direction: view.sort.direction,
  })}`, signal);
}

export function fetchHealthRosterDevice(networkId, checkId, deviceId, signal) {
  return healthRequest(
    `api/health/roster/${encodeURIComponent(deviceId)}${healthQuery(networkId, checkId)}`, signal,
  );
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
      const code = details.match(/^(stale-revision):/)?.[1];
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

export function isHealthRosterPageForQuery(page, checkId, offset, limit) {
  return page?.schemaVersion === 2 && page.checkId === checkId
    && Array.isArray(page.devices)
    && Number.isInteger(page.total) && page.total >= 0
    && Number.isInteger(page.filteredTotal) && page.filteredTotal >= 0
    && Number.isInteger(page.limit) && page.limit === limit
    && Number.isInteger(page.offset) && page.offset === offset
    && page.devices.length <= limit
    && offset + page.devices.length <= page.filteredTotal;
}

export function activeRosterFilters(roster) {
  return [
    ["#health-roster-search", roster.search !== ""],
    ["#health-roster-presence", roster.presence !== "observed"],
    ["#health-roster-designation", roster.rosterState !== "all"],
  ].filter(([, active]) => active).map(([selector]) => selector);
}

export function formatCheckTime(timestamp) {
  const time = new Date(timestamp);
  return Number.isFinite(time.getTime())
    ? time.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "unknown time";
}

export function buildHealthStatus({ result = null, past = false, loading = false, error = "",
  refreshStatus = "", refreshDetail = "" } = {}) {
  const processing = {
    running: "Processing", cancelling: "Cancelling processing", cancelled: "Processing cancelled",
    completed: "Processing completed", unconfirmed: "Processing outcome unconfirmed",
    error: "Processing failed",
  }[refreshStatus] || "";
  const details = [];
  if (error) details.push({ label: "Health error", value: error });
  if (processing) details.push({ label: "Processing", value: [processing, refreshDetail].filter(Boolean).join(": ") });
  if (!result?.check) {
    const summary = loading ? "Loading health" : error ? "Health unavailable" : "No health data yet";
    return {
      summary: [summary, processing].filter(Boolean).join(" | "), details,
      state: loading ? "loading" : error ? "error" : "empty",
    };
  }
  details.push(
    { label: "Checked", value: formatCheckTime(result.check.collectedAt) },
    { label: "Compared with", value: result.comparedWith
      ? formatCheckTime(result.comparedWith.collectedAt) : "Nothing yet" },
    { label: "Network ID", value: result.networkId },
    { label: "Check ID", value: result.check.checkId },
    ...Object.entries(result.check.sources).map(([source, state]) => (
      { label: HEALTH_SOURCES[source] ?? source, value: state })),
  );
  return {
    summary: [HEALTH_RATINGS[result.rating], `Checked ${formatAge(result.check.collectedAt)}`,
      past && "Past check", processing, error && "Refresh failed"].filter(Boolean).join(" | "),
    details, state: error ? "error" : "ready",
  };
}

export function formatHealthInsightsTabAccessibleName(label, count, unit) {
  if (count === null) return label;
  return `${label}, ${count} ${unit}${count === 1 ? "" : "s"}`;
}

export function renderHealthStatus(container, { result, loading, error, refreshStatus }) {
  if (!container) return;
  container.replaceChildren();
  const busy = ["running", "cancelling"].includes(refreshStatus);
  container.hidden = !busy && !loading && (Boolean(error) || !result?.check);
  if (container.hidden) return;
  appendText(container, "span", "Health:", "health-status-label");
  if (busy || !result?.check) {
    appendText(container, "span", busy ? "processing" : "loading", "health-status-state is-loading");
    return;
  }
  appendText(container, "span", HEALTH_RATINGS[result.rating], `health-status-state rating-${result.rating}`);
  const time = appendText(container, "time", formatAge(result.check.collectedAt), "health-status-detail");
  time.dateTime = result.check.collectedAt;
  time.title = `Checked ${formatCheckTime(result.check.collectedAt)}`;
}

export function renderHealthNights(select, checks, pinnedCheckId) {
  if (!select) return;
  select.replaceChildren();
  const add = (value, text) => {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = text;
    select.appendChild(option);
  };
  add("", checks.length ? `Newest: ${formatCheckTime(checks[0].collectedAt)}` : "No checks stored");
  checks.slice(1).forEach(({ checkId, collectedAt }) => add(checkId, formatCheckTime(collectedAt)));
  select.value = pinnedCheckId ?? "";
  select.disabled = checks.length < 2;
}

function appendDeviceButton(parent, device, focusKey, actions) {
  const button = appendText(parent, "button", device.name, "health-device-button");
  button.type = "button";
  button.dataset.deviceId = device.deviceId;
  button.dataset.healthFocusKey = `${focusKey}:${device.deviceId}`;
  button.title = `Show ${device.name} (${device.deviceId.replace(/^extaddr:/, "")})`;
  button.addEventListener("click", () => actions.inspect?.(device.deviceId, button.dataset.healthFocusKey));
  return button;
}

function appendDevices(parent, devices, focusKey, actions, separator = "") {
  let target = parent;
  if (devices.length > INLINE_DEVICE_LIMIT) {
    target = appendText(parent, "details", "", "health-item-devices");
    appendText(target, "summary", `${devices.length} devices`);
  }
  const list = appendText(target, "div", "", "health-device-list");
  devices.forEach((device, index) => {
    if (separator && index) appendText(list, "span", separator, "health-device-separator");
    appendDeviceButton(list, device, focusKey, actions);
  });
}

function appendHealthItem(list, item, actions) {
  const link = item.rule === "weak-link";
  const row = appendText(list, "li", "", `health-item${item.severity ? ` severity-${item.severity}` : ""}`);
  row.dataset.itemKey = item.key;
  const heading = appendText(row, "div", "", "health-item-heading");
  if (!link) appendText(heading, "strong", item.title);
  if (item.new) appendText(heading, "span", "New", "health-item-new");
  if (item.devices.length) appendDevices(link ? heading : row, item.devices, item.key, actions, link ? "→" : "");
  appendText(row, "p", item.summary);
  const deviceIds = item.devices.map(({ deviceId }) => deviceId);
  if (actions.topologyTargets?.(deviceIds)) {
    const button = appendText(row, "button", "Show in topology", "health-item-action");
    button.type = "button";
    button.dataset.healthFocusKey = `${item.key}:topology`;
    button.setAttribute("aria-label", `Show in topology: ${item.title}, ${
      item.devices.map(({ name }) => name).slice(0, 3).join(", ")}`);
    button.addEventListener("click", () => actions.showTopology?.(deviceIds));
  }
}

function appendHealthSection(container, title, note = "") {
  const section = appendText(container, "section", "", "health-section");
  appendText(section, "h3", title);
  if (note) appendText(section, "p", note, "health-section-note");
  return appendText(section, "ul", "", "health-item-list");
}

export function renderHealthAttention(container, model, actions = {}) {
  if (!container) return;
  container.replaceChildren();
  const { result } = model;
  if (model.error) appendText(container, "p", `Health is unavailable: ${model.error}`, "error");
  if (!result?.check) {
    if (!model.error) {
      appendText(container, "p", model.loading ? "Loading health…"
        : "No health data yet. Collect data, then choose Process.", "health-empty");
    }
    return;
  }
  const rating = HEALTH_RATINGS[result.rating];
  const header = appendText(container, "header", "", `health-rating rating-${result.rating}`);
  appendText(header, "h3", rating);
  appendText(header, "p", result.headline.replace(`${rating}: `, "").replace(/^./, (letter) => letter.toUpperCase()));
  if (result.notes.length) {
    const notes = appendText(container, "ul", "", "health-notes");
    result.notes.forEach((note) => appendText(notes, "li", note));
  }
  if (result.items.length) {
    const list = appendHealthSection(container, `${result.items.length} item${result.items.length === 1 ? "" : "s"}`);
    result.items.forEach((item) => appendHealthItem(list, item, actions));
  }
  if (result.weakLinks.length) {
    const list = appendHealthSection(container, "Weak links", "Listed for information. They do not lower the rating.");
    result.weakLinks.forEach((item) => appendHealthItem(list, item, actions));
  }
  if (result.notSeen.length) {
    const list = appendHealthSection(container, "Not seen last night", "They are Offline if the next check misses them too.");
    result.notSeen.forEach((device) => {
      appendDeviceButton(appendText(list, "li", "", "health-item"), device, "not-seen", actions);
    });
  }
}

const deviceOnly = (row, item, key, actions) => { appendDeviceButton(row, item, key, actions); };
const fromTo = (describe) => (row, item, key, actions) => {
  appendDeviceButton(row, item, key, actions);
  appendText(row, "span", `${describe(item.from)} → ${describe(item.to)}`);
};
const changedLink = (row, item, key, actions) => {
  appendDevices(row, item.devices, key, actions, "↔");
  appendText(row, "span", `${Math.round(100 * item.messageLoss)}% of messages lost`);
};
const plainAddress = (values) => values.map((value) => value.replace(/^extaddr:/, "")).join(", ");
const CHANGE_SECTIONS = Object.freeze([
  ["disappeared", "Disappeared", deviceOnly],
  ["returned", "Came back", deviceOnly],
  ["appeared", "Appeared", deviceOnly],
  ["addressChanges", "Changed address", fromTo(plainAddress)],
  ["partitionChanges", "Changed partition", (row, item, key, actions) => {
    appendText(row, "span", `From ${item.from} to ${item.to}`);
    appendDevices(row, item.devices, key, actions);
  }],
  ["parentChanges", "Changed parent", fromTo(({ name }) => name)],
  ["roleChanges", "Changed role", fromTo((role) => role)],
  ["weakLinks", "Links that became weak", changedLink],
  ["recoveredLinks", "Links that recovered", changedLink],
]);

export function countHealthChanges(changes) {
  return changes?.comparedWith
    ? Object.values(changes.changes).reduce((total, items) => total + items.length, 0) : null;
}

export function renderHealthChanges(container, model, actions = {}) {
  if (!container) return;
  const closed = new Set(Array.from(container.querySelectorAll("details[data-change]"))
    .filter(({ open }) => !open).map(({ dataset }) => dataset.change));
  const opened = new Set(Array.from(container.querySelectorAll("details[data-change]"))
    .filter(({ open }) => open).map(({ dataset }) => dataset.change));
  container.replaceChildren();
  const { changes } = model;
  if (model.changesError) appendText(container, "p", `Changes are unavailable: ${model.changesError}`, "error");
  if (!changes) {
    if (!model.changesError) {
      appendText(container, "p", model.loading ? "Loading changes…" : "No health data yet.", "health-empty");
    }
    return;
  }
  if (changes.comparedWith) {
    appendText(container, "p", `Checked ${formatCheckTime(changes.check.collectedAt)}, compared with ${
      formatCheckTime(changes.comparedWith.collectedAt)}.`, "health-section-note");
  }
  if (changes.notes.length) {
    const notes = appendText(container, "ul", "", "health-notes");
    changes.notes.forEach((note) => appendText(notes, "li", note));
  }
  if (countHealthChanges(changes) === 0) appendText(container, "p", "No changes found.", "health-empty");
  CHANGE_SECTIONS.forEach(([key, title, describe]) => {
    const items = changes.changes[key];
    if (!items.length) return;
    const section = appendText(container, "details", "", "health-section");
    section.dataset.change = key;
    section.open = opened.has(key) || (!closed.has(key) && items.length <= OPEN_CHANGE_LIMIT);
    appendText(section, "summary", `${title} (${items.length})`);
    const list = appendText(section, "ul", "", "health-item-list");
    items.forEach((item) => {
      describe(appendText(list, "li", "", "health-item health-change"), item, `changes:${key}`, actions);
    });
  });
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

function presenceLabel(value) {
  return PRESENCE_LABELS[value] ?? rosterLabel(value);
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
      ? "No devices were seen in this check."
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
        appendText(cell, "small", `${presenceLabel(device.presenceState)} · ${rosterLabel(device.rosterState)} · ${
          device.lastEndpointPresenceAt ? formatAge(device.lastEndpointPresenceAt) : "Never observed"}`,
        "health-roster-mobile-meta");
      } else if (column.key === "presence") {
        appendText(cell, "span", presenceLabel(device.presenceState));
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
  appendText(container, "p", `Presence in this check: ${
    presenceLabel(detail.presenceState || presenceState)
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
      ? "Add to Roster requires a stored check."
      : unavailableReason === "device-not-present-in-context"
        ? "Add to Roster is available only for a device seen in this check."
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

function appendFacts(container, title, facts) {
  const known = facts.filter(([, value]) => value !== null && value !== undefined && value !== "");
  if (!known.length) return;
  const section = appendText(container, "section", "", "device-insights-source");
  appendText(section, "h4", title);
  const list = appendText(section, "dl", "", "health-facts");
  known.forEach(([label, value]) => {
    appendText(list, "dt", label);
    appendText(list, "dd", String(value));
  });
}

const percent = (value, digits = 0) => (value == null ? null : `${(100 * value).toFixed(digits)}%`);

function radioFacts(signal, usual = {}) {
  if (!signal) return [];
  const usually = (value) => (value == null ? "" : `, usually ${value}`);
  return [
    ["Frames sent", signal.framesSent],
    ["Channel busy", signal.channelBusyPer100 == null ? null
      : `${signal.channelBusyPer100} per 100 frames${usually(usual.channelBusyPer100)}`],
    ["Frames given up", signal.framesGivenUp],
    ["Receive errors", signal.receiveErrorShare == null ? signal.receiveErrors
      : `${signal.receiveErrors}, ${percent(signal.receiveErrorShare, 1)} of frames heard${
        usually(percent(usual.receiveErrorShare, 1))}`],
  ];
}

export function renderDeviceHealth(container, model, actions = {}) {
  if (!container) return;
  container.replaceChildren();
  const { device } = model;
  if (!device) {
    appendText(container, "p", model.loading ? "Loading device health…"
      : model.error || "This device is not in the selected check.", "device-insights-empty");
    return;
  }
  appendText(container, "h3", device.name, "device-insights-title");
  appendText(container, "p", [device.role ?? "Unknown role", device.isBorderRouter && "border router",
    `checked ${formatAge(device.check.collectedAt)}`].filter(Boolean).join(" · "), "health-section-note");
  const items = [...device.items, ...device.weakLinks];
  if (items.length) {
    const list = appendHealthSection(container, "Needs attention");
    items.forEach((item) => appendHealthItem(list, item, actions));
  } else appendText(container, "p", "Nothing is listed for this device.", "device-insights-empty");
  appendFacts(container, "Presence", [
    ["In this check", device.present ? "Seen" : "Not seen"],
    ["Last seen", device.lastSeenAt && formatCheckTime(device.lastSeenAt)],
    ["Home Assistant", device.homeAssistant === "unknown" ? null : device.homeAssistant],
    ["Parent", device.parent?.name], ["Partition", device.partitionId],
  ]);
  appendFacts(container, "Radio since last night", [
    ...radioFacts(device.radio.sinceLastNight, device.radio.usual),
    ["Retries", device.radio.retries], ["Damaged frames", device.radio.damagedFrames],
  ]);
  appendFacts(container, "Radio during collection", radioFacts(device.radio.duringCollection));
  appendFacts(container, "Other readings", [
    ["Time as router", device.routerRolePercent == null ? null : `${device.routerRolePercent}%`],
    ["Diagnostic timeouts", device.diagnosticTimeouts.length || null],
  ]);
  if (!device.links.length) return;
  const section = appendText(container, "details", "", "device-insights-source");
  appendText(section, "summary", `Links (${device.links.length})`);
  const wrap = appendText(section, "div", "", "health-link-table");
  const table = document.createElement("table");
  const head = table.createTHead().insertRow();
  const columns = [
    ["Reported by", ({ reporter }) => reporter.name], ["About", ({ peer }) => peer.name],
    ["Signal", ({ signalDbm }) => (signalDbm == null ? null : `${signalDbm} dBm`)],
    ["Margin", ({ linkMarginDb }) => (linkMarginDb == null ? null : `${linkMarginDb} dB`)],
    ["Quality in/out", ({ linkQualityIn, linkQualityOut }) => (
      linkQualityIn == null && linkQualityOut == null ? null : `${linkQualityIn ?? "–"}/${linkQualityOut ?? "–"}`)],
    ["Messages lost", ({ messageLoss }) => percent(messageLoss, 1)],
    ["Frame errors", ({ frameErrors }) => percent(frameErrors, 1)],
    ["Queued", ({ queuedMessages }) => queuedMessages],
  ];
  columns.forEach(([title]) => {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = title;
    head.appendChild(cell);
  });
  const body = table.createTBody();
  device.links.forEach((link) => {
    const row = body.insertRow();
    columns.forEach(([, read]) => { row.insertCell().textContent = String(read(link) ?? "–"); });
  });
  wrap.appendChild(table);
}
