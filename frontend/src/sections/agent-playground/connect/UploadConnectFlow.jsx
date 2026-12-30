import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import { Box, Button, Stack, Typography } from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import {
  useAgentScan,
  useStopReplacedScan,
  useConnectAgent,
  useStartScan,
} from "src/api/agents/agentConnect";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import RunWithAlk from "src/sections/simulate/environments/buildDrawer/forms/shared/RunWithAlk";
import { DEFAULT_BUNDLE_PATH } from "src/sections/simulate/environments/buildDrawer/forms/shared/runWithAlk.constants";
import {
  FormFooter,
  PreflightRow,
  SourceLine,
} from "src/sections/simulate/environments/buildDrawer/forms/formBits";
import {
  BTN_SX,
  FILL_SX,
} from "src/sections/simulate/environments/buildDrawer/drawerStyles";
import DisabledReason from "src/sections/simulate/environments/components/DisabledReason";
import KeysNotChecked from "src/sections/simulate/environments/components/KeysNotChecked";
import {
  DISABLED_FALLBACK,
  NAME_FIRST_REASON,
} from "src/sections/common/agents/preflightCopy";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import { AgentDetails, FoundAgents } from "./ConnectAgentSteps";
import EntryPicker from "src/sections/common/agents/EntryPicker";
import {
  UPLOAD_ENTRY_HELP,
  entryError,
  entryOptionsOf,
  pickedEntry,
} from "src/sections/common/agents/entryFile";
import useSoleAgentPick from "./useSoleAgentPick";
import { TextLink } from "./connectBits";
import {
  choiceNames,
  choicesPayload,
  mergeChoices,
} from "src/sections/common/agents/envChoices";
import {
  clearConnectDraft,
  credentialFileRefs,
  credentialsOf,
  draftHasProgress,
  preflightMissingFileNames,
  preflightMissingNames,
  mergeEnvSources,
  preflightEnvSources,
  preflightRejectedNames,
  preflightChoiceGroups,
  preflightRequiredNames,
  readConnectDraft,
  saveConnectDraft,
  selectionKey,
  shownEnvValues,
} from "./connectDraft";
import { UPLOAD_SOURCE } from "./connectSources";
import { ACTION_SX } from "./connectStyles";
import useConnectPreflight from "./useConnectPreflight";
import FolderUploadField from "./FolderUploadField";
import { ZIP_KIND, kindOf } from "src/sections/common/agents/uploadKind";
import ConnectTracingProjectLine from "./ConnectTracingProjectLine";
import {
  PROJECT_KEPT_ON_RECONNECT,
  parseProjectLinkConflict,
  tracingProjectRequestFields,
} from "../connected/detail/autoTracerCatalog";

const WHOLE_UPLOAD = "Connect the uploaded folder anyway";
const VIEWER_CONNECT_LOCK = "You don't have permission to connect agents.";
const VIEWER_UPLOAD_LOCK =
  "You don't have permission to upload or connect agents.";

const defaultName = (picked, folder) =>
  folder?.uploadedName || folder?.name || picked?.name || "";

const NO_REQUIRED = { key: "", names: [] };
const NO_FEEDBACK = { key: "", missing: [], missingFiles: [], rejected: [] };

const stageOf = (saved) => (saved === "details" ? "details" : "pick");

/**
 * Connect an agent from a folder in two steps. Pick: upload it, the agents in
 * it are listed below, pick one and continue. Details: give it a name and its
 * values, connect. The agent page then shows it being read. A reload comes back
 * to the same step; the upload is never sent twice.
 */
