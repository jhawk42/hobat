"""Browser health requests stay on the dashboard's direct or proxied origin."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_roster_filter_count_excludes_defaults() -> None:
    script = r"""
      import assert from "node:assert/strict";
      import {activeRosterFilters} from "./src/js/tdash-health.js";
      const roster = {search: "", presence: "observed", rosterState: "all", offset: 100};
      assert.deepEqual(activeRosterFilters(roster), []);
      assert.deepEqual(activeRosterFilters({...roster, search: "lamp", rosterState: "expected"}),
        ["#health-roster-search", "#health-roster-designation"]);
    """
    result = subprocess.run(
        ["node", "--experimental-default-type=module", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_collapsed_area_selector_uses_shared_activation_without_hidden_focus() -> None:
    script = r"""
      import assert from "node:assert/strict";
      import fs from "node:fs";
      import vm from "node:vm";
      const source = fs.readFileSync("src/js/tdash-ui.js", "utf8");
      const start = source.indexOf("function activateHealthTab(");
      const end = source.indexOf('\ndocument.getElementById("health-insights-subview-select")', start);
      const focus = [];
      const element = (id, visible = true) => ({id, visible,
        classList: {toggle() {}}, focus() {focus.push(id);}});
      const nodes = Object.fromEntries(["device-details", "health-insights-subview-select",
        "health-tab-attention", "health-tab-changes", "health-tab-roster"]
        .map(id => [id, element(id, !id.startsWith("health-tab-"))]));
      let renders = 0;
      const collapsed = [];
      const context = {
        HEALTH_INSIGHTS_TABS: ["attention", "changes", "roster"].map(id => ({id})),
        healthInsightsTab: "attention", rosterNavigationGeneration: 0,
        healthInsightsState: {rosterDetail: null},
        document: {getElementById: id => nodes[id]}, saveRosterScroll() {},
        isVisibleHealthControl: element => Boolean(element?.visible),
        contextDetailsController: {setCollapsed: value => collapsed.push(value)},
        renderNetworkInsights() {renders++;},
      };
      vm.createContext(context);
      vm.runInContext(source.slice(start, end), context);
      context.activateHealthTab("changes", "selector");
      assert.deepEqual(focus, ["health-insights-subview-select"]);
      context.healthInsightsState.rosterDetail = {};
      context.activateHealthTab("roster");
      assert.equal(focus.length, 1, "hidden symbol tab must not receive focus");
      assert.deepEqual(collapsed, [true, false], "the selected roster device reopens");
      context.activateHealthTab("unknown");
      assert.equal(renders, 2);
    """
    result = subprocess.run(
        ["node", "--experimental-default-type=module", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_roster_submit_saving_feedback_preserves_retry_and_refresh_paths() -> None:
    script = r"""
      import assert from "node:assert/strict";
      import fs from "node:fs";
      import vm from "node:vm";
      const source = fs.readFileSync("src/js/tdash-ui.js", "utf8");
      const html = fs.readFileSync("src/tdash.html", "utf8");
      assert.match(html, /id="health-roster-action-status" role="status" aria-live="polite"/);
      const code = source.slice(source.indexOf("function rosterActionIsCurrent("),
        source.indexOf("\nfunction beginRosterAction(")) + "\n" +
        source.slice(source.indexOf("async function submitRosterAction("),
        source.indexOf("\nfunction changeRosterSort("));
      const refreshCode = source.slice(source.indexOf("function clearRosterMutationRefreshStatus("),
        source.indexOf("\nconst ROSTER_ACTION_TITLES"));
      const deferred = () => {
        let resolve, reject;
        const promise = new Promise((yes, no) => {resolve = yes; reject = no;});
        return {promise, resolve, reject};
      };
      const saving = "Saving roster change...";
      for (const action of ["enroll", "mark-offline"]) {
        for (const path of ["success", "noop", "stale", "rejection",
          "uncertain", "refresh-failure", "navigation"]) {
          const element = () => ({
            value: "", textContent: "", disabled: false, children: [], listeners: {},
            close() {this.closed = true;},
            replaceChildren() {this.children = [];},
            append(...items) {this.children.push(...items);},
            addEventListener(name, callback) {this.listeners[name] = callback;},
          });
          const ids = ["confirm", "cancel", "status", "dialog", "label", "reason"];
          const nodes = Object.fromEntries(ids.map(id => [`health-roster-action-${id}`, element()]));
          nodes["health-roster-mutation-status"] = element();
          nodes["health-roster-action-label"].value = " Router ";
          nodes["health-roster-action-reason"].value = " Test ";
          const capture = {action, deviceId: "device", networkId: "network",
            checkId: "check", generation: 1, revision: 0};
          let pending = deferred(), patches = [], reconciliations = 0, reconfirmations = 0;
          const announcements = [];
          const context = {
            activeRosterAction: capture, activeRosterRequest: null,
            rosterMutationPendingDeviceId: null,
            healthInsightsState: {networkId: "network", requestVersion: 1, rosterDetail: null},
            currentCheckId: () => "check",
            document: {getElementById: id => nodes[id], createElement: element},
            createHealthMutationRequestId: () => "same-request-id",
            renderRosterDetailPanel() {},
            announceHealthInsight: text => announcements.push(text),
            beginRosterAction: () => {reconfirmations++;},
            patchHealthRosterDevice: (_network, _device, payload) => {
              patches.push(payload); return pending.promise;
            },
            reconcileCommittedRosterAction: async () => {
              reconciliations++;
              if (path === "navigation") {
                context.activeRosterAction = {deviceId: "new-device"};
                nodes["health-roster-action-status"].textContent = "New dialog status";
                throw new Error("old refresh failed");
              }
              if (path === "refresh-failure" && reconciliations === 1) {
                throw new Error("refresh unavailable");
              }
            },
          };
          vm.createContext(context);
          vm.runInContext(refreshCode + "\n" + code, context);
          const event = {preventDefault() {}};
          const request = context.submitRosterAction(event);
          const status = nodes["health-roster-action-status"];
          const confirm = nodes["health-roster-action-confirm"];
          const cancel = nodes["health-roster-action-cancel"];
          const dialog = nodes["health-roster-action-dialog"];
          assert.equal(status.textContent, saving, `${action}/${path}: before response`);
          assert.equal(confirm.disabled, true);
          assert.equal(cancel.disabled, true);
          assert.equal(dialog.closed, undefined);
          await context.submitRosterAction(event);
          assert.equal(patches.length, 1, "duplicate submit is ignored");
          assert.equal(patches[0].reason, "Test");
          assert.equal(patches[0].contextCheckId, action === "enroll" ? "check" : undefined);
          assert.equal(patches[0].deviceLabel, action === "enroll" ? "Router" : undefined);
          if (["success", "noop", "refresh-failure", "navigation"].includes(path)) {
            pending.resolve({changed: path !== "noop"});
          } else {
            const error = new Error("request rejected");
            if (path !== "uncertain") {
              error.status = path === "rejection" ? 422 : 409;
              error.code = path === "stale" ? "stale-revision" : undefined;
            }
            pending.reject(error);
          }
          await request;
          assert.equal(context.rosterMutationPendingDeviceId, null);
          assert.equal(cancel.disabled, false);
          assert.notEqual(status.textContent, saving);
          if (path === "uncertain") {
            assert.match(status.textContent, /Outcome unclear/);
            assert.equal(confirm.textContent, "Retry same request");
            const payload = context.activeRosterRequest;
            pending = deferred();
            const retry = context.submitRosterAction(event);
            assert.equal(status.textContent, saving);
            assert.equal(patches[1], payload);
            assert.equal(patches[1].requestId, patches[0].requestId);
            pending.resolve({changed: true});
            await retry;
            assert.equal(status.textContent, "");
            assert.equal(reconciliations, 1);
          } else if (path === "stale") {
            assert.equal(status.textContent, "");
            assert.equal(reconfirmations, 1);
            assert.equal(context.activeRosterRequest, null);
            assert.equal(patches.length, 1);
          } else if (path === "rejection") {
            assert.match(status.textContent, /failed \(422\)/);
            assert.equal(context.activeRosterRequest, null);
            assert.equal(confirm.disabled, false);
            assert.equal(reconciliations, 0);
          } else {
            assert.equal(dialog.closed, true);
            assert.equal(reconciliations, 1);
            assert.equal(status.textContent, path === "navigation" ? "New dialog status" : "");
            assert.ok(announcements.includes(path === "noop"
              ? "Roster is already in the requested state." : "Roster change saved."));
            if (path === "refresh-failure") {
              const external = nodes["health-roster-mutation-status"];
              assert.match(external.children[0].textContent, /Change saved; view refresh failed/);
              external.children[1].listeners.click();
              await Promise.resolve();
              await Promise.resolve();
              assert.equal(reconciliations, 2);
              assert.equal(patches.length, 1, "refresh retry never PATCHes again");
              assert.equal(external.hidden, true);
            }
          }
        }
      }
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


