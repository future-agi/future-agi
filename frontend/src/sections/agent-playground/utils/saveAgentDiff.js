import { diffLines } from "diff";
import { jsonDiff } from "src/sections/common/Values/jsonDiff";
import { buildVersionPayload } from "./versionPayloadUtils";

export const CHANGE_STATUS = {
  CREATED: "created",
  UPDATED: "updated",
  DELETED: "deleted",
  REROUTED: "rerouted",
  UNCHANGED: "unchanged",
};

export const CHANGE_STATUS_LABEL = {
  [CHANGE_STATUS.CREATED]: "Created",
  [CHANGE_STATUS.UPDATED]: "Updated",
  [CHANGE_STATUS.DELETED]: "Deleted",
  [CHANGE_STATUS.REROUTED]: "Rerouting",
  [CHANGE_STATUS.UNCHANGED]: "No changes",
};

function sortKeys(value) {
  if (Array.isArray(value)) return value.map(sortKeys);
  if (value && typeof value === "object") {
    return Object.keys(value)
      .sort()
      .reduce((acc, key) => {
        if (value[key] === undefined) return acc;
        acc[key] = sortKeys(value[key]);
        return acc;
      }, {});
  }
  return value;
}

function stableStringify(value) {
  return `${JSON.stringify(sortKeys(value), null, 2)}\n`;
}

function splitDiffLines(text) {
  if (!text) return [];
  const lines = text.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  return lines;
}

function nodeName(node) {
  return node?.name || node?.id || "Untitled node";
}

function sourceId(connection) {
  return connection?.source_node_id || connection?.sourceNodeId;
}

function targetId(connection) {
  return connection?.target_node_id || connection?.targetNodeId;
}

function nodeConfig(node) {
  const config = node?.config;
  if (!config || typeof config !== "object" || Array.isArray(config)) {
    return null;
  }
  return Object.keys(config).length > 0 ? config : null;
}

/**
 * Default: no node type derives its ports from `config`, so ports are compared.
 * Pass a predicate when the server starts deriving ports for some node types.
 */
const noDerivedPorts = () => false;

function normalizeMessageContent(content) {
  if (typeof content === "string") {
    return [{ type: "text", text: content }];
  }
  if (Array.isArray(content)) {
    return content.map((part) => {
      if (typeof part === "string") {
        return { type: "text", text: part };
      }
      return {
        type: part?.type || "text",
        text: part?.text || "",
      };
    });
  }
  if (content == null) return [{ type: "text", text: "" }];
  return [{ type: "text", text: String(content) }];
}

/**
 * Drop GET-serializer-only fields and flatten message content so a NodeRead
 * prompt_template can be compared with buildVersionPayload output.
 */
export function canonicalPromptTemplate(prompt) {
  if (!prompt) return null;
  return {
    model: prompt.model || null,
    // The editor adds an empty system message; an empty message changes nothing.
    messages: (prompt.messages || [])
      .map((message) => ({
        role: message.role,
        content: normalizeMessageContent(message.content),
      }))
      .filter((message) => message.content.some((part) => part.text.trim())),
    response_format: prompt.response_format || prompt.responseFormat || "text",
    temperature: prompt.temperature ?? null,
    max_tokens: prompt.max_tokens ?? null,
    top_p: prompt.top_p ?? null,
    frequency_penalty: prompt.frequency_penalty ?? null,
    presence_penalty: prompt.presence_penalty ?? null,
    tools: prompt.tools || [],
    // Unset means the default, "auto".
    tool_choice: prompt.tool_choice || prompt.toolChoice || "auto",
  };
}

function canonicalPorts(ports = []) {
  return ports
    .map((port) => ({
      key: port.key,
      display_name: port.display_name || port.displayName,
      direction: port.direction,
      data_schema: port.data_schema || port.dataSchema || {},
    }))
    .sort((a, b) =>
      `${a.direction}:${a.key}:${a.display_name}`.localeCompare(
        `${b.direction}:${b.key}:${b.display_name}`,
      ),
    );
}

/**
 * Strip identity/layout so a remapped draft can be compared with the last save.
 */
