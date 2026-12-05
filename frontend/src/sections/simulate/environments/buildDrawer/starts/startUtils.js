import { enqueueSnackbar } from "notistack";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import { uiOnlyText } from "../../uiOnlyText";

/** The final action of a UI-only start: says so, builds nothing. */
export const uiOnlyToast = (what) =>
  enqueueSnackbar(
    uiOnlyText(
      `UI only: ${what} isn't wired to the API yet.`,
      `${what.charAt(0).toUpperCase()}${what.slice(1)} isn't available yet.`,
    ),
    { variant: "info" },
  );

/** The personal data choice for dropped files, as [value, label]. */
export const PERSONAL_DATA = [
  ["replace", "Replace with stand-ins"],
  ["keep", "Keep as is"],
  ["none", "There's none"],
];

const CODE_SOURCES = new Set(["github", "archive"]);

/** A connected agent's mark: code for a repository or upload, else a cloud. */
export const agentIconOf = (agent) =>
  CODE_SOURCES.has(agent?.source) ? "solar:code-linear" : "solar:cloud-linear";

/** "Vapi · v3 · 2 environments" */
export const agentMetaOf = (agent) =>
  [
    agent.source && sourceLabel(agent.source),
    agent.latestLabel || "No version yet",
    agent.environmentCount != null &&
      `${agent.environmentCount} environment${agent.environmentCount === 1 ? "" : "s"}`,
  ]
    .filter(Boolean)
    .join(" · ");