def test_table_device_selection_uses_direct_identity_not_nested_references() -> None:
    script = r"""
      import {findTableRowByDeviceId} from "./src/js/tdash-table-renderer.js";
      const target = {extAddress: "device-a", name: "Target"};
      const referencing = {
        extAddress: "device-b", name: "Referencing device",
        routerNeighbors: [{extAddress: "device-a"}],
      };
      console.log(JSON.stringify({
        target: findTableRowByDeviceId([referencing, target], "extaddr:device-a")?.name,
        duplicate: findTableRowByDeviceId([target, {...target}], "extaddr:device-a"),
        absent: findTableRowByDeviceId([referencing], "extaddr:device-a"),
      }));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True, timeout=30,
    )

    assert json.loads(completed.stdout) == {
        "target": "Target",
        "duplicate": None,
        "absent": None,
    }


def test_health_detail_sections_preserve_dom_and_action_contracts() -> None:
    completed = subprocess.run(
        ["node", "tests/js/run-health-detail-contracts.mjs"],
        cwd=ROOT, check=True, capture_output=True, text=True, timeout=30,
    )
    assert completed.stdout.strip() == "Health detail contracts passed"


def test_health_requests_resolve_relative_to_direct_and_proxy_dashboard_paths() -> None:
    script = r"""
      import {
        fetchNetworkHealth,
        fetchHealthChanges,
        fetchHealthChecks,
        fetchHealthCapabilities,
        fetchHealthDevice,
        startHealthProcessing,
        fetchHealthJob,
        cancelHealthJob,
      } from "./src/js/tdash-health.js";

      const requested = [];
      globalThis.fetch = async (path) => {
        requested.push(path);
        return { ok: true, json: async () => ({job_id: "job-id", status: "running"}) };
      };

      await fetchNetworkHealth(null, null);
      await fetchNetworkHealth("extpan:0011223344556677", "check:one");
      await fetchHealthChanges("extpan:0011223344556677", "check:one");
      await fetchHealthChecks("extpan:0011223344556677");
      await fetchHealthCapabilities();
      await fetchHealthDevice("extpan:0011223344556677", "check:one", "extaddr:0011223344556677");
      await startHealthProcessing();
      await fetchHealthJob("job-id");
      await cancelHealthJob("job-id");

      const pageUrls = [
        "http://localhost:9165/tdash.html",
        "https://ha.example/api/hassio_ingress/session/tdash.html",
      ];
      console.log(JSON.stringify({
        requested,
        resolved: pageUrls.map((base) => requested.map((path) => new URL(path, base).href)),
      }));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True, timeout=30,
    )
    result = json.loads(completed.stdout)

    network = "network=extpan%3A0011223344556677"
    assert result["requested"] == [
        "api/health",
        f"api/health?{network}&check=check%3Aone",
        f"api/health/changes?{network}&check=check%3Aone",
        f"api/health/checks?{network}",
        "api/health/capabilities",
        f"api/health/devices/extaddr%3A0011223344556677?{network}&check=check%3Aone",
        "api/health/process",
        "api/job/job-id",
        "api/job/job-id",
    ]
    assert all(url.startswith("http://localhost:9165/api/") for url in result["resolved"][0])
    assert all(
      url.startswith("https://ha.example/api/hassio_ingress/session/api/")
        for url in result["resolved"][1]
    )


