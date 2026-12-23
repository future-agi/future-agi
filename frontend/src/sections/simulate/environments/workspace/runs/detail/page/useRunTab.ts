import { useLocation, useSearchParams } from "react-router-dom";

const RUN_TAB_PARAM = "runTab";

interface RunTabInput {
  hasTrials: boolean;
  optimizationsLoading: boolean;
  selfImprovementOpen: boolean;
  backed: boolean;
  showReportTab: boolean;
}

/**
 * The open tab lives in `?runTab=` (the workspace keeps its own in `?tab=`),
 * so a reload or a shared link lands on it. Test runs is the bare URL; a tab
 * this run doesn't offer falls back to it.
 */
export function useRunTab({
  hasTrials,
  optimizationsLoading,
  selfImprovementOpen,
  backed,
  showReportTab,
}: RunTabInput) {
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const linkedTab = searchParams.get(RUN_TAB_PARAM);
  // A Trials link waits on its tab while the runs load, instead of opening Test
  // runs and then jumping. A closed beta keeps the tab disabled, so not offered.
  const showTrials =
    hasTrials || (optimizationsLoading && linkedTab === "trials");
  const offered: Record<string, boolean> = {
    tasks: true,
    trials: showTrials && selfImprovementOpen,
    analytics: true,
    evaluate: backed,
    insights: backed,
    report: showReportTab,
    logs: true,
  };
  const tab = linkedTab && offered[linkedTab] ? linkedTab : "tasks";
  const setTab = (next: string) =>
    setSearchParams(
      (current) => {
        const params = new URLSearchParams(current);
        if (next === "tasks") params.delete(RUN_TAB_PARAM);
        else params.set(RUN_TAB_PARAM, next);
        return params;
      },
      { replace: true, state: location.state },
    );
  return { tab, setTab, showTrials };
}
