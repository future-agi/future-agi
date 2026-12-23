import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { clampParallelism } from "../../../parallelism.constants";
import { uiOnlyText } from "../../../uiOnlyText";

const SAMPLE_PREFLIGHT_MS = 900;

/**
 * The build state of a UI-only form, shaped like usePanelBuild so the form
 * switches to the real hook the day its API lands. Preflight returns
 * `sampleChecks` as passed checks; "building" only says it isn't wired.
 */
export function useUiOnlyBuild(
  sampleChecks: { label: string; detail: string }[] = [],
) {
  const [status, setStatus] = useState("idle");
  const [parallelismInput, setParallelismInput] = useState("1");
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);
  const resetPreflight = () => {
    clearTimeout(timer.current);
    setStatus("idle");
  };
  const done = status === "done";
  return {
    status,
    result: done
      ? {
          ready_to_submit: true,
          credentials: {
            scanned_files: 0,
            detected_connectors: [],
            requirements: sampleChecks.map((c) => ({
              environment_name: c.label,
              purpose: c.detail,
              required: true,
              status: "configured",
            })),
            credential_choices: [],
            probe: [],
          },
        }
      : null,
    error: null,
    readyToSubmit: done,
    canCommit: done,
    committing: false,
    parallelism: clampParallelism(parallelismInput),
    parallelismInput,
    parallelismEnabled: true,
    admittedParallelism: undefined,
    setParallelism: (v: string) => {
      setParallelismInput(String(v ?? ""));
      resetPreflight();
    },
    runPreflight: () => {
      setStatus("running");
      timer.current = setTimeout(() => setStatus("done"), SAMPLE_PREFLIGHT_MS);
    },
    resetPreflight,
    commitBuild: () =>
      enqueueSnackbar(
        uiOnlyText(
          "UI only: building from this flow isn't wired to the API yet.",
          "Building from this flow isn't available yet.",
        ),
        { variant: "info" },
      ),
    creditExhaustion: { error: null, onUpgrade: () => {}, onDismiss: () => {} },
  };
}
