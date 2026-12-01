import assert from "node:assert/strict";

import { runAdaptor } from "../../src/js/tdash-adaptors.js";
import { resolveLayoutCollisions } from "../../src/js/tdash-layouts.js";
import { assignParallelEdgeCurves, buildTopologyHoverContent, closeTopologyPopup } from "../../src/js/tdash-topology-renderer.js";
import { buildEdgeTitle, buildNodeHoverLabel, buildVisNodeData } from "../../src/js/tdash-topology-utils.js";

function mergedEdges(row) {
  return runAdaptor({
    entry: { adaptor: "merged-detailed", files: ["merged.json"] },
    rawFiles: [[row, { rloc16: "0x2000", role: "router" }, { rloc16: "0x3000", role: "router" }]],
    rows: [],
  }).edgeData;
}

function default3Edges(edges) {
  return edges.filter((edge) => edge.linkCategories.includes("default_3_links"));
}

const canonicalEdges = mergedEdges({ rloc16: "0x1000", role: "router", links3: [{ rloc16: "0x2000" }] });
assert.equal(default3Edges(canonicalEdges).length, 1);
const legacyEdges = mergedEdges({ rloc16: "0x1000", role: "router", "3_links": [{ rloc16: "0x2000" }] });
assert.equal(default3Edges(legacyEdges).length, 1);
const preferredEdges = mergedEdges({
  rloc16: "0x1000", role: "router",
  links3: [{ rloc16: "0x2000" }], "3_links": [{ rloc16: "0x3000" }],
});
assert.deepEqual(default3Edges(preferredEdges).map((edge) => edge.to), ["0x2000"]);

const coincident = [{ id: "alpha", x: 0, y: 0 }, { id: "beta", x: 0, y: 0 }];
const result = resolveLayoutCollisions(coincident, { separation: () => 100 });
assert.equal(Math.hypot(coincident[0].x - coincident[1].x, coincident[0].y - coincident[1].y) > 0, true);
assert.equal(result.converged, true);
const repeat = [{ id: "beta", x: 0, y: 0 }, { id: "alpha", x: 0, y: 0 }];
resolveLayoutCollisions(repeat, { separation: () => 100 });
assert.deepEqual(
  Object.fromEntries(coincident.map((node) => [node.id, [node.x, node.y]])),
  Object.fromEntries(repeat.map((node) => [node.id, [node.x, node.y]])),
);

const curveEdges = ["route", "neighbor", "diagnostic"].map((id) => ({ id, from: "a", to: "b" }));
assignParallelEdgeCurves(curveEdges, [{ id: "a", isRouter: true }, { id: "b", isRouter: true }]);
assert.equal(new Set(curveEdges.map((edge) => `${edge.smooth.type}:${edge.smooth.roundness}`)).size, 3);

const visNodes = buildVisNodeData(
  new Map([["node", { id: "node", totalLink1: 0, totalLink2: 1, totalLink3: 2, lq1Ratio: 0, lq3Ratio: 3 }]]),
  new Set(), new Map(), () => "node", new Map(),
);
assert.deepEqual(
  [visNodes[0].total_link_1, visNodes[0].total_link_2, visNodes[0].total_link_3, visNodes[0].lq1_ratio, visNodes[0].lq3_ratio],
  [0, 1, 2, 0, 3],
);
assert.equal(
  buildNodeHoverLabel({ rloc16: "0x1000", deviceLabel: "Preferred", name: "Ignored", hostname: "Ignored" }),
  "Preferred\nRloc16: 0x1000",
);
assert.equal(
  buildNodeHoverLabel({ extAddress: "AA:00:11:22:33:44:55:66", hostname: "\nHost\tName " }),
  "Host Name\nExtAddr: aa:00:11:22:33:44:55:66",
);
assert.equal(
  buildNodeHoverLabel({ extAddress: "unknown-0x1000", hostName: "Fallback host" }),
  "Fallback host\nIdentifier: unavailable",
);
assert.equal(buildNodeHoverLabel({}), "Unknown node\nIdentifier: unavailable");
assert.equal(
  buildNodeHoverLabel({
    device_label: "Office Sensor", rloc16: "0x1001", role: "child",
    vendorName: "Eve", vendorModel: "Room",
  }),
  "Office Sensor\nRloc16: 0x1001\nRole: child\nVendor: Eve\nModel: Room",
);
assert.equal(
  buildNodeHoverLabel({ name: "Router", role: "border router", vendor: "Acme", model: "Hub" }),
  "Router\nIdentifier: unavailable\nRole: border router\nVendor: Acme\nModel: Hub",
);
assert.equal(
  buildNodeHoverLabel({
    name: "Sensor", role: " REED ", vendorName: " \n ", vendor: "\tAcme\nLabs ",
    vendorModel: null, model: "", vendor_model: " Sensor\tOne ",
  }),
  "Sensor\nIdentifier: unavailable\nRole: REED\nVendor: Acme Labs\nModel: Sensor One",
);
assert.equal(
  buildNodeHoverLabel({
    name: "Sensor", extAddress: "aaaaaaaaaaaaaaaa", role: null,
    vendorName: "Preferred vendor", vendor: "Ignored", vendor_name: "Ignored",
    vendorModel: "Preferred model", model: "Ignored", vendor_model: "Ignored",
  }),
  "Sensor\nExtAddr: aaaaaaaaaaaaaaaa\nVendor: Preferred vendor\nModel: Preferred model",
);
assert.equal(
  buildNodeHoverLabel({ name: "Sensor", role: "", vendor: null, model: " \t " }),
  "Sensor\nIdentifier: unavailable",
);
const hoverRecord = {
  id: "hover-node", deviceLabel: "Router", rloc16: "0x1000",
  role: "router", vendor_name: "Acme", vendor_model: "Hub",
};
const hoverVisNodes = buildVisNodeData(
  new Map([[hoverRecord.id, hoverRecord]]), new Set(), new Map(), () => "Router", new Map(),
);
assert.equal(hoverVisNodes[0].title, "Router\nRloc16: 0x1000\nRole: router\nVendor: Acme\nModel: Hub");
const longHoverLabel = buildNodeHoverLabel({
  name: "x".repeat(81),
  rloc16: "0x2000",
});
assert.equal(longHoverLabel.split("\n")[0].length, 80);
assert.match(longHoverLabel, /\.\.\.\nRloc16: 0x2000$/);
assert.equal(visNodes[0].title, "Unknown node\nIdentifier: unavailable");

