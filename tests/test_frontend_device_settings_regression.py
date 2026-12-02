from __future__ import annotations

from pathlib import Path
import subprocess


REPO_ROOT = Path(__file__).resolve().parents[1]
UTILS_JS = REPO_ROOT / "src" / "js" / "tdash-utils.js"
TOPOLOGY_JS = REPO_ROOT / "src" / "js" / "tdash-topology-renderer.js"
TOPOLOGY_VIEW_MODEL_JS = REPO_ROOT / "src" / "js" / "tdash-topology-view-model.js"
TABLE_JS = REPO_ROOT / "src" / "js" / "tdash-table-renderer.js"
DATASET_JS = REPO_ROOT / "src" / "js" / "tdash-dataset.js"
UI_JS = REPO_ROOT / "src" / "js" / "tdash-ui.js"
HTML = REPO_ROOT / "src" / "tdash.html"
CONSTANTS_JS = REPO_ROOT / "src" / "js" / "tdash-constants.js"
DIAGNOSTICS_JS = REPO_ROOT / "src" / "js" / "tdash-device-diagnostics.js"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_diagnostic_invocation_and_protocol_execution() -> None:
    result = subprocess.run(
        ["node", "tests/js/run-device-diagnostics.mjs", "--ui"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_device_label_body_completion_owns_selection_and_loading() -> None:
    result = subprocess.run(
        ["node", "--unhandled-rejections=strict", "--input-type=module", "-e", r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { getColumnValue, toText } from "./src/js/tdash-utils.js";
import { canonicalizeExtAddress } from "./src/js/tdash-device-fields.js";
import { canonicalLabelEui, enrichRows, loadStaticLabelMap } from "./src/js/tdash-dataset.js";

const source = readFileSync("./src/js/tdash-ui.js", "utf8");
const settings = source.slice(source.indexOf("const DEVICE_EXTADDRESS_PATTERN"),
  source.indexOf("function initDeviceSettings()"));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
const A = { extAddress: "aaaaaaaaaaaaaaaa", deviceLabel: "Raw A",
  attributes: { eui: "0123456789abcdef" } };
const B = { extAddress: "bbbbbbbbbbbbbbbb", deviceLabel: "Raw B" };
globalThis.fetch = async () => new Response(JSON.stringify([
  { extAddress: A.extAddress, deviceLabel: "Saved A", eui: A.attributes.eui },
  { extAddress: B.extAddress, deviceLabel: "Saved B", previousExtAddresses: ["cccccccccccccccc"] },
  { extAddress: "dddddddddddddddd", deviceLabel: "Duplicate 1", eui: "fedcba9876543210" },
  { extAddress: "eeeeeeeeeeeeeeee", deviceLabel: "Duplicate 2", eui: "fedcba9876543210" },
]));
await loadStaticLabelMap();
assert.deepEqual(enrichRows([
  { ...B, eui: A.attributes.eui },
  { extAddress: "cccccccccccccccc", eui: A.attributes.eui },
  { extAddress: "1212121212121212", attributes: { eui: A.attributes.eui } },
  { extAddress: "1313131313131313", eui: "fedcba9876543210" },
]).map((row) => row.deviceLabel), ["Saved B", "Saved B", "Saved A", undefined]);
function harness({ refreshFails = false } = {}) {
  const elements = new Map(), reads = [];
  const reloads = [];
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, {
      value: "", textContent: "", disabled: false, hidden: false,
      classList: { toggle() {} }, children: [],
      replaceChildren() { this.children = []; },
      append(...children) { this.children.push(...children); },
      querySelectorAll() { return []; },
      addEventListener() {},
    });
    return elements.get(id);
  };
  const context = vm.createContext({
    getColumnValue, toText, canonicalizeExtAddress, canonicalLabelEui,
    document: { getElementById: element, createElement: element, createDocumentFragment: () => element("fragment") },
    loadStaticLabelMap: async (options) => {
      reloads.push(options);
      if (refreshFails) throw new Error("map unavailable");
    },
    renderCurrentView() {},
    trackedFetch: async (_url, options) => {
      const body = deferred();
      const read = { body, status: 200, parsed: false, options };
      reads.push(read);
      return {
        get status() { return read.status; },
        get ok() { return [200, 201].includes(read.status); },
        json() { read.parsed = true; return body.promise; },
      };
    },
  });
  vm.runInContext(`${settings}
    globalThis.api = { state: deviceSettingsState, select: displaySelectedDevice,
      load: loadSelectedDeviceLabel, save: saveSelectedDeviceLabel };
  `, context);
  const snapshot = () => JSON.stringify({
    label: element("device-label").value,
    metadata: ["stored-eui", "comment"].map((id) => [
      element(`device-${id}`).textContent, element(`device-${id}-row`).hidden,
    ]),
    loaded: context.api.state.loadedLabel,
    loading: context.api.state.loading,
    status: element("device-settings-status").textContent,
    controls: ["device-label", "btn-device-settings-save", "btn-device-settings-cancel"]
      .map((id) => element(id).disabled),
  });
  return { ...context.api, reads, element, snapshot, reloads };
}
{
  const h = harness();
  h.select(A);
  const loading = h.load();
  await flush();
  h.reads[0].body.resolve({deviceLabel: "Saved A", eui: A.attributes.eui, comment: "<note>"});
  await loading;
  assert.equal(h.element("device-stored-eui").textContent, A.attributes.eui);
  assert.equal(h.element("device-comment").textContent, "<note>");
  assert.equal(h.element("device-comment-row").hidden, false);
  h.select(B);
  assert.equal(h.element("device-stored-eui-row").hidden, true);
  assert.equal(h.element("device-comment").textContent, "");
}
for (const disposition of ["other-device", "cleared", "same-address", "stale-error"]) {
  const h = harness();
  h.select(A);
  const old = h.load();
  await flush();
  assert.equal(h.reads[0].parsed, true, "must hold the body, not the headers");
  h.select(disposition === "cleared" ? null : disposition === "same-address" ? A : B);
  let newer;
  if (disposition !== "cleared") {
    newer = h.load();
    await flush();
    if (disposition === "same-address") {
      h.reads[1].body.resolve({ deviceLabel: "Newest A" });
      await newer;
    }
  }
  const before = h.snapshot();
  if (disposition === "stale-error") h.reads[0].body.reject(new Error("Old body failed"));
  else h.reads[0].body.resolve({ deviceLabel: "Obsolete A" });
  await old;
  assert.equal(h.snapshot(), before, disposition);
  if (newer && disposition !== "same-address") {
    assert.equal(h.state.loading, true);
    h.reads[1].body.resolve({ deviceLabel: "Saved B" });
    await newer;
    assert.equal(h.element("device-label").value, "Saved B");
    assert.equal(h.state.loading, false);
    assert.equal(h.element("device-label").disabled, false);
  }
  if (disposition === "cleared") {
    assert.equal(h.element("device-label").value, "");
    assert.equal(h.element("device-label").disabled, true);
  }
}
for (const outcome of ["success", "missing", "parse-error"]) {
  const h = harness();
  h.select(A);
  const loading = h.load();
  if (outcome === "missing") h.reads[0].status = 404;
  await flush();
  if (outcome === "parse-error") h.reads[0].body.reject(new Error("Invalid JSON"));
  else if (outcome === "success") h.reads[0].body.resolve({ deviceLabel: "Saved A" });
  await loading;
  assert.equal(h.state.loading, false);
  assert.equal(h.element("device-label").disabled, false);
  assert.equal(h.element("device-label").value, outcome === "success" ? "Saved A" : "Raw A");
  assert.equal(h.element("device-settings-status").textContent,
    outcome === "parse-error" ? "Invalid JSON" : "");
}
for (const [device, stale] of [[A, false], [B, false], [{ ...B, eui: "ffffffffffffffff" }, false], [A, true]]) {
  const h = harness();
  h.select(device);
  h.element("device-label").value = "Edited";
  const saving = h.save();
  await flush();
  const { options, body } = h.reads[0];
  assert.equal(options.method, "POST");
  assert.deepEqual(JSON.parse(options.body), device === A
    ? { deviceLabel: "Edited", observedEui: "0123456789abcdef" }
    : { deviceLabel: "Edited" });
  if (stale) h.select(B);
  const before = h.snapshot();
  body.resolve({ record: { deviceLabel: "Edited", extAddress: device.extAddress } });
  await saving;
  assert.equal(h.reloads.length, 1);
  assert.equal(h.reloads[0].cacheOnly, true);
  if (stale) assert.equal(h.snapshot(), before);
  else {
    assert.equal(h.element("device-label").value, "Edited");
    const status = h.element("device-settings-status").textContent;
    assert.ok(status.startsWith("Device label saved."));
  }
}
{
  const h = harness({ refreshFails: true });
  h.select(A);
  const loading = h.load();
  await flush();
  h.reads[0].body.resolve({ deviceLabel: "Saved A", extAddress: A.extAddress });
  await loading;
  assert.equal(h.element("btn-device-settings-save").disabled, false, "unchanged label can fill an EUI");
  const saving = h.save();
  await flush();
  h.reads[1].body.resolve({ record: { deviceLabel: "Saved A", extAddress: A.extAddress, eui: A.attributes.eui } });
  await saving;
  assert.equal(h.element("device-settings-status").textContent, "Saved, refresh failed: map unavailable");
}
{
  const h = harness();
  h.select(A);
  h.element("device-label").value = "Edit";
  const saving = h.save();
  await flush();
  h.reads[0].status = 409;
  h.reads[0].body.resolve({ reason: "observed-eui-owned-by-another-primary", proposals: [{
    action: "move", revision: "x", ownerLabel: "Old owner", ownerExtAddress: B.extAddress,
  }] });
  await saving;
  assert.equal(h.state.proposalPending, true);
  assert.equal(h.element("btn-device-settings-save").disabled, true);
  assert.equal(h.reloads.length, 0);
  h.select(B);
  assert.equal(h.state.proposalPending, false);
}
"""],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_device_selection_event_is_shared_by_both_renderers() -> None:
    utils_text = _read_text(UTILS_JS)
    topology_text = _read_text(TOPOLOGY_JS)
    table_text = _read_text(TABLE_JS)

    assert 'DEVICE_SELECTION_EVENT = "tdash:device-selected"' in utils_text
    assert "export function publishDeviceSelection(record, { direct = false, resolved = false } = {})" in utils_text
    assert "detail: { record: record ?? null, direct, resolved }" in utils_text
    assert "publishDeviceSelection(mergedDetails, { direct });" in topology_text
    assert "selectTableRow(_lastFilteredRows[idx] ?? row, tr);" in table_text
    assert "publishDeviceSelection(row, { direct: true });" in table_text


def test_direct_selection_resolves_current_dataset_and_reopens_only_when_valid() -> None:
    ui_text = _read_text(UI_JS)

    selection_start = ui_text.index("function clearSelectedDeviceDetails()")
    selection_end = ui_text.index("function renderWorkspaceLogs()", selection_start)
    selection_source = ui_text[selection_start:selection_end]

    assert "function resolveCurrentDeviceSelection(record)" in selection_source
    assert "getDeviceIdentityKeys(candidate).includes(identityKey)" in selection_source
    assert "if (matches.length === 1) return matches[0];" in selection_source
    assert "if (matches.length > 1) return null;" in selection_source
    assert "event.stopImmediatePropagation();" in selection_source
    assert "if (!record) clearSelectedDeviceDetails();" in selection_source
    assert 'if (record && selection.direct) {' in selection_source
    assert 'setContextDetailsMode("device");' in selection_source
    assert "contextDetailsController.setCollapsed(false);" in selection_source
    assert "publishDeviceSelection(record, { resolved: true });" in selection_source


def test_table_direct_selection_validates_details_and_filtering_clears_hidden_selection() -> None:
    table_text = _read_text(TABLE_JS)

    click_start = table_text.index('tr.addEventListener("click", () => {')
    click_end = table_text.index("fragment.appendChild(tr);", click_start)
    click_source = table_text[click_start:click_end]
    selection_start = table_text.index("function selectTableRow(")
    selection_end = table_text.index("function identityColumnForRow", selection_start)
    selection_source = table_text[selection_start:selection_end]
    filters_start = table_text.index("export function applyTableFilters")
    filters_end = table_text.index("export function renderTableForDataset", filters_start)
    filters_source = table_text[filters_start:filters_end]

    assert "selectTableRow(_lastFilteredRows[idx] ?? row, tr);" in click_source
    assert selection_source.index("if (details.length === 0) {") < selection_source.index(
        "publishDeviceSelection(row, { direct: true });"
    )
    assert "publishDeviceSelection(null, { direct: true });" in selection_source
    assert "sortedRows.includes(_selectedTableRow)" in filters_source
    assert "if (preserveSelection && !selectedRow) _selectedTableRow = null;" in filters_source


def test_selection_clear_paths_publish_null() -> None:
    topology_text = _read_text(TOPOLOGY_JS)
    table_text = _read_text(TABLE_JS)

    assert topology_text.count("publishDeviceSelection(null);") >= 3
    assert "publishDeviceSelection(null);" in table_text


def test_static_label_cache_can_override_stale_raw_labels() -> None:
    dataset_text = _read_text(DATASET_JS)
    enrichment_start = dataset_text.index("function enrichNodeWithStaticLabel(node)")
    enrichment_end = dataset_text.index(
        "export function enrichRows(",
        enrichment_start,
    )
    enrichment = dataset_text[enrichment_start:enrichment_end]

    assert "export function setStaticDeviceLabel(extaddr, deviceLabel, eui)" in dataset_text
    assert "staticExtaddrLabelMap.set(key, label);" in dataset_text
    assert "if (toText(node.deviceLabel)" not in enrichment
    assert "return { ...node, deviceLabel: label, device_label: label };" in enrichment


def test_settings_uses_authoritative_get_and_ownership_aware_save() -> None:
    ui_text = _read_text(UI_JS)

    assert "async function loadSelectedDeviceLabel()" in ui_text
    assert "if (response.status === 404)" in ui_text
    assert "async function saveSelectedDeviceLabel(confirmation = null)" in ui_text
    assert '/label-save`' in ui_text
    assert "await loadStaticLabelMap({ cacheOnly: true });" in ui_text
    assert "renderCurrentView();" in ui_text
    assert 'response.status === 201 ? "Device label added." : "Device label saved."' in ui_text


def test_settings_guards_stale_responses_and_supports_cancel() -> None:
    ui_text = _read_text(UI_JS)

    assert "requestVersion === deviceSettingsState.requestVersion" in ui_text
    assert "extAddress === deviceSettingsState.projection?.extAddress" in ui_text
    assert "inputEl.value = deviceSettingsState.loadedLabel;" in ui_text
    assert 'event.key === "Escape"' in ui_text
    assert 'event.key === "Enter"' in ui_text


def test_invalid_extaddress_is_treated_as_cleared_selection() -> None:
    ui_text = _read_text(UI_JS)

    assert "const hasValidSelection = candidateProjection?.hasValidExtAddress === true;" in ui_text
    assert "deviceSettingsState.record = hasValidSelection ? record : null;" in ui_text
    assert "deviceSettingsState.projection = hasValidSelection ? candidateProjection : null;" in ui_text


def test_settings_markup_starts_empty_and_disabled() -> None:
    html = _read_text(HTML)

    assert 'id="device-rloc16" class="detail-kv-value"></span>' in html
    assert 'id="device-extaddress" class="detail-kv-value"></span>' in html
    assert 'id="device-label" name="device-label" maxlength="128"' in html
    assert 'id="device-settings-status"' in html
    assert 'role="status" aria-live="polite"' in html
    assert "0xa800" not in html
    assert "4e866ce96501b9ed" not in html


def test_thread_details_section_precedes_matter_and_uses_source_fields() -> None:
    html = _read_text(HTML)
    constants_text = _read_text(CONSTANTS_JS)
    utils_text = _read_text(UTILS_JS)

    assert html.index('id="thread-list"') < html.index('id="matter-list"') < html.index('id="mdns-list"')
    assert 'sectionId: "thread-list"' in constants_text
    for field in (
        "modelName",
        "borderAgentIdHex",
        "extendedPanIdHex",
        "networkName",
        "threadNetworkDiagnostics.channel",
    ):
        assert f'"{field}"' in constants_text
    assert '`${listIdPrefix}thread-list`,' in utils_text


def test_reed_role_is_in_device_details_highlights() -> None:
    constants_text = _read_text(CONSTANTS_JS)
    highlights_start = constants_text.index('sectionId: "highlights-list"')
    highlights_end = constants_text.index('sectionId: "network-list"', highlights_start)
    details_start = constants_text.index('sectionId: "details-list"')
    details_end = constants_text.index("]);", details_start)

    assert '"isReed"' in constants_text[highlights_start:highlights_end]
    assert '"isReed"' not in constants_text[details_start:details_end]


def test_requested_native_field_registry_entries_are_available() -> None:
    constants_text = _read_text(CONSTANTS_JS)
    utils_text = _read_text(UTILS_JS)

    for field in (
        '"matter.available"',
        '"matter.isBridge"',
        '"extendedPanIdHex"',
        '"topologyId"',
        '"totalRoutes"',
        '"kind"',
        '"network_type"',
        '"routingRole"',
        '"macCounters.rxBroadcastCount"',
        '"macCounters.rxTotalCount"',
        '"macCounters.rxUnicastCount"',
        '"macCounters.txBroadcastCount"',
        '"macCounters.txTotalCount"',
        '"macCounters.txUnicastCount"',
        '"mleCounters.attachAttemptCount"',
        '"mleCounters.betterPartIdAttachAttemptsCount"',
        '"mleCounters.childRoleCount"',
        '"mleCounters.detachedRoleCount"',
        '"mleCounters.leaderRoleCount"',
        '"mleCounters.newParentCount"',
        '"mleCounters.partIdChangesCount"',
        '"mleCounters.routerRoleCount"',
    ):
        assert field in constants_text
    assert 'sectionId: "matter-list"' in constants_text
    for field in (
        "matter.deviceLabel",
        "matter.nodeId",
        "matter.matterId",
        "matter.vendorName",
        "matter.vendorModel",
        "matter.serialNumber",
        "matter.matterVersion",
        "matter.dateCommissioned",
        "matter.lastInterview",
        "deviceTypes",
        "networkInterfaces",
    ):
        assert f'"{field}"' in constants_text
    assert '`${listIdPrefix}matter-list`,' in utils_text


def test_table_category_control_is_registry_driven_and_precedes_more_info() -> None:
    html = _read_text(HTML)
    table_text = _read_text(TABLE_JS)
    ui_text = _read_text(UI_JS)

    assert html.index('id="table-column-category"') < html.index('id="btn-more-info"')
    assert 'value="all">All</option>' in html
    assert "getTableColumnCategories" in table_text
    assert "DEVICE_DETAILS_SECTIONS" in table_text
    assert "function populateTableColumnCategories(rows)" in ui_text
    assert "populateTableColumnCategories(tableRows);" in ui_text
    assert 'applyTableFilters({ preserveSelection: true })' in ui_text
    assert "let _tableSort = null;" in table_text
    assert "function sortedTableRows(rows)" in table_text


def test_insights_panel_uses_shared_selection_and_evaluator() -> None:
    ui_text = _read_text(UI_JS)
    html = _read_text(HTML)

    assert 'id="device-insights-panel-content" role="status" aria-live="polite"' in html
    assert "evaluateDiagnosticsForRecord," in ui_text
    assert "selectHighestQualifyingDiagnosticEvaluations," in ui_text
    assert "function renderDeviceInsights(record)" in ui_text
    assert 'contentEl.replaceChildren();' in ui_text
    assert "evaluateDiagnosticsForRecord(record, currentView)" in ui_text
    assert "selectHighestQualifyingDiagnosticEvaluations(" in ui_text
    assert "evaluation.triggered || (isMoreInfoEnabled() && evaluation.metricText)" in ui_text
    assert "renderDeviceInsights(deviceInsightsState.record);" in ui_text
    assert "document.addEventListener(DEVICE_SELECTION_EVENT" in ui_text
    assert "function initDeviceInsights()" in ui_text
    assert "initDeviceInsights();" in ui_text


def test_diagnostics_tab_and_lifecycle_are_separate_from_sync() -> None:
    ui_text = _read_text(UI_JS)
    html = _read_text(HTML)
    diagnostics_text = _read_text(DIAGNOSTICS_JS)

    assert html.index('id="btn-device-details-insights"') < html.index(
        'id="btn-device-details-diagnostics"'
    ) < html.index('id="btn-device-details-settings"')
    assert 'id="device-diagnostics-status"' in html
    assert 'role="status" aria-live="polite"' in html
    assert 'id="btn-device-diagnostics-cancel"' in html
    assert 'name="device-diagnostics-counters" value="both"' in html
    assert 'fetch("/api/device-actions"' in ui_text
    assert '`/api/device-action-jobs/${encodeURIComponent(invocation.jobId)}`' in ui_text
    assert "invocation.version === deviceDiagnosticsState.invocationVersion" in ui_text
    assert "buildDeviceDiagnosticsModel" in diagnostics_text
    assert 'DEVICE_ACTIONS.MATTER_PING' in diagnostics_text
    assert 'DEVICE_ACTIONS.SYSTEM_PING' in diagnostics_text


def test_network_insights_uses_aggregation_and_dataset_refresh_lifecycle() -> None:
    ui_text = _read_text(UI_JS)
    html = _read_text(HTML)

    assert 'id="network-insights-content" role="status" aria-live="polite"' in html
    assert "aggregateNetworkDiagnosticsForRows," in ui_text
    assert "function renderNetworkInsights()" in ui_text
    assert "contentEl.replaceChildren();" in ui_text
    legacy_start = ui_text.index("function renderLegacyNetworkInsights(contentEl, dataset)")
    legacy_source = ui_text[legacy_start:ui_text.index("\nfunction ", legacy_start + 1)]
    assert "aggregateNetworkDiagnosticsForRows(dataset.rows)" in legacy_source
    assert "renderLegacyNetworkInsights(contentEl, currentDataset);" in ui_text
    assert 'id="health-insights-workspace" hidden' in html
    assert 'id="health-insights-announcement"' in html
    assert "renderHealthInsights(healthWorkspaceEl" in ui_text
    assert "renderNetworkInsights();\n  const view = currentView;" in ui_text
    assert "renderNetworkInsights();\ninitDeviceDetailsPanelTabs();" in ui_text
    assert "NETWORK_INSIGHT_DEVICE_LIMIT = 10" in ui_text
    assert "condition.triggeredDevices.slice(0, NETWORK_INSIGHT_DEVICE_LIMIT)" in ui_text
    assert "Load a dataset to view network diagnostic insights." in ui_text
    assert "dataset.entry.healthEligible === false" in legacy_source
    assert "Health assessment is unavailable for this dataset." in ui_text
    assert "No eligible Thread devices are available in this dataset." in ui_text
    assert "Eligible Thread devices do not provide diagnostic metrics." in ui_text
    assert "not triggering this condition." in ui_text


def test_topology_selection_includes_adapted_node_diagnostic_fields() -> None:
    topology_text = _read_text(TOPOLOGY_VIEW_MODEL_JS)

    assert "const TOPOLOGY_DIAGNOSTIC_FIELDS" in topology_text
    assert "TOPOLOGY_DIAGNOSTIC_FIELDS.map((field) => [field, node[field]])" in topology_text
    assert "mergeForDisplay(viewModel.rawByIdForDetails.get(selectedId) || {}, diagnosticDetails)" in topology_text