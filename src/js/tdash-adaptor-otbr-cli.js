import {
  EDGE_CATEGORY_DEFAULT_CHILDREN, EDGE_CATEGORY_DEFAULT_1,
  EDGE_CATEGORY_DEFAULT_2, EDGE_CATEGORY_DEFAULT_3,
  EDGE_CATEGORY_ROUTER_NEIGHBOR, EDGE_CATEGORY_OTBR_ROUTE,
  EDGE_CATEGORY_OTBR_ROUTE_ROUTER, EDGE_CATEGORY_OTBR_ROUTE_FTD_CHILD,
  EDGE_CATEGORY_OTBR_CHILD, EDGE_CATEGORY_EVE_ROUTE,
  EDGE_CATEGORY_EVE_CHILD, EDGE_CATEGORY_EVE_NATIVE_ROUTE,
  EDGE_CATEGORY_EVE_NATIVE_CHILD, NODE_COLORS, NODE_SHAPES, PALETTE
} from './tdash-constants.js';
import {
  toText, toFiniteNumber, isPlainObject,
  getCanonicalRloc16, getCanonicalExtaddr,
  getCanonicalOmrIpv6Address,
  mergeForDisplay,
  getColumnValue,
  normalizeNestedArrayFields,
} from './tdash-utils.js';
import {
  chooseNodeId, buildLabel,
  buildMainRouterRloc16, buildChildRloc16,
  addEdge, buildEdgeTitle, buildNodeHoverLabel, groupIsolatedUnknownNodes, buildVisNodeData, buildNodeLabelFont,
  lqStyleFromField, lqStyleFromAvgLqi, lqStyleFromLinkMargin
} from './tdash-topology-utils.js';
import { getDeviceIdentityKeys, isPlaceholderOmrAddress } from './tdash-device-fields.js';
import {
  createAdaptorModel,
  createAdaptorModelFromResult,
  emitAdaptorResult,
  registerDetails,
  registerDevice,
  registerRelationship,
  registerRouterChildRows,
  registerRouterNeighborRows,
} from './tdash-adaptor-model.js';

import {
  asArray,
  borderRouterEvidenceFields,
  emitThroughAdaptorModel,
  buildEdgeEndpointTitles,
  getOtbrRouteCategories,
  getRelationshipLinkQuality,
  mergeBorderRouterEvidence,
  mergeRelationshipMetrics,
  normalizeRelationshipOwner,
  normalizeRelationshipRecord,
  projectRelationshipMetrics,
  resolveBorderRouterEvidence,
} from './tdash-adaptor-shared.js';

const FILE_MESHDIAG              = 'td-otbr-cli-meshdiag-topology.json';

const FILE_NETWORKDIAG_FETCH_ALL      = 'td-otbr-cli-networkdiag-fetch-all.json';

const FILE_NETWORKDIAG_MULTICAST = 'td-otbr-cli-networkdiag-multicast-network.json';

const FILE_NETWORKDIAG_MULTICAST_NODES = 'td-otbr-cli-networkdiag-multicast-nodes.json';
const COMBINED_MULTICAST_DATASET = 'otbr_cli_mesh_diagnostics_multicast';

const FILE_ROUTER_NEIGHBORTABLES = 'td-otbr-cli-meshdiag-router-neighbortables.json';

const FILE_ROUTER_CHILDTABLES    = 'td-otbr-cli-meshdiag-router-childtables.json';

const FILE_RESTAPI_DIAGNOSTICS   = 'td-otbr-restapi-diagnostics.json';

const FILE_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL = 'td-otbr-restapi-mesh-diagnostics-fetch-all.json';

const MESHDIAG_PRIMARY_FILES = new Set([
  FILE_MESHDIAG, FILE_NETWORKDIAG_FETCH_ALL, FILE_NETWORKDIAG_MULTICAST,
  FILE_NETWORKDIAG_MULTICAST_NODES,
  FILE_ROUTER_NEIGHBORTABLES, FILE_ROUTER_CHILDTABLES,
  FILE_RESTAPI_DIAGNOSTICS,
]);

function applyMergedRowLabels(nodeMap, mergedRows) {
  if (!Array.isArray(mergedRows) || mergedRows.length === 0) return;

  const nodeIdByRloc16 = new Map();
  const nodeIdByExtaddr = new Map();
  const nodeIdByOmr = new Map();
  nodeMap.forEach((node, nodeId) => {
    const rloc16 = getCanonicalRloc16(node);
    const extaddr = getCanonicalExtaddr(node);
    const omr = getCanonicalOmrIpv6Address(node);
    if (rloc16) nodeIdByRloc16.set(rloc16, nodeId);
    if (extaddr) nodeIdByExtaddr.set(extaddr, nodeId);
    if (omr && !isPlaceholderOmrAddress(omr)) nodeIdByOmr.set(omr, nodeId);
  });

  mergedRows.forEach((row) => {
    if (!isPlainObject(row)) return;
    const rloc16 = getCanonicalRloc16(row);
    const extaddr = getCanonicalExtaddr(row);
    const omr = getCanonicalOmrIpv6Address(row);
    const nodeId =
      (extaddr && nodeIdByExtaddr.get(extaddr))
      || (omr && !isPlaceholderOmrAddress(omr) && nodeIdByOmr.get(omr))
      || (rloc16 && nodeIdByRloc16.get(rloc16));
    if (!nodeId) return;

    const deviceLabel =
      toText(row.deviceLabel) || toText(row.device_label) || toText(row.name);
    if (!deviceLabel) return;
    const node = nodeMap.get(nodeId);
    if (node) nodeMap.set(nodeId, { ...node, deviceLabel });
  });
}

// ── Adaptor 1: meshdiag + networkdiag + routerNeighbors + restApi ─────────────

function registerMeshdiagRow(node, index, { meshdiagById, meshIdToUnifiedId, upsertNode }) {
  const uid = chooseNodeId(node, 'meshdiag-node', index + 1);
  meshdiagById.set(uid, node);
  const meshRawId = toText(node.id);
  if (meshRawId) meshIdToUnifiedId.set(meshRawId, uid);
  upsertNode(uid, node, {
    source: 'meshdiag', shape: NODE_SHAPES.router,
    color: mergeBorderRouterEvidence(node) === true ? NODE_COLORS.borderRouter : NODE_COLORS.router
  });
}

function registerDiagnosticRow(node, index, prefix, byId, upsertNode) {
  const uid = chooseNodeId(node, prefix, index + 1);
  byId.set(uid, node);
  upsertNode(uid, node, { source: 'networkdiagnostic', shape: NODE_SHAPES.router, color: NODE_COLORS.router });
}

function addOtbrRouteDataEdges(node, fromId, source, {
  ensureNode, nodeMap, edgeMap, edgeData, resolveDiagnosticEndpoint,
}) {
  const routeData = Array.isArray(node.route?.routeData) ? node.route.routeData : [];
  const routeCategories = getOtbrRouteCategories(node);
  if (routeCategories.length === 0) return routeData.length > 0;

  routeData.forEach((route) => {
    const toRloc16 = toText(route.rloc16);
    if (!toRloc16) return;
    const endpointId = resolveDiagnosticEndpoint ? resolveDiagnosticEndpoint(route) : toRloc16;
    if (resolveDiagnosticEndpoint && (!endpointId || endpointId === fromId)) return;
    const toId = ensureNode(
      endpointId,
      { rloc16: toRloc16, id: toRloc16, device_label: toRloc16 },
      { source, shape: NODE_SHAPES.router, color: NODE_COLORS.router }
    );
    const lqIn = toFiniteNumber(route.linkQualityIn) || 0;
    const lqOut = toFiniteNumber(route.linkQualityOut) || 0;
    const lqStyle = lqStyleFromAvgLqi(Math.max(lqIn, lqOut), 3);
    const toNodeEnriched = nodeMap.get(toId);
    addEdge(edgeMap, edgeData, fromId, toId, {
      ...lqStyle,
      ...buildEdgeEndpointTitles(node, toNodeEnriched, fromId, toId),
      linkCategories: routeCategories,
    });
  });
  return routeData.length > 0;
}

function addDiagnosticChildEdges(node, fromId, source, {
  findRouterChildMetrics, upsertNode, nodeMap, edgeMap, edgeData, routerIdsWithChildren,
  resolveDiagnosticEndpoint,
}) {
  (normalizeRelationshipOwner(node).children || []).forEach((rawChild, ci) => {
    const child = normalizeRelationshipRecord(rawChild);
    const childId = resolveDiagnosticEndpoint
      ? resolveDiagnosticEndpoint(child, `${fromId}-child-${ci + 1}`)
      : toText(child.rloc16) || `${fromId}-child-${ci + 1}`;
    if (resolveDiagnosticEndpoint && (!childId || childId === fromId)) return;
    const supplementary = findRouterChildMetrics(node.rloc16, child);
    const metrics = mergeRelationshipMetrics(child, supplementary);
    const linkMargin = metrics.linkMargin;
    const childLq = getRelationshipLinkQuality(child)
      ?? getRelationshipLinkQuality(supplementary);
    const lqStyle = Number.isFinite(childLq)
      ? lqStyleFromAvgLqi(childLq, 3)
      : (Number.isFinite(linkMargin) ? lqStyleFromLinkMargin(linkMargin) : {});
    if (!resolveDiagnosticEndpoint || !nodeMap.has(childId)) upsertNode(childId, {
      device_label: toText(child.deviceLabel) || toText(child.device_label),
      rloc16: toText(child.rloc16),
      extaddr: getCanonicalExtaddr(child),
      id: childId,
    },
      { source, shape: NODE_SHAPES.child, color: NODE_COLORS.child });
    const childNodeEnriched = nodeMap.get(childId);
    addEdge(edgeMap, edgeData, fromId, childId, {
      dashes: false,
      isParentChild: true,
      ...lqStyle,
      linkMargin,
      ...metrics,
      ...buildEdgeEndpointTitles(node, childNodeEnriched, fromId, childId),
      linkCategories: [EDGE_CATEGORY_DEFAULT_CHILDREN]
    });
    routerIdsWithChildren.add(fromId);
  });
}

function addMeshdiagLinkEdges(node, fromId, { meshIdToUnifiedId, nodeMap, upsertNode, edgeMap, edgeData }) {
  [
    ['links3', '3_links', EDGE_CATEGORY_DEFAULT_3],
    ['links2', '2_links', EDGE_CATEGORY_DEFAULT_2],
    ['links1', '1_links', EDGE_CATEGORY_DEFAULT_1],
  ].forEach(([field, legacyField, category]) => {
    const links = Array.isArray(node[field])
      ? node[field]
      : (Array.isArray(node[legacyField]) ? node[legacyField] : []);
    const lqStyle = lqStyleFromField(legacyField);
    links.forEach((link) => {
      const linkMeshId = toText(link.id);
      const toId = meshIdToUnifiedId.get(linkMeshId) || toText(link.rloc16) || linkMeshId;
      if (!toId) return;
      if (!nodeMap.has(toId)) {
        upsertNode(toId, { device_label: toText(link.device_label), rloc16: toText(link.rloc16), id: linkMeshId || toId },
          { source: 'meshdiag', shape: NODE_SHAPES.router, color: NODE_COLORS.eve });
      }
      const toNodeEnriched = nodeMap.get(toId);
      addEdge(edgeMap, edgeData, fromId, toId, {
        ...lqStyle,
        ...buildEdgeEndpointTitles(node, toNodeEnriched, fromId, toId),
        linkCategories: [category]
      });
    });
  });
}

function addRouterNeighborEdges(node, fromId, neighborRow, { ensureNode, nodeMap, edgeMap, edgeData }) {
  const normalizedRow = normalizeRelationshipOwner(neighborRow);
  (normalizedRow?.routerNeighbors || normalizedRow?.router_neighbor_table || []).forEach((neighbor) => {
    const toId = ensureNode(
      toText(neighbor.rloc16) || getCanonicalExtaddr(neighbor),
      {
        rloc16: toText(neighbor.rloc16),
        extaddr: getCanonicalExtaddr(neighbor),
        device_label: toText(neighbor.deviceLabel) || toText(neighbor.device_label),
        id: toText(neighbor.rloc16) || getCanonicalExtaddr(neighbor)
      },
      { source: 'meshdiag', shape: NODE_SHAPES.router, color: NODE_COLORS.eve }
    );
    const toNodeEnriched = nodeMap.get(toId);
    const metrics = projectRelationshipMetrics(neighbor);
    addEdge(edgeMap, edgeData, fromId, toId, {
      width: 1.5,
      linkMargin: metrics.linkMargin,
      ...metrics,
      ...buildEdgeEndpointTitles(node, toNodeEnriched, fromId, toId),
      linkCategories: [EDGE_CATEGORY_ROUTER_NEIGHBOR],
    });
  });
}