globalThis.document = {
  createElement(tagName) {
    return {
      tagName, children: [], className: "", textContent: "", attributes: {}, handlers: {},
      append(...children) { this.children.push(...children); },
      setAttribute(name, value) { this.attributes[name] = value; },
      addEventListener(name, handler) { this.handlers[name] = handler; },
    };
  },
};
let closes = 0;
let stopped = 0;
const nodeHover = buildTopologyHoverContent("Router: A\nRloc16: 0x1000\nVendor: A: B", true, () => { closes += 1; });
assert.equal(nodeHover.children[0].children[0].textContent, "Router: A");
const close = nodeHover.children[0].children[1];
assert.equal(close.tagName, "button");
assert.equal(close.attributes["aria-label"], "Close node popover");
close.handlers.click({ stopPropagation() { stopped += 1; } });
assert.equal(closes, 1);
assert.equal(stopped, 1);
const events = [];
const network = {
  interactionHandler: { popupObj: { id: "node" }, popup: { hide() { events.push("hidden"); } } },
  body: { emitter: { emit(name) { events.push(name); } } },
};
closeTopologyPopup(network);
assert.equal(network.interactionHandler.popupObj, undefined);
assert.deepEqual(events, ["hidden", "hidePopup"]);
assert.deepEqual(nodeHover.children[1].children.map(({ tagName, textContent }) => [tagName, textContent]), [
  ["dt", "Rloc16:"], ["dd", "0x1000"], ["dt", "Vendor:"], ["dd", "A: B"],
]);
const edgeTitle = buildEdgeTitle({
  edgeFromTitle: "<router>", edgeToTitle: "node", linkCategories: ["route"],
  lqi: 3, lastRssi: -65,
});
const edgeHover = buildTopologyHoverContent(edgeTitle, false, () => { closes += 1; });
assert.equal(edgeHover.children[0].textContent, "Link: LQI: 3, Last RSSI: -65 dBm");
const edgeClose = edgeHover.children[1];
assert.equal(edgeClose.tagName, "button");
assert.equal(edgeClose.attributes["aria-label"], "Close edge popover");
edgeClose.handlers.click({ stopPropagation() { stopped += 1; } });
assert.equal(closes, 2);
assert.equal(stopped, 2);
assert.deepEqual(edgeHover.children[2].children.map(({ tagName, textContent }) => [tagName, textContent]), [
  ["dt", "from:"], ["dd", "<router>"], ["dt", "to:"], ["dd", "node"],
  ["dt", "type:"], ["dd", "route"], ["dt", "LQI:"], ["dd", "3"],
  ["dt", "Last RSSI:"], ["dd", "-65 dBm"],
]);
const lqiIndicator = edgeHover.children[2].children[7].children[0];
assert.equal(lqiIndicator.attributes["aria-hidden"], "true");
assert.equal(lqiIndicator.children.length, 3);
for (const [metrics, expected] of [
  [{ lqi: 0, lqiIn: 1, lqiOut: 2, linkMargin: 9 }, [2, 1, 1, 1]],
  [{ lqi: 3, linkMargin: 10 }, [3, 2]],
  [{ lqi: 2, linkMargin: 20 }, [2, 3]],
  [{ lqi: 1, linkMargin: 30 }, [1, 3]],
  [{ linkMargin: 31 }, [4]],
]) {
  const hover = buildTopologyHoverContent(buildEdgeTitle(metrics), false);
  const indicators = hover.children[2].children.filter((child) => child.children[0]?.className === "topology-hover-signal");
  assert.deepEqual(indicators.map((child) => child.children[0].children.length), expected);
}
const zeroIndicator = buildTopologyHoverContent(buildEdgeTitle({ lqi: 0 }), false).children[2].children[1].children[0];
assert.equal(zeroIndicator.children[0].className, "topology-hover-signal-zero");
const noMetrics = buildTopologyHoverContent(buildEdgeTitle({ lastRssi: -65 }), false);
assert.equal(noMetrics.children[2].children[1].textContent, "-65 dBm");
assert.equal(noMetrics.children[2].children[1].children.length, 0);
const missingRssi = buildTopologyHoverContent(buildEdgeTitle({lqi: 0, lastRssi: ""}), false);
assert.equal(missingRssi.children[0].textContent, "Link: LQI: 0");
const invalidRssi = buildTopologyHoverContent("LQI: 2 ▂▄\nLast RSSI: invalid dBm", false);
assert.equal(invalidRssi.children[0].textContent, "Link: LQI: 2");
const plainHover = buildTopologyHoverContent("standalone", false);
assert.equal(plainHover.children[0].textContent, "Link: LQI: n/a");
assert.equal(plainHover.children[2].children[0].textContent, "standalone");

process.stdout.write("phase2 regressions passed\n");