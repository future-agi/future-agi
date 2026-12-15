import { useSearchParams } from "react-router-dom";
import { WORKSPACE_TABS } from "../workspace.constants";

const TAB_IDS = WORKSPACE_TABS.map((t) => t.id);
// Friendly URL aliases (e.g. ?tab=history -> History tab, whose internal id is "versions").
const TAB_ALIASES = { history: "versions" };
// Overview is the landing tab and the first tab in the rail.
const DEFAULT_TAB = "overview";

// The route workspace keeps the active tab in `?tab=` (the Phase-1 convention),
// so a deep link and a refresh land on the same panel. Clone of
// hooks/useEnvironmentsTab over the workspace tabs; an unknown value falls
// back to the overview.
// Opens Overview's agent versions drawer, e.g. from a run's fix on the agent.
export const AGENT_VERSIONS_PARAM = "agentVersions";
// Reopens Overview's Connect drawer at a way, e.g. after the GitHub install sends the browser back.
export const CONNECT_PARAM = "connect";
// Opens the Scenarios tab's drawer on the scenario with this key.
export const SCENARIO_PARAM = "scenario";

export default function useWorkspaceTab() {
  const [params, setParams] = useSearchParams();
  const raw = params.get("tab");
  const normalized = TAB_ALIASES[raw] || raw;
  const tab = TAB_IDS.includes(normalized) ? normalized : DEFAULT_TAB;

  // `extra` rides along as more params (the History tab's `version` or `kind`).
  // A new link drops the last one's, so the newest always wins.
  const setTab = (next, extra = {}, { replace = false } = {}) => {
    const q = new URLSearchParams(params);
    q.delete("version");
    q.delete("kind");
    // Opening a tab leaves the review: its own close reads the same params and would be overwritten.
    q.delete("reviewChanges");
    q.set("tab", next);
    Object.entries(extra).forEach(([key, value]) => q.set(key, value));
    setParams(q, { replace });
  };

  return { tab, setTab };
}
