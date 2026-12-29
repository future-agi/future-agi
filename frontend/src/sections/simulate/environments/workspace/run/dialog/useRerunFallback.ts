import { useEffect, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import type { InitialPicks, Split } from "./runDialog.types";
import type useCheckedPlan from "./useCheckedPlan";
import type useRunVersions from "./useRunVersions";
import { PICKABLE } from "./useRunVersions";

/**
 * A re-run opens on its run's versions. Those that can't run now give way to the defaults: only the agent's when just
 * that one can't, else all of them and the split.
 */
export default function useRerunFallback({
  initialPicks,
  versions,
  checkedPlan,
  setSplit,
}: {
  initialPicks?: InitialPicks;
  versions: ReturnType<typeof useRunVersions>;
  checkedPlan: ReturnType<typeof useCheckedPlan>;
  setSplit: Dispatch<SetStateAction<Split | null>>;
}) {
  const { versioned, data, versionsReady, options, overrides, setOverrides } =
    versions;
  const { plan, planWanted, refusedPlan } = checkedPlan;
  // A re-run's versions: "checking" until their plan resolves, "fellBack" to the defaults when they can't run now.
  // With versioning off there are none to check, though the run may carry the ones it had.
  const [rerun, setRerun] = useState<"checking" | "fellBack" | "done">(() =>
    versioned && PICKABLE.some((piece) => initialPicks?.[piece])
      ? "checking"
      : "done",
  );
  // Only the re-run's agent version fell back; its other versions are kept.
  const [agentFellBack, setAgentFellBack] = useState(false);

  useEffect(() => {
    if (rerun !== "checking" || !data || !versionsReady) return;
    const stale = PICKABLE.filter(
      (piece) =>
        overrides[piece] &&
        !options[piece].some((one) => one.id === overrides[piece]),
    );
    const agentRefused =
      refusedPlan?.error === "version_not_pickable" &&
      refusedPlan?.piece === "agent" &&
      Boolean(overrides.agent);
    if (agentRefused && !stale.includes("agent")) stale.push("agent");
    if (stale.length === 1 && stale[0] === "agent") {
      // The environment and scenario versions are still checked together.
      setOverrides(({ agent, ...kept }) => kept);
      setAgentFellBack(true);
    } else if (stale.length || refusedPlan) {
      setOverrides({});
      setSplit(null);
      setAgentFellBack(false);
      setRerun("fellBack");
    } else if (plan.data || plan.isError || !planWanted) {
      // A plan that failed on the server keeps the re-run's versions.
      setRerun(agentFellBack ? "fellBack" : "done");
    }
  }, [
    rerun,
    versionsReady,
    data,
    options,
    overrides,
    setOverrides,
    setSplit,
    agentFellBack,
    refusedPlan,
    plan.data,
    plan.isError,
    planWanted,
  ]);

  return { rerun, agentFellBack, settleRerun: () => setRerun("done") };
}