function addRestMeshNeighborEdges(node, fromId, restMeshRow, { ensureNode, nodeMap, edgeMap, edgeData }) {
  const normalizedRow = normalizeRelationshipOwner(restMeshRow);
  (normalizedRow?.routerNeighbors || normalizedRow?.router_neighbor_table || []).forEach((neighbor) => {
    const toId = ensureNode(
      toText(neighbor.rloc16) || getCanonicalExtaddr(neighbor),
      {
        rloc16: toText(neighbor.rloc16),
        extaddr: getCanonicalExtaddr(neighbor),
        device_label: toText(neighbor.deviceLabel) || toText(neighbor.device_label),
        id: toText(neighbor.rloc16) || getCanonicalExtaddr(neighbor)
      },
      { source: 'networkdiagnostic', shape: NODE_SHAPES.router, color: NODE_COLORS.eve }
    );
    const toNodeEnriched = nodeMap.get(toId);
    const metrics = projectRelationshipMetrics(neighbor);
    addEdge(edgeMap, edgeData, fromId, toId, {
      ...lqStyleFromLinkMargin(metrics.linkMargin),
      linkMargin: metrics.linkMargin,
      ...metrics,
      ...buildEdgeEndpointTitles(node, toNodeEnriched, fromId, toId),
      linkCategories: [EDGE_CATEGORY_ROUTER_NEIGHBOR],
    });
  });
}

function addRestMeshChildEdges(node, fromId, restMeshRow, {
  ensureNode, nodeMap, edgeMap, edgeData, routerIdsWithChildren,
}) {
  (normalizeRelationshipOwner(restMeshRow)?.children || []).forEach((child, ci) => {
    const childId = ensureNode(
      toText(child.rloc16) || getCanonicalExtaddr(child) || `${fromId}-restmesh-child-${ci + 1}`,
      {
        rloc16: toText(child.rloc16),
        extaddr: getCanonicalExtaddr(child),
        device_label: toText(child.deviceLabel) || toText(child.device_label),
        id: toText(child.rloc16) || getCanonicalExtaddr(child) || `${fromId}-restmesh-child-${ci + 1}`
      },
      { source: 'networkdiagnostic', shape: NODE_SHAPES.child, color: NODE_COLORS.child }
    );
    const metrics = projectRelationshipMetrics(child);
    const linkMargin = metrics.linkMargin;
    const childLq = getRelationshipLinkQuality(child);
    const lqStyle = Number.isFinite(childLq)
      ? lqStyleFromAvgLqi(childLq, 3)
      : (Number.isFinite(linkMargin) ? lqStyleFromLinkMargin(linkMargin) : {});
    const childNodeEnriched = nodeMap.get(childId);
    addEdge(edgeMap, edgeData, fromId, childId, {
      dashes: false,
      isParentChild: true,
      ...lqStyle,
      linkMargin,
      ...metrics,
      ...buildEdgeEndpointTitles(node, childNodeEnriched, fromId, childId),
      linkCategories: [EDGE_CATEGORY_OTBR_CHILD],
    });
    routerIdsWithChildren.add(fromId);
  });
}

function addRestDiagnosticRouteEdges(node, fromId, routeCategories, { ensureNode, nodeMap, edgeMap, edgeData }) {
  (Array.isArray(node.route?.routeData) ? node.route.routeData : []).forEach((route) => {
    if (routeCategories.length === 0) return;
    const toRloc16 = buildMainRouterRloc16(route.routeId);
    if (!toRloc16) return;
    const toId = ensureNode(toRloc16, { rloc16: toRloc16, id: toRloc16, device_label: toRloc16 },
      { source: 'networkdiagnostic', shape: NODE_SHAPES.router, color: NODE_COLORS.router });
    const toNodeEnriched = nodeMap.get(toId);
    addEdge(edgeMap, edgeData, fromId, toId, {
      width: 1.5,
      ...buildEdgeEndpointTitles(node, toNodeEnriched, fromId, toId),
      linkCategories: routeCategories,
    });
  });
}

function addRestDiagnosticChildEdges(node, fromId, {
  findRouterChildMetrics, ensureNode, nodeMap, edgeMap, edgeData, routerIdsWithChildren,
}) {
  const normalizedNode = normalizeRelationshipOwner(node);
  (normalizedNode?.childTable || normalizedNode?.router_child_table || []).forEach((rawChild, ci) => {
    const child = normalizeRelationshipRecord(rawChild);
    const childRloc16 = getCanonicalRloc16(child)
      || buildChildRloc16(node.rloc16, child.childId);
    const childWithRloc16 = { ...child, rloc16: child.rloc16 || childRloc16 };
    const supplementary = findRouterChildMetrics(node.rloc16, childWithRloc16);
    const metrics = mergeRelationshipMetrics(child, supplementary);
    const linkMargin = metrics.linkMargin;
    const childLq = getRelationshipLinkQuality(child)
      ?? getRelationshipLinkQuality(supplementary);
    const lqStyle = Number.isFinite(childLq)
      ? lqStyleFromAvgLqi(childLq, 3)
      : (Number.isFinite(linkMargin) ? lqStyleFromLinkMargin(linkMargin) : {});
    const childId = ensureNode(
      childRloc16 || `${fromId}-rest-child-${ci + 1}`,
      {
        rloc16: childRloc16, id: childRloc16 || `${fromId}-rest-child-${ci + 1}`,
        device_label: childRloc16 || `${fromId} child ${child.childId}`
      },
      { source: 'networkdiagnostic', shape: NODE_SHAPES.child, color: NODE_COLORS.child }
    );
    const childNodeEnriched = nodeMap.get(childId);
    addEdge(edgeMap, edgeData, fromId, childId, {
      dashes: false,
      isParentChild: true,
      ...lqStyle,
      linkMargin,
      ...metrics,
      ...buildEdgeEndpointTitles(node, childNodeEnriched, fromId, childId),
      linkCategories: [EDGE_CATEGORY_OTBR_CHILD]
    });
    routerIdsWithChildren.add(fromId);
  });
}

function enrichSupplementaryDetails(record, { omrToNodeId, extaddrToNodeId, rawByIdForDetails }) {
  if (!isPlainObject(record)) return;
  const omr = getCanonicalOmrIpv6Address(record);
  const ea = getCanonicalExtaddr(record);
  const nodeId = (omr && !isPlaceholderOmrAddress(omr) && omrToNodeId.get(omr))
    || (ea && extaddrToNodeId.get(ea));
  if (!nodeId) return;
  const existing = rawByIdForDetails.get(nodeId) || {};
  // Supplementary records enrich missing fields without replacing primary values.
  rawByIdForDetails.set(nodeId, mergeForDisplay(record, existing));
}

function indexMulticastIdentity(index, key, id) {
  if (!index.has(key)) index.set(key, id);
  else if (index.get(key) !== id) index.set(key, null);
}

function rloc16Number(text) {
  const match = /^(?:0x)?([0-9a-f]{1,4})$/i.exec(toText(text));
  return match ? Number.parseInt(match[1], 16) : null;
}

