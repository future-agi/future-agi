import { soleScannedEntry } from "src/api/simulate-environments/preflightPayload";
import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  useAgentScan,
  useConnectAgent,
  useStartScan,
} from "src/api/agents/agentConnect";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import RuntimePreflight from "src/sections/simulate/environments/panels/RuntimePreflight";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import { AgentDetails, FoundAgents } from "./ConnectAgentSteps";
import { TextLink } from "./connectBits";
import {
  clearConnectDraft,
  credentialsOf,
  draftHasProgress,
  readConnectDraft,
  saveConnectDraft,
  selectionKey,
  shownEnvValues,
} from "./connectDraft";
import { UPLOAD_SOURCE } from "./connectSources";
import { ACTION_SX, MONO } from "./connectStyles";
import useConnectPreflight from "./useConnectPreflight";
import FolderUploadField from "./FolderUploadField";
import ConnectTracingProjectLine from "./ConnectTracingProjectLine";
import {
  parseProjectLinkConflict,
  tracingProjectRequestFields,
} from "../connected/detail/autoTracerCatalog";

const WHOLE_UPLOAD = "Connect the uploaded folder anyway";

const defaultName = (picked, folder) => folder?.name || picked?.name || "";

/**
 * Connect an agent from a folder: upload it, find the agents in it, pick one,
 * give it a name and its values, connect. The agent page then shows it being
 * read. A reload comes back to the same step; the upload is never sent twice.
 */
