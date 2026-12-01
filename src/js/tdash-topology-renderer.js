import {
  VIS_OPTIONS,
  getPhysicsProfile,
  getPhysicsProfileLabel,
  PHYSICS_PROFILE_MESH_BALANCED_HUB_SPOKE,
  PHYSICS_PROFILE_MESH_RING,
  PHYSICS_PROFILE_MESH_COMPACT,
  PHYSICS_PROFILE_MESH_TREE_HORIZONTAL,
  PHYSICS_PROFILE_MESH_TREE_VERTICAL,
  EDGE_CATEGORY_ROUTER_NEIGHBOR,
  EDGE_CATEGORY_OTBR_ROUTE,
  EDGE_CATEGORY_OTBR_ROUTE_FTD_CHILD,
  EDGE_CATEGORY_OTBR_ROUTE_ROUTER,
} from "./tdash-constants.js";
import {
  toText,
  toFiniteNumber,
  flattenObjectEntries,
  shouldExcludeDetailPath,
  sortDetailsWithPriority,
  formatValue,
  populateNodeDetailsLists,
  publishDeviceSelection,
} from "./tdash-utils.js";
import {
  computeTopologyCapabilities,
  updateFilterOptionVisibility,
  normalizeLinkCategories,
} from "./tdash-filters.js";
import { runAdaptor } from "./tdash-adaptors.js";
import {
  applyTopologyTransition,
  buildTopologyDetails,
  buildTopologyStatus,
  computeSearchHighlight,
  computeTopologyVisibility,
  createTopologyEventBindings,
  createTopologyFilterState,
  createTopologyRenderOwner,
  createTopologySearchState,
  createTopologyViewModel,
  projectTopologyTheme,
  projectTopologySelection,
} from "./tdash-topology-view-model.js";
import {
  applyMeshLabHybridSeedLayout as applyExtractedMeshLabHybridSeedLayout,
  applyMeshTreeHorizontalSeedLayout as applyExtractedMeshTreeHorizontalSeedLayout,
  applyMeshTreeVerticalSeedLayout as applyExtractedMeshTreeVerticalSeedLayout,
  applyRingStarSeedLayout as applyExtractedRingStarSeedLayout,
  buildMeshTreeZoningContext as buildExtractedMeshTreeZoningContext,
} from "./tdash-layouts.js";
import { publishViewStatus } from "./tdash-view-status.js";

// ── Module-level state ────────────────────────────────────────────────────────

let _visNetwork = null;
let _topologyFilterHandlers = null;
let _autoZoomEnabled = true;
let _animationEnabled = false;
let _topologyNodeData = null;  // Store nodeData from last render for filter validation
let _topologyRawRows = null;   // Map<nodeId, rawRow> from last render, used for search
let _topologyDatasetCounts = null;  // Counts derived from last topology render
let _originalNodeStyling = null;  // Map<nodeId, {color, borderWidth, font}> — original styling for search restore
let _onPhysicsDisabledCallback = null;  // Callback invoked when physics is auto-disabled after stabilization
let _topologyRenderOwner = null;
let _healthStatusByDeviceId = new Map();

const THEME_TOKENS = Object.freeze({
  ...Object.fromEntries(["router", "borderRouter", "reed", "med", "sed", "child", "eve", "unknown"].flatMap((role) => {
    const cssRole = role === "borderRouter" ? "border-router" : role;
    return [[`${role}Bg`, `--node-${cssRole}-bg`], [`${role}Border`, `--node-${cssRole}-border`]];
  })),
  ...Object.fromEntries(["High", "Medium", "Low", "None", "ParentChild", "Otbr"].map((quality) => [
    `lq${quality}`, `--lq-${quality.replace(/([a-z])([A-Z])/g, "$1-$2").toLowerCase()}`,
  ])),
  ...Object.fromEntries(["poor", "moderate", "strong", "unknown"].flatMap((status) => {
    const name = status[0].toUpperCase() + status.slice(1);
    return [[`health${name}`, `--health-${status}`], [`health${name}Bg`, `--health-${status}-bg`]];
  })),
  labelText: "--topology-label-text",
  labelBg: "--topology-label-bg",
  selectedBorder: "--topology-selected-border",
  hoverBorder: "--topology-hover-border",
  searchMatch: "--topology-search-match",
  searchDimBg: "--topology-search-dim-bg",
  searchDimBorder: "--topology-search-dim-border",
  searchDimText: "--topology-search-dim-text",
});
let activeThemePalette = null;
let activePaletteTheme = null;