export function canonicalNodeBody(
  node = {},
  { derivesPorts = noDerivedPorts } = {},
) {
  const body = {
    name: nodeName(node),
    type: node.type || null,
  };
  const templateId = node.node_template_id ?? node.nodeTemplateId;
  if (templateId != null) body.node_template_id = templateId;
  const prompt = node.prompt_template || node.promptTemplate;
  if (prompt) body.prompt_template = canonicalPromptTemplate(prompt);
  const config = nodeConfig(node);
  if (config && !prompt) body.config = config;
  if (
    Array.isArray(node.ports) &&
    node.ports.length > 0 &&
    !derivesPorts(node)
  ) {
    body.ports = canonicalPorts(node.ports);
  }
  const refVersion = node.ref_graph_version_id ?? node.refGraphVersionId;
  if (refVersion) body.ref_graph_version_id = refVersion;
  const mappings = node.input_mappings || node.inputMappings;
  if (Array.isArray(mappings) && mappings.length > 0) {
    body.input_mappings = mappings;
  }
  return body;
}

const templateNameOf = (node) =>
  node.node_template_name ?? node.nodeTemplateName ?? null;

export function toGraphSnapshot(source = {}) {
  return {
    nodes: source.nodes || [],
    connections:
      source.node_connections ||
      source.nodeConnections ||
      source.connections ||
      [],
  };
}

/**
 * Put GET version-detail, store canvas, and payload snapshots on the same
 * buildVersionPayload shape before comparing.
 */
export function toComparableSnapshot(source = {}) {
  const nodes = source.nodes || [];
  const edges = source.edges || [];
  const connections =
    source.connections ||
    source.node_connections ||
    source.nodeConnections ||
    [];
  if (!nodes.length && !edges.length && !connections.length) {
    return { nodes: [], connections: [] };
  }
  if (nodes.some((node) => node?.data != null) || edges.length > 0) {
    return toGraphSnapshot(buildVersionPayload(nodes, edges));
  }
  // API version detail: compare as served, so `config` is kept.
  return { nodes, connections };
}

function idToNameMap(nodes = []) {
  return new Map(nodes.map((node) => [node.id, nodeName(node)]));
}

function namedConnections(snapshot) {
  const names = idToNameMap(snapshot.nodes);
  return (snapshot.connections || []).map((connection) => {
    const fromId = sourceId(connection);
    const toId = targetId(connection);
    return {
      from: names.get(fromId) || fromId,
      to: names.get(toId) || toId,
    };
  });
}

const connectionKey = (connection) => `${connection.from}\0${connection.to}`;

function incidentConnectionSet(snapshot, name) {
  return new Set(
    namedConnections(snapshot)
      .filter(
        (connection) => connection.from === name || connection.to === name,
      )
      .map(connectionKey),
  );
}

function setsEqual(left, right) {
  if (left.size !== right.size) return false;
  for (const value of left) {
    if (!right.has(value)) return false;
  }
  return true;
}

/**
 * Pair previous/current nodes by name. Draft creation remaps UUIDs, so id is not stable.
 * Duplicate names are paired in order of appearance.
 */
export function pairNodesByName(previousNodes = [], currentNodes = []) {
  const previousByName = new Map();
  previousNodes.forEach((node) => {
    const name = nodeName(node);
    if (!previousByName.has(name)) previousByName.set(name, []);
    previousByName.get(name).push(node);
  });

  const used = new Map();
  const pairs = [];
  const created = [];

  currentNodes.forEach((current) => {
    const name = nodeName(current);
    const index = used.get(name) || 0;
    const previousList = previousByName.get(name) || [];
    const previous = previousList[index];
    used.set(name, index + 1);
    if (previous) {
      pairs.push({ previous, current });
    } else {
      created.push(current);
    }
  });

  const deleted = [];
  previousByName.forEach((list, name) => {
    const start = used.get(name) || 0;
    for (let i = start; i < list.length; i += 1) {
      deleted.push(list[i]);
    }
  });

  return { pairs, created, deleted };
}

const MAX_LISTED_PATHS = 3;

