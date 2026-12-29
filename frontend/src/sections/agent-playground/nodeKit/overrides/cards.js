// Card facet of the override registry: canvas components for override nodes.
import {
  PromptNode,
  AgentNode,
  HttpRequestNode,
  CodeExecutionNode,
  ConditionalNode,
} from "../../AgentBuilder/nodes";
import { NODE_TYPES } from "../../utils/constants";

export const CARD_OVERRIDES = {
  [NODE_TYPES.LLM_PROMPT]: PromptNode,
  [NODE_TYPES.AGENT]: AgentNode,
  [NODE_TYPES.HTTP_REQUEST]: HttpRequestNode,
  [NODE_TYPES.CODE_EXECUTION]: CodeExecutionNode,
  [NODE_TYPES.CONDITIONAL]: ConditionalNode,
};