export function buildTopologyHoverContent(title, isNode, closePopup) {
  const content = document.createElement("div");
  content.className = `topology-hover-details topology-hover-${isNode ? "node" : "edge"}`;
  const lines = title.split("\n");
  const close = document.createElement("button");
  close.type = "button";
  close.className = "topology-hover-close";
  close.setAttribute("aria-label", `Close ${isNode ? "node" : "edge"} popover`);
  close.textContent = "×";
  close.addEventListener("click", (event) => {
    event.stopPropagation();
    closePopup();
  });
  if (isNode) {
    const header = document.createElement("div");
    header.className = "topology-hover-header";
    const heading = document.createElement("div");
    heading.className = "topology-hover-heading";
    heading.textContent = lines.shift();
    header.append(heading, close);
    content.append(header);
  } else {
    const typeIndex = lines.findIndex((line) => line.startsWith("type: "));
    const toIndex = lines.findIndex((line) => line.startsWith("to: "));
    if (typeIndex >= 0 && toIndex > typeIndex) {
      lines.splice(toIndex, 0, lines.splice(typeIndex, 1)[0]);
    }
    const lqiLine = lines.find((line) => line.startsWith("LQI: "));
    const rssiLine = lines.find((line) => line.startsWith("Last RSSI: "));
    const lqi = toFiniteNumber(lqiLine?.slice(5).split(" ")[0]);
    const rssi = toFiniteNumber(rssiLine?.slice(11).replace(/ dBm$/, ""));
    const heading = document.createElement("div");
    heading.className = "topology-hover-edge-heading";
    heading.textContent = `Link: LQI: ${lqi ?? "n/a"}${rssi !== undefined ? `, Last RSSI: ${rssi} dBm` : ""}`;
    content.append(heading, close);
  }
  const list = document.createElement("dl");
  list.className = "topology-hover-list";
  for (const line of lines) {
    const separator = line.indexOf(": ");
    if (separator < 0) {
      const text = document.createElement("div");
      text.className = "topology-hover-text";
      text.textContent = line;
      list.append(text);
      continue;
    }
    const key = document.createElement("dt");
    const value = document.createElement("dd");
    key.textContent = line.slice(0, separator + 1);
    const valueText = line.slice(separator + 2);
    const bars = !isNode && /^(LQI(?: in| out)?|Link margin):$/.test(key.textContent)
      ? valueText.match(/^(.*?)\s+(▂▄▆█|▂▄▆|▂▄|▂|_)$/)
      : null;
    if (bars) {
      value.textContent = bars[1];
      const indicator = document.createElement("span");
      indicator.className = "topology-hover-signal";
      indicator.setAttribute("aria-hidden", "true");
      for (const _ of bars[2]) {
        const bar = document.createElement("span");
        bar.className = bars[2] === "_" ? "topology-hover-signal-zero" : "topology-hover-signal-bar";
        indicator.append(bar);
      }
      value.append(indicator);
    } else {
      value.textContent = valueText;
    }
    list.append(key, value);
  }
  content.append(list);
  return content;
}

export function closeTopologyPopup(network) {
  // Keep vis-network's popup state in sync so the same item can reopen it.
  const interaction = network.interactionHandler;
  interaction.popupObj = undefined;
  interaction.popup.hide();
  network.body.emitter.emit("hidePopup");
}

export function readThemePalette() {
  const root = document.documentElement;
  const theme = root.dataset.theme ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  if (activeThemePalette && activePaletteTheme === theme) return activeThemePalette;
  const style = getComputedStyle(root);
  const palette = {};
  for (const [key, token] of Object.entries(THEME_TOKENS)) {
    const value = style.getPropertyValue(token).trim();
    if (!value || !CSS.supports("color", value)) {
      throw new Error(`Appearance palette is missing a valid ${token}.`);
    }
    palette[key] = value;
  }
  activeThemePalette = Object.freeze(palette);
  activePaletteTheme = theme;
  return activeThemePalette;
}

export function decorateTopologyNavigation(container, network, bindings) {
  const actions = {
    up: ["Pan up", () => pan(0, -60)],
    down: ["Pan down", () => pan(0, 60)],
    left: ["Pan left", () => pan(-60, 0)],
    right: ["Pan right", () => pan(60, 0)],
    zoomIn: ["Zoom in", () => network.moveTo({ scale: network.getScale() * 1.2 })],
    zoomOut: ["Zoom out", () => network.moveTo({ scale: network.getScale() / 1.2 })],
    zoomExtends: ["Fit network", () => network.fit({ animation: false })],
  };
  function pan(x, y) {
    const position = network.getViewPosition();
    const scale = network.getScale();
    network.moveTo({ position: { x: position.x + x / scale, y: position.y + y / scale } });
  }
  for (const [name, [label, action]] of Object.entries(actions)) {
    const control = container.querySelector(`.vis-navigation .vis-${name}`);
    if (!control) continue;
    control.setAttribute("role", "button");
    control.setAttribute("aria-label", label);
    control.setAttribute("title", label);
    control.tabIndex = 0;
    bindings.listen(control, "keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      if (!event.repeat) action();
    });
  }
}

const MESH_COMPACT_LAYOUT = Object.freeze({
  ftdMinEdgeLength: 280,
  mtdMinEdgeLength: 450,
});

const MESH_RING_LAYOUT = Object.freeze({
  routeEdgeWidth: 0.45,
  routeEdgeOpacity: 0.16,
});