def test_roster_request_pins_check_and_bounded_query() -> None:
    script = r"""
      import {fetchHealthRoster} from "./src/js/tdash-health.js";
      const urls = [];
      globalThis.fetch = async (path) => {
        urls.push(path);
        return {ok: true, json: async () => ({schemaVersion: 2})};
      };
      await fetchHealthRoster("extpan:78b9775b001c1cbe", "check-1", {
        offset: 25, limit: 50, search: "Office Router", presence: "missing", rosterState: "expected",
        sort: {column: "lastObserved", direction: "descending"},
      });
      await fetchHealthRoster("extpan:78b9775b001c1cbe", "check-1", {
        offset: 0, search: "", presence: "observed", rosterState: "all",
        sort: {column: "label", direction: "ascending"},
      });
      console.log(JSON.stringify(urls.map((url) =>
        Object.fromEntries(new URL(url, "http://localhost/").searchParams))));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT,
        check=True, capture_output=True, text=True, timeout=30,
    )
    assert json.loads(completed.stdout) == [{
        "network": "extpan:78b9775b001c1cbe", "check": "check-1",
        "limit": "50", "offset": "25", "q": "Office Router", "presence": "missing",
        "rosterState": "expected", "sort": "lastObserved", "direction": "descending",
    }, {
        "network": "extpan:78b9775b001c1cbe", "check": "check-1",
        "limit": "100", "offset": "0", "q": "", "presence": "observed",
        "rosterState": "all", "sort": "label", "direction": "ascending",
    }]


def test_roster_detail_context_and_patch_use_same_origin_json_api() -> None:
    script = r"""
      import {
        fetchHealthRosterDevice,
        patchHealthRosterDevice,
      } from "./src/js/tdash-health.js";
      const requests = [];
      globalThis.fetch = async (path, options = {}) => {
        requests.push({path, options});
        return {ok: true, status: 200, json: async () => ({ok: true})};
      };
      await fetchHealthRosterDevice(
        "extpan:78b9775b001c1cbe", "check:one", "extaddr:8672766ae0578187",
      );
      const payload = {
        action: "retire", requestId: "stable-request-id", expectedRevision: 3,
        contextCheckId: "check:one", reason: "Removed",
      };
      await patchHealthRosterDevice(
        "extpan:78b9775b001c1cbe", "extaddr:8672766ae0578187", payload,
      );
      console.log(JSON.stringify(requests.map(({path, options}) => ({
        path, method: options.method || "GET",
        contentType: options.headers?.["Content-Type"] || null,
        body: options.body ? JSON.parse(options.body) : null,
      }))));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT,
        check=True, capture_output=True, text=True, timeout=30,
    )
    result = json.loads(completed.stdout)
    assert result == [
        {
            "path": "api/health/roster/extaddr%3A8672766ae0578187"
            "?network=extpan%3A78b9775b001c1cbe&check=check%3Aone",
            "method": "GET",
            "contentType": None,
            "body": None,
        },
        {
            "path": "api/health/roster/extaddr%3A8672766ae0578187"
            "?network=extpan%3A78b9775b001c1cbe",
            "method": "PATCH",
            "contentType": "application/json",
            "body": {
                "action": "retire", "requestId": "stable-request-id",
                "expectedRevision": 3, "contextCheckId": "check:one",
                "reason": "Removed",
            },
        },
    ]