/** "Config changed: branches, timeout_ms" from a jsonDiff of two configs. */
export function describeConfigChange(previousConfig, currentConfig) {
  const { changes } = jsonDiff(previousConfig || {}, currentConfig || {}, {
    arrayMatch: "key",
  });
  if (changes.length === 0) return null;
  const paths = [...new Set(changes.map((change) => change.path))];
  const listed = paths.slice(0, MAX_LISTED_PATHS).join(", ");
  const more = paths.length - MAX_LISTED_PATHS;
  return `Config changed: ${listed}${more > 0 ? ` and ${more} more` : ""}`;
}

const jsonOf = (value) => JSON.stringify(sortKeys(value ?? null));

/** Every kind of change between two bodies of one node, most relevant first. */
function listUpdatedChanges(previousBody, currentBody) {
  const changes = [];
  const prevPrompt = previousBody.prompt_template || null;
  const nextPrompt = currentBody.prompt_template || null;
  if (jsonOf(prevPrompt) !== jsonOf(nextPrompt)) {
    if (
      jsonOf(prevPrompt?.messages || []) !== jsonOf(nextPrompt?.messages || [])
    ) {
      changes.push("Prompt instructions changed");
    }
    if (prevPrompt?.model !== nextPrompt?.model) changes.push("Model changed");
    const settings = (prompt) => {
      const { messages, model, ...rest } = prompt || {};
      return rest;
    };
    if (jsonOf(settings(prevPrompt)) !== jsonOf(settings(nextPrompt))) {
      changes.push("Model settings changed");
    }
  }
  if (previousBody.type !== currentBody.type) {
    changes.push("Node type changed");
  }
  const configSummary = describeConfigChange(
    previousBody.config,
    currentBody.config,
  );
  if (configSummary) changes.push(configSummary);
  if (jsonOf(previousBody.ports || []) !== jsonOf(currentBody.ports || [])) {
    changes.push("Ports changed");
  }
  if (previousBody.ref_graph_version_id !== currentBody.ref_graph_version_id) {
    changes.push("Referenced agent version changed");
  }
  return changes;
}

/** The per-change list a changelog row expands to. */
export function listChanges(
  status,
  previousBody,
  currentBody,
  routesChanged = false,
) {
  const connections = routesChanged ? ["Connections changed"] : [];
  switch (status) {
    case CHANGE_STATUS.UPDATED:
      return [...listUpdatedChanges(previousBody, currentBody), ...connections];
    case CHANGE_STATUS.REROUTED:
      return ["Connections changed"];
    default:
      return [];
  }
}

export function describeChange(status, previousBody, currentBody) {
  switch (status) {
    case CHANGE_STATUS.CREATED:
      return "Node added";
    case CHANGE_STATUS.DELETED:
      return "Node removed";
    case CHANGE_STATUS.REROUTED:
      return "Connections changed";
    case CHANGE_STATUS.UNCHANGED:
      return "No changes";
    case CHANGE_STATUS.UPDATED:
      return (
        listUpdatedChanges(previousBody, currentBody)[0] ||
        "Node configuration changed"
      );
    default:
      return "Node configuration changed";
  }
}

// A line that differs only by its trailing comma (a sibling added or removed
// after it) is not a change.
const withoutTrailingComma = (line) => line.replace(/,?(\r?\n)?$/, "");
const sameLine = (left, right) =>
  withoutTrailingComma(left) === withoutTrailingComma(right);

export function computeAlignedLineDiff(original, current) {
  const parts = diffLines(original || "", current || "", {
    comparator: sameLine,
  });
  const originalLines = splitDiffLines(original || "");
  const left = [];
  const right = [];
  let leftLine = 0;
  let rightLine = 0;

  const pushSplit = (text, side) => {
    splitDiffLines(text).forEach((line) => {
      if (side === "both") {
        leftLine += 1;
        rightLine += 1;
        left.push({
          text: originalLines[leftLine - 1] ?? line,
          type: "unchanged",
          lineNumber: leftLine,
        });
        right.push({ text: line, type: "unchanged", lineNumber: rightLine });
      } else if (side === "left") {
        leftLine += 1;
        left.push({ text: line, type: "removed", lineNumber: leftLine });
        right.push({ text: "", type: "filler", lineNumber: null });
      } else {
        rightLine += 1;
        left.push({ text: "", type: "filler", lineNumber: null });
        right.push({ text: line, type: "added", lineNumber: rightLine });
      }
    });
  };

  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i];
    if (part.removed && parts[i + 1]?.added) {
      const removedLines = splitDiffLines(part.value);
      const addedLines = splitDiffLines(parts[i + 1].value);
      const max = Math.max(removedLines.length, addedLines.length);
      for (let j = 0; j < max; j += 1) {
        if (j < removedLines.length) {
          leftLine += 1;
          left.push({
            text: removedLines[j],
            type: "removed",
            lineNumber: leftLine,
          });
        } else {
          left.push({ text: "", type: "filler", lineNumber: null });
        }
        if (j < addedLines.length) {
          rightLine += 1;
          right.push({
            text: addedLines[j],
            type: "added",
            lineNumber: rightLine,
          });
        } else {
          right.push({ text: "", type: "filler", lineNumber: null });
        }
      }
      i += 1;
    } else if (part.added) {
      pushSplit(part.value, "right");
    } else if (part.removed) {
      pushSplit(part.value, "left");
    } else {
      pushSplit(part.value, "both");
    }
  }

  return { left, right };
}