const MESH_HUB_SPOKE_LAYOUT = Object.freeze({
  ftdMinEdgeLength: 300,
  mtdMinEdgeLength: 460,
  routerMinEdgeLength: 680,
  routeEdgeWidth: 0.45,
  routeEdgeOpacity: 0.16,
});

export function isSecondaryRouterRouteEdge(linkCategories) {
  const categories = normalizeLinkCategories(linkCategories);
  return categories.includes(EDGE_CATEGORY_OTBR_ROUTE)
    && categories.includes(EDGE_CATEGORY_OTBR_ROUTE_ROUTER)
    && !categories.includes(EDGE_CATEGORY_ROUTER_NEIGHBOR)
    && !categories.includes(EDGE_CATEGORY_OTBR_ROUTE_FTD_CHILD);
}

export function assignParallelEdgeCurves(edgeData, nodeData) {
  const nodeById = new Map(nodeData.map((node) => [node.id, node]));
  const groups = new Map();
  edgeData.forEach((edge) => {
    if (edge.baseHidden === true) return;
    const fromNode = nodeById.get(edge.from);
    const toNode = nodeById.get(edge.to);
    if (edge.isParentChild !== true && (fromNode?.isRouter !== true || toNode?.isRouter !== true)) return;
    const pairKey = [String(edge.from), String(edge.to)].sort().join("|");
    const group = groups.get(pairKey) ?? [];
    group.push(edge);
    groups.set(pairKey, group);
  });
  groups.forEach((group) => {
    group.sort((left, right) => String(left.id).localeCompare(String(right.id)));
    const baseRoundness = group.length === 1 && group[0].isParentChild !== true ? 0.26 : 0.2;
    group.forEach((edge, index) => {
      edge.smooth = {
        enabled: true,
        type: index % 2 === 0 ? "curvedCW" : "curvedCCW",
        roundness: baseRoundness + Math.floor(index / 2) * 0.08,
      };
    });
  });
}

// ── Exported accessors / setters ──────────────────────────────────────────────

export function getVisNetwork() {
  return _visNetwork;
}
export function getTopologyFilterHandlers() {
  return _topologyFilterHandlers;
}
export function getTopologyNodeData() {
  return _topologyNodeData;
}
export function getTopologyDatasetCounts() {
  return _topologyDatasetCounts;
}
export function setTopologyHealthFindings(findings = [], enabled = false) {
  _healthStatusByDeviceId = new Map();
  if (!enabled) {
    _topologyFilterHandlers?.applyHealthOverlay?.();
    return;
  }
  const severity = { unknown: 0, strong: 1, moderate: 2, poor: 3 };
  findings.forEach((finding) => {
    (finding.deviceIds || []).forEach((deviceId) => {
      const current = _healthStatusByDeviceId.get(deviceId);
      if (!current || severity[finding.status] > severity[current]) {
        _healthStatusByDeviceId.set(deviceId, finding.status);
      }
    });
  });
  _topologyFilterHandlers?.applyHealthOverlay?.();
}
export function setAutoZoomEnabled(val) {
  _autoZoomEnabled = val;
}
export function setAnimationEnabled(val) {
  _animationEnabled = val;
}
export function isAutoZoomEnabled() {
  return _autoZoomEnabled;
}
export function isAnimationEnabled() {
  return _animationEnabled;
}
export function setOnPhysicsDisabledCallback(callback) {
  _onPhysicsDisabledCallback = callback;
}

// ── Debug accessors (for development/troubleshooting) ────────────────────────

/**
 * DEBUG: Expose the vis Network instance for browser console inspection.
 * Usage in browser console: window.tdashDebug.getVisNetwork()
 */
if (typeof window !== 'undefined') {
  window.tdashDebug = window.tdashDebug || {};
  window.tdashDebug.getVisNetwork = function() { return _visNetwork; };
  window.tdashDebug.getTopologyNodeData = function() { return _topologyNodeData; };
  window.tdashDebug.getOriginalNodeStyling = function() { return _originalNodeStyling; };
  window.tdashDebug.getMeshTreeZoningContext = function(nodeData, edgeData) {
    return buildExtractedMeshTreeZoningContext(nodeData || [], edgeData || []);
  };
  window.tdashDebug.getCompactChildSpacing = function() {
    return getCompactChildSpacingReport();
  };
}

