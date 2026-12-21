import { useCallback, useState } from "react";
import { useSkillRuntime } from "src/api/skills/runtime";
import { useRuntimePagination } from "./RuntimePagination";
import { DEFAULT_WINDOW } from "./runtimeCopy";

// The controls a Runtime tab opens with: the default window, every project.
const OPENING_CONTROLS = { windowValue: DEFAULT_WINDOW, projectIds: [] };

/**
 * The window, projects, cursor and read behind a skill's Runtime tab. The page
 * owns it, so the read that picks the landing tab is the very read the tab
 * then shows, with no second request.
 *
 * `enabled` switches the read on. While `selectingDefault` is true the read
 * runs with the opening controls whatever the tab last held: Back can return
 * to an undecided landing from a filtered Runtime visit, and the landing
 * choice must not depend on those leftover filters. Cursor history restarts
 * when the scope or either switch changes, so every new visit to the tab
 * starts on page 1 with a window measured from that moment.
 */
export default function useRuntimeTabData(skillId, { enabled, selectingDefault = false }) {
  const [controls, setControls] = useState(OPENING_CONTROLS);
  if (selectingDefault && controls !== OPENING_CONTROLS) {
    setControls(OPENING_CONTROLS);
  }
  const current = selectingDefault ? OPENING_CONTROLS : controls;
  const paging = useRuntimePagination([
    skillId,
    current.windowValue,
    current.projectIds,
    enabled,
    selectingDefault,
  ]);
  const query = useSkillRuntime(skillId, {
    window: current.windowValue,
    projectIds: current.projectIds,
    cursor: paging.cursor,
    enabled,
  });
  const setWindowValue = useCallback(
    (windowValue) => setControls((previous) => ({ ...previous, windowValue })),
    [],
  );
  const setProjectIds = useCallback(
    (projectIds) => setControls((previous) => ({ ...previous, projectIds })),
    [],
  );
  return {
    windowValue: current.windowValue,
    setWindowValue,
    projectIds: current.projectIds,
    setProjectIds,
    paging,
    query,
  };
}
