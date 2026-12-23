// The kinds of place a derived fact can come from, as the reading reports them.
export const ORIGIN_ID = {
  CODE: "code",
  CONFIG: "config",
  PROMPT: "prompt",
  PROVIDER_SYSTEM_PROMPT: "provider_system_prompt",
  PROVIDER_TOOL_LIST: "provider_tool_list",
  SYSTEM_PROMPT: "system_prompt",
  TOOL_LIST: "tool_list",
  FILE: "file",
  PLATFORM_BUILTIN: "platform_builtin",
  PROVIDER_FIELD: "provider_field",
  DOC: "doc",
  CALL_GRAPH: "callGraph",
  POLICY: "policy",
  FIXTURE: "fixture",
  INFERRED: "inferred",
};