export function getCompactChildSpacingReport() {
  if (!_visNetwork || !_topologyNodeData) return [];

  const nodeById = new Map(_topologyNodeData.map((node) => [node.id, node]));
  const positions = _visNetwork.getPositions();
  const candidatesByChildId = new Map();

  _topologyNodeData.forEach((node) => {
    if (node?.isRouter === true) return;
    candidatesByChildId.set(node.id, new Map());
  });

  _visNetwork.body.data.edges.get().forEach((edge) => {
    const fromNode = nodeById.get(edge.from);
    const toNode = nodeById.get(edge.to);
    const fromIsRouter = fromNode?.isRouter === true;
    const toIsRouter = toNode?.isRouter === true;
    if (fromIsRouter === toIsRouter) return;

    const parentId = fromIsRouter ? fromNode.id : toNode.id;
    const childId = fromIsRouter ? toNode.id : fromNode.id;
    const weight = edge.isParentChild === true ? 2 : 1;
    const candidates = candidatesByChildId.get(childId);
    if (!candidates) return;
    candidates.set(parentId, (candidates.get(parentId) || 0) + weight);
  });

  return Array.from(candidatesByChildId.entries())
    .flatMap(([childId, candidates]) => {
      const childPosition = positions[childId];
      if (!childPosition || candidates.size === 0) return [];
      const [parentId] = Array.from(candidates.entries())
        .sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])))[0];
      const parentPosition = positions[parentId];
      if (!parentPosition) return [];

      let nearestNonParentDistance = Infinity;
      Object.entries(positions).forEach(([nodeId, position]) => {
        if (nodeId === String(childId) || nodeId === String(parentId)) return;
        nearestNonParentDistance = Math.min(
          nearestNonParentDistance,
          Math.hypot(position.x - childPosition.x, position.y - childPosition.y),
        );
      });

      const childNode = nodeById.get(childId);
      return [{
        parentId,
        childId,
        childType: _meshTreeUpperText(childNode?.mode_device) === "FTD" ? "ftd" : "mtd",
        parentDistance: Math.round(Math.hypot(
          childPosition.x - parentPosition.x,
          childPosition.y - parentPosition.y,
        )),
        nearestNonParentDistance: Number.isFinite(nearestNonParentDistance)
          ? Math.round(nearestNonParentDistance)
          : null,
        x: Math.round(childPosition.x),
        y: Math.round(childPosition.y),
      }];
    })
    .sort((a, b) => a.parentDistance - b.parentDistance || String(a.childId).localeCompare(String(b.childId)));
}

function _meshTreeUpperText(value) {
  return typeof value === "string" ? value.trim().toUpperCase() : "";
}

