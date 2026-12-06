import { NODE_TYPES } from "../../utils/constants";

const NODE_TYPE_CONFIG = {
  [NODE_TYPES.LLM_PROMPT]: {
    iconSrc: "/assets/icons/ic_chat_single.svg",
    color: "status.warning.fg",
  },
  agent: {
    iconSrc: "/assets/icons/navbar/ic_agents.svg",
    color: "text.secondary",
  },
  eval: {
    iconSrc: "/assets/icons/ic_rounded_square.svg",
    color: "status.success.fg",
  },
  default: {
    iconSrc: "/assets/icons/navbar/ic_agents.svg",
    color: "text.secondary",
  },
};

export const getNodeConfig = (type) => {
  return NODE_TYPE_CONFIG[type] || NODE_TYPE_CONFIG.default;
};

const executionNodeTypes = { atomic: NODE_TYPES.LLM_PROMPT, subgraph: "agent" };

const getExecution = (node) => node?.nodeExecution || node?.node_execution;

export const buildNodeOutputTree = (nodes = [], parentId = null) =>
  nodes.reduce((result, node) => {
    const execution = getExecution(node);
    const id = parentId ? `${parentId}__${node.id}` : node.id;
    const subGraph = node.sub_graph || node.subGraph;
    const children = buildNodeOutputTree(subGraph?.nodes || [], id);

    if (!execution && children.length === 0) return result;

    const duration = Date.parse(execution?.completed_at) - Date.parse(execution?.started_at);
    result.push({
      id,
      name: node.name || "Unnamed node",
      type: executionNodeTypes[node.type] || (subGraph ? "agent" : node.type),
      ...(Number.isFinite(duration) && duration >= 0 && { duration }),
      ...(execution?.cost != null && { cost: execution.cost }),
      ...(execution?.tokens != null && { tokens: execution.tokens }),
      children,
    });
    return result;
  }, []);