export default function UploadConnectFlow({
  onComplete,
  onConnected,
  onBusyChange,
  onSourceKind,
  draftKey,
  prefillProjectId: prefillProjectIdProp = null,
  prefillProjectName: prefillProjectNameProp = null,
  showLocalAlk = false,
}) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const prefillProjectId =
    prefillProjectIdProp || searchParams.get("projectId") || null;
  const prefillProjectName =
    prefillProjectNameProp || searchParams.get("projectName") || null;
  const { enqueueSnackbar } = useSnackbar();
  const { canEdit: canConnect } = useSimulationAccess();
  const keepsDraft = !onComplete || !!draftKey;
  const [draft] = useState(
    () => (keepsDraft && readConnectDraft(UPLOAD_SOURCE, draftKey)) || {},
  );
  const [folder, setFolder] = useState(draft.folder || null);
  const [sourceKind, setSourceKind] = useState(() => kindOf(draft.folder));
  const [uploading, setUploading] = useState(false);
  const shownKind = folder || uploading ? sourceKind : null;
  useEffect(() => {
    onSourceKind?.(shownKind);
  }, [shownKind, onSourceKind]);
  const [stage, setStage] = useState(
    draft.scanId ? stageOf(draft.stage) : "pick",
  );
  const [scanId, setScanId] = useState(draft.scanId || null);
  const [picked, setPicked] = useState(draft.picked || null);
  const [manual, setManual] = useState(!!draft.manual);
  const [entryPick, setEntryPick] = useState(draft.entryPick || null);
  const [name, setName] = useState(draft.name || "");
  const [named, setNamed] = useState(draft.named || null);
  const [held, setHeld] = useState(null);
  const [preflightRequired, setPreflightRequired] = useState(NO_REQUIRED);
  const [preflightFeedback, setPreflightFeedback] = useState(NO_FEEDBACK);
  const [scanFailed, setScanFailed] = useState(null);
  const scannedFor = useRef(draft.scanId ? draft.folder?.sourceId : null);
  const [tracingProject, setTracingProject] = useState(() =>
    prefillProjectId
      ? {
          mode: "existing",
          projectId: prefillProjectId,
          existingName: prefillProjectName || undefined,
        }
      : draft.tracingProject || { mode: "create", projectName: "" },
  );
  const [projectConflict, setProjectConflict] = useState(null);
  const startScan = useStartScan();
  const scan = useAgentScan(scanId);
  const stopScan = useStopReplacedScan(scanId);
  const connect = useConnectAgent();
  useEffect(() => {
    onBusyChange?.(connect.isPending);
    return () => onBusyChange?.(false);
  }, [connect.isPending, onBusyChange]);
  const connecting = useRef(false);
  const check = useConnectPreflight();
  const backToPick = () => {
    check.reset();
    setPreflightRequired(NO_REQUIRED);
    setPreflightFeedback(NO_FEEDBACK);
    setStage("pick");
  };

  useEffect(() => {
    if (!keepsDraft) return;
    const next = {
      stage,
      folder,
      scanId,
      picked,
      manual,
      entryPick,
      name,
      named,
      tracingProject,
    };
    if (draftHasProgress(next)) {
      saveConnectDraft(next, UPLOAD_SOURCE, draftKey);
    } else {
      clearConnectDraft(UPLOAD_SOURCE, draftKey);
    }
  }, [
    keepsDraft,
    draftKey,
    stage,
    folder,
    scanId,
    picked,
    manual,
    entryPick,
    name,
    named,
    tracingProject,
  ]);

  const source = folder?.sourceId
    ? { kind: "archive", archive_artifact_id: folder.sourceId }
    : null;

  const forgetUpload = (next) => {
    setFolder(next);
    if (next) setSourceKind(kindOf(next));
    setScanFailed(null);
    setScanId(null);
    setPicked(null);
    setManual(false);
    setHeld(null);
  };

  const uploadingChanged = (busy, kind) => {
    setUploading(busy);
    if (!busy) return;
    if (kind) setSourceKind(kind);
    forgetUpload(null);
  };

  const sourceId = folder?.sourceId || null;
  const currentUpload = useRef(sourceId);
  useEffect(() => {
    currentUpload.current = sourceId;
  }, [sourceId]);

  const findAgents = () => {
    const scanning = sourceId;
    scannedFor.current = scanning;
    setScanFailed(null);
    setScanId(null);
    setPicked(null);
    setManual(false);
    startScan.mutate(source, {
      onSuccess: (data) => {
        if (currentUpload.current !== scanning) {
          stopScan(data.id);
          return;
        }
        setScanId(data.id);
      },
      onError: (e) => {
        if (currentUpload.current !== scanning) return;
        setScanFailed(errorMessage(e));
      },
    });
  };
  const findAgentsNow = useRef(findAgents);
  findAgentsNow.current = findAgents;
  useEffect(() => {
    if (stage !== "pick" || !sourceId || uploading || !canConnect) return;
    if (scannedFor.current === sourceId) return;
    findAgentsNow.current();
  }, [stage, sourceId, uploading, canConnect]);

  useSoleAgentPick({
    scan: scanId ? scan.data : null,
    scanId,
    picked,
    manual,
    onPick: setPicked,
    settledScanId: draft.picked || draft.manual ? draft.scanId || null : null,
  });

  const envNames = manual ? [] : picked?.envNames || [];
  const scanRequiredEnvNames = manual ? [] : picked?.requiredEnvNames || [];
  const scanRequiredEnvChoices = choicesPayload(
    manual ? [] : picked?.requiredEnvChoices,
  );
  const scanEntry = manual ? "" : picked?.entry || "";
  const entryOptions = manual ? [] : entryOptionsOf(picked);
  const entryKey = JSON.stringify([scanId, manual, picked?.name, scanEntry]);
  const typedEntry = entryPick?.key === entryKey ? entryPick.path : scanEntry;
  const chosenEntry = pickedEntry(typedEntry, scanEntry);
  const entryProblem = entryError(typedEntry, { options: entryOptions });
  const selection = selectionKey(source, scanId, scanEntry, manual);
  useEffect(() => {
    if (!check.result) return;
    const found = preflightRequiredNames(check.result);
    if (found.length) {
      setPreflightRequired((prev) => ({
        key: selection,
        names: [
          ...new Set([...(prev.key === selection ? prev.names : []), ...found]),
        ],
      }));
    }
    setPreflightFeedback({
      key: selection,
      missing: preflightMissingNames(check.result),
      missingFiles: preflightMissingFileNames(check.result),
      rejected: preflightRejectedNames(check.result),
    });
  }, [check.result, selection]);
  const rememberedRequired =
    preflightRequired.key === selection ? preflightRequired.names : [];
  const requiredEnvNames = [
    ...new Set([
      ...scanRequiredEnvNames,
      ...rememberedRequired,
      ...preflightRequiredNames(check.result),
    ]),
  ];
  const missingEnvNames = [
    ...new Set([
      ...(preflightFeedback.key === selection ? preflightFeedback.missing : []),
      ...preflightMissingNames(check.result),
    ]),
  ];
  const missingFileNames = [
    ...new Set([
      ...(preflightFeedback.key === selection
        ? preflightFeedback.missingFiles
        : []),
      ...preflightMissingFileNames(check.result),
    ]),
  ];
  const rejectedEnvNames = [
    ...new Set([
      ...(preflightFeedback.key === selection
        ? preflightFeedback.rejected
        : []),
      ...preflightRejectedNames(check.result),
    ]),
  ];
  const allEnvNames = [
    ...new Set([
      ...envNames,
      ...requiredEnvNames,
      ...choiceNames(
        mergeChoices(
          scanRequiredEnvChoices,
          preflightChoiceGroups(check.result),
        ),
      ),
    ]),
  ];
  const credentials = credentialsOf(held, selection);
  const credentialFileMissing =
    missingFileNames.length > 0 && credentials.secretFiles.length === 0;
  const checkedInputs = JSON.stringify([
    selection,
    chosenEntry,
    name,
    credentials.values,
    credentials.extra,
    credentials.secretFiles,
  ]);
  const resetCheck = check.reset;
  useEffect(() => {
    resetCheck();
  }, [checkedInputs, resetCheck]);
  const checkSource = () => ({
    kind: "upload",
    folderName: folder?.name || "",
    entry: chosenEntry,
    archive_artifact_id: folder?.sourceId,
    displayName: name.trim(),
    envValues: shownEnvValues(credentials, allEnvNames),
    ...(credentials.secretFiles.length
      ? { secretFiles: credentials.secretFiles }
      : {}),
  });

  const toDetails = () => {
    if (!canConnect) return;
    if (onComplete) {
      onComplete({
        source,
        folderName: folder?.name || "",
        sourceKind: folder ? kindOf(folder) : sourceKind,
        entry: chosenEntry,
        entryOptions,
        envNames,
        requiredEnvNames: scanRequiredEnvNames,
        requiredEnvChoices: scanRequiredEnvChoices,
        name: defaultName(manual ? null : picked, folder),
      });
      return;
    }
    if (named !== selection) {
      setName(defaultName(manual ? null : picked, folder));
      setNamed(selection);
    }
    setStage("details");
  };

  const projectMissing =
    tracingProject?.mode === "existing" && !tracingProject.projectId;
  const connectable = check.keys ? check.keys.proceed : check.ready;
  const readyToConnect = check.ready && connectable;

  const connectAgent = (confirmMove = false) => {
    if (!canConnect || connecting.current) return;
    connecting.current = true;
    setProjectConflict(null);
    const files = credentialFileRefs(credentials.secretFiles);
    connect.mutate(
      {
        ...source,
        ...(chosenEntry ? { entry: chosenEntry } : {}),
        name: name.trim(),
        env_values: shownEnvValues(credentials, allEnvNames),
        ...(requiredEnvNames.length
          ? { required_env_names: requiredEnvNames }
          : {}),
        ...(scanRequiredEnvChoices.length
          ? { required_env_choices: scanRequiredEnvChoices }
          : {}),
        ...(files.length ? { files } : {}),
        ...tracingProjectRequestFields(tracingProject, { confirmMove }),
      },
      {
        onSuccess: (data) => {
          clearConnectDraft(UPLOAD_SOURCE, draftKey);
          enqueueSnackbar(
            data.exists
              ? tracingProject?.mode === "none"
                ? PROJECT_KEPT_ON_RECONNECT
                : "This agent is already connected"
              : `${name.trim()} connected; we're reading it now`,
            { variant: data.exists ? "info" : "success" },
          );
          // Embedded drawers take the connected agent back instead of opening it.
          if (onConnected)
            onConnected({
              id: data.agent_id,
              name: name.trim(),
              modality: "text",
              source: "archive",
            });
          else navigate(`${CONNECTED_AGENTS_PATH}/${data.agent_id}/overview`);
        },
        onError: (e) => {
          const conflict = parseProjectLinkConflict(e);
          if (conflict) {
            setProjectConflict(conflict);
            return;
          }
          enqueueSnackbar(errorMessage(e), { variant: "error" });
        },
        onSettled: () => {
          connecting.current = false;
        },
      },
    );
  };

  const folderLine = (
    <>
      <SourceLine
        where={`${folder?.name || "Uploaded folder"}${chosenEntry ? ` · ${chosenEntry}` : ""}`}
        onChange={backToPick}
      />
      <EntryPicker
        value={typedEntry}
        onChange={(path) => setEntryPick({ key: entryKey, path })}
        options={entryOptions}
        error={entryProblem}
        helper={UPLOAD_ENTRY_HELP}
        disabled={connect.isPending}
      />
    </>
  );

  let body;
  let hint;
  let action;
  let actionDisabled;
  if (stage === "pick") {
    let found = null;
    if (scanFailed) {
      found = (
        <ErrorState
          title="Couldn't read the folder"
          detail={scanFailed}
          onRetry={findAgents}
          sx={{ py: 2 }}
          data-testid="scan-start-error"
        />
      );
    } else if (scanId && manual) {
      found = (
        <Stack spacing={1} data-testid="connect-whole-upload">
          <Typography sx={{ typography: "s1" }}>
            {`We connect ${folder?.name || "the upload"} as one agent and read it from the top of the folder.`}
          </Typography>
          <TextLink
            onClick={() => setManual(false)}
            sx={{ alignSelf: "flex-start" }}
          >
            Back to the agents we found
          </TextLink>
        </Stack>
      );
    } else if (scanId || (source && startScan.isPending)) {
      found = (
        <FoundAgents
          scan={scanId ? scan.data : null}
          scanId={scanId}
          sourceLabel={folder?.name || undefined}
          loadError={scanId && scan.isError ? scan.error : null}
          onRetry={() => scan.refetch()}
          picked={picked}
          onPick={setPicked}
          onManual={() => {
            setPicked(null);
            setManual(true);
          }}
          manualLabel={WHOLE_UPLOAD}
          failedManualLabel={WHOLE_UPLOAD}
          rootLabel="the whole folder"
        />
      );
    }
    body = (
      <>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Pick the folder with the agent&apos;s code, not a whole repository. We
          upload it once and list the agents in it.
        </Typography>
        <ViewerLock locked={!canConnect} title={VIEWER_UPLOAD_LOCK}>
          <FolderUploadField
            folder={folder}
            onUploaded={forgetUpload}
            onUploading={uploadingChanged}
            disabled={!canConnect || startScan.isPending}
            testId="connect-upload-dropzone"
          />
        </ViewerLock>
        {found}
        {showLocalAlk && <RunWithAlk path={DEFAULT_BUNDLE_PATH} />}
      </>
    );
    const ready = !!scanId && (manual || !!picked);
    actionDisabled = !ready || uploading || !canConnect;
    if (!canConnect) {
      hint = "You don't have permission to connect agents";
    } else if (uploading) {
      hint =
        sourceKind === ZIP_KIND ? "Uploading the ZIP" : "Uploading the folder";
    } else if (!source) {
      hint = "Choose a folder";
    } else if (!ready) {
      hint = "Pick the agent to connect";
    } else {
      hint = onComplete
        ? "Next: add its values"
        : "Next: name it and add its values";
    }
    action = (
      <ViewerLock locked={!canConnect} title={VIEWER_CONNECT_LOCK}>
        <Button
          size="medium"
          variant="contained"
          color="primary"
          disabled={actionDisabled}
          onClick={toDetails}
          endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={13} />}
          sx={{ ...BTN_SX, ...ACTION_SX }}
        >
          Continue
        </Button>
      </ViewerLock>
    );
  } else {
    body = (
      <>
        {folderLine}
        <AgentDetails
          name={name}
          onName={setName}
          envNames={envNames}
          requiredEnvNames={requiredEnvNames}
          missingEnvNames={missingEnvNames}
          rejectedEnvNames={rejectedEnvNames}
          envSources={mergeEnvSources(
            picked?.envSources,
            picked?.env_sources,
            preflightEnvSources(check.result),
          )}
          choiceGroups={preflightChoiceGroups(check.result)}
          requiredChoices={scanRequiredEnvChoices}
          values={credentials.values}
          onValue={(envName, value) => {
            setPreflightFeedback((prev) =>
              prev.key === selection && prev.rejected.includes(envName)
                ? {
                    ...prev,
                    rejected: prev.rejected.filter((n) => n !== envName),
                  }
                : prev,
            );
            setHeld((prev) => {
              const current = credentialsOf(prev, selection);
              return {
                ...current,
                values: { ...current.values, [envName]: value },
              };
            });
          }}
          extra={credentials.extra}
          onExtra={(extra) =>
            setHeld((prev) => ({ ...credentialsOf(prev, selection), extra }))
          }
          secretFiles={credentials.secretFiles}
          onSecretFiles={(next) =>
            setHeld((prev) => {
              const current = credentialsOf(prev, selection);
              const nextFiles =
                typeof next === "function" ? next(current.secretFiles) : next;
              return { ...current, secretFiles: nextFiles };
            })
          }
          credentialFileMissing={credentialFileMissing}
        />
        <ConnectTracingProjectLine
          agentName={name}
          agentKind="code"
          instrumentation={manual ? "none" : picked?.instrumentation || "none"}
          value={tracingProject}
          onChange={(next) => {
            setTracingProject(next);
            setProjectConflict(null);
          }}
          prefillProjectId={prefillProjectId}
          prefillProjectName={prefillProjectName}
          disabled={connect.isPending}
          conflict={projectConflict}
          busy={connect.isPending}
          onConfirmMove={() => connectAgent(true)}
        />
        <Stack spacing={1.25}>
          <PreflightRow
            build={{
              status: check.status,
              result: check.result,
              error: check.error,
              readyToSubmit: readyToConnect,
            }}
            canRun={!!name.trim() && !entryProblem && canConnect}
            blockedReason={
              entryProblem || (name.trim() ? null : NAME_FIRST_REASON)
            }
            onRun={() => check.run(checkSource())}
            readyTitle="Ready to connect"
          />
          {!readyToConnect &&
            check.keys?.proceed &&
            check.keys.unchecked.length > 0 && (
              <KeysNotChecked names={check.keys.unchecked} />
            )}
        </Stack>
      </>
    );
    hint = entryProblem
      ? entryProblem
      : !name.trim()
        ? "Name the agent"
        : projectMissing
          ? "Pick a tracing project"
          : !connectable
            ? check.keys?.blocked
              ? check.keys.reason
              : check.status === "done" || check.status === "error"
                ? "Fix what preflight found, then run it again"
                : "Run preflight first"
            : "We read the agent once it's connected";
    const connectBlocked =
      !!entryProblem || !name.trim() || projectMissing || !connectable;
    const connectDisabled =
      connectBlocked ||
      !canConnect ||
      connect.isPending ||
      Boolean(projectConflict?.activePoller);
    actionDisabled = connectDisabled;
    const connectButton = (
      <Button
        size="medium"
        variant="contained"
        color="primary"
        disabled={connectDisabled}
        onClick={() => connectAgent(false)}
        startIcon={<Iconify icon="solar:link-circle-linear" width={13} />}
        sx={{ ...BTN_SX, flexShrink: 0 }}
      >
        Connect agent
      </Button>
    );
    action = !canConnect ? (
      <ViewerLock locked title={VIEWER_CONNECT_LOCK}>
        {connectButton}
      </ViewerLock>
    ) : (
      <DisabledReason
        disabled={connectDisabled && !connect.isPending}
        reason={connectBlocked ? hint : DISABLED_FALLBACK}
      >
        {connectButton}
      </DisabledReason>
    );
  }

  return (
    <Box sx={FILL_SX}>
      <Stack spacing={1.75} sx={{ p: 2.5, flex: 1 }}>
        {body}
      </Stack>
      <FormFooter
        start={
          stage === "details" && (
            <Button
              color="inherit"
              onClick={backToPick}
              startIcon={
                <Iconify icon="solar:alt-arrow-left-linear" width={13} />
              }
              sx={{ flexShrink: 0, color: "text.secondary" }}
            >
              Back
            </Button>
          )
        }
        hint={actionDisabled ? hint : null}
        busyLabel={connect.isPending ? "Connecting the agent…" : null}
      >
        {action}
      </FormFooter>
    </Box>
  );
}

UploadConnectFlow.propTypes = {
  onComplete: PropTypes.func,
  // Embedded drawers take the new agent back instead of opening it.
  onConnected: PropTypes.func,
  onBusyChange: PropTypes.func,
  onSourceKind: PropTypes.func,
  draftKey: PropTypes.string,
  prefillProjectId: PropTypes.string,
  prefillProjectName: PropTypes.string,
  showLocalAlk: PropTypes.bool,
};
