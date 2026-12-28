import {
  startTransition,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { hasBlockingPreflightCheck } from "src/api/simulate-environments/preflightChecks";
import { useRuntimePreflight } from "src/api/simulate-environments/useRuntimePreflight";
import { useBuildEnvironment } from "src/api/simulate-environments/environments";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { useEnvironmentsStore } from "../store/useEnvironmentsStore";
import { prepareSourceForBuild } from "./prepareSourceForBuild";
import {
  clampParallelism,
  isParallelismOverLimit,
} from "../parallelism.constants";
import { useCreditExhaustion } from "src/hooks/use-credit-exhaustion";
import useBuildSources from "../buildDrawer/forms/shared/useBuildSources";
import { REPLACES_PARAM, clearBuildDrafts } from "../buildDrawer/buildDraft";
import { takeReturnToTopic } from "../workspace/returnToTopic";
import {
  agentOfCreateError,
  heldByAgent,
  splitByOrigin,
  valuesFromCreateError,
  valuesFromPreflight,
} from "../buildDrawer/forms/refusedValues";
import { keyGate } from "../panels/keyGate";
import {
  classifyErrorReason,
  classifySourceKind,
  trackBuildPreflightCompleted,
  trackBuildSourcePrepared,
  trackBuildSubmitted,
} from "../buildDrawer/buildTelemetry";

const sourceIdentity = (draft) =>
  JSON.stringify(
    Object.fromEntries(
      Object.entries(draft ?? {}).filter(
        ([key]) =>
          key !== "secretFiles" &&
          key !== "secret_refs" &&
          key !== "parallelism",
      ),
    ),
  );

/**
 * The inline build machine shared by every Build environment drawer form. A
 * form calls:
 *   - `runPreflight(source)` when the user clicks "Run preflight" — POSTs hosted
 *     preflight with the source's credential values (write-only); the
 *     credential report feeds the form's preflight result.
 *   - `resetPreflight()` on any form edit — a green result for one source must
 *     never build a different one.
 *   - `commitBuild()` on "Build environment" (only enabled once `canCommit`)
 *     — creates the real harness job and navigates straight to the environment
 *     workspace (`/environments/:jobId`), which hosts the build experience and
 *     then becomes the live workspace. There is no separate /build page.
 */
export default function usePanelBuild() {
  const navigate = useNavigate();
  const setDraft = useEnvironmentsStore((s) => s.setDraft);
  const preflight = useRuntimePreflight();
  const preflightRef = useRef(preflight);
  preflightRef.current = preflight;
  const build = useBuildEnvironment();
  const sources = useBuildSources();
  const {
    exhaustionError,
    handleError: handleCreditError,
    handleUpgradeClick,
    handleDismiss,
  } = useCreditExhaustion({
    feature: "hosted_harness",
    openUpgradeInNewTab: true,
  });
  // The create POST is a real network step, so the CTA shows a pending state
  // through it and the guard blocks a second submit until it resolves.
  const [committing, setCommitting] = useState(false);
  const commitInFlight = useRef(false);
  // The redacted draft of the last successful run — reused verbatim at commit so
  // the built job is the one that passed preflight.
  const [prepared, setPrepared] = useState(null);
  // The credential values that run checked, sent again with the create. Held in a
  // ref only, never in the draft or the persisted store.
  const heldValues = useRef(null);
  // One idempotency key per checked build, kept across a failed create, so a
  // retry replays the job the failed attempt may already have made.
  const buildKey = useRef(null);
  const submittedSourceSelection = useRef(null);
  const lastSource = useRef(null);
  const typedValues = useRef({});
  const typedBase = useRef({});
  const typedSource = useRef(null);
  const typedFiles = useRef([]);
  const [sentNames, setSentNames] = useState([]);
  const buildAfterCheck = useRef(false);
  const [createRefusal, setCreateRefusal] = useState([]);
  const [refusedAgentId, setRefusedAgentId] = useState(null);
  // prepareSourceForBuild is async, so there is a window between the click and
  // the mutation. `preparing` disables the trigger through it; `runSeq`
  // supersedes a run still in flight when the user edits or re-runs — without it
  // a stale run would resolve and mutate the source the user just changed.
  const [preparing, setPreparing] = useState(false);
  const runSeq = useRef(0);
  const [parallelismInput, setParallelismInput] = useState("1");
  const parallelism = clampParallelism(parallelismInput);
  // Preflight answers per form (the agent type sizes the sandbox), so the field
  // stays editable until this form's preflight says no. null until it answers.
  const answered = preflight.data?.parallelism_enabled;
  const parallelismEnabled = typeof answered === "boolean" ? answered : null;

  const dropStaleTyped = useCallback((draft, formValues) => {
    const identity = sourceIdentity(draft);
    if (typedSource.current !== null && typedSource.current !== identity) {
      typedValues.current = {};
      typedBase.current = {};
      typedFiles.current = [];
    }
    Object.keys(typedValues.current).forEach((name) => {
      if (!(name in typedBase.current)) {
        typedBase.current[name] = formValues[name];
      } else if (typedBase.current[name] !== formValues[name]) {
        delete typedValues.current[name];
        delete typedBase.current[name];
      }
    });
    typedSource.current =
      Object.keys(typedValues.current).length || typedFiles.current.length
        ? identity
        : null;
  }, []);

  const runPreflight = useCallback(
    async (source) => {
      const seq = (runSeq.current += 1);
      lastSource.current = source;
      setCreateRefusal([]);
      setRefusedAgentId(null);
      setPreparing(true);
      let result;
      const fileNames = new Set(
        typedFiles.current.map((file) => file.environment_name),
      );
      const secretFiles = typedFiles.current.length
        ? [
            ...(source?.secretFiles ?? []).filter(
              (file) => !fileNames.has(file?.environment_name),
            ),
            ...typedFiles.current,
          ]
        : source?.secretFiles;
      try {
        result = await prepareSourceForBuild({
          ...source,
          ...(secretFiles ? { secretFiles } : {}),
          parallelism,
        });
      } catch (e) {
        if (seq === runSeq.current) {
          buildAfterCheck.current = false;
          setPreparing(false);
          const { failureClass } = classifyErrorReason(e);
          trackBuildSourcePrepared({
            status: "rejected",
            sourceKind: classifySourceKind(source),
            reasonCode: failureClass,
          });
          enqueueSnackbar(errorMessage(e), { variant: "error" });
        }
        return;
      }
      // Superseded by an edit (resetPreflight) or a newer run meanwhile.
      if (seq !== runSeq.current) return;
      setPreparing(false);
      trackBuildSourcePrepared({
        status: "accepted",
        sourceKind: classifySourceKind(result.draft ?? source),
      });
      dropStaleTyped(result.draft, result.credentialValues);
      // Only the redacted draft is staged for build; the raw credentialValues
      // ride the preflight and create requests (write-only) and are never persisted.
      setPrepared(result.draft);
      const credentialValues = {
        ...result.credentialValues,
        ...typedValues.current,
      };
      setSentNames(Object.keys(credentialValues));
      const buildValues =
        result.buildCredentialValues ?? result.credentialValues;
      heldValues.current =
        buildValues === result.credentialValues
          ? credentialValues
          : buildValues;
      buildKey.current = harnessIdempotencyKey();
      submittedSourceSelection.current = null;
      preflight.mutate({
        draft: result.draft,
        credentialValues,
      });
    },
    [preflight, parallelism, dropStaleTyped],
  );

  const resetPreflight = useCallback(() => {
    // Invalidate any in-flight run so its late resolve can't re-green a source
    // that has since changed.
    runSeq.current += 1;
    setPreparing(false);
    setCreateRefusal([]);
    setRefusedAgentId(null);
    buildAfterCheck.current = false;
    const latest = preflightRef.current;
    if (latest.data || latest.error || latest.isPending) latest.reset();
    setPrepared(null);
    setSentNames([]);
    heldValues.current = null;
    buildKey.current = null;
  }, []);

  const setParallelism = useCallback(
    (value) => {
      setParallelismInput(String(value ?? ""));
      resetPreflight();
    },
    [resetPreflight],
  );

  const commitBuild = useCallback(() => {
    if (
      !prepared ||
      !keyGate(preflight.data).proceed ||
      hasBlockingPreflightCheck(preflight.data) ||
      !preflight.data?.credentials ||
      sources.blocked ||
      committing ||
      commitInFlight.current
    )
      return;
    commitInFlight.current = true;
    const agentName = preflight.data.credentials.probe?.find(
      (p) => p.ok && p.target_name,
    )?.target_name;
    const draft = {
      ...(parallelismEnabled !== false
        ? prepared
        : { ...prepared, parallelism: 1 }),
      ...(agentName ? { agentName } : {}),
    };
    // Keep the passing draft in the persisted slot so the panel form rehydrates
    // on a back-navigation; the create call below is what actually builds it.
    setDraft(draft);
    setCommitting(true);
    const signature = JSON.stringify(sources.selection ?? null);
    if (
      submittedSourceSelection.current !== null &&
      submittedSourceSelection.current !== signature
    ) {
      buildKey.current = harnessIdempotencyKey();
    }
    submittedSourceSelection.current = signature;
    build.mutate(
      {
        draft,
        credentialValues: heldValues.current || {},
        idempotencyKey: buildKey.current,
        sourceSelection: sources.selection,
      },
      {
        onSuccess: ({ envId, skipped }) => {
          heldValues.current = null;
          buildKey.current = null;
          // A skipped (un-preflightable) draft never reaches here — preflight
          // rejects it before ready_to_submit — but guard rather than route to an
          // id the workspace can't resolve.
          if (skipped || !envId) {
            setCommitting(false);
            trackBuildSubmitted({
              status: "skipped",
              sourceKind: classifySourceKind(draft),
              failureClass: "unbuildable_source",
            });
            enqueueSnackbar("This source can't be built yet.", {
              variant: "error",
            });
            return;
          }
          trackBuildSubmitted({
            status: "submitted",
            envId,
            sourceKind: classifySourceKind(draft),
            parallelism: draft.parallelism,
          });
          clearBuildDrafts();
          takeReturnToTopic(envId);
          // New build on a stopped build passes the stopped one on, so its page can offer to delete it.
          const replaces = new URLSearchParams(window.location.search).get(
            REPLACES_PARAM,
          );
          const detail = paths.dashboard.simulate.environments.detail(envId);
          // A transition keeps this page, drawer included, until the
          // environment page has loaded: a plain navigate suspends the page
          // behind a loader but leaves the portalled drawer on top of it.
          startTransition(() =>
            navigate(
              replaces
                ? `${detail}?${REPLACES_PARAM}=${encodeURIComponent(replaces)}`
                : detail,
            ),
          );
        },
        // A create failure (e.g. the sandbox is unavailable) must surface, not
        // silently strand the user on the form.
        onError: (error) => {
          setCommitting(false);
          const { failureClass, httpStatus } = classifyErrorReason(error);
          const refused = valuesFromCreateError(error);
          if (refused.length) {
            trackBuildSubmitted({
              status: "failed",
              sourceKind: classifySourceKind(draft),
              failureClass: "refused_values",
              httpStatus,
            });
            setCreateRefusal(refused);
            setRefusedAgentId(agentOfCreateError(error));
            return;
          }
          if (handleCreditError(error)) {
            trackBuildSubmitted({
              status: "failed",
              sourceKind: classifySourceKind(draft),
              failureClass: "credit_exhaustion",
              httpStatus,
            });
            return;
          }
          trackBuildSubmitted({
            status: "failed",
            sourceKind: classifySourceKind(draft),
            failureClass,
            httpStatus,
          });
          enqueueSnackbar(errorMessage(error), { variant: "error" });
        },
        onSettled: () => {
          commitInFlight.current = false;
        },
      },
    );
  }, [
    prepared,
    preflight.data,
    committing,
    parallelismEnabled,
    setDraft,
    build,
    navigate,
    handleCreditError,
    sources.blocked,
    sources.selection,
  ]);

  const updateValues = useCallback(
    ({ values = {}, files = [] }) => {
      if (!lastSource.current) return;
      typedValues.current = { ...typedValues.current, ...values };
      const replaced = new Set(files.map((file) => file.environment_name));
      typedFiles.current = [
        ...typedFiles.current.filter(
          (file) => !replaced.has(file.environment_name),
        ),
        ...files,
      ];
      buildAfterCheck.current = createRefusal.length > 0;
      runPreflight(lastSource.current);
    },
    [createRefusal.length, runPreflight],
  );

  useEffect(() => {
    if (!buildAfterCheck.current || preflight.isPending || preparing) return;
    if (keyGate(preflight.data).proceed && preflight.data?.credentials) {
      buildAfterCheck.current = false;
      commitBuild();
    } else if (preflight.data || preflight.error) {
      buildAfterCheck.current = false;
    }
  }, [
    preflight.data,
    preflight.error,
    preflight.isPending,
    preparing,
    commitBuild,
  ]);

  const agentKeysSaved = useCallback(() => {
    if (!lastSource.current) return;
    buildAfterCheck.current = createRefusal.length > 0;
    runPreflight(lastSource.current);
  }, [createRefusal.length, runPreflight]);

  const refusedRows = createRefusal.length
    ? createRefusal
    : valuesFromPreflight(preflight.data);
  const keysAgentId = createRefusal.length
    ? refusedAgentId
    : preflight.data?.agent_definition_id ?? null;
  const agentHeld = createRefusal.length
    ? createRefusal.map((row) => row.name)
    : heldByAgent(preflight.data);
  const { formRows, agentRows } = keysAgentId
    ? splitByOrigin(refusedRows, sentNames, agentHeld)
    : { formRows: refusedRows, agentRows: [] };

  const keys = preflight.data ? keyGate(preflight.data) : null;
  const hasBlock = hasBlockingPreflightCheck(preflight.data);
  const passed = preflight.data?.ready_to_submit === true && !hasBlock;
  const canCommit =
    !createRefusal.length &&
    !(
      parallelismEnabled !== false && isParallelismOverLimit(parallelismInput)
    ) &&
    !hasBlock &&
    Boolean(keys?.proceed) &&
    !!preflight.data?.credentials;

  const lastTrackedPreflight = useRef(null);
  useEffect(() => {
    if (preparing || preflight.isPending || (!prepared && !lastSource.current))
      return;
    const settled = preflight.error || preflight.data;
    if (!settled || lastTrackedPreflight.current === settled) return;
    lastTrackedPreflight.current = settled;
    trackBuildPreflightCompleted({
      data: preflight.data,
      error: preflight.error,
      keys,
      canCommit,
      sourceKind: classifySourceKind(prepared ?? lastSource.current),
    });
  }, [
    preparing,
    preflight.isPending,
    preflight.data,
    preflight.error,
    keys,
    canCommit,
    prepared,
  ]);

  const status =
    preparing || preflight.isPending
      ? "running"
      : preflight.error
        ? "error"
        : preflight.data
          ? "done"
          : "idle";

  return {
    status,
    sources,
    result: preflight.data,
    readyToSubmit: canCommit && passed,
    canCommit,
    keys,
    committing,
    parallelism,
    parallelismInput,
    parallelismEnabled,
    admittedParallelism: preflight.data?.effective_parallelism,
    setParallelism,
    error: preflight.error,
    runPreflight,
    resetPreflight,
    commitBuild,
    valuesToFix: formRows,
    agentValuesToFix: agentRows,
    valuesRefusedAtBuild: createRefusal.length > 0,
    updateValues,
    keysAgentId: agentRows.length ? keysAgentId : null,
    agentKeysSaved,
    creditExhaustion: {
      error: exhaustionError,
      onUpgrade: handleUpgradeClick,
      onDismiss: handleDismiss,
    },
  };
}