// Both captures must finish within this window before RLOC16-only FTD
// references may target devices seen only in the nodes snapshot.
export const COMBINED_MULTICAST_CAPTURE_WINDOW_MS = 30 * 60 * 1000;

function capturesAreContemporaneous(fileCaptureTimes) {
  const ftdAt = fileCaptureTimes?.[FILE_NETWORKDIAG_MULTICAST];
  const nodesAt = fileCaptureTimes?.[FILE_NETWORKDIAG_MULTICAST_NODES];
  return Number.isFinite(ftdAt) && Number.isFinite(nodesAt)
    && Math.abs(ftdAt - nodesAt) <= COMBINED_MULTICAST_CAPTURE_WINDOW_MS;
}

function registerCombinedMulticastRows(rows, ftdRows, nodesRows, relaxLocators, byId, upsertNode) {
  const ftdIdentity = new Map();
  const strongIdentity = new Map();
  const ftdLocator = new Map();

  rows.forEach((row, index) => {
    const keys = getDeviceIdentityKeys(row);
    const preferredId = keys[0] || `responder:${index}`;
    const id = byId.has(preferredId) ? `responder:${index}` : preferredId;
    byId.set(id, row);
    upsertNode(id, { ...row, extaddr: getCanonicalExtaddr(row), device_label: row.deviceLabel }, {
      source: 'networkdiagnostic',
      shape: toText(row.role).toLowerCase() === 'child' ? NODE_SHAPES.child : NODE_SHAPES.router,
      color: NODE_COLORS.router,
    });
    for (const key of new Set([...keys, ...(row._merge_identity_keys ?? [])])) {
      if (row._source_files?.includes(FILE_NETWORKDIAG_MULTICAST)) {
        indexMulticastIdentity(ftdIdentity, key, id);
      }
      if (!key.startsWith('rloc16:')) indexMulticastIdentity(strongIdentity, key, id);
    }
  });

  const ftdSources = ftdRows.map((row) => {
    const keys = getDeviceIdentityKeys(row);
    const key = keys.find((candidate) => ftdIdentity.has(candidate));
    const id = ftdIdentity.get(key) ?? null;
    const locator = getCanonicalRloc16(row);
    if (locator) indexMulticastIdentity(ftdLocator, locator, id);
    return [row, id];
  });

  // RLOC16s are only unambiguous within one snapshot.
  const nodesLocator = new Map();
  const nodesChildren = [];
  nodesRows.forEach((row) => {
    const locator = rloc16Number(getCanonicalRloc16(row));
    const extKey = getDeviceIdentityKeys(row).find((key) => key.startsWith('extAddress:'));
    const id = (extKey && strongIdentity.get(extKey)) || null;
    if (locator === null) return;
    indexMulticastIdentity(nodesLocator, locator, id);
    if (id && (locator & 0x3ff) !== 0) nodesChildren.push([locator, id]);
  });

  function resolveDiagnosticEndpoint(record, fallback) {
    const locator = getCanonicalRloc16(record);
    const extKey = getDeviceIdentityKeys(record).find((key) => key.startsWith('extAddress:'));
    if (extKey && strongIdentity.has(extKey)) return strongIdentity.get(extKey);
    if (extKey) return `ftd:${extKey}`;
    // An FTD locator targets a nodes-only observation only for contemporaneous captures.
    if (ftdLocator.has(locator)) return ftdLocator.get(locator);
    const nodesId = relaxLocators ? nodesLocator.get(rloc16Number(locator)) : null;
    if (nodesId) return nodesId;
    return locator ? `ftd:rloc16:${locator}` : fallback;
  }

  const parentForNodesChild = (locator) => nodesLocator.get(locator & 0xfc00) || null;
  const idForExtAddress = (record) => {
    const extKey = getDeviceIdentityKeys(record).find((key) => key.startsWith('extAddress:'));
    return (extKey && strongIdentity.get(extKey)) || null;
  };

  return { ftdSources, resolveDiagnosticEndpoint, nodesChildren, parentForNodesChild, idForExtAddress };
}

function meshdiagIsContemporaneous(fileCaptureTimes) {
  const meshdiagAt = fileCaptureTimes?.[FILE_MESHDIAG];
  return Number.isFinite(meshdiagAt)
    && [FILE_NETWORKDIAG_MULTICAST, FILE_NETWORKDIAG_MULTICAST_NODES].every((filename) => {
      const capturedAt = fileCaptureTimes?.[filename];
      return Number.isFinite(capturedAt)
        && Math.abs(meshdiagAt - capturedAt) <= COMBINED_MULTICAST_CAPTURE_WINDOW_MS;
    });
}

const MESHDIAG_OVERLAY_FIELDS = [
  'links1', 'links2', 'links3', 'totalLink1', 'totalLink2', 'totalLink3', 'totalLinks',
  'isBorderRouter', 'isLeader', 'leaderEvidence',
];

// Meshdiag router flags take precedence over multicast-derived ones; it never adds nodes or links.
function applyMeshdiagRouterOverlay(meshdiagRows, combinedMulticast, { nodeMap, upsertNode }) {
  const overlays = new Map();
  meshdiagRows.forEach((row) => {
    if (!isPlainObject(row)) return;
    const id = combinedMulticast.idForExtAddress(row);
    const existing = id ? nodeMap.get(id) : null;
    const rloc16 = rloc16Number(getCanonicalRloc16(row));
    if (!existing || rloc16 === null || rloc16 !== rloc16Number(existing.rloc16)) return;

    const overlay = Object.fromEntries(MESHDIAG_OVERLAY_FIELDS
      .filter((field) => row[field] !== undefined)
      .map((field) => [field, row[field]]));
    const { isBorderRouter: _br, ...metrics } = overlay;
    upsertNode(id, metrics, { source: 'meshdiag', shape: existing.shape, color: existing.color });
    const node = { ...nodeMap.get(id) };

    if (typeof row.isBorderRouter === 'boolean') {
      if (typeof node.isBorderRouter === 'boolean' && node.isBorderRouter !== row.isBorderRouter) {
        node._merge_conflicts = [...(node._merge_conflicts ?? []),
          { path: 'isBorderRouter', current: row.isBorderRouter, incoming: node.isBorderRouter }];
      }
      node.isBorderRouter = row.isBorderRouter;
      if (row.isBorderRouter) {
        node.role = 'border router';
        node.type = 'border router';
      } else {
        if (node.role === 'border router') node.role = 'router';
        if (node.type === 'border router') node.type = 'router';
      }
      overlay.role = node.role;
      overlay.type = node.type;
      node.color = row.isBorderRouter ? NODE_COLORS.borderRouter
        : node.shape === NODE_SHAPES.child ? NODE_COLORS.child : NODE_COLORS.router;
    }
    if (typeof row.isLeader === 'boolean') node.isLeader = row.isLeader;
    if (row.leaderEvidence !== undefined) node.leaderEvidence = row.leaderEvidence;
    node._source_files = [...new Set([...(node._source_files ?? []), FILE_MESHDIAG])];
    nodeMap.set(id, node);
    overlays.set(id, overlay);
  });
  return overlays;
}

