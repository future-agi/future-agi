import { useEffect, useRef } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import {
  insideOverlay,
  typingInto,
} from "src/components/observe-tabs/shortcutGuards";
import { HUB_TABS, SIMULATOR_SOURCE, hubPath } from "./insightsHubLinks";

// The Observe tab bar's shortcuts, answered in the hub too: 1, 2 and 3 open
// the project's Trace, Sessions and Users, T opens Insights › Topics and A
// Insights › Reports. As there, a key typed into a field, pressed in an
// open menu or dialog, held down or composed, or with a modifier, is not a
// shortcut. With no project picked, T and A open the tab's pick page and the
// digits do nothing; a voice project has no Sessions or Users. The tab
// already open keeps its address (its report, run or question).

const OBSERVE_VIEW = {
  1: "llm-tracing?tab=traces&selectedTab=trace",
  2: "sessions?tab=sessions",
  3: "users?tab=users",
};

/** Where a key leads from the hub, or null when it is not a shortcut. */
export function hubShortcutTarget(key, { projectId, source, tabs }) {
  const letter = typeof key === "string" ? key.toLowerCase() : "";
  if (letter === "t" || letter === "a") {
    const tab = letter === "t" ? HUB_TABS.TOPICS : HUB_TABS.REPORTS;
    return tabs.includes(tab) ? hubPath(projectId, tab) : null;
  }
  const view = OBSERVE_VIEW[letter];
  if (!view || !projectId) return null;
  // Until the project is read (`source` undefined) it may be a voice
  // project, which has no Sessions or Users: 2 and 3 wait for it.
  if (letter !== "1" && source === undefined) return null;
  if (source === SIMULATOR_SOURCE && letter !== "1") return null;
  return `/dashboard/observe/${projectId}/${view}`;
}

// `onTab`, when given, opens a hub tab of the open project as the tab row
// does (so Topics comes back with its own lens, period and filters).
export default function useHubShortcuts({ projectId, source, tabs, onTab }) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  // Read when a key is pressed, so the listener is added once.
  const latest = useRef({});
  latest.current = { projectId, source, tabs, pathname, onTab };
  useEffect(() => {
    const onKeyDown = (event) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.repeat || event.isComposing || event.keyCode === 229) return;
      const active = document.activeElement;
      if (typingInto(event.target) || typingInto(active)) return;
      if (insideOverlay(event.target) || insideOverlay(active)) return;
      const { pathname: here, onTab: openTab, ...scope } = latest.current;
      const to = hubShortcutTarget(event.key, scope);
      if (!to || here.replace(/\/$/, "") === to) return;
      const tab = Object.values(HUB_TABS).find(
        (key) => scope.projectId && to === hubPath(scope.projectId, key),
      );
      if (tab && openTab) openTab(tab);
      else navigate(to);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [navigate]);
}
