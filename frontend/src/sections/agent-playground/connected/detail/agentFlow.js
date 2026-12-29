import Dagre from "@dagrejs/dagre";
import { cleanExtractedPrompt } from "./promptText";

export const FLOW_NODE_WIDTH = 232;
export const FLOW_NODE_HEIGHT = 76;
export const FLOW_ENTRY_NODE_HEIGHT = 84;
const NODESEP = 44;
const RANKSEP = 64;

const MIN_GRAPH_HEIGHT = 320;
const MAX_GRAPH_HEIGHT = 480;
const HEIGHT_PER_EXTRA_NODE = 40;
const NODES_IN_MIN_HEIGHT = 6;

export const FLOW_NOT_DESCRIBED = "flow_not_described";

const wordOf = (word) =>
  word.length > 1 && word === word.toUpperCase() ? word : word.toLowerCase();

export const unitName = (id, index = 0) => {
  const words = String(id ?? "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .split(/[\s_\-.:]+/)
    .filter(Boolean)
    .map(wordOf);
  if (!words.length) return `Agent ${index + 1}`;
  const text = words.join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
};

const textOf = (value) => cleanExtractedPrompt(value);

const ENTRY_EXACT_IDS = new Set([
  "main",
  "root",
  "entry",
  "entrypoint",
  "entry_point",
  "start",
  "supervisor",
  "coordinator",
  "orchestrator",
  "router",
  "dispatcher",
  "triage",
]);

const COORDINATOR_TOKENS = new Set([
  "supervisor",
  "coordinator",
  "orchestrator",
  "router",
  "dispatcher",
]);

const ENTRY_PREFIX_TOKENS = new Set(["main", "root"]);

const tokensOf = (id) =>
  String(id ?? "")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .toLowerCase()
    .split(/[\s_\-.:]+/)
    .filter(Boolean);

const isExplicitEntryId = (id) => {
  const normalized = String(id ?? "").trim().toLowerCase();
  if (!normalized) return false;
  if (ENTRY_EXACT_IDS.has(normalized)) return true;
  const tokens = tokensOf(id);
  return (
    tokens.some((token) => COORDINATOR_TOKENS.has(token)) ||
    (tokens.length > 0 && ENTRY_PREFIX_TOKENS.has(tokens[0]))
  );
};

const reachableFrom = (startKey, transitionsByKey) => {
  const visited = new Set([startKey]);
  const queue = [startKey];
  while (queue.length) {
    const current = queue.shift();
    for (const next of transitionsByKey.get(current) ?? []) {
      if (!visited.has(next)) {
        visited.add(next);
        queue.push(next);
      }
    }
  }
  return visited;
};

const findEntryKey = (drafts, isChain) => {
  if (drafts.length === 0) return null;
  if (drafts.length === 1 || isChain) return drafts[0].key;

  const transitionsByKey = new Map(drafts.map((u) => [u.key, u.transitions]));
  const inDegree = new Map(drafts.map((u) => [u.key, 0]));
  drafts.forEach((unit) => {
    unit.transitions.forEach((target) => {
      inDegree.set(target, (inDegree.get(target) ?? 0) + 1);
    });
  });

  const explicit = drafts.filter((unit) => isExplicitEntryId(unit.id));
  if (explicit.length === 1) return explicit[0].key;
  if (explicit.length > 1) {
    const explicitSpanningSources = explicit.filter(
      (unit) =>
        inDegree.get(unit.key) === 0 &&
        reachableFrom(unit.key, transitionsByKey).size === drafts.length,
    );
    if (explicitSpanningSources.length === 1) {
      return explicitSpanningSources[0].key;
    }
    const explicitFullHubs = explicit.filter(
      (unit) => unit.transitions.length === drafts.length - 1,
    );
    if (explicitFullHubs.length === 1) return explicitFullHubs[0].key;
    const mains = explicit.filter(
      (unit) => String(unit.id ?? "").trim().toLowerCase() === "main",
    );
    if (mains.length === 1) return mains[0].key;
    return null;
  }

  // No explicit coordinator/entry name: only promote a node structurally when
  // it is unambiguously the sole entry source reaching every other agent, or
  // the sole hub handing off directly to every other agent.
  const spanningSources = drafts.filter(
    (unit) =>
      inDegree.get(unit.key) === 0 &&
      reachableFrom(unit.key, transitionsByKey).size === drafts.length,
  );
  if (spanningSources.length === 1) return spanningSources[0].key;

  const fullHubs = drafts.filter(
    (unit) => unit.transitions.length === drafts.length - 1,
  );
  if (fullHubs.length === 1) return fullHubs[0].key;

  return null;
};

const listOf = (value) =>
  Array.isArray(value)
    ? value.filter((item) => typeof item === "string" && item.trim())
    : [];

const keysOf = (behaviour) => {
  const used = new Set();
  return behaviour.map((unit, index) => {
    const id = typeof unit?.id === "string" && unit.id ? unit.id : null;
    const key = id && !used.has(id) ? id : `unit-${index + 1}`;
    used.add(key);
    return { id, key };
  });
};

const isChainOf = (units) =>
  units.length > 1 &&
  units.every((unit, index) => {
    const next = units[index + 1];
    return next
      ? unit.transitions.length === 1 && unit.transitions[0] === next.key
      : unit.transitions.length === 0;
  });

const roleOf = (index, isChain, isEntry, totalUnits) => {
  if (isChain) return `Step ${index + 1}`;
  if (isEntry && totalUnits > 1) return "Coordinator · starts the conversation";
  return "Agent";
};

export const buildAgentFlow = (behaviour, gaps) => {
  const list = Array.isArray(behaviour) ? behaviour.filter(Boolean) : [];
  const ids = keysOf(list);
  const keyById = new Map();
  ids.forEach(({ id, key }) => {
    if (id && !keyById.has(id)) keyById.set(id, key);
  });

  const drafts = list.map((unit, index) => {
    const { id, key } = ids[index];
    const transitions = [];
    listOf(unit.transitions).forEach((target) => {
      const targetKey = keyById.get(target);
      if (targetKey && targetKey !== key && !transitions.includes(targetKey))
        transitions.push(targetKey);
    });
    return {
      key,
      id,
      name: unitName(id, index),
      instructions: textOf(unit.instructions),
      tools: [...new Set(listOf(unit.tools))],
      transitions,
    };
  });

  const isChain = isChainOf(drafts);
  const entryKey = findEntryKey(drafts, isChain);
  const units = drafts.map((unit, index) => {
    const isEntry = unit.key === entryKey;
    return {
      ...unit,
      isEntry,
      role: roleOf(index, isChain, isEntry, drafts.length),
    };
  });
  const edges = units.flatMap((unit) =>
    unit.transitions.map((target) => ({
      id: `${unit.key}->${target}`,
      source: unit.key,
      target,
    })),
  );
  const handoffsMissing =
    units.length > 1 && listOf(gaps).includes(FLOW_NOT_DESCRIBED);
  const hasEntry = entryKey !== null;

  return { units, edges, isChain, handoffsMissing, hasEntry };
};

export const nodeHeightOf = (unit) =>
  unit.isEntry ? FLOW_ENTRY_NODE_HEIGHT : FLOW_NODE_HEIGHT;

export const layoutAgentFlow = (units, edges, direction = "TB") => {
  if (!edges.length && units.length > 2) {
    const cols = 2;
    const colGap = 32;
    const rowGap = 28;
    const cellW = FLOW_NODE_WIDTH + colGap;
    const cellH = FLOW_ENTRY_NODE_HEIGHT + rowGap;
    return Object.fromEntries(
      units.map((unit, index) => [
        unit.key,
        {
          x: (index % cols) * cellW + FLOW_NODE_WIDTH / 2,
          y: Math.floor(index / cols) * cellH + nodeHeightOf(unit) / 2,
        },
      ]),
    );
  }
  const isLR = direction === "LR";
  const g = new Dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  g.setGraph({
    rankdir: isLR ? "LR" : "TB",
    nodesep: isLR ? 32 : NODESEP,
    ranksep: isLR ? 40 : RANKSEP,
  });
  units.forEach((unit) =>
    g.setNode(unit.key, {
      width: FLOW_NODE_WIDTH,
      height: nodeHeightOf(unit),
    }),
  );
  edges.forEach((edge) => g.setEdge(edge.source, edge.target));
  Dagre.layout(g);
  return Object.fromEntries(
    units.map((unit) => {
      const { x, y } = g.node(unit.key);
      return [unit.key, { x, y }];
    }),
  );
};

export const edgeHandles = (from, to, direction = "TB") => {
  if (direction === "LR") {
    if (!from || !to) return { sourceHandle: "right-out", targetHandle: "left-in" };
    if (to.x > from.x) return { sourceHandle: "right-out", targetHandle: "left-in" };
    if (to.x < from.x)
      return from.y <= to.y
        ? { sourceHandle: "bottom", targetHandle: "bottom-in" }
        : { sourceHandle: "top-out", targetHandle: "top" };
    return to.y >= from.y
      ? { sourceHandle: "bottom", targetHandle: "top" }
      : { sourceHandle: "top-out", targetHandle: "bottom-in" };
  }
  if (!from || !to) return { sourceHandle: "bottom", targetHandle: "top" };
  if (to.y > from.y) return { sourceHandle: "bottom", targetHandle: "top" };
  if (to.y < from.y)
    return from.x < to.x
      ? { sourceHandle: "left-out", targetHandle: "left-in" }
      : { sourceHandle: "right-out", targetHandle: "right-in" };
  return to.x >= from.x
    ? { sourceHandle: "right-out", targetHandle: "left-in" }
    : { sourceHandle: "left-out", targetHandle: "right-in" };
};

export const isBackEdge = (from, to, direction = "TB") => {
  if (!from || !to) return false;
  return direction === "LR" ? to.x < from.x : to.y < from.y;
};

export const graphHeight = (count) =>
  Math.min(
    MAX_GRAPH_HEIGHT,
    MIN_GRAPH_HEIGHT +
      Math.max(0, count - NODES_IN_MIN_HEIGHT) * HEIGHT_PER_EXTRA_NODE,
  );

export const plural = (count, word) =>
  `${count} ${word}${count === 1 ? "" : "s"}`;