// A child's RLOC16 encodes its parent router, so link unparented nodes-snapshot children.
function addRloc16ParentEdges(combinedMulticast, { nodeMap, edgeMap, edgeData, routerIdsWithChildren }) {
  const parented = new Set();
  edgeData.forEach((edge) => {
    // Merged edges keep their first direction, so mark both endpoints.
    if (edge.isParentChild === true && !edge.baseHidden) {
      parented.add(edge.from);
      parented.add(edge.to);
    }
  });
  combinedMulticast.nodesChildren.forEach(([locator, childId]) => {
    if (parented.has(childId)) return;
    const parentId = combinedMulticast.parentForNodesChild(locator);
    if (!parentId || parentId === childId || !nodeMap.has(parentId)) return;
    addEdge(edgeMap, edgeData, parentId, childId, {
      dashes: false,
      isParentChild: true,
      parentInferredFromRloc16: true,
      ...buildEdgeEndpointTitles(nodeMap.get(parentId), nodeMap.get(childId), parentId, childId),
      linkCategories: [EDGE_CATEGORY_DEFAULT_CHILDREN],
    });
    routerIdsWithChildren.add(parentId);
    parented.add(childId);
  });
}

export function adaptMeshdiagNetworkdiag(fileMap, mergedRows = [], entry, context = {}) {
  const combined = entry?.value === COMBINED_MULTICAST_DATASET;
  const meshdiag = asArray(fileMap.get(FILE_MESHDIAG));
  const networkDiag = asArray(
    fileMap.get(FILE_NETWORKDIAG_FETCH_ALL) ?? fileMap.get(FILE_NETWORKDIAG_MULTICAST)
      ?? (combined ? undefined : fileMap.get(FILE_NETWORKDIAG_MULTICAST_NODES))
  );
  const routerNeighborTables = asArray(fileMap.get(FILE_ROUTER_NEIGHBORTABLES));
  const routerChildTables = asArray(fileMap.get(FILE_ROUTER_CHILDTABLES));
  const restApiMeshDiagnostics = asArray(fileMap.get(FILE_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL));
  const restApiRaw = fileMap.get(FILE_RESTAPI_DIAGNOSTICS);
  const restApiDiagnostics = (restApiRaw && Array.isArray(restApiRaw.data))
    ? restApiRaw.data
      .map((item) => ({ id: item.id, type: item.type, ...(item.attributes || {}) }))
      .filter((item) => item && typeof item === 'object')
    : [];

  const nodeMap = new Map();
  const meshdiagById = new Map();
  const networkDiagById = new Map();
  const restApiById = new Map();
  const meshIdToUnifiedId = new Map();
  const edgeMap = new Map();
  const edgeData = [];
  const routerIdsWithChildren = new Set();
  const routerNeighborByRloc16 = new Map();
  const routerChildByRloc16 = new Map();
  const routerChildObservationsByRloc16 = new Map();
  const restMeshByRloc16 = new Map();

  function upsertNode(nodeId, rawNode, style) {
    const existing = nodeMap.get(nodeId);
    const borderRouterResolution = resolveBorderRouterEvidence(rawNode, existing);
    const isBorderRouter = borderRouterResolution.value;
    const rawIpv6 = Array.isArray(rawNode.ipv6_addrs) ? rawNode.ipv6_addrs : [];
    const existingIpv6 = existing && Array.isArray(existing.ipv6_addrs) ? existing.ipv6_addrs : [];
    const mergedIpv6 = rawIpv6.length > 0 ? rawIpv6 : existingIpv6;
    const rawChildren = Array.isArray(rawNode.children) ? rawNode.children : [];
    const getRawMetric = (path) => toFiniteNumber(getColumnValue(rawNode, path));
    const rawPacketErrorDiscardPct = getRawMetric('macCounters.ifInDiscardsPercentage');
    const rawInerrorsPct = getRawMetric('macCounters.ifInErrorsPercentage');
    const rawOuterrorsPct = getRawMetric('macCounters.ifOutErrorsPercentage');
    const rawModeDevice = rawNode.mode && toText(rawNode.mode.device)
      ? toText(rawNode.mode.device)
      : (rawNode.mode?.deviceTypeFTD === true ? 'FTD' : (rawNode.mode?.deviceTypeFTD === false ? 'MTD' : ''));
    const rawPartitionIdChanges = getRawMetric('mleCounters.partIdChangesCount');
    const rawParentChanges = getRawMetric('mleCounters.newParentCount');
    // Phase 1a: new fields
    const mergedTotalLink3 = Number.isFinite(rawNode.totalLink3) ? rawNode.totalLink3
      : (Number.isFinite(rawNode.total_link_3) ? rawNode.total_link_3
        : (Array.isArray(rawNode.links3) ? rawNode.links3.length
          : (Number.isFinite(rawNode.links3) ? rawNode.links3
            : (existing && Number.isFinite(existing.totalLink3 ?? existing.total_link_3)
              ? (existing.totalLink3 ?? existing.total_link_3)
              : undefined))));
    const mergedTotalLink2 = Number.isFinite(rawNode.totalLink2) ? rawNode.totalLink2
      : (Number.isFinite(rawNode.total_link_2) ? rawNode.total_link_2
        : (Array.isArray(rawNode.links2) ? rawNode.links2.length
          : (Number.isFinite(rawNode.links2) ? rawNode.links2
            : (existing && Number.isFinite(existing.totalLink2 ?? existing.total_link_2)
              ? (existing.totalLink2 ?? existing.total_link_2)
              : undefined))));
    const mergedTotalLink1 = Number.isFinite(rawNode.totalLink1) ? rawNode.totalLink1
      : (Number.isFinite(rawNode.total_link_1) ? rawNode.total_link_1
        : (Array.isArray(rawNode.links1) ? rawNode.links1.length
          : (Number.isFinite(rawNode.links1) ? rawNode.links1
            : (existing && Number.isFinite(existing.totalLink1 ?? existing.total_link_1)
              ? (existing.totalLink1 ?? existing.total_link_1)
              : undefined))));
    const mergedTotalLinks = Number.isFinite(rawNode.totalLinks) ? rawNode.totalLinks
      : (Number.isFinite(rawNode.total_links) ? rawNode.total_links
        : (Number.isFinite(mergedTotalLink3) && Number.isFinite(mergedTotalLink2) && Number.isFinite(mergedTotalLink1)
          ? (mergedTotalLink3 + mergedTotalLink2 + mergedTotalLink1)
          : (existing ? (existing.totalLinks ?? existing.total_links ?? 0) : 0)));
    const lq3Ratio = (Number.isFinite(mergedTotalLink3) && mergedTotalLinks > 0)
      ? mergedTotalLink3 / mergedTotalLinks : undefined;
    const lq1Ratio = (Number.isFinite(mergedTotalLink1) && mergedTotalLinks > 0)
      ? mergedTotalLink1 / mergedTotalLinks : undefined;
    let hasChildLqMedium = false;
    let hasChildLqPoor = false;
    rawChildren.forEach((child) => {
      const lqRaw = child.lq !== undefined ? child.lq : child.linkQuality;
      const lqNum = Number.parseInt(lqRaw, 10);
      if (Number.isFinite(lqNum)) {
        if (lqNum <= 2) hasChildLqMedium = true;
        if (lqNum === 1) hasChildLqPoor = true;
      }
    });
    const rawTotalErrorsRatio = getRawMetric('macCounters.ifTotalErrorsTotalPktsRatio');
    const rawTotalDiscardsRatio = getRawMetric('macCounters.ifTotalDiscardsTotalPktsRatio');
    const rawBetterPartition = getRawMetric('mleCounters.betterPartIdAttachAttemptsCount');
    const rawTotalParentPartition = getRawMetric('mleCounters.totalParentPartitionChangesCount');
    const rawRouterPct = getRawMetric('timeStatistics.routerPct');
    const rawDetachedDisabledPct = getRawMetric('timeStatistics.detachedDisabledPct');
    const merged = {
      id: nodeId,
      deviceLabel: toText(rawNode.device_label) || (existing ? existing.deviceLabel || existing.device_label : ''),
      rloc16: toText(rawNode.rloc16) || (existing ? existing.rloc16 : ''),
      sourceId: toText(rawNode.id) || (existing ? existing.sourceId || existing.source_id : ''),
      extAddress: toText(rawNode.extaddr) || (existing ? existing.extAddress || existing.extaddr : ''),
      eui: toText(rawNode.eui) || (existing ? existing.eui : ''),
      type: toText(rawNode.type) || (existing ? existing.type : ''),
      role: toText(rawNode.role).trim().toLowerCase() || (existing ? existing.role : ''),
      threadVersionDecimal: Number.isSafeInteger(rawNode.threadVersionDecimal)
        ? rawNode.threadVersionDecimal : (existing ? existing.threadVersionDecimal : undefined),
      threadVersion: toText(rawNode.threadVersion) || (existing ? existing.threadVersion : ''),
      threadStackVersion: toText(rawNode.threadStackVersion) || (existing ? existing.threadStackVersion : ''),
      ipv6Addresses: mergedIpv6,
      totalChildren: Number.isFinite(rawNode.total_children)
        ? rawNode.total_children : (rawChildren.length || (existing ? existing.totalChildren || existing.total_children : 0)),
      totalLinks: mergedTotalLinks,
      totalLink3: mergedTotalLink3,
      totalLink2: mergedTotalLink2,
      totalLink1: mergedTotalLink1,
      lq3Ratio: lq3Ratio,
      lq1Ratio: lq1Ratio,
      hasChildLqMedium: hasChildLqMedium || (existing ? (existing.hasChildLqMedium || existing.has_child_lq_medium) === true : false),
      hasChildLqPoor: hasChildLqPoor || (existing ? (existing.hasChildLqPoor || existing.has_child_lq_poor) === true : false),
      ifInDiscardsPct: Number.isFinite(rawPacketErrorDiscardPct) ? rawPacketErrorDiscardPct
        : (existing && Number.isFinite(existing.ifInDiscardsPct || existing.ifindiscards_pct) ? (existing.ifInDiscardsPct || existing.ifindiscards_pct) : undefined),
      ifInErrorsPct: Number.isFinite(rawInerrorsPct) ? rawInerrorsPct
        : (existing && Number.isFinite(existing.ifInErrorsPct || existing.ifinerrors_pct) ? (existing.ifInErrorsPct || existing.ifinerrors_pct) : undefined),
      ifOutErrorsPct: Number.isFinite(rawOuterrorsPct) ? rawOuterrorsPct
        : (existing && Number.isFinite(existing.ifOutErrorsPct || existing.ifouterrors_pct) ? (existing.ifOutErrorsPct || existing.ifouterrors_pct) : undefined),
      ifTotalErrorsTotalPktsRatio: rawTotalErrorsRatio !== undefined ? rawTotalErrorsRatio
        : (existing && Number.isFinite(existing.ifTotalErrorsTotalPktsRatio || existing.iftotalerrors_totalpkts_ratio) ? (existing.ifTotalErrorsTotalPktsRatio || existing.iftotalerrors_totalpkts_ratio) : undefined),
      ifTotalDiscardsTotalPktsRatio: rawTotalDiscardsRatio !== undefined ? rawTotalDiscardsRatio
        : (existing && Number.isFinite(existing.ifTotalDiscardsTotalPktsRatio || existing.iftotaldiscards_totalpkts_ratio) ? (existing.ifTotalDiscardsTotalPktsRatio || existing.iftotaldiscards_totalpkts_ratio) : undefined),
      modeDevice: rawModeDevice || (existing ? existing.modeDevice || existing.mode_device : ''),
      partitionIdChanges: Number.isFinite(rawPartitionIdChanges) ? rawPartitionIdChanges
        : (existing && Number.isFinite(existing.partitionIdChanges || existing.partitionidchanges) ? (existing.partitionIdChanges || existing.partitionidchanges) : undefined),
      parentChanges: Number.isFinite(rawParentChanges) ? rawParentChanges
        : (existing && Number.isFinite(existing.parentChanges || existing.parentchanges) ? (existing.parentChanges || existing.parentchanges) : undefined),
      betterPartitionAttachAttempts: rawBetterPartition !== undefined ? rawBetterPartition
        : (existing && Number.isFinite(existing.betterPartitionAttachAttempts || existing.betterpartitionattachattempts) ? (existing.betterPartitionAttachAttempts || existing.betterpartitionattachattempts) : undefined),
      totalParentPartitionChanges: rawTotalParentPartition !== undefined ? rawTotalParentPartition
        : (existing && Number.isFinite(existing.totalParentPartitionChanges || existing.totalparentpartitionchanges) ? (existing.totalParentPartitionChanges || existing.totalparentpartitionchanges) : undefined),
      routerPct: rawRouterPct !== undefined ? rawRouterPct
        : (existing && Number.isFinite(existing.routerPct || existing.router_pct) ? (existing.routerPct || existing.router_pct) : undefined),
      detachedDisabledPct: rawDetachedDisabledPct !== undefined ? rawDetachedDisabledPct
        : (existing && Number.isFinite(existing.detachedDisabledPct || existing.detached_disabled_pct) ? (existing.detachedDisabledPct || existing.detached_disabled_pct) : undefined),
      ...borderRouterEvidenceFields(borderRouterResolution),
      isLeader: rawNode.isLeader === true || (existing ? existing.isLeader === true : false),
      isPrimaryBBR: rawNode.isPrimaryBBR === true || (existing ? existing.isPrimaryBBR === true : false),
      fromMeshdiag: (style.source === 'meshdiag') || (existing ? (existing.fromMeshdiag || existing.from_meshdiag) === true : false),
      fromNetworkdiagnostic: (style.source === 'networkdiagnostic') || (existing ? (existing.fromNetworkdiagnostic || existing.from_networkdiagnostic) === true : false),
      shape: (existing && existing.shape === NODE_SHAPES.child) ? NODE_SHAPES.child : (style.shape || (existing ? existing.shape : NODE_SHAPES.router)),
      color: style.color || (existing ? existing.color : NODE_COLORS.router)
    };
    merged.isFtdRouter = merged.modeDevice === 'FTD' && merged.rloc16.toLowerCase().endsWith('00');
    // Apply role-based color overrides
    if (merged.isBorderRouter === true) {
      merged.color = NODE_COLORS.borderRouter;
    } else if (merged.shape === NODE_SHAPES.child) {
      // Child nodes (ellipse shape) should always use child color, not router default
      merged.color = NODE_COLORS.child;
    }
    nodeMap.set(nodeId, merged);
  }

  function ensureNode(nodeId, rawNode, style) {
    if (!nodeId) return '';
    if (!nodeMap.has(nodeId)) upsertNode(nodeId, rawNode, style);
    return nodeId;
  }

  meshdiag.forEach((node, index) => {
    registerMeshdiagRow(node, index, { meshdiagById, meshIdToUnifiedId, upsertNode });
  });

  const combinedMulticast = combined
    ? registerCombinedMulticastRows(
      mergedRows,
      networkDiag,
      asArray(fileMap.get(FILE_NETWORKDIAG_MULTICAST_NODES)),
      capturesAreContemporaneous(context.fileCaptureTimes),
      networkDiagById,
      upsertNode,
    )
    : null;
  if (!combinedMulticast) {
    networkDiag.forEach((node, index) => {
      registerDiagnosticRow(node, index, 'netdiag-node', networkDiagById, upsertNode);
    });
  }

  restApiDiagnostics.forEach((node, index) => {
    registerDiagnosticRow(node, index, 'restapi-node', restApiById, upsertNode);
  });

  routerNeighborTables.forEach((row) => {
    const rloc16 = getCanonicalRloc16(row);
    if (rloc16) routerNeighborByRloc16.set(rloc16, row);
  });

  routerChildTables.forEach((row) => {
    const parentRloc16 = getCanonicalRloc16({ rloc16: row.parent_rloc16 })
      || getCanonicalRloc16(row);
    if (!parentRloc16) return;
    routerChildByRloc16.set(parentRloc16, row);
    const normalized = normalizeRelationshipOwner(row);
    const observations = routerChildObservationsByRloc16.get(parentRloc16) || [];
    observations.push(...(
      Array.isArray(normalized.childTable)
        ? normalized.childTable
        : (Array.isArray(normalized.router_child_table) ? normalized.router_child_table : [])
    ));
    routerChildObservationsByRloc16.set(parentRloc16, observations);
  });

  restApiMeshDiagnostics.forEach((row) => {
    const rloc16 = getCanonicalRloc16(row);
    if (rloc16) restMeshByRloc16.set(rloc16, row);
  });

  function findRouterChildMetrics(parentRloc16, child) {
    const parentKey = getCanonicalRloc16({ rloc16: parentRloc16 });
    const childKey = getCanonicalRloc16(child);
    if (!parentKey || !childKey) return undefined;
    const childExtaddr = getCanonicalExtaddr(child);
    const matches = (routerChildObservationsByRloc16.get(parentKey) || []).filter((entry) => {
      if (getCanonicalRloc16(entry) !== childKey) return false;
      const entryExtaddr = getCanonicalExtaddr(entry);
      return !(childExtaddr && entryExtaddr && childExtaddr !== entryExtaddr);
    });
    const observedExtaddresses = new Set(matches
      .map((entry) => getCanonicalExtaddr(entry))
      .filter(Boolean));
    if (!childExtaddr && observedExtaddresses.size > 1) return undefined;
    return matches.reduce(
      (metrics, entry) => mergeRelationshipMetrics(metrics, entry),
      {},
    );
  }

  const relationshipContext = {
    ensureNode, upsertNode, nodeMap, edgeMap, edgeData, routerIdsWithChildren,
    findRouterChildMetrics, meshIdToUnifiedId,
    resolveDiagnosticEndpoint: combinedMulticast?.resolveDiagnosticEndpoint,
  };

  for (const node of meshdiag) {
    const fromId = chooseNodeId(node, 'meshdiag-parent', 0);
    addDiagnosticChildEdges(node, fromId, 'meshdiag', relationshipContext);

    const hasRouteData = addOtbrRouteDataEdges(node, fromId, 'meshdiag', relationshipContext);
    if (!hasRouteData) addMeshdiagLinkEdges(node, fromId, relationshipContext);

    const neighborRow = routerNeighborByRloc16.get(getCanonicalRloc16(node));
    addRouterNeighborEdges(node, fromId, neighborRow, relationshipContext);

    const restMeshRow = restMeshByRloc16.get(getCanonicalRloc16(node));
    addRestMeshNeighborEdges(node, fromId, restMeshRow, relationshipContext);

    addRestMeshChildEdges(node, fromId, restMeshRow, relationshipContext);
  }

  const diagnosticSources = combinedMulticast?.ftdSources
    ?? networkDiag.map((node) => [node, chooseNodeId(node, 'netdiag-parent', 0)]);
  for (const [node, fromId] of diagnosticSources) {
    if (!fromId) continue;
    addDiagnosticChildEdges(node, fromId, 'networkdiagnostic', relationshipContext);
    addOtbrRouteDataEdges(node, fromId, 'networkdiagnostic', relationshipContext);
  }
  if (combinedMulticast) addRloc16ParentEdges(combinedMulticast, relationshipContext);

  restApiDiagnostics.forEach((node) => {
    const fromId = chooseNodeId(node, 'restapi-parent', 0);
    const routeCategories = getOtbrRouteCategories(node);
    addRestDiagnosticRouteEdges(node, fromId, routeCategories, relationshipContext);
    addRestDiagnosticChildEdges(node, fromId, relationshipContext);
  });

  if (!combined) applyMergedRowLabels(nodeMap, mergedRows);
  // Runs after every edge pass so no later upsert can re-resolve the meshdiag flags.
  const meshdiagOverlays = combinedMulticast && meshdiagIsContemporaneous(context.fileCaptureTimes)
    ? applyMeshdiagRouterOverlay(asArray(context.auxiliaryFiles?.[FILE_MESHDIAG]), combinedMulticast,
      { nodeMap, upsertNode })
    : new Map();
  const nodeData = buildVisNodeData(nodeMap, routerIdsWithChildren, routerNeighborByRloc16, buildLabel, routerChildByRloc16);

  const rawByIdForDetails = new Map();
  nodeMap.forEach((_, id) => {
    const m = meshdiagById.get(id) || {};
    const n = networkDiagById.get(id) || {};
    const r = restApiById.get(id) || {};
    const detail = mergeForDisplay(mergeForDisplay(m, n), r);
    rawByIdForDetails.set(id, meshdiagOverlays.has(id) ? { ...detail, ...meshdiagOverlays.get(id) } : detail);
  });

  // Merge supplementary files (non-primary fileMap entries, e.g. mdns) into rawByIdForDetails.
  // MTD/FTD mdns records match by omr_ipv6_addr; BR mdns records match by extaddr.
  const omrToNodeId = new Map();
  const extaddrToNodeId = new Map();
  rawByIdForDetails.forEach((raw, id) => {
    const omr = getCanonicalOmrIpv6Address(raw);
    if (omr && !isPlaceholderOmrAddress(omr)) omrToNodeId.set(omr, id);
    const ea = getCanonicalExtaddr(raw);
    if (ea) extaddrToNodeId.set(ea, id);
  });
  nodeMap.forEach((node, id) => {
    const omr = getCanonicalOmrIpv6Address(node);
    if (omr && !isPlaceholderOmrAddress(omr) && !omrToNodeId.has(omr)) omrToNodeId.set(omr, id);
    const ea = getCanonicalExtaddr(node);
    if (ea && !extaddrToNodeId.has(ea)) extaddrToNodeId.set(ea, id);
  });
  for (const [supplementaryFileName, extraFile] of fileMap) {
    if (MESHDIAG_PRIMARY_FILES.has(supplementaryFileName)) continue;
    if (!Array.isArray(extraFile)) continue;
    extraFile.forEach((record) => {
      enrichSupplementaryDetails(record, { omrToNodeId, extaddrToNodeId, rawByIdForDetails });
    });
  }

  const sourceNames = [];
  if (meshdiag.length > 0 || meshdiagOverlays.size > 0) sourceNames.push('meshdiag');
  if (networkDiagById.size > 0) sourceNames.push('networkdiagnostic');
  if (routerNeighborTables.length > 0) sourceNames.push('routerneighbortables');
  if (routerChildTables.length > 0) sourceNames.push('routerchildtables');
  if (restApiDiagnostics.length > 0) sourceNames.push('restapi');
  if (restApiMeshDiagnostics.length > 0) sourceNames.push('restapi_mesh_diagnostics');

  groupIsolatedUnknownNodes(nodeData, edgeData, edgeMap);

  return emitThroughAdaptorModel({ nodeData, edgeData, nodeMap, rawByIdForDetails, routerNeighborByRloc16, routerChildByRloc16, sourceNames });
}