export function applyProfileEdgeConstraints(nodeData, edgeData, physicsProfileName) {
  const isMeshTreeProfile =
    physicsProfileName === PHYSICS_PROFILE_MESH_TREE_HORIZONTAL ||
    physicsProfileName === PHYSICS_PROFILE_MESH_TREE_VERTICAL;
  if (
    physicsProfileName === PHYSICS_PROFILE_MESH_COMPACT ||
    physicsProfileName === PHYSICS_PROFILE_MESH_RING ||
    isMeshTreeProfile
  ) {
    const nodeById = new Map(nodeData.map((n) => [n.id, n]));
    const isFtdChildNode = (node) => toText(node?.mode_device).toUpperCase() === "FTD";
    const meshTreeZoneByNodeId = isMeshTreeProfile
      ? buildExtractedMeshTreeZoningContext(nodeData, edgeData).zoneByNodeId
      : null;
    const applyMinEdgeLength = (edge, minLength) => {
      edge.length = Number.isFinite(edge.length)
        ? Math.max(edge.length, minLength)
        : minLength;
    };

    edgeData.forEach((edge) => {
      if (edge.baseHidden === true) return;
      const fromNode = nodeById.get(edge.from);
      const toNode = nodeById.get(edge.to);
      const fromIsRouter = fromNode?.isRouter === true;
      const toIsRouter = toNode?.isRouter === true;
      const routerToChildLike = (fromIsRouter && !toIsRouter) || (!fromIsRouter && toIsRouter);
      const fromZone = meshTreeZoneByNodeId?.get(edge.from);
      const toZone = meshTreeZoneByNodeId?.get(edge.to);
      const isCrossZoneLink =
        Number.isInteger(fromZone) &&
        Number.isInteger(toZone) &&
        fromZone !== toZone;

      if (edge.isParentChild === true) {
        const childNode = fromIsRouter ? toNode : fromNode;
        let childBandLength;
        if (isMeshTreeProfile) {
          childBandLength = isFtdChildNode(childNode) ? 170 : 250;
        } else if (physicsProfileName === PHYSICS_PROFILE_MESH_COMPACT) {
          childBandLength = isFtdChildNode(childNode)
            ? MESH_COMPACT_LAYOUT.ftdMinEdgeLength
            : MESH_COMPACT_LAYOUT.mtdMinEdgeLength;
        } else {
          childBandLength = isFtdChildNode(childNode) ? 200 : 430;
        }
        applyMinEdgeLength(edge, childBandLength);
        edge.physics = true;
        // Alternate curve direction to separate sibling parent-child edges.
        const hashSeed = `${edge.from}|${edge.to}`;
        const curveType = (hashSeed.length % 2 === 0) ? "curvedCW" : "curvedCCW";
        edge.smooth = {
          enabled: true,
          type: curveType,
          roundness: isMeshTreeProfile ? 0.34 : 0.3,
        };
      } else if (physicsProfileName === PHYSICS_PROFILE_MESH_RING && routerToChildLike) {
        if (isSecondaryRouterRouteEdge(edge.linkCategories)) {
          const color = typeof edge.color === "string" ? edge.color : undefined;
          edge.color = { color, opacity: MESH_RING_LAYOUT.routeEdgeOpacity };
          edge.width = Math.min(Number(edge.width) || 1.5, MESH_RING_LAYOUT.routeEdgeWidth);
          edge.dashes = [2, 8];
        }
      } else if (
        (physicsProfileName === PHYSICS_PROFILE_MESH_COMPACT || isMeshTreeProfile) &&
        routerToChildLike
      ) {
        // Keep non-parent router-to-child links visual, but remove spring force to
        // avoid pulling children into dense central clusters.
        edge.physics = false;
      } else if (fromIsRouter && toIsRouter) {
        applyMinEdgeLength(edge, isMeshTreeProfile ? 620 : 430);
      } else if (isMeshTreeProfile && isCrossZoneLink) {
        // Increase spring length for non-parent links crossing zone bands
        // to preserve explicit mesh-tree separation.
        applyMinEdgeLength(edge, 520);
      }
    });
  }

  if (physicsProfileName === PHYSICS_PROFILE_MESH_BALANCED_HUB_SPOKE) {
    const nodeById = new Map(nodeData.map((n) => [n.id, n]));
    const isFtdChildNode = (node) => toText(node?.mode_device).toUpperCase() === "FTD";
    edgeData.forEach((edge) => {
      if (edge.baseHidden === true) return;
      const fromNode = nodeById.get(edge.from);
      const toNode = nodeById.get(edge.to);
      const fromIsRouter = fromNode?.isRouter === true;
      const toIsRouter = toNode?.isRouter === true;
      const routerToChildLike = (fromIsRouter && !toIsRouter) || (!fromIsRouter && toIsRouter);
      const applyMinEdgeLength = (minLength) => {
        edge.length = Number.isFinite(edge.length)
          ? Math.max(edge.length, minLength)
          : minLength;
      };

      if (edge.isParentChild === true && routerToChildLike) {
        const childNode = fromIsRouter ? toNode : fromNode;
        applyMinEdgeLength(
          isFtdChildNode(childNode)
            ? MESH_HUB_SPOKE_LAYOUT.ftdMinEdgeLength
            : MESH_HUB_SPOKE_LAYOUT.mtdMinEdgeLength,
        );
        edge.physics = true;
        return;
      }

      if (routerToChildLike) {
        if (isSecondaryRouterRouteEdge(edge.linkCategories)) {
          const color = typeof edge.color === "string" ? edge.color : undefined;
          edge.color = { color, opacity: MESH_HUB_SPOKE_LAYOUT.routeEdgeOpacity };
          edge.width = Math.min(Number(edge.width) || 1.5, MESH_HUB_SPOKE_LAYOUT.routeEdgeWidth);
          edge.dashes = [2, 8];
        }
        edge.physics = false;
        return;
      }

      if (!fromIsRouter || !toIsRouter) return;

      // Hub Spoke: keep border-router links longer so BRs do not collapse into
      // the central router mass during stabilization.
      const touchesBorderRouter =
        fromNode?.isBorderRouter === true || toNode?.isBorderRouter === true;
      if (!touchesBorderRouter) {
        applyMinEdgeLength(MESH_HUB_SPOKE_LAYOUT.routerMinEdgeLength);
        return;
      }

      const bothBorderRouters =
        fromNode?.isBorderRouter === true && toNode?.isBorderRouter === true;

      const minBorderRouterLength = bothBorderRouters ? 1345 : 1097;

      applyMinEdgeLength(minBorderRouterLength);
    });
  }
}

// ── Main renderer ─────────────────────────────────────────────────────────────