def test_stale_roster_conflict_code_survives_aiohttp_status_prefix() -> None:
    script = r"""
      import {patchHealthRosterDevice} from "./src/js/tdash-health.js";
      globalThis.fetch = async () => ({
        ok: false,
        status: 409,
        text: async () => "409: stale-revision: refetch roster detail and reconfirm the action",
      });
      try {
        await patchHealthRosterDevice("extpan:78b9775b001c1cbe", "extaddr:8672766ae0578187", {});
      } catch (error) {
        console.log(JSON.stringify({code: error.code, message: error.message}));
      }
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT,
        check=True, capture_output=True, text=True, timeout=30,
    )
    assert json.loads(completed.stdout) == {
        "code": "stale-revision",
        "message": "stale-revision: refetch roster detail and reconfirm the action",
    }


def test_health_mutation_request_id_works_without_secure_context_crypto() -> None:
    script = r"""
      import {createHealthMutationRequestId} from "./src/js/tdash-health.js";
      console.log(createHealthMutationRequestId(null));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT,
        check=True, capture_output=True, text=True, timeout=30,
    )
    request_id = completed.stdout.strip()
    assert len(request_id) == 36
    assert request_id[14] == "4"
    assert request_id[19] in "89ab"


def test_health_status_summary_is_informational_not_a_coloring_control() -> None:
    script = r'''
      import { renderHealthStatus } from "./src/js/tdash-health.js";

      class Element {
        constructor(tagName) {
          this.tagName = tagName;
          this.children = [];
          this.attributes = {};
          this.listeners = {};
          this.textContent = "";
          this.className = "";
        }
        appendChild(child) { this.children.push(child); return child; }
        replaceChildren(...children) { this.children = children; }
        toggleAttribute(name, force) { this.attributes[name] = String(Boolean(force)); }
        setAttribute(name, value) { this.attributes[name] = String(value); }
        addEventListener(type, listener) { this.listeners[type] = listener; }
        click() { this.listeners.click?.(); }
      }
      globalThis.document = { createElement: (tagName) => new Element(tagName) };

      const container = new Element("div");
      let toggledColoring = 0;
      renderHealthStatus(container, {
        result: {rating: "needs-attention", check: {collectedAt: "2026-09-18T00:00:00Z"}},
        loading: false, error: "", refreshStatus: "",
      });
      const [heading, status] = container.children;
      status.click();
      console.log(JSON.stringify({
        heading: [heading.tagName, heading.textContent],
        status: [status.tagName, status.textContent, status.className, status.attributes["aria-pressed"] ?? null],
        toggledColoring,
      }));
    '''
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True, timeout=30,
    )

    result = json.loads(completed.stdout)
    assert result["heading"] == ["span", "Health:"]
    assert result["status"] == [
      "span",
      "Needs attention",
      "health-status-state rating-needs-attention",
      None,
    ]
    assert result["toggledColoring"] == 0


