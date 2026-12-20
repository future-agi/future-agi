import { useCallback, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { hasBlockingPreflightCheck } from "src/api/simulate-environments/preflightChecks";
import { useRuntimePreflight } from "src/api/simulate-environments/useRuntimePreflight";
import { prepareSourceForBuild } from "src/sections/simulate/environments/hooks/prepareSourceForBuild";
import { keyGate } from "src/sections/simulate/environments/panels/keyGate";

export default function useConnectPreflight() {
  const preflight = useRuntimePreflight();
  const { mutate, reset: resetPreflight } = preflight;
  const [preparing, setPreparing] = useState(false);
  const runSeq = useRef(0);

  const run = useCallback(
    async (source) => {
      const seq = (runSeq.current += 1);
      setPreparing(true);
      let prepared;
      try {
        prepared = await prepareSourceForBuild(source);
      } catch (e) {
        if (seq === runSeq.current) {
          setPreparing(false);
          enqueueSnackbar(errorMessage(e), { variant: "error" });
        }
        return;
      }
      if (seq !== runSeq.current) return;
      setPreparing(false);
      mutate({
        draft: prepared.draft,
        credentialValues: prepared.credentialValues,
      });
    },
    [mutate],
  );

  const reset = useCallback(() => {
    runSeq.current += 1;
    setPreparing(false);
    resetPreflight();
  }, [resetPreflight]);

  const status =
    preparing || preflight.isPending
      ? "running"
      : preflight.error
        ? "error"
        : preflight.data
          ? "done"
          : "idle";

  const keys = status === "done" ? keyGate(preflight.data) : null;
  const ready =
    preflight.data?.ready_to_submit === true &&
    !hasBlockingPreflightCheck(preflight.data) &&
    Boolean(keys?.proceed) &&
    (keys?.unchecked?.length ?? 0) === 0;

  return {
    status,
    result: preflight.data,
    error: preflight.error,
    ready,
    keys,
    run,
    reset,
  };
}