export function renderTopologyForDataset(
  dataset,
  physicsEnabled,
  physicsProfileName = "mesh-baseline",
  statusDatasetToken = dataset,
) {
  const container = document.getElementById("topology-view");
  const nodeFilterEl = document.getElementById("node-filter");
  const linkFilterEl = document.getElementById("link-filter");
  const diagnosticFilterEl = document.getElementById("diagnostic-filter");
  let lastStatusCounts = null;
  let lastStabilizationMs = null;
  const renderStartedAt = (typeof performance !== "undefined" && typeof performance.now === "function")
    ? performance.now()
    : Date.now();
  const physicsProfile = getPhysicsProfile(physicsProfileName);
  const physicsProfileLabel = getPhysicsProfileLabel(physicsProfileName);

  if (_topologyRenderOwner) {
    _topologyRenderOwner.dispose();
    _topologyRenderOwner = null;
  } else if (_visNetwork) {
    _visNetwork.destroy();
  }
  _visNetwork = null;
  _topologyFilterHandlers = null;
  _topologyNodeData = null;
  _topologyRawRows = null;
  _topologyDatasetCounts = null;
  _originalNodeStyling = null;
  container.innerHTML = "";

  // Reset all details lists
  document.getElementById("summary-list").innerHTML =
    "<li>Click a node or row to view its properties.</li>";
  document
    .querySelectorAll(
      "#identity-list, #highlights-list, #network-list, #connections-list, #mdns-list, #routes-links-list, #neighbors-list, #children-list, #counters-list, #details-list",
    )
    .forEach((list) => {
      list.innerHTML = "";
      list.classList.add("hidden");
    });

  let adaptorResult;
  try {
    adaptorResult = runAdaptor(dataset);
  } catch (err) {
    publishViewStatus("topology", { summary: `Topology error: ${err.message}`, details: [], state: "error" }, statusDatasetToken);
    return;
  }

  const {
    nodeData,
    edgeData,
  } = adaptorResult;

  if (physicsProfileName === PHYSICS_PROFILE_MESH_RING) {
    applyExtractedRingStarSeedLayout(nodeData, edgeData);
  } else if (physicsProfileName === PHYSICS_PROFILE_MESH_COMPACT) {
    applyExtractedMeshLabHybridSeedLayout(nodeData, edgeData);
  } else if (physicsProfileName === PHYSICS_PROFILE_MESH_TREE_HORIZONTAL) {
    applyExtractedMeshTreeHorizontalSeedLayout(nodeData, edgeData);
  } else if (physicsProfileName === PHYSICS_PROFILE_MESH_TREE_VERTICAL) {
    applyExtractedMeshTreeVerticalSeedLayout(nodeData, edgeData);
  }

  assignParallelEdgeCurves(edgeData, nodeData);
  applyProfileEdgeConstraints(nodeData, edgeData, physicsProfileName);

  const capabilities = computeTopologyCapabilities(nodeData, edgeData);
  dataset.capabilities = capabilities;
  updateFilterOptionVisibility(capabilities, "topology");

  let viewModel = createTopologyViewModel(
    adaptorResult,
    dataset.deviceProjections,
  );
  let palette;
  try {
    palette = readThemePalette();
  } catch (error) {
    console.error("Unable to resolve topology appearance.", error);
    publishViewStatus("topology", { summary: `Topology error: ${error.message}`, details: [], state: "error" }, statusDatasetToken);
    return;
  }
  const themed = projectTopologyTheme(viewModel, palette, "canonical", null, _healthStatusByDeviceId);
  viewModel = themed.viewModel;
  const nodeStyles = new Map(themed.nodeUpdates.map((patch) => [patch.id, patch]));
  const edgeStyles = new Map(themed.edgeUpdates.map((patch) => [patch.id, patch]));
  let network;
  const closePopup = () => closeTopologyPopup(network);
  const nodesDataset = new vis.DataSet(viewModel.nodes.map((node) => ({
    ...node, ...nodeStyles.get(node.id),
    title: node.title ? buildTopologyHoverContent(node.title, true, closePopup) : node.title,
  })));
  const edgesDataset = new vis.DataSet(viewModel.edges.map((edge) => ({
    ...edge, ...edgeStyles.get(edge.id),
    title: edge.title ? buildTopologyHoverContent(edge.title, false, closePopup) : edge.title,
  })));
  const optionsWithProfile = Object.assign({}, VIS_OPTIONS, {
    physics: Object.assign({}, VIS_OPTIONS.physics, {
      barnesHut: Object.assign({}, VIS_OPTIONS.physics?.barnesHut, physicsProfile.barnesHut),
      stabilization: Object.assign({}, VIS_OPTIONS.physics?.stabilization, physicsProfile.stabilization),
    }),
  });

  const effectiveOptions = physicsEnabled
    ? optionsWithProfile
    : Object.assign({}, VIS_OPTIONS, {
      physics: Object.assign({}, optionsWithProfile.physics, { enabled: false }),
    });
  network = new vis.Network(
    container,
    { nodes: nodesDataset, edges: edgesDataset },
    effectiveOptions,
  );
  const bindings = createTopologyEventBindings();
  bindings.listen(container, "mousemove", (event) => {
    const popup = network.interactionHandler.popup;
    if (!popup || popup.hidden) return;
    const tooltip = container.querySelector(".vis-tooltip");
    const rect = tooltip.getBoundingClientRect();
    if (event.clientX >= rect.left - 10 && event.clientX <= rect.right + 10
        && event.clientY >= rect.top - 10 && event.clientY <= rect.bottom + 10) {
      event.stopPropagation();
    }
  }, true);
  decorateTopologyNavigation(container, network, bindings);
  let currentSearchState = createTopologySearchState("", false, viewModel);
  let styleMode = "canonical";
  let currentVisibility = null;
  let healthTargetSelection = false;

  function applySelectionPresentation() {
    edgesDataset.update(projectTopologySelection(viewModel, {
      selectedNodeIds: network.getSelectedNodes(),
      visibility: currentVisibility,
      searchQuery: currentSearchState.query,
      healthTarget: healthTargetSelection,
    }));
  }

  // ── applyFilters ───────────────────────────────────────────────────────

  function applyFilters(nodeFilterMode, linkFilterMode, diagnosticFilterMode) {
    currentSearchState = createTopologySearchState("", false, viewModel);
    const visibility = computeTopologyVisibility(
      viewModel,
      createTopologyFilterState(nodeFilterMode, linkFilterMode, diagnosticFilterMode),
    );
    currentVisibility = visibility;
    applyTopologyTransition(nodesDataset, edgesDataset, { viewModel, visibility });
    applySelectionPresentation();
    return visibility;
  }

  // Recompose from theme bases so overlays never become restoration defaults.
  function restoreOriginalNodeStyling() {
    styleMode = currentSearchState.query ? "search" : "canonical";
    const restore = projectTopologyTheme(viewModel, palette, styleMode, currentSearchState, _healthStatusByDeviceId);
    viewModel = restore.viewModel;
    _originalNodeStyling = viewModel.originalNodeStyling;
    nodesDataset.update(restore.nodeUpdates);
    applySelectionPresentation();
  }

  // ── Search highlight ─────────────────────────────────────────────────────

  function applySearchHighlight(searchQuery, advancedMode) {
    const baseCounts = applyFilters(
      nodeFilterEl.value,
      linkFilterEl.value,
      diagnosticFilterEl.value,
    );
    currentSearchState = createTopologySearchState(searchQuery, advancedMode, viewModel);
    if (currentSearchState.query) healthTargetSelection = false;
    const highlight = computeSearchHighlight(viewModel, currentSearchState);
    restoreOriginalNodeStyling();
    updateStatus(baseCounts);

    if (highlight.focusTarget) {
      network.selectNodes([highlight.focusTarget]);
      showNodeDetails(highlight.focusTarget);
      const viewEl = document.getElementById("view-topology");
      const canvasHeight = viewEl ? viewEl.clientHeight : 400;
      const yOffset = -Math.min(Math.round(canvasHeight * 0.22), 100);
      network.focus(highlight.focusTarget, {
        scale: 1.10,
        animation: { duration: 600, easingFunction: "easeInOutQuad" },
        offset: { x: 0, y: yOffset },
      });
    }
    applySelectionPresentation();
  }

  // ── Status line ────────────────────────────────────────────────────────

  function updateStatus(counts) {
    lastStatusCounts = counts;
    const status = buildTopologyStatus(viewModel, counts, currentSearchState, network.getScale(), {
      diagnosticMode: diagnosticFilterEl.value,
      filtered: nodeFilterEl.value !== "all" || diagnosticFilterEl.value !== "all"
        || linkFilterEl.value !== "default_links",
      filterLabels: {
        "Node filter": nodeFilterEl.selectedOptions?.[0]?.text ?? nodeFilterEl.value,
        "Diagnostic filter": diagnosticFilterEl.selectedOptions?.[0]?.text ?? diagnosticFilterEl.value,
        "Link filter": linkFilterEl.selectedOptions?.[0]?.text ?? linkFilterEl.value,
      },
      resolvedLayout: document.getElementById("physics-profile-select")?.value === "auto" ? physicsProfileLabel : "",
      stabilizationMs: lastStabilizationMs,
    });
    const fetchStatusEl = document.getElementById("fetch-status-line-content");
    const fetchStatusPinnedUntil = window.tdashDebug?.fetchStatusPinnedUntil ?? 0;
    const isFetchStatusPinned = Date.now() < fetchStatusPinnedUntil;
    if (fetchStatusEl && !isFetchStatusPinned) {
      fetchStatusEl.textContent = `Loaded: ${viewModel.sourceNames.join(", ")}`;
    }
    publishViewStatus("topology", status.presentation, statusDatasetToken);
  }

  // ── Node detail click handler ──────────────────────────────────────────

  function onNativeSelection() {
    if (!owner.isActive()) return;
    healthTargetSelection = false;
    applySelectionPresentation();
  }
  bindings.on(network, "selectNode", onNativeSelection);
  bindings.on(network, "deselectNode", onNativeSelection);

  bindings.on(network, "click", (params) => {
    onNativeSelection();
    if (params.nodes.length === 0) {
      publishDeviceSelection(null);
      document.getElementById("summary-list").innerHTML =
        "<li>Click a node or row to view its properties.</li>";
      document
        .querySelectorAll(
          "#identity-list, #highlights-list, #network-list, #connections-list, #mdns-list, #routes-links-list, #neighbors-list, #children-list, #counters-list, #details-list",
        )
        .forEach((list) => {
          list.classList.add("hidden");
        });
      return;
    }
    showNodeDetails(params.nodes[0], { direct: true });
  });

  function showNodeDetails(selectedId, { direct = false } = {}) {
    const _QL =
      "#identity-list, #highlights-list, #network-list, #connections-list, " +
      "#mdns-list, #routes-links-list, #neighbors-list, #children-list, " +
      "#counters-list, #details-list";
    const _hide = () => document.querySelectorAll(_QL).forEach((l) => l.classList.add("hidden"));
    const mergedDetails = buildTopologyDetails(viewModel, selectedId);
    if (!mergedDetails) {
      publishDeviceSelection(null);
      document.getElementById("summary-list").innerHTML =
        "<li>No details available for selected node.</li>";
      _hide();
      return;
    }
    const details = sortDetailsWithPriority(
      flattenObjectEntries(mergedDetails).filter(
        ([key]) => !shouldExcludeDetailPath(key),
      ),
    );
    if (details.length === 0) {
      publishDeviceSelection(null);
      document.getElementById("summary-list").innerHTML =
        "<li>No details available for selected node.</li>";
      _hide();
      return;
    }
    publishDeviceSelection(mergedDetails, { direct });
    populateNodeDetailsLists(details);
  }

  function refreshStatusScale() {
    if (lastStatusCounts) updateStatus(lastStatusCounts);
  }

  bindings.on(network, "zoom", refreshStatusScale);
  bindings.on(network, "animationFinished", refreshStatusScale);
  bindings.once(network, "stabilized", refreshStatusScale);

  let stabilizationHandled = false;
  bindings.on(network, "stabilizationIterationsDone", function () {
    if (_topologyRenderOwner !== owner || stabilizationHandled) return;
    stabilizationHandled = true;
    const stabilizedAt = (typeof performance !== "undefined" && typeof performance.now === "function")
      ? performance.now()
      : Date.now();
    lastStabilizationMs = Math.max(0, stabilizedAt - renderStartedAt);

    if (typeof window !== "undefined") {
      window.tdashDebug = window.tdashDebug || {};
      window.tdashDebug.phase1Runs = Array.isArray(window.tdashDebug.phase1Runs)
        ? window.tdashDebug.phase1Runs
        : [];
      window.tdashDebug.phase1Runs.push({
        timestampIso: new Date().toISOString(),
        profile: physicsProfileName,
        profileLabel: physicsProfileLabel,
        stabilizationMs: Math.round(lastStabilizationMs),
        nodeCount: nodeData.length,
        edgeCount: edgeData.filter((e) => e.baseHidden !== true).length,
      });
    }

    network.setOptions({ physics: false });
    if (physicsProfileName === PHYSICS_PROFILE_MESH_RING && _autoZoomEnabled) {
      requestAnimationFrame(() => {
        if (_topologyRenderOwner === owner) network.fit({ animation: _animationEnabled });
      });
    }
    // Notify UI layer that physics has been disabled
    if (_onPhysicsDisabledCallback) {
      _onPhysicsDisabledCallback();
    }

    if (lastStatusCounts) updateStatus(lastStatusCounts);
  });

  const handlers = {
    applyTheme(nextPalette) {
      if (!owner.isActive() || palette === nextPalette) return;
      const projection = projectTopologyTheme(viewModel, nextPalette, styleMode, currentSearchState, _healthStatusByDeviceId);
      palette = nextPalette;
      viewModel = projection.viewModel;
      _originalNodeStyling = viewModel.originalNodeStyling;
      nodesDataset.update(projection.nodeUpdates);
      applySelectionPresentation();
    },
    applySelectionPresentation: ({ healthTarget = false } = {}) => {
      if (!owner.isActive()) return;
      healthTargetSelection = healthTarget;
      applySelectionPresentation();
    },
    applyFilters: (...args) => owner.isActive() ? applyFilters(...args) : null,
    applySearchHighlight: (...args) => owner.isActive() ? applySearchHighlight(...args) : null,
    restoreOriginalNodeStyling: () => {
      if (owner.isActive()) restoreOriginalNodeStyling();
    },
    applyHealthOverlay: () => {
      if (owner.isActive()) restoreOriginalNodeStyling();
    },
    updateStatus: (...args) => {
      if (owner.isActive()) updateStatus(...args);
    },
    fitIfEnabled: () => {
      if (_autoZoomEnabled && owner.isActive()) {
        requestAnimationFrame(() => {
          if (_topologyRenderOwner === owner) network.fit({ animation: _animationEnabled });
        });
      }
    },
  };
  const owner = createTopologyRenderOwner(network, bindings);

  try {
    const initial = applyFilters(
      nodeFilterEl.value,
      linkFilterEl.value,
      diagnosticFilterEl.value,
    );
    updateStatus(initial);
    restoreOriginalNodeStyling();
  } catch (error) {
    owner.dispose();
    publishViewStatus("topology", { summary: `Topology error: ${error.message}`, details: [], state: "error" }, statusDatasetToken);
    return;
  }

  _topologyRenderOwner = owner;
  _visNetwork = network;
  _topologyFilterHandlers = handlers;
  _topologyNodeData = viewModel.nodes;
  _topologyRawRows = viewModel.rawByIdForDetails;
  _topologyDatasetCounts = viewModel.datasetCounts;
  _originalNodeStyling = viewModel.originalNodeStyling;
  handlers.fitIfEnabled();
}
