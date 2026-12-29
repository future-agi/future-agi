import {
  CATALOG_ITEMS,
  FRAMEWORK_ITEMS,
} from "src/sections/simulate/environments/buildDrawer/buildDrawerCatalog";

export const GITHUB_SOURCE = "github";
export const UPLOAD_SOURCE = "upload";

// Hosted platforms and other ways that save an agent to Agents.
export const PLATFORM_SOURCES = [
  "vapi",
  "retell",
  "livekit",
  "phone",
  "chat_endpoint",
];

const BUILD_DRAWER_ONLY = new Set(["cua_endpoint", "url_to_gym"]);

export const PAGE_CATALOG_ITEMS = CATALOG_ITEMS.filter(
  (item) => !BUILD_DRAWER_ONLY.has(item.id),
);

// What each row says it brings: Vapi connects voice agents; Retell AI supports both voice and chat.
const PAGE_LINES = {
  vapi: "Add your Vapi API key and the assistant · Voice",
  retell: "Add your Retell AI API key and the agent · Voice and chat",
};

const LIVE_FRAMEWORK_ORDER = [
  "fw-langgraph",
  "fw-langchain",
  "fw-openai-agents",
  "fw-crewai",
  "fw-claude-agent-sdk",
  "fw-livekit-agents",
  "fw-google-adk",
  "fw-pydantic-ai",
  "fw-deepagents",
];

export const LIVE_FRAMEWORK_IDS = new Set(LIVE_FRAMEWORK_ORDER);

const frameworkById = new Map(FRAMEWORK_ITEMS.map((item) => [item.id, item]));

export const LIVE_FRAMEWORKS = LIVE_FRAMEWORK_ORDER.map((id) => {
  const item = frameworkById.get(id);
  if (!item) {
    throw new Error(`Unknown live framework id: ${id}`);
  }
  return {
    ...item,
    setup: { panel: "repo" },
    next: "Connect via GitHub",
  };
});

export const COMING_SOON_FRAMEWORKS = FRAMEWORK_ITEMS.filter(
  (item) => !LIVE_FRAMEWORK_IDS.has(item.id),
).map(({ setup: _setup, ...item }) => item);

/**
 * The ways in on the New agent page: the build drawer's live ones, plus
 * supported and coming-soon SDK frameworks.
 */
export const AGENT_CONNECT_ITEMS = [
  ...PAGE_CATALOG_ITEMS.map((item) =>
    PAGE_LINES[item.id] ? { ...item, next: PAGE_LINES[item.id] } : item,
  ),
  ...LIVE_FRAMEWORKS,
  ...COMING_SOON_FRAMEWORKS,
];

export const connectItemOf = (id) =>
  AGENT_CONNECT_ITEMS.find((item) => item.id === id) || null;