const byConnectionKey = (a, b) =>
  connectionKey(a).localeCompare(connectionKey(b));

/** Snapshot nodes in definition-document order, with their canonical bodies. */
function sortedNodeBodies(snapshot, options) {
  return (snapshot.nodes || [])
    .map((node) => ({ node, body: canonicalNodeBody(node, options) }))
    .sort((a, b) => a.body.name.localeCompare(b.body.name));
}

export function buildDefinitionDocument(
  snapshot = { nodes: [], connections: [] },
  options = {},
) {
  const nodes = sortedNodeBodies(snapshot, options).map(({ body }) => body);
  const connections = namedConnections(snapshot).sort(byConnectionKey);
  return { nodes, connections };
}

export function definitionToJson(document) {
  return stableStringify(document);
}

/**
 * Map each 1-based line of a definition document to the snapshot node whose
 * body it belongs to (by identity, so nodes sharing a name stay apart).
 * Connection lines stay unowned.
 */
function lineOwners(document, snapshot, options) {
  const ownerNodes = sortedNodeBodies(snapshot, options);
  const lines = splitDiffLines(definitionToJson(document));
  const owners = new Array(lines.length + 1).fill(null);
  let line = lines.indexOf('  "nodes": [') + 2;
  if (line < 2) return owners;
  document.nodes.forEach((body, index) => {
    const count = splitDiffLines(definitionToJson(body)).length;
    for (let i = 0; i < count; i += 1)
      owners[line + i] = ownerNodes[index].node;
    line += count;
  });
  return owners;
}

/**
 * Count the highlighted rows of the aligned diff once, and split them by node
 * so the totals always equal the per-node counts plus the connection lines.
 */
function attributeLineChanges(aligned, previousOwners, currentOwners) {
  const totals = { added: 0, removed: 0 };
  const connectionLines = { added: 0, removed: 0 };
  const nodeLines = new Map();
  const tally = (owner, key) => {
    totals[key] += 1;
    if (owner == null) {
      connectionLines[key] += 1;
      return;
    }
    if (!nodeLines.has(owner)) nodeLines.set(owner, { added: 0, removed: 0 });
    nodeLines.get(owner)[key] += 1;
  };
  aligned.left.forEach((row) => {
    if (row.type === "removed")
      tally(previousOwners[row.lineNumber], "removed");
  });
  aligned.right.forEach((row) => {
    if (row.type === "added") tally(currentOwners[row.lineNumber], "added");
  });
  return { totals, nodeLines, connectionLines };
}

const STATUS_ORDER = {
  [CHANGE_STATUS.CREATED]: 0,
  [CHANGE_STATUS.UPDATED]: 1,
  [CHANGE_STATUS.REROUTED]: 2,
  [CHANGE_STATUS.DELETED]: 3,
  [CHANGE_STATUS.UNCHANGED]: 4,
};

export function buildAgentDefinitionFileName(agentName) {
  const raw = (agentName || "untitled").trim() || "untitled";
  const slug = raw
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return `${slug || "untitled"}-agent.json`;
}

/**
 * Classify every node (including unchanged) and compute definition + line diffs.
 */
