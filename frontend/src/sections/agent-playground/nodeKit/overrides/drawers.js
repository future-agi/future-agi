// Drawer facet of the override registry: hand-written config forms.
import {
  PromptNodeForm,
  AgentNodeForm,
  HttpRequestNodeForm,
  CodeExecutionNodeForm,
  ConditionalNodeForm,
} from "../../AgentBuilder/NodeDrawer/forms";
import { NODE_TYPES } from "../../utils/constants";

export const DRAWER_OVERRIDES = {
  [NODE_TYPES.LLM_PROMPT]: PromptNodeForm,
  [NODE_TYPES.AGENT]: AgentNodeForm,
  [NODE_TYPES.HTTP_REQUEST]: HttpRequestNodeForm,
  [NODE_TYPES.CODE_EXECUTION]: CodeExecutionNodeForm,
  [NODE_TYPES.CONDITIONAL]: ConditionalNodeForm,
};