export default function UploadConnectFlow({
  onComplete,
  onConnected,
  onBusyChange,
  draftKey,
  prefillProjectId: prefillProjectIdProp = null,
  prefillProjectName: prefillProjectNameProp = null,
}) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const prefillProjectId =
    prefillProjectIdProp || searchParams.get("projectId") || null;
  const prefillProjectName =
    prefillProjectNameProp || searchParams.get("projectName") || null;
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();
  const canConnect =
    !!RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role];
  const keepsDraft = !onComplete || !!draftKey;
  const [draft] = useState(
    () => (keepsDraft && readConnectDraft(UPLOAD_SOURCE, draftKey)) || {},
  );
  const [folder, setFolder] = useState(draft.folder || null);
  const [uploading, setUploading] = useState(false);
  const [stage, setStage] = useState(
    draft.scanId ? draft.stage || "source" : "source",
  );
  const [scanId, setScanId] = useState(draft.scanId || null);
  const [picked, setPicked] = useState(draft.picked || null);
  const [manual, setManual] = useState(!!draft.manual);
  const [name, setName] = useState(draft.name || "");
  const [named, setNamed] = useState(draft.named || null);
  const [held, setHeld] = useState(null);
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
  const connect = useConnectAgent();
  useEffect(() => {
    onBusyChange?.(connect.isPending);
    return () => onBusyChange?.(false);
  }, [connect.isPending, onBusyChange]);
  const connecting = useRef(false);
  const check = useConnectPreflight();

  useEffect(() => {
    if (!keepsDraft) return;
    const next = {
      stage,
      folder,
      scanId,
      picked,
      manual,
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
    name,
    named,
    tracingProject,
  ]);

  const source = folder?.sourceId
    ? { kind: "archive", archive_artifact_id: folder.sourceId }
    : null;

  const forgetUpload = (next) => {
    setFolder(next);
    setScanId(null);
    setPicked(null);
    setManual(false);
    setHeld(null);
  };

  const uploadingChanged = (busy) => {
    setUploading(busy);
    if (busy) forgetUpload(null);
  };

  const findAgents = () =>
    startScan.mutate(source, {
      onSuccess: (data) => {
        setScanId(data.id);
        setPicked(null);
        setManual(false);
        setStage("agents");
      },
      onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
    });

  const envNames = manual ? [] : picked?.envNames || [];
  const chosenEntry = manual ? "" : picked?.entry || "";
  const selection = selectionKey(source, scanId, chosenEntry, manual);
  const credentials = credentialsOf(held, selection);
  const checkedInputs = JSON.stringify([
    selection,
    name,
    credentials.values,
    credentials.extra,
  ]);
  const resetCheck = check.reset;
  useEffect(() => {
    resetCheck();
  }, [checkedInputs, resetCheck]);
  const scannedEntry = soleScannedEntry(
    scan.data,
    manual ? null : picked,
    "archive",
  );
  const checkSource = () => ({
    kind: "upload",
    folderName: folder?.name || "",
    entry: chosenEntry,
    ...(chosenEntry ? { scannedEntry } : {}),
    standalone: !onComplete,
    archive_artifact_id: folder?.sourceId,
    displayName: name.trim(),
    envValues: shownEnvValues(credentials, envNames),
  });

  const toDetails = () => {
    if (onComplete) {
      onComplete({
        source,
        folderName: folder?.name || "",
        entry: chosenEntry,
        ...(manual ? {} : { scannedEntry }),
        envNames,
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

  const connectAgent = (confirmMove = false) => {
    if (connecting.current) return;
    connecting.current = true;
    setProjectConflict(null);
    connect.mutate(
      {
        ...source,
        ...(chosenEntry ? { entry: chosenEntry } : {}),
        name: name.trim(),
        env_values: shownEnvValues(credentials, envNames),
        ...tracingProjectRequestFields(tracingProject, { confirmMove }),
      },
      {
        onSuccess: (data) => {
          clearConnectDraft(UPLOAD_SOURCE, draftKey);
          enqueueSnackbar(
            data.exists
              ? "This agent is already connected"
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
    <Typography
      component="div"
      sx={{ typography: "s3", color: "text.secondary" }}
    >
      <Box component="span" sx={{ fontFamily: MONO, color: "text.primary" }}>
        {folder?.name}
      </Box>
      {stage === "details"
        ? " · the whole folder"
        : ` · ${folder?.files} file${folder?.files === 1 ? "" : "s"}`}
      {" · "}
      <TextLink
        onClick={() => setStage(stage === "details" ? "agents" : "source")}
      >
        Change
      </TextLink>
    </Typography>
  );

  let body;
  let hint;
  let action;
  if (stage === "source") {
    body = (
      <>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Pick the folder with the agent&apos;s code, not a whole repository. We
          upload it once and read it as one agent.
        </Typography>
        <FolderUploadField
          folder={folder}
          onUploaded={forgetUpload}
          onUploading={uploadingChanged}
          disabled={!canConnect || startScan.isPending}
          testId="connect-upload-dropzone"
        />
      </>
    );
    hint = uploading
      ? "Uploading the folder"
      : source
        ? `We read ${folder.name} and list the agents in it.`
        : "Choose a folder";
    action = (
      <Button
        variant="contained"
        color="primary"
        disabled={!source || uploading || !canConnect || startScan.isPending}
        onClick={findAgents}
        endIcon={<Iconify icon="solar:magnifer-linear" width={14} />}
        sx={ACTION_SX}
      >
        Find agents
      </Button>
    );
  } else if (stage === "agents") {
    body = (
      <>
        {folderLine}
        {manual ? (
          <Stack spacing={1} data-testid="connect-whole-upload">
            <Typography sx={{ typography: "s1" }}>
              {`We connect ${folder?.name || "the upload"} as one agent and read it from the top of the folder.`}
            </Typography>
            <TextLink onClick={() => setManual(false)}>
              Back to the agents we found
            </TextLink>
          </Stack>
        ) : (
          <FoundAgents
            scan={scan.data}
            loadError={scan.isError ? scan.error : null}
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
        )}
      </>
    );
    const ready = manual || !!picked;
    hint = ready
      ? "Next: name it and add its values"
      : "Pick the agent to connect";
    action = (
      <Button
        variant="contained"
        color="primary"
        disabled={!ready}
        onClick={toDetails}
        endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={14} />}
        sx={ACTION_SX}
      >
        Next
      </Button>
    );
  } else {
    body = (
      <>
        {folderLine}
        <AgentDetails
          name={name}
          onName={setName}
          envNames={envNames}
          values={credentials.values}
          onValue={(envName, value) =>
            setHeld((prev) => {
              const current = credentialsOf(prev, selection);
              return {
                ...current,
                values: { ...current.values, [envName]: value },
              };
            })
          }
          extra={credentials.extra}
          onExtra={(extra) =>
            setHeld((prev) => ({ ...credentialsOf(prev, selection), extra }))
          }
        />
        <ConnectTracingProjectLine
          agentName={name}
          agentKind="code"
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
        <RuntimePreflight
          status={check.status}
          canRun={!!name.trim() && canConnect}
          blockedReason={name.trim() ? null : "Name the agent first."}
          onRun={() => check.run(checkSource())}
          result={check.result}
          error={check.error}
        />
      </>
    );
    hint = !name.trim()
      ? "Name the agent"
      : projectMissing
        ? "Pick a tracing project"
        : !check.ready
          ? check.status === "done" || check.status === "error"
            ? "Fix what preflight found, then run it again"
            : "Run preflight first"
          : "We read the agent once it's connected";
    action = (
      <Button
        variant="contained"
        color="primary"
        disabled={
          !name.trim() ||
          projectMissing ||
          !check.ready ||
          !canConnect ||
          connect.isPending ||
          Boolean(projectConflict?.activePoller)
        }
        onClick={() => connectAgent(false)}
        endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={14} />}
        sx={ACTION_SX}
      >
        Connect agent
      </Button>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={1.75} sx={{ p: 2.5, flex: 1 }}>
        {body}
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          position: "sticky",
          bottom: 0,
          bgcolor: "background.paper",
        }}
      >
        {stage !== "source" && (
          <Button
            color="inherit"
            onClick={() => setStage(stage === "details" ? "agents" : "source")}
            startIcon={
              <Iconify icon="solar:alt-arrow-left-linear" width={14} />
            }
            sx={{ flexShrink: 0, color: "text.secondary" }}
          >
            Back
          </Button>
        )}
        <Box flex={1} />
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {hint}
        </Typography>
        {action}
      </Stack>
    </Box>
  );
}

UploadConnectFlow.propTypes = {
  onComplete: PropTypes.func,
  // Embedded drawers take the new agent back instead of opening it.
  onConnected: PropTypes.func,
  onBusyChange: PropTypes.func,
  draftKey: PropTypes.string,
  prefillProjectId: PropTypes.string,
  prefillProjectName: PropTypes.string,
};
