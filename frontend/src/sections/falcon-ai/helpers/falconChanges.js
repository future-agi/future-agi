import { useEffect, useRef } from "react";
import debounce from "lodash/debounce";
import { useQueryClient } from "@tanstack/react-query";

const FALCON_CHANGED_DATA = "falcon-changed-data";

// The first word of the tools that only read. Any other tool may have changed
// something; one refresh too many does no harm.
const READS = new Set(
  "analyze ask check compare explore find get list preview query read render review search tool web whoami".split(
    " ",
  ),
);

// What the pages read again after their own buttons: lists, and the object
// that is open. A query that fills a form in a dialog is not in here, because
// reading it again would overwrite what somebody is typing.
const SHOWN_DATA = [
  ["datasets"],
  ["develop", "dataset-list"],
  ["develop", "dataset-name-list"],
  ["develop", "user-eval-list"],
  ["develop", "experiment-list"],
  ["develop", "dataset-runs"],
  ["experiment-list"],
  ["prompt-summary"],
  ["evals-summary"],
  ["folder-items"],
  ["prompt-templates"],
  ["prompt-versions"],
  ["evals"],
  ["eval-tasks"],
  ["eval-task-logs"],
  ["taskDetails"],
  ["annotation-queues"],
  ["queue-items"],
  ["annotation-labels"],
  ["dashboards", "list"],
  ["dashboards", "detail"],
  ["agents", "connected"],
  ["agents", "detail"],
  ["agents", "version"],
  ["skills"],
  ["workspaces-list"],
  ["dev-keys"],
];

// Falcon often changes several things in a row: the page is read again once.
const announce = debounce(
  () => window.dispatchEvent(new Event(FALCON_CHANGED_DATA)),
  500,
  { maxWait: 3000 },
);

/** Call it when a tool is done: tells the open page if it may have changed something. */
export function announceToolDone(toolName) {
  if (!READS.has(String(toolName).split("_")[0])) announce();
}

/** Calls `refresh` after Falcon has changed something, for a table with its own rows. */
export function useFalconChange(refresh) {
  const refreshRef = useRef(refresh);
  refreshRef.current = refresh;
  useEffect(() => {
    const onChange = () => refreshRef.current();
    window.addEventListener(FALCON_CHANGED_DATA, onChange);
    return () => window.removeEventListener(FALCON_CHANGED_DATA, onChange);
  }, []);
}

/** Reads the lists and the open object again after Falcon has changed something. */
export function useRefreshShownData() {
  const queryClient = useQueryClient();
  useFalconChange(() => {
    SHOWN_DATA.forEach((queryKey) =>
      queryClient.invalidateQueries({ queryKey }),
    );
    // The rows of a dataset that was open before are read when it is opened
    // again. The open one reads its own (DevelopDetailProvider).
    queryClient.invalidateQueries({
      queryKey: ["dataset-detail"],
      refetchType: "none",
    });
  });
}
