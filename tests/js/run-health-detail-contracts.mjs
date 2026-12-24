import assert from "node:assert/strict";
import { renderHealthRoster, renderHealthRosterDetail } from "../../src/js/tdash-health.js";

class Element {
  constructor(tagName) {
    Object.assign(this, {tagName, children: [], dataset: {}, attributes: {}, listeners: {},
      classList: {toggle: () => {}}});
  }
  get childNodes() { return this.children; }
  appendChild(child) { this.children.push(child); child.parentNode = this; return child; }
  replaceChildren() { this.children = []; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  createTHead() { return this.appendChild(new Element("thead")); }
  createTBody() { return this.appendChild(new Element("tbody")); }
  insertRow() { return this.appendChild(new Element("tr")); }
  insertCell() { return this.appendChild(new Element("td")); }
  click() {
    for (let element = this; element; element = element.parentNode) {
      element.listeners.click?.({target: this, currentTarget: element});
    }
  }
}
globalThis.document = {createElement: (tag) => new Element(tag)};
const nodes = (root) => [root, ...root.children.flatMap(nodes)];
const texts = (root) => nodes(root).map((node) => node.textContent).filter(Boolean);
const rosterContainer = new Element("section");
const selectedDevices = [];
const rosterSorts = [];
const rosterColumns = [
  "label", "presence", "rosterState", "lastObserved", "extAddress", "rloc16",
  "eui", "quality", "omrIpv6Address", "isBorderRouter", "isRouter",
  "isLeader", "leaderData.partitionId", "threadVersion", "threadStackVersion",
  "vendorName", "vendorModel", "vendorSwVersion",
];
renderHealthRoster(rosterContainer, {
  filteredTotal: 1, total: 1, offset: 0, limit: 25, activeExpectedTotal: 1,
  devices: [{
    deviceId: "extaddr:roster", displayLabel: "Roster device", presenceState: "observed",
    rosterState: "active", lastEndpointPresenceAt: null,
    fieldCounts: {fresh: 1, stale: 0, conflicted: 0},
    fields: {
      extAddress: {value: "0011223344556677"},
      rloc16: {value: "0x1234"},
      omrIpv6Address: {value: "2001:db8::1"},
      isBorderRouter: {value: false},
      isRouter: {value: true},
      isLeader: {value: false},
      "leaderData.partitionId": {value: 0},
      threadVersion: {value: "1.4"},
      threadStackVersion: {value: "1.4.0"},
      vendorName: {value: "Vendor"},
      vendorModel: {value: "Model"},
      vendorSwVersion: {value: "Version"},
    },
  }],
}, {selectedDeviceId: null, loading: false, search: "", presence: "all", rosterState: "all",
  sort: {column: "label", direction: "ascending"}}, {
  select: (deviceId) => selectedDevices.push(deviceId),
  sort: (column) => rosterSorts.push(column),
});
const rosterRow = nodes(rosterContainer).find((node) => node.tagName === "tr" && node.listeners.click);
const rosterCells = rosterRow.children;
const rosterHeader = nodes(rosterContainer).find(
  (node) => node.tagName === "tr" && node.children.length === 18
    && node.children[0].tagName === "th",
);
assert.deepEqual(rosterHeader.children.map((cell) => cell.dataset.column), rosterColumns);
assert.deepEqual(rosterHeader.children.map((cell) => cell.children[0].textContent), [
  "Device", "Presence", "Roster designation", "Last observed", "extAddress",
  "rloc16", "eui", "Data quality", "omrIpv6Address", "isBorderRouter", "isRouter",
  "isLeader", "leaderData.partitionId", "threadVersion", "threadStackVersion",
  "vendorName", "vendorModel", "vendorSwVersion",
]);
const rosterResults = nodes(rosterContainer).find(
  (node) => node.className === "health-roster-results",
);
assert.equal(rosterResults.attributes.role, "status");
assert.equal(rosterResults.attributes["aria-live"], "polite");
assert.equal(rosterHeader.children[0].attributes["aria-sort"], "ascending");
rosterHeader.children.filter((cell) => cell.dataset.column !== "label"
  && cell.dataset.column !== "presence" && cell.dataset.column !== "rosterState"
  && cell.dataset.column !== "lastObserved" && cell.dataset.column !== "quality")
  .forEach((cell) => cell.children[0].click());
assert.deepEqual(rosterSorts, rosterColumns.filter((column) => ![
  "label", "presence", "rosterState", "lastObserved", "quality",
].includes(column)));
assert.equal(rosterCells.length, 18);
assert.deepEqual(rosterCells.map((cell) => cell.dataset.column), rosterColumns);
const rosterCell = (key) => rosterCells.find((cell) => cell.dataset.column === key);
assert.equal(rosterCell("extAddress").children[0].textContent, "0011223344556677");
assert.equal(rosterCell("rloc16").children[0].textContent, "0x1234");
assert.equal(rosterCell("eui").children[0].textContent, "Absent");
assert.equal(rosterCell("isBorderRouter").children[0].textContent, "false");
assert.equal(rosterCell("leaderData.partitionId").children[0].textContent, "0");
assert.equal(rosterCell("label").children[0].className, "health-roster-device-button");
rosterCells.find((cell) => cell.dataset.column === "presence").click();
rosterCells.find((cell) => cell.dataset.column === "eui").click();
rosterCells.find((cell) => cell.dataset.column === "label").children[0].click();
assert.deepEqual(selectedDevices, Array(3).fill("extaddr:roster"));

const rosterNavigationContainer = new Element("section");
const rosterNavigationActions = [];
const rosterNavigationDevices = [{
  deviceId: "extaddr:paged", displayLabel: "Paged device", presenceState: "observed",
  rosterState: "expected", lastEndpointPresenceAt: null,
  fieldCounts: {fresh: 0, stale: 0, conflicted: 0}, fields: {},
}];
renderHealthRoster(rosterNavigationContainer, {
  schemaVersion: 2, assessmentId: "assessment", filteredTotal: 250, total: 250,
  offset: 100, limit: 100, activeExpectedTotal: 250, devices: rosterNavigationDevices,
}, {selectedDeviceId: null, loading: false, search: "", presence: "all",
  rosterState: "all", sort: {column: "label", direction: "ascending"}}, {
  page: (offset, action) => rosterNavigationActions.push([offset, action]),
  pageSize: (size) => rosterNavigationActions.push([0, "page-size", size]),
});
const rosterNavigation = nodes(rosterNavigationContainer).find(
  (node) => node.className === "health-roster-navigation",
);
const rosterPageButtons = rosterNavigation.children.filter((node) => node.tagName === "button");
const rosterPageSize = rosterNavigation.children.at(-1);
rosterPageButtons[3].listeners.click();
rosterPageSize.value = "50";
rosterPageSize.listeners.change();
assert.deepEqual(rosterPageButtons.map((button) => [
  button.textContent, button.attributes["aria-label"], button.title,
]), [
  ["«", "First page", "First page"],
  ["‹", "Previous page", "Previous page"],
  ["›", "Next page", "Next page"],
  ["»", "Last page", "Last page"],
]);
assert.equal(rosterNavigation.children[2].textContent, "Page 2 of 3");
assert.equal(rosterNavigation.children[5].textContent, "Rows Per Page:");
assert.deepEqual(rosterPageSize.children.map((option) => option.value), ["25", "50", "100"]);
assert.equal(rosterPageSize.value, "50");
assert.deepEqual(rosterNavigationActions, [[200, "last"], [0, "page-size", 50]]);

const oldPayloadContainer = new Element("section");
renderHealthRoster(oldPayloadContainer, {
  filteredTotal: 1, total: 1, offset: 0, limit: 25, activeExpectedTotal: 0,
  devices: [{
    deviceId: "extaddr:old", displayLabel: "Older server", presenceState: "observed",
    rosterState: "untracked", lastEndpointPresenceAt: null,
    fieldCounts: {fresh: 0, stale: 0, conflicted: 0},
  }],
}, {selectedDeviceId: null, loading: false, search: "", presence: "all", rosterState: "all",
  sort: {column: "label", direction: "ascending"}});
const oldRow = nodes(oldPayloadContainer).find(
  (node) => node.tagName === "tr" && node.listeners.click,
);
assert.equal(oldRow.children[0].children[0].textContent, "Older server");

const container = new Element("section");
const rosterDetail = {
  displayLabel: "Detail device", deviceId: "extaddr:0000000000000001", rosterState: "expected",
  allowedActions: ["enroll", "mark-offline", "clear-offline", "retire", "unretire"],
  fields: {
    isRouter: {value: false, freshness: "fresh", confidence: "high", sourceFile: "fixture.json"},
    partition: {value: 0, freshness: "fresh", confidence: "high"},
    missing: {freshness: "absent"},
  },
};
const detailActions = [], copied = [];
const navigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, "navigator");
Object.defineProperty(globalThis, "navigator", {configurable: true,
  value: {clipboard: {writeText: value => copied.push(value)}}});
