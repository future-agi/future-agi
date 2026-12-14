import { CONNECTED_AGENTS_PATH } from "../../agentsTabs";

export const DETAIL_TABS = [
  { id: "overview", label: "Overview" },
  { id: "skills", label: "Skills" },
  { id: "definition", label: "Definition" },
  { id: "versions", label: "Versions" },
  { id: "environments", label: "Environments" },
  { id: "epochs", label: "Epochs", feature: "fix_my_agent" },
  { id: "constraints", label: "Constraints", feature: "fix_my_agent" },
  { id: "connections", label: "Connections" },
];

export const COMING_SOON_TABS = [];

export const agentDetailPath = (agentId, tab = "overview") =>
  `${CONNECTED_AGENTS_PATH}/${agentId}/${tab}`;

// The version the page shows: `?v=` as given, else the active one. It isn't
// checked against a version list, so a long history needn't be loaded first.
export const resolveVersionId = (raw, activeVersionId) =>
  raw || activeVersionId || null;