def test_health_insights_tab_accessible_names_distinguish_counts_and_missing_data() -> None:
    script = r"""
      import {formatHealthInsightsTabAccessibleName} from "./src/js/tdash-health.js";

      console.log(JSON.stringify({
        zero: formatHealthInsightsTabAccessibleName("Needs attention", 0, "item"),
        singular: formatHealthInsightsTabAccessibleName("Needs attention", 1, "item"),
        multiple: formatHealthInsightsTabAccessibleName("Devices", 65, "device"),
        missing: formatHealthInsightsTabAccessibleName("Devices", null, "device"),
      }));
    """
    completed = subprocess.run(
        ["node", "--input-type=module", "--eval", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True, timeout=30,
    )

    assert json.loads(completed.stdout) == {
        "zero": "Needs attention, 0 items",
        "singular": "Needs attention, 1 item",
        "multiple": "Devices, 65 devices",
        "missing": "Devices",
    }


def _run(script: str) -> str:
    completed = subprocess.run(
        ["node", "--experimental-default-type=module", "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


DOM = r"""
  import assert from "node:assert/strict";
  class Element {
    constructor(tagName) {
      Object.assign(this, {tagName, children: [], dataset: {}, attributes: {}, listeners: {},
        textContent: "", className: "", classList: {toggle() {}}});
    }
    appendChild(child) { this.children.push(child); return child; }
    replaceChildren() { this.children = []; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    addEventListener(name, listener) { this.listeners[name] = listener; }
    createTHead() { return this.appendChild(new Element("thead")); }
    createTBody() { return this.appendChild(new Element("tbody")); }
    insertRow() { return this.appendChild(new Element("tr")); }
    insertCell() { return this.appendChild(new Element("td")); }
    querySelectorAll() { return nodes(this).filter(node => node.dataset.change); }
  }
  const nodes = root => [root, ...root.children.flatMap(nodes)];
  const texts = root => nodes(root).map(node => node.textContent).filter(Boolean);
  const byClass = (root, name) => nodes(root).filter(node => node.className.split(" ").includes(name));
  globalThis.document = {createElement: tag => new Element(tag)};
  const device = (id, name) => ({deviceId: `extaddr:${id}`, name});
  const check = {checkId: "check-2", collectedAt: "2026-12-23T04:31:00Z", sources: {"otbr-cli": "complete"}};
  const comparedWith = {checkId: "check-1", collectedAt: "2026-12-22T04:32:00Z"};
"""


def test_attention_list_shows_result_items_links_and_devices_not_seen() -> None:
    _run(DOM + r"""
      import {renderHealthAttention} from "./src/js/tdash-health.js";
      const lamp = device("a", "Lamp"), plug = device("b", "Plug"), router = device("c", "Router");
      const many = Array.from({length: 7}, (_, index) => device(`m${index}`, `Device ${index}`));
      const result = {check, comparedWith, rating: "problem", headline: "Problem: 1 device offline",
        notes: ["REST was incomplete."],
        items: [
          {key: "offline:a", rule: "offline", severity: "problem", title: "Offline", new: true,
            summary: "Not seen in the last two complete checks.", devices: [lamp]},
          {key: "network", rule: "network", severity: "problem", title: "The network was disrupted",
            new: false, summary: "7 of 9 devices changed partition.", devices: many},
        ],
        weakLinks: [{key: "link", rule: "weak-link", title: "Weak link", new: false,
          summary: "Lost 9% of messages.", devices: [plug, router]}],
        notSeen: [plug]};
      const root = new Element("div"), inspected = [], shown = [];
      renderHealthAttention(root, {result, loading: false, error: ""}, {
        inspect: (...args) => inspected.push(args),
        topologyTargets: ids => ids.includes("extaddr:b"),
        showTopology: ids => shown.push(ids),
      });
      const text = texts(root);
      for (const expected of ["Problem", "1 device offline", "REST was incomplete.", "2 items",
        "New", "7 devices", "→", "Weak links", "Not seen last night"]) assert.ok(text.includes(expected), expected);
      assert.equal(text.filter(value => value === "New").length, 1);
      assert.equal(byClass(root, "severity-problem").length, 2);
      nodes(root).find(node => node.dataset.deviceId === "extaddr:a").listeners.click();
      assert.deepEqual(inspected, [["extaddr:a", "offline:a:extaddr:a"]]);
      const actions = byClass(root, "health-item-action");
      assert.equal(actions.length, 1, "topology is offered only when a device is on it");
      actions[0].listeners.click();
      assert.deepEqual(shown, [["extaddr:b", "extaddr:c"]]);

      for (const [model, expected] of [
        [{result: null, loading: true, error: ""}, "Loading health…"],
        [{result: null, loading: false, error: ""}, "No health data yet. Collect data, then choose Process."],
        [{result: null, loading: false, error: "locked"}, "Health is unavailable: locked"],
      ]) {
        renderHealthAttention(root, model);
        assert.deepEqual(texts(root), [expected]);
      }
      renderHealthAttention(root, {result, loading: false, error: "locked"});
      assert.ok(texts(root).includes("Problem"), "a failed refresh keeps the last result");
    """)


def test_changes_list_describes_each_kind_and_keeps_open_sections() -> None:
    _run(DOM + r"""
      import {countHealthChanges, renderHealthChanges} from "./src/js/tdash-health.js";
      const lamp = device("a", "Lamp"), plug = device("b", "Plug");
      const none = Object.fromEntries(["disappeared", "returned", "appeared", "addressChanges",
        "partitionChanges", "parentChanges", "roleChanges", "weakLinks", "recoveredLinks"].map(key => [key, []]));
      const changes = {check, comparedWith, notes: [], changes: {...none,
        disappeared: [lamp],
        addressChanges: [{...plug, from: ["extaddr:old"], to: ["extaddr:b"]}],
        partitionChanges: [{from: 1, to: 2, devices: [lamp, plug]}],
        parentChanges: [{...lamp, from: device("p", "Parent A"), to: device("q", "Parent B")}],
        weakLinks: [{devices: [lamp, plug], messageLoss: 0.094}],
        appeared: Array.from({length: 13}, (_, index) => device(`n${index}`, `New ${index}`)),
      }};
      const root = new Element("div");
      renderHealthChanges(root, {changes});
      assert.equal(countHealthChanges(changes), 18);
      const text = texts(root);
      for (const expected of ["Disappeared (1)", "Changed address (1)", "old → b", "From 1 to 2",
        "Parent A → Parent B", "9% of messages lost", "Appeared (13)"]) assert.ok(text.includes(expected), expected);
      assert.ok(!text.some(value => value.startsWith("Changed role")), "empty kinds are not listed");
      const section = key => nodes(root).find(node => node.dataset.change === key);
      assert.equal(section("appeared").open, false, "long lists start closed");
      section("appeared").open = true;
      section("disappeared").open = false;
      renderHealthChanges(root, {changes});
      assert.equal(section("appeared").open, true);
      assert.equal(section("disappeared").open, false);

      const first = {check, comparedWith: null, notes: ["Nothing to compare with yet."], changes: none};
      assert.equal(countHealthChanges(first), null);
      renderHealthChanges(root, {changes: first});
      assert.deepEqual(texts(root), ["Nothing to compare with yet."]);
      renderHealthChanges(root, {changes: {...changes, changes: none}});
      assert.ok(texts(root).includes("No changes found."));
    """)


def test_night_selector_offers_stored_checks_and_marks_the_newest() -> None:
    _run(DOM + r"""
      import {renderHealthNights} from "./src/js/tdash-health.js";
      const select = new Element("select");
      renderHealthNights(select, [check, comparedWith], "check-1");
      assert.deepEqual(select.children.map(({value}) => value), ["", "check-1"]);
      assert.match(select.children[0].textContent, /^Newest: /);
      assert.equal(select.value, "check-1");
      assert.equal(select.disabled, false);
      renderHealthNights(select, [check], null);
      assert.equal(select.value, "");
      assert.equal(select.disabled, true);
      renderHealthNights(select, [], null);
      assert.deepEqual(texts(select), ["No checks stored"]);
    """)


def test_status_line_reports_rating_past_checks_and_failures() -> None:
    _run(DOM + r"""
      import {buildHealthStatus} from "./src/js/tdash-health.js";
      const result = {check, comparedWith, rating: "needs-attention", networkId: "extpan:one"};
      const ready = buildHealthStatus({result});
      assert.match(ready.summary, /^Needs attention \| Checked /);
      assert.equal(ready.state, "ready");
      assert.ok(ready.details.some(({label, value}) => label === "OTBR CLI" && value === "complete"));
      assert.match(buildHealthStatus({result, past: true}).summary, /Past check/);
      const failed = buildHealthStatus({result, error: "locked"});
      assert.match(failed.summary, /Refresh failed/);
      assert.equal(failed.state, "error");
      assert.equal(buildHealthStatus({}).summary, "No health data yet");
      assert.equal(buildHealthStatus({loading: true}).state, "loading");
      assert.equal(buildHealthStatus({error: "locked"}).summary, "Health unavailable");
      const busy = buildHealthStatus({result, refreshStatus: "error", refreshDetail: "No files."});
      assert.match(busy.summary, /Processing failed/);
      assert.ok(busy.details.some(({value}) => value === "Processing failed: No files."));
    """)


def test_device_health_separates_measured_zero_from_missing_values() -> None:
    _run(DOM + r"""
      import {renderDeviceHealth} from "./src/js/tdash-health.js";
      const base = {...device("a", "Lamp"), check, role: "router", isBorderRouter: false, present: true,
        items: [], weakLinks: [], lastSeenAt: null, homeAssistant: "unknown", parent: null, partitionId: 7,
        radio: {sinceLastNight: null, usual: {}, retries: null, damagedFrames: null, duringCollection: null},
        routerRolePercent: null, diagnosticTimeouts: [], links: []};
      const root = new Element("div");
      renderDeviceHealth(root, {device: base});
      assert.ok(texts(root).includes("Nothing is listed for this device."));
      assert.ok(!texts(root).includes("Radio since last night"), "no counters means no radio section");
      renderDeviceHealth(root, {device: {...base,
        radio: {...base.radio, usual: {channelBusyPer100: 5, receiveErrorShare: 0.12},
          sinceLastNight: {framesSent: 9000, channelBusyPer100: 14, framesGivenUp: 0,
            receiveErrors: 410, receiveErrorShare: 0.311}},
        links: [{reporter: device("a", "Lamp"), peer: device("b", "Plug"), signalDbm: 0,
          linkMarginDb: null, linkQualityIn: 3, linkQualityOut: null, messageLoss: 0, frameErrors: null,
          queuedMessages: 0}]}});
      const text = texts(root);
      for (const expected of ["Frames given up", "0", "14 per 100 frames, usually 5",
        "410, 31.1% of frames heard, usually 12.0%", "0 dBm", "3/–", "0.0%"]) {
        assert.ok(text.includes(expected), expected);
      }
      renderDeviceHealth(root, {device: null, loading: false, error: ""});
      assert.deepEqual(texts(root), ["This device is not in the selected check."]);
    """)


CONTROLLER = r"""
  import assert from "node:assert/strict";
  import fs from "node:fs";
  import vm from "node:vm";
  const source = fs.readFileSync("src/js/tdash-ui.js", "utf8");
  const extract = (start, end) => {
    const from = source.indexOf(start), to = source.indexOf(end, from);
    assert.ok(from >= 0 && to > from, `${start} .. ${end}`);
    return source.slice(from, to);
  };
  const helpers = extract("function currentCheckId(", "/** True when") ;
  const refresh = extract("async function refreshHealth(", "function selectHealthNight(");
  const deferred = () => {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return {promise, resolve, reject};
  };
  const result = id => ({networkId: "network", items: [], check: {checkId: id, collectedAt: "2026-12-23T04:31:00Z"}});
  const failure = (message, status) => Object.assign(new Error(message), {status});
  const settle = () => new Promise(setImmediate);
  const controller = overrides => {
    const context = {
      currentView: "insights", currentDataset: null, healthTableColumnsEnabled: false,
      healthInsightsTab: "roster", rosterNavigationGeneration: 7, announcements: [], rosterLoads: [],
      healthInsightsState: {networkId: null, result: null, changes: null, changesError: "", checks: [],
        capabilities: null, pinnedCheckId: null, requestVersion: 0, roster: null, rosterError: ""},
      healthRosterViewState: {offset: 0, selectedDeviceId: null, rosterState: "all", presence: "all"},
      deviceInsightsState: {record: null}, contextDetailsController: {setCollapsed() {}},
      renderHealthStatusSummary() {}, renderNetworkInsights() {}, updateHealthProcessControls() {},
      applyHealthPresentation() {}, enableHealthColoringOnFirstInsightsVisit() {}, clearRosterSelection() {},
      refreshSelectedDeviceHealth: async () => {}, formatCheckTime: value => value,
      fetchHealthChanges: async () => ({changes: {}}), fetchHealthChecks: async () => ({checks: []}),
      fetchHealthCapabilities: async () => ({rosterMutation: 1}),
      ...overrides,
    };
    context.announceHealthInsight = text => context.announcements.push(text);
    context.loadRosterPage ??= async offset => { context.rosterLoads.push(offset); };
    return vm.createContext(context);
  };
"""


def test_late_health_reads_never_replace_a_newer_request() -> None:
    _run(CONTROLLER + r"""
      for (const stage of ["result", "details"]) {
        for (const fails of [false, true]) {
          const old = deferred(), newer = deferred(), requests = [];
          const context = controller({
            fetchNetworkHealth: (network, check) => {
              requests.push(check);
              if (requests.length > 1) return newer.promise;
              return stage === "result" ? old.promise : Promise.resolve(result("old"));
            },
            fetchHealthChanges: async () => {
              if (requests.length === 1) return old.promise;
              return {changes: "new"};
            },
          });
          vm.runInContext(helpers + refresh, context);
          const first = context.refreshHealth();
          await settle();
          const second = context.refreshHealth();
          if (fails) old.reject(failure("late failure", 500));
          else old.resolve(stage === "result" ? result("old") : {changes: "old"});
          await first;
          const state = context.healthInsightsState;
          assert.equal(state.result, null, `${stage}/${fails}`);
          assert.equal(state.error, "");
          assert.equal(state.loading, true, "the newer request still owns the loading state");
          newer.resolve(result("new"));
          await second;
          assert.equal(state.result.check.checkId, "new");
          assert.equal(state.changes.changes, "new");
          assert.equal(state.loading, false);
          assert.deepEqual(context.rosterLoads, [0]);
        }
      }
    """)


def test_health_refresh_handles_missing_store_pruned_night_and_failed_reads() -> None:
    _run(CONTROLLER + r"""
      const run = async (fetchNetworkHealth, state = {}, overrides = {}) => {
        const context = controller({fetchNetworkHealth, ...overrides});
        Object.assign(context.healthInsightsState, state);
        vm.runInContext(helpers + refresh, context);
        await context.refreshHealth();
        await settle();
        return context;
      };
      let context = await run(async () => { throw failure("Health store is not available", 503); });
      assert.equal(context.healthInsightsState.error, "", "a new install is not an error");
      assert.equal(context.healthInsightsState.result, null);

      context = await run(async () => { throw failure("locked", 503); }, {result: result("kept")});
      assert.equal(context.healthInsightsState.error, "locked");
      assert.equal(context.healthInsightsState.result.check.checkId, "kept");

      const requested = [];
      context = await run(async (network, check) => {
        requested.push([network, check]);
        if (check) throw failure("gone", 404);
        return result("newest");
      }, {networkId: "network", pinnedCheckId: "pruned"});
      assert.deepEqual(requested, [["network", "pruned"], [null, null]]);
      assert.equal(context.healthInsightsState.pinnedCheckId, null);
      assert.equal(context.healthInsightsState.result.check.checkId, "newest");
      assert.match(context.announcements[0], /no longer stored/);

      context = await run(async () => result("one"), {}, {
        fetchHealthChanges: async () => { throw failure("changes failed", 500); },
      });
      assert.equal(context.healthInsightsState.changesError, "changes failed");
      assert.equal(context.healthInsightsState.result.check.checkId, "one", "the result does not depend on it");
    """)


def test_roster_reconciliation_reads_once_and_keeps_the_device_visible() -> None:
    _run(CONTROLLER + r"""
      const code = extract("async function reconcileCommittedRosterAction(", "\nasync function submitRosterAction(");
      for (const mode of ["retry", "designation", "presence", "both", "moved"]) {
        const element = () => ({value: "", classList: {add() {}, remove() {}}});
        const loads = [];
        const context = controller({
          fetchNetworkHealth: async () => result("new"),
          clearRosterMutationRefreshStatus() {}, renderRosterDetailPanel() {},
          document: {getElementById: element},
          fetchHealthRosterDevice: async (network, check, device) => {
            assert.deepEqual([network, check, device], ["network", "new", "device"]);
            if (mode === "moved") context.rosterNavigationGeneration += 1;
            return {rosterState: "retired", presenceState: "observed"};
          },
          loadRosterPage: async () => {
            loads.push([context.healthRosterViewState.rosterState, context.healthRosterViewState.presence]);
          },
        });
        Object.assign(context.healthInsightsState, {networkId: "network", result: result("new")});
        context.healthRosterViewState.selectedDeviceId = "device";
        if (["designation", "both"].includes(mode)) context.healthRosterViewState.rosterState = "expected";
        if (["presence", "both"].includes(mode)) context.healthRosterViewState.presence = "missing";
        vm.runInContext(helpers + refresh + code, context);
        await context.reconcileCommittedRosterAction({networkId: "network", deviceId: "device",
          navigation: {tab: "roster", generation: 7, view: "insights"}});
        const expanded = ["designation", "presence", "both"].includes(mode);
        assert.equal(loads.length, expanded ? 2 : 1, mode);
        if (expanded) assert.deepEqual(loads[1], ["all", "all"]);
        assert.equal(context.healthInsightsState.rosterDetail?.rosterState,
          mode === "moved" ? undefined : "retired", "a user who moved on is left alone");
      }
    """)


def test_opening_a_listed_device_uses_the_dataset_or_its_stored_details() -> None:
    _run(CONTROLLER + r"""
      const code = extract("function setHealthItemReturn(", "function resetHealthRosterViewState(");
      for (const loaded of [true, false]) {
        const calls = [], back = {hidden: true};
        const context = vm.createContext({
          currentView: "insights", healthInsightsTab: "changes", healthItemReturnContext: null,
          document: {getElementById: id => id === "btn-back-to-health-item" ? back : null},
          contextDetailsController: {setCollapsed: value => calls.push(["collapsed", value])},
          requestAnimationFrame: callback => callback(),
          findCurrentDeviceRecord: () => loaded ? {name: "row"} : null,
          publishDeviceSelection: row => calls.push(["select", row.name]),
          setActiveDeviceDetailsPanel: panel => calls.push(["panel", panel]),
          activateHealthTab: tab => calls.push(["tab", tab]),
          selectRosterDevice: async id => { calls.push(["roster", id]); },
          focusHealthTarget: key => calls.push(["focus", key]),
        });
        vm.runInContext(code, context);
        context.inspectHealthDevice("extaddr:a", "changes:appeared:extaddr:a");
        assert.deepEqual(calls, loaded
          ? [["collapsed", false], ["select", "row"], ["panel", "device-insights-panel"]]
          : [["tab", "roster"], ["roster", "extaddr:a"]]);
        assert.equal(back.hidden, false);
        calls.length = 0;
        context.returnToHealthItem();
        assert.deepEqual(calls, [["collapsed", true], ["tab", "changes"],
          ["focus", "changes:appeared:extaddr:a"]]);
        assert.equal(back.hidden, true);
      }
    """)


def test_past_check_label_follows_the_result_on_screen() -> None:
    _run(CONTROLLER + r"""
      const context = controller({});
      vm.runInContext(extract("function currentCheckId(", "function publishHealthInsightsStatus("), context);
      const state = context.healthInsightsState;
      assert.equal(context.showsPastCheck(), false);
      Object.assign(state, {checks: [{checkId: "new"}, {checkId: "old"}], result: result("new"),
        pinnedCheckId: "old"});
      assert.equal(context.showsPastCheck(), false, "the older night is still loading");
      state.result = result("old");
      assert.equal(context.showsPastCheck(), true);
    """)
