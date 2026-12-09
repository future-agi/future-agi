// Dagre layout sizes for the Agent Graph. AgentGraph.jsx lays the graph out
// with them and observedOrderEdgePath.ts sizes the "As it ran" arcs against
// them, so the two cannot drift apart.

// The layout box of an AgentNode, and of the Start / Stop sentinels.
export const AGENT_NODE_WIDTH = 140;
export const AGENT_NODE_HEIGHT = 44;
export const SENTINEL_WIDTH = 50;
export const SENTINEL_HEIGHT = 32;

// Space between neighbours on one rank, and between consecutive ranks.
// LAYOUT_NODESEP is the LR spacing and the smallest one used. In TB, siblings
// sit side by side and need room for their name labels.
export const LAYOUT_NODESEP = 25;
export const LAYOUT_NODESEP_TB = 60;
export const LAYOUT_RANKSEP_LR = 80;
export const LAYOUT_RANKSEP_TB = 50;

export const layoutNodesep = (direction: string): number =>
  direction === "LR" ? LAYOUT_NODESEP : LAYOUT_NODESEP_TB;

export const layoutRanksep = (direction: string): number =>
  direction === "LR" ? LAYOUT_RANKSEP_LR : LAYOUT_RANKSEP_TB;

// The room past the last rank's box edge that the observed-order arcs are
// sized for: 44 px in TB, 35 px in LR. layoutGraph centres every node on its
// dagre position and placeStop centres Stop one ranksep past the last rank, so
// Stop's own box starts a full ranksep past that edge. These values are what
// an earlier corner-based placement left and stay a lower bound on that room,
// which keeps the arcs' shape unchanged.
export const STOP_GAP_TB =
  LAYOUT_RANKSEP_TB + SENTINEL_HEIGHT / 2 - AGENT_NODE_HEIGHT / 2;
export const STOP_GAP_LR =
  LAYOUT_RANKSEP_LR + SENTINEL_WIDTH / 2 - AGENT_NODE_WIDTH / 2;
