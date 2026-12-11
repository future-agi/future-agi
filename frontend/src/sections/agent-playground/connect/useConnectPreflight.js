import { useCallback, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { useRuntimePreflight } from "src/api/simulate-environments/useRuntimePreflight";
import { prepareSourceForBuild } from "src/sections/simulate/environments/hooks/prepareSourceForBuild";

const KEY_CHECKS = new Set([
  "credentials_present",
  "credentials_valid",
  "connected_agent_keys",
]);

const isKeyProbe = (probe) => {
  const provider = String(probe?.provider || "");
  return !provider.endsWith("_target") && provider !== "livekit_routing";
};

export const uncheckedKeys = (result) => {
  if (!result || result.ready_to_submit === true) return null;
  const failed = (result.checks || []).filter(
    (item) => item.status === "failed",
  );
  if (!failed.length || !failed.every((item) => KEY_CHECKS.has(item.id))) {
    return null;
  }
  const probed = (result.credentials?.probe || [])
    .filter((probe) => !probe.ok && isKeyProbe(probe))
    .flatMap((probe) => probe.aliases || []);
  return [
    ...new Set([...failed.flatMap((item) => item.missing || []), ...probed]),
  ];
};

export const hasRejectedKeys = (result) =>
  Boolean(
    result &&
      result.ready_to_submit !== true &&
      (result.credentials?.probe || []).some(
        (probe) => !probe.ok && isKeyProbe(probe) && probe.retryable === false,
      ),
  );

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

  const ready = preflight.data?.ready_to_submit === true;
  const keysUnchecked =
    status === "done" ? uncheckedKeys(preflight.data) : null;
  const keysRejected =
    status === "done" &&
    Boolean(keysUnchecked) &&
    hasRejectedKeys(preflight.data);

  return {
    status,
    result: preflight.data,
    error: preflight.error,
    ready,
    keysUnchecked,
    keysRejected,
    run,
    reset,
  };
}
