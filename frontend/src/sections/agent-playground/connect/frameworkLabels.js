const FRAMEWORK_LABELS = {
  langchain: "LangChain",
  langgraph: "LangGraph",
  livekit: "LiveKit Agents",
  claude_agent_sdk: "Claude Agent SDK",
  openai_agents: "OpenAI Agents SDK",
  pydantic_ai: "Pydantic AI",
  google_adk: "Google ADK",
  crewai: "CrewAI",
  pipecat: "Pipecat",
  deepagents: "Deep Agents",
  none: "No agent framework",
  unknown: "Couldn't tell the framework",
};

const CONNECTOR_LABELS = {
  livekit: "LiveKit",
  vapi: "Vapi",
  retell: "Retell",
  retell_chat: "Retell chat",
  phone: "Phone",
};

export const humanizeId = (value) => {
  const text = String(value ?? "")
    .replace(/[_-]+/g, " ")
    .trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
};

export const frameworkLabel = (framework) => {
  if (!framework) return FRAMEWORK_LABELS.unknown;
  if (framework.name === "other") return framework.label || "Other framework";
  const name = FRAMEWORK_LABELS[framework.name] || framework.name;
  return framework.version ? `${name} ${framework.version}` : name;
};

export const connectorLabel = (id) =>
  CONNECTOR_LABELS[id] || FRAMEWORK_LABELS[id] || humanizeId(id);
