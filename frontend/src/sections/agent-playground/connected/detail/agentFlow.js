import Dagre from "@dagrejs/dagre";

export const FLOW_NODE_WIDTH = 176;
export const FLOW_NODE_HEIGHT = 40;
export const FLOW_ENTRY_NODE_HEIGHT = 64;
const NODESEP = 48;
const RANKSEP = 56;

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

const textOf = (value) =>
  typeof value === "string" && value.trim() ? value : null;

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

const roleOf = (index, isChain) => {
  if (isChain) return `Step ${index + 1}`;
  return index === 0 ? "Coordinator · starts the conversation" : "Agent";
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
      isEntry: index === 0,
    };
  });

  const isChain = isChainOf(drafts);
  const units = drafts.map((unit, index) => ({
    ...unit,
    role: roleOf(index, isChain),
  }));
  const edges = units.flatMap((unit) =>
    unit.transitions.map((target) => ({
      id: `${unit.key}->${target}`,
      source: unit.key,
      target,
    })),
  );
  const handoffsMissing =
    units.length > 1 && listOf(gaps).includes(FLOW_NOT_DESCRIBED);

  return { units, edges, isChain, handoffsMissing };
};

export const nodeHeightOf = (unit) =>
  unit.isEntry ? FLOW_ENTRY_NODE_HEIGHT : FLOW_NODE_HEIGHT;

export const layoutAgentFlow = (units, edges) => {
  const g = new Dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  g.setGraph({ rankdir: "TB", nodesep: NODESEP, ranksep: RANKSEP });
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

export const edgeHandles = (from, to) => {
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

export const graphHeight = (count) =>
  Math.min(
    MAX_GRAPH_HEIGHT,
    MIN_GRAPH_HEIGHT +
      Math.max(0, count - NODES_IN_MIN_HEIGHT) * HEIGHT_PER_EXTRA_NODE,
  );
