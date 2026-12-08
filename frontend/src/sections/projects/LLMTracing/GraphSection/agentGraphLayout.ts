// Dagre layout sizes for the Agent Graph. AgentGraph.jsx lays the graph out
// with them and observedOrderEdgePath.ts sizes the "As it ran" arcs against
// them, so the two cannot drift apart.

// The layout box of an AgentNode, and of the Start / Stop sentinels.
export const AGENT_NODE_WIDTH = 140;
export const AGENT_NODE_HEIGHT = 44;
export const SENTINEL_WIDTH = 50;
export const SENTINEL_HEIGHT = 32;

// Space between neighbours on one rank, and between consecutive ranks.
export const LAYOUT_NODESEP = 25;
export const LAYOUT_RANKSEP_LR = 80;
export const LAYOUT_RANKSEP_TB = 50;

export const layoutRanksep = (direction: string): number =>
  direction === "LR" ? LAYOUT_RANKSEP_LR : LAYOUT_RANKSEP_TB;

// placeStop centres Stop one ranksep past the last rank, and layoutGraph then
// places every node by the top-left corner of an AgentNode box centred on its
// dagre position. So the Stop pill's near edge sits this far past the last
// rank's box edge: 44 px in TB, 35 px in LR.
export const STOP_GAP_TB =
  LAYOUT_RANKSEP_TB + SENTINEL_HEIGHT / 2 - AGENT_NODE_HEIGHT / 2;
export const STOP_GAP_LR =
  LAYOUT_RANKSEP_LR + SENTINEL_WIDTH / 2 - AGENT_NODE_WIDTH / 2;