try {
  renderHealthRosterDetail(container, null);
  assert.equal(container.children.length, 0);
  for (const [available, pending] of [[true, false], [true, true], [false, false]]) {
    renderHealthRosterDetail(container, rosterDetail, "observed", {
      mutationAvailable: available, pending,
      action: (action, detail) => detailActions.push([action, detail]),
    });
    const buttons = nodes(container).filter(node => node.tagName === "button");
    buttons[0].click();
    assert.equal(buttons.length, available ? 6 : 1);
    if (available) {
      assert.ok(buttons.slice(1).every(button => button.disabled === pending));
      if (!pending) buttons.slice(1).forEach(button => button.click());
    }
    assert.ok(texts(container).some(text => text.startsWith("false · fresh")));
    assert.ok(texts(container).some(text => text.startsWith("0 · fresh")));
    assert.ok(texts(container).includes("Absent"));
  }
  assert.deepEqual(detailActions, rosterDetail.allowedActions.map(action => [action, rosterDetail]));
  assert.deepEqual(copied, Array(3).fill(rosterDetail.deviceId));
  for (const [reason, message] of [
    ["observation-context-required", /requires a stored check/],
    ["device-not-present-in-context", /seen in this check/],
    ["other", /unavailable in the current context/],
  ]) {
    renderHealthRosterDetail(container, {...rosterDetail, disabledActionReasons: {enroll: reason}});
    assert.ok(texts(container).some(text => message.test(text)));
  }
} finally {
  if (navigatorDescriptor) Object.defineProperty(globalThis, "navigator", navigatorDescriptor);
  else delete globalThis.navigator;
}
console.log("Health detail contracts passed");