export function classifySaveChanges({
  previousSnapshot = { nodes: [], connections: [] },
  currentSnapshot = { nodes: [], connections: [] },
  occurredAt = {},
  derivesPorts = noDerivedPorts,
} = {}) {
  const options = { derivesPorts };
  const previous = toComparableSnapshot(previousSnapshot);
  const current = toComparableSnapshot(currentSnapshot);

  const { pairs, created, deleted } = pairNodesByName(
    previous.nodes,
    current.nodes,
  );
  const entries = [];
  // The exact previous/current node behind each entry, for its line counts.
  const entryNodes = new Map();
  const pushEntry = (entry, prevNode, nextNode) => {
    entries.push(entry);
    entryNodes.set(entry, { prevNode, nextNode });
  };

  created.forEach((node) => {
    const body = canonicalNodeBody(node, options);
    pushEntry(
      {
        id: node.id,
        name: nodeName(node),
        type: node.type || null,
        nodeTemplateName: templateNameOf(node),
        status: CHANGE_STATUS.CREATED,
        description: describeChange(CHANGE_STATUS.CREATED),
        changes: [],
        occurredAt: occurredAt.current || null,
        previousBody: null,
        currentBody: body,
      },
      null,
      node,
    );
  });

  pairs.forEach(({ previous: prevNode, current: nextNode }) => {
    const previousBody = canonicalNodeBody(prevNode, options);
    const currentBody = canonicalNodeBody(nextNode, options);
    const bodyChanged =
      JSON.stringify(sortKeys(previousBody)) !==
      JSON.stringify(sortKeys(currentBody));
    const routesChanged = !setsEqual(
      incidentConnectionSet(previous, nodeName(prevNode)),
      incidentConnectionSet(current, nodeName(nextNode)),
    );

    let status = CHANGE_STATUS.UNCHANGED;
    if (bodyChanged) status = CHANGE_STATUS.UPDATED;
    else if (routesChanged) status = CHANGE_STATUS.REROUTED;

    pushEntry(
      {
        id: nextNode.id,
        name: nodeName(nextNode),
        type: nextNode.type || currentBody.type,
        nodeTemplateName: templateNameOf(nextNode),
        status,
        description: describeChange(status, previousBody, currentBody),
        changes: listChanges(status, previousBody, currentBody, routesChanged),
        occurredAt:
          status === CHANGE_STATUS.UNCHANGED
            ? occurredAt.previous || null
            : occurredAt.current || occurredAt.previous || null,
        previousBody,
        currentBody,
      },
      prevNode,
      nextNode,
    );
  });

  deleted.forEach((node) => {
    const body = canonicalNodeBody(node, options);
    pushEntry(
      {
        id: node.id,
        name: nodeName(node),
        type: node.type || null,
        nodeTemplateName: templateNameOf(node),
        status: CHANGE_STATUS.DELETED,
        description: describeChange(CHANGE_STATUS.DELETED),
        changes: [],
        occurredAt: occurredAt.previous || null,
        previousBody: body,
        currentBody: null,
      },
      node,
      null,
    );
  });

  entries.sort((a, b) => {
    const rank = STATUS_ORDER[a.status] - STATUS_ORDER[b.status];
    if (rank !== 0) return rank;
    return a.name.localeCompare(b.name);
  });

  const previousDoc = buildDefinitionDocument(previous, options);
  const currentDoc = buildDefinitionDocument(current, options);
  const previousJson = definitionToJson(previousDoc);
  const currentJson = definitionToJson(currentDoc);
  const aligned = computeAlignedLineDiff(previousJson, currentJson);
  const { totals, nodeLines, connectionLines } = attributeLineChanges(
    aligned,
    lineOwners(previousDoc, previous, options),
    lineOwners(currentDoc, current, options),
  );
  const perNode = entries.map((entry) => {
    const { prevNode, nextNode } = entryNodes.get(entry);
    return {
      id: entry.id,
      name: entry.name,
      status: entry.status,
      added: nodeLines.get(nextNode)?.added || 0,
      removed: nodeLines.get(prevNode)?.removed || 0,
    };
  });

  return {
    entries,
    previousDocument: previousDoc,
    currentDocument: currentDoc,
    previousJson,
    currentJson,
    totals,
    aligned,
    perNode,
    connectionLines,
    hasBaseline: previous.nodes.length > 0 || previous.connections.length > 0,
  };
}