// ── Adaptor 4: Router table (Nodes from ID/rloc16, edges from Next Hop) ───────

export function adaptRouterTable(fileMap) {
  const rows = asArray(fileMap.values().next().value);
  const nodeMap = new Map();
  const rawByIdForDetails = new Map();
  const edgeMap = new Map();
  const edgeData = [];
  const routerIdsWithChildren = new Set();
  const routerNeighborByRloc16 = new Map();

  // Index rows by rloc16 for next-hop lookup
  const byRloc16 = new Map();
  rows.forEach((row) => {
    const rloc16 = getCanonicalRloc16(row);
    if (rloc16) byRloc16.set(rloc16, row);
  });

  rows.forEach((row) => {
    const nodeId = toText(row.rloc16) || getCanonicalExtaddr(row);
    if (!nodeId) return;
    const borderRouterResolution = resolveBorderRouterEvidence(row);
    const isBorderRouter = borderRouterResolution.value;
    nodeMap.set(nodeId, {
      id: nodeId,
      device_label: toText(row.device_label),
      rloc16: toText(row.rloc16),
      extaddr: getCanonicalExtaddr(row),
      type: 'router',
      mode_device: 'FTD',
      ...borderRouterEvidenceFields(borderRouterResolution),
      shape: NODE_SHAPES.router,
      color: isBorderRouter === true ? NODE_COLORS.borderRouter : NODE_COLORS.router
    });
    rawByIdForDetails.set(nodeId, row);
  });

  // Build edges: row.rloc16 → rloc16 of Next Hop router ID
  rows.forEach((row) => {
    const fromId = toText(row.rloc16);
    if (!fromId) return;

    // "Next Hop" is a router ID integer → convert to rloc16
    const nextHopId = toFiniteNumber(row['nextHop']);
    if (Number.isFinite(nextHopId)) {
      const toRloc16 = buildMainRouterRloc16(nextHopId);
      const toRow = byRloc16.get(toRloc16.toLowerCase());
      if (toRow && toRloc16 && toRloc16 !== fromId) {
        const lqOut = toFiniteNumber(row['linkQualityOut']);
        const edgeWidth = Number.isFinite(lqOut) ? (lqOut >= 3 ? 4 : lqOut >= 2 ? 2 : 1) : 1.5;
        addEdge(edgeMap, edgeData, fromId, toRloc16, {
          width: edgeWidth,
          linkCategories: [EDGE_CATEGORY_DEFAULT_1]
        });
      }
    }
  });

  const nodeData = buildVisNodeData(nodeMap, routerIdsWithChildren, routerNeighborByRloc16, buildLabel);

  groupIsolatedUnknownNodes(nodeData, edgeData, edgeMap);

  return emitThroughAdaptorModel({ nodeData, edgeData, nodeMap, rawByIdForDetails, routerNeighborByRloc16, sourceNames: ['router-table'] });
}

// ── Adaptor 5: Raw array generic fallback ─────────────────────────────────────
