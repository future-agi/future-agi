import { soleScannedEntry } from "src/api/simulate-environments/preflightPayload";
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  CircularProgress,
  Divider,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { paths } from "src/routes/paths";
import { useDebounce } from "src/hooks/use-debounce";
import {
  useGitHubConnections,
  useSourceBranches,
  useSourceRepositories,
} from "src/api/integrations";
import {
  useAgentScan,
  useConnectAgent,
  useStartScan,
} from "src/api/agents/agentConnect";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { parseGitHubInput } from "src/pages/dashboard/harness/requestMapper";
import { GITHUB_INSTALL_OUTCOMES } from "src/sections/settings/integrations/constants";
import useGitHubInstallWindow from "src/sections/settings/integrations/useGitHubInstallWindow";
import Field from "src/sections/simulate/environments/components/Field";
import RuntimePreflight from "src/sections/simulate/environments/panels/RuntimePreflight";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import { AgentDetails, FoundAgents, ManualAgent } from "./ConnectAgentSteps";
import { githubSource } from "./githubSource";
import {
  clearConnectDraft,
  credentialsOf,
  draftHasProgress,
  readConnectDraft,
  saveConnectDraft,
  selectionKey,
  shownEnvValues,
} from "./connectDraft";
import { LogoTile, OptionCard, TextLink } from "./connectBits";
import { ACTION_SX, MONO } from "./connectStyles";
import useConnectPreflight from "./useConnectPreflight";
import ConnectTracingProjectLine from "./ConnectTracingProjectLine";
import {
  parseProjectLinkConflict,
  tracingProjectRequestFields,
} from "../connected/detail/autoTracerCatalog";

const keepAll = (options) => options;
const ADD_GITHUB_ORG_VALUE = "__add_github_org__";

const activeConnectionOf = (connections, selectedId) => {
  if (!connections.length) return null;
  const matched = selectedId
    ? connections.find((item) => item.id === selectedId)
    : null;
  return (
    matched ||
    connections.find((item) => item.status === "active") ||
    connections[0]
  );
};

const closedNote = (connected, connectedBefore, addedOrg) => {
  if (addedOrg || (connected && !connectedBefore))
    return GITHUB_INSTALL_OUTCOMES.connected;
  if (connected) {
    return {
      severity: "info",
      text: "The GitHub window was closed. Repositories you added there show in the list.",
      done: true,
    };
  }
  return {
    severity: "info",
    text: "The GitHub window closed and GitHub isn't connected yet. If you finished the install there, this updates in a moment. Otherwise, try again.",
  };
};

function InstallWindowNote({
  installWindow,
  onInstall,
  connected,
  connectedBefore,
  addedOrg,
}) {
  const { status, error, focus, dismiss } = installWindow;
  if (status === "waiting" || status === "checking") {
    return (
      <Stack direction="row" alignItems="center" spacing={1}>
        <CircularProgress size={14} />
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {status === "checking"
            ? "Checking the GitHub connection…"
            : "Finish in the GitHub window. This updates as soon as you're done."}
        </Typography>
        {status === "waiting" && (
          <TextLink onClick={focus}>Show the window</TextLink>
        )}
      </Stack>
    );
  }
  const notes = {
    blocked: {
      severity: "warning",
      text: "Your browser blocked the GitHub window. Allow pop-ups for this site, then try again.",
    },
    error: { severity: "error", text: error },
  };
  const note =
    status === "closed"
      ? closedNote(connected, connectedBefore, addedOrg)
      : notes[status];
  if (!note) return null;
  const finished = note.done || note.severity === "success";
  return (
    <Alert
      severity={note.severity}
      onClose={dismiss}
      action={
        finished ? undefined : (
          <Button size="small" color="inherit" onClick={onInstall}>
            Try again
          </Button>
        )
      }
    >
      {note.text}
    </Alert>
  );
}
InstallWindowNote.propTypes = {
  installWindow: PropTypes.shape({
    status: PropTypes.string.isRequired,
    error: PropTypes.string,
    focus: PropTypes.func.isRequired,
    dismiss: PropTypes.func.isRequired,
  }).isRequired,
  onInstall: PropTypes.func.isRequired,
  connected: PropTypes.bool,
  connectedBefore: PropTypes.bool,
  addedOrg: PropTypes.bool,
};

function InstallApp({ onInstall, onPaste, canInstall, waiting }) {
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          p: 1.75,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
        }}
      >
        <LogoTile icon="simple-icons:github" size={32} />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            Install the GitHub App to pick the agent
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Read only. We find the agents in the repositories you choose.
          </Typography>
        </Box>
        <CustomTooltip
          show={!canInstall}
          title="You don't have permission to connect GitHub."
          placement="top"
          arrow
          size="small"
        >
          <span>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canInstall || waiting}
              onClick={onInstall}
              startIcon={<Iconify icon="simple-icons:github" width={14} />}
              sx={{ flexShrink: 0, borderColor: "divider" }}
            >
              Install GitHub App
            </Button>
          </span>
        </CustomTooltip>
      </Stack>
      <TextLink onClick={onPaste} sx={{ mt: 0.75 }}>
        Can&apos;t install the app? Paste the repository link instead
      </TextLink>
    </Box>
  );
}
InstallApp.propTypes = {
  onInstall: PropTypes.func.isRequired,
  onPaste: PropTypes.func.isRequired,
  canInstall: PropTypes.bool.isRequired,
  waiting: PropTypes.bool,
};

function PickFromGitHub({
  connections,
  connection,
  onConnection,
  repository,
  onRepository,
  branch,
  onBranch,
  onInstall,
  onManage,
}) {
  const [query, setQuery] = useState("");
  const [changingBranch, setChangingBranch] = useState(false);
  const isActive = connection.status === "active";
  const multiOrg = connections.length > 1;
  const search = useDebounce(repository ? "" : query.trim(), 300);
  const repositories = useSourceRepositories(
    isActive ? connection.id : null,
    search,
  );
  const branches = useSourceBranches(
    isActive ? connection.id : null,
    repository?.id,
  );

  useEffect(() => {
    setQuery("");
    setChangingBranch(false);
  }, [connection.id]);

  const repositoryPicker = isActive ? (
    <Autocomplete
      size="small"
      options={repositories.data || []}
      value={repository}
      onChange={(_event, picked) => {
        onRepository(picked);
        setChangingBranch(false);
      }}
      inputValue={query}
      onInputChange={(_event, next) => setQuery(next)}
      filterOptions={keepAll}
      getOptionLabel={(option) => option.full_name}
      isOptionEqualToValue={(option, value) => option.id === value.id}
      loading={repositories.isFetching}
      noOptionsText={
        repositories.isError
          ? "Couldn't load repositories from GitHub. Try again."
          : "No repository the GitHub App can read matches."
      }
      renderOption={(props, option) => (
        <Box component="li" {...props} key={option.id} sx={{ gap: 1 }}>
          <Box
            component="span"
            sx={{
              fontFamily: MONO,
              typography: "s1",
              flex: 1,
              minWidth: 0,
            }}
          >
            {option.full_name}
          </Box>
          <Box
            component="span"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {option.private ? "Private" : "Public"}
          </Box>
        </Box>
      )}
      renderInput={(params) => (
        <TextField
          {...params}
          // The row above names the field.
          inputProps={{ ...params.inputProps, "aria-label": "Repository" }}
          placeholder="Choose a repository"
          sx={{
            "& .MuiInputBase-input": { typography: "s1", fontFamily: MONO },
          }}
        />
      )}
    />
  ) : (
    <Alert
      severity="warning"
      action={
        onManage && (
          <Button size="small" color="inherit" onClick={onManage}>
            Manage
          </Button>
        )
      }
    >
      {`The GitHub App is suspended for ${connection.display_name || "this organization"}. Unsuspend it on GitHub or choose another organization.`}
    </Alert>
  );

  return (
    <Stack spacing={1.5}>
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ mb: 0.5 }}
        >
          <Typography sx={{ typography: "s3", fontWeight: 600 }}>
            Repository
          </Typography>
          {!multiOrg && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {`· from GitHub (${connection.display_name})`}
            </Typography>
          )}
          <Box flex={1} />
          {onInstall && (
            <TextLink onClick={onInstall}>
              Missing a repository or an account? Add it on GitHub
            </TextLink>
          )}
        </Stack>
        {multiOrg ? (
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={1}
            alignItems={{ xs: "stretch", sm: "flex-start" }}
          >
            <Select
              size="small"
              inputProps={{ "aria-label": "GitHub organization" }}
              value={connection.id}
              onChange={(event) => {
                const nextId = event.target.value;
                if (nextId === ADD_GITHUB_ORG_VALUE) {
                  onInstall?.();
                  return;
                }
                onConnection(nextId);
              }}
              renderValue={(selectedId) => {
                const selected = connections.find((c) => c.id === selectedId);
                return (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.75}
                    minWidth={0}
                  >
                    <Iconify
                      icon="simple-icons:github"
                      width={14}
                      sx={{ flexShrink: 0, color: "text.secondary" }}
                    />
                    <Typography
                      noWrap
                      component="span"
                      sx={{ typography: "s1", color: "text.primary" }}
                    >
                      {selected?.display_name ||
                        selected?.external_project_name ||
                        "GitHub"}
                    </Typography>
                  </Stack>
                );
              }}
              sx={{ minWidth: 190, flexShrink: 0, typography: "s1" }}
            >
              {connections.map((item) => (
                <MenuItem key={item.id} value={item.id} sx={{ gap: 1 }}>
                  <Iconify
                    icon="simple-icons:github"
                    width={14}
                    sx={{ flexShrink: 0, color: "text.secondary" }}
                  />
                  <Box component="span" sx={{ flex: 1, minWidth: 0 }}>
                    {item.display_name || item.external_project_name}
                  </Box>
                  {item.status !== "active" && (
                    <Box
                      component="span"
                      sx={{ typography: "s3", color: "warning.main" }}
                    >
                      Suspended
                    </Box>
                  )}
                </MenuItem>
              ))}
              {onInstall && <Divider />}
              {onInstall && (
                <MenuItem value={ADD_GITHUB_ORG_VALUE} sx={{ gap: 1 }}>
                  <Iconify icon="solar:add-circle-linear" width={14} />
                  <span>Add GitHub organization</span>
                </MenuItem>
              )}
            </Select>
            <Box sx={{ flex: 1, minWidth: 0 }}>{repositoryPicker}</Box>
          </Stack>
        ) : (
          repositoryPicker
        )}
      </Box>
      {isActive &&
        repository &&
        (changingBranch ? (
          <Box sx={{ maxWidth: 320 }}>
            <Select
              size="small"
              fullWidth
              inputProps={{ "aria-label": "Branch" }}
              value={branch}
              onChange={(event) => {
                onBranch(event.target.value);
                setChangingBranch(false);
              }}
              renderValue={(value) => (
                <Box component="span" sx={{ fontFamily: MONO }}>
                  {value}
                </Box>
              )}
              sx={{ typography: "s1" }}
            >
              {branches.isFetching && (
                <MenuItem disabled value="">
                  <CircularProgress size={14} sx={{ mr: 1 }} />
                  Loading branches
                </MenuItem>
              )}
              {(branches.data || []).map((item) => (
                <MenuItem
                  key={item.name}
                  value={item.name}
                  sx={{ typography: "s1", gap: 1 }}
                >
                  <Box component="span" sx={{ fontFamily: MONO, flex: 1 }}>
                    {item.name}
                  </Box>
                  {item.is_default && (
                    <Box
                      component="span"
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      default
                    </Box>
                  )}
                </MenuItem>
              ))}
            </Select>
            {branches.isError && !branches.isFetching && (
              <Typography
                component="div"
                sx={{ typography: "s3", color: "error.main", mt: 0.5 }}
              >
                {"Couldn't load the branches from GitHub. "}
                <TextLink onClick={() => branches.refetch()}>
                  Try again
                </TextLink>
              </Typography>
            )}
          </Box>
        ) : (
          <Typography
            component="div"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {"Reads "}
            <Box
              component="span"
              sx={{ fontFamily: MONO, color: "text.primary" }}
            >
              {branch}
            </Box>
            {". A fix merged there counts as released. "}
            <TextLink onClick={() => setChangingBranch(true)}>Change</TextLink>
          </Typography>
        ))}
    </Stack>
  );
}
PickFromGitHub.propTypes = {
  connections: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      display_name: PropTypes.string,
      external_project_name: PropTypes.string,
      status: PropTypes.string,
    }),
  ).isRequired,
  connection: PropTypes.shape({
    id: PropTypes.string.isRequired,
    display_name: PropTypes.string,
    external_project_name: PropTypes.string,
    status: PropTypes.string,
  }).isRequired,
  onConnection: PropTypes.func.isRequired,
  repository: PropTypes.object,
  onRepository: PropTypes.func.isRequired,
  branch: PropTypes.string,
  onBranch: PropTypes.func.isRequired,
  onInstall: PropTypes.func,
  onManage: PropTypes.func,
};

function PasteLink({ link, onLink, branch, onBranch, onCommit, onPick }) {
  const pasted = useRef(null);
  const typed = (field, onValue) => (value) => {
    onValue(value);
    if (pasted.current !== field) return;
    pasted.current = null;
    onCommit({ [field]: value });
  };
  const commitOn = (field, value) => ({
    onPaste: () => {
      pasted.current = field;
    },
    onBlur: () => onCommit({ [field]: value }),
    onKeyDown: (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      onCommit({ [field]: value });
    },
  });
  return (
    <Stack spacing={1.5}>
      <Field
        label="Repository link"
        required
        mono
        placeholder="https://github.com/owner/repo"
        value={link}
        onChange={typed("link", onLink)}
        inputProps={commitOn("link", link)}
        error={
          link.trim() && !parseGitHubInput(link)
            ? "Enter a GitHub link or owner/repo."
            : ""
        }
        helper="Public repositories only. Private ones need the GitHub App. Paste the link or press Enter to find its agents."
      />
      <Box sx={{ maxWidth: 320 }}>
        <Field
          label="Branch or tag"
          mono
          placeholder="Default branch"
          value={branch}
          onChange={typed("branch", onBranch)}
          inputProps={commitOn("branch", branch)}
        />
      </Box>
      <TextLink onClick={onPick}>Pick from GitHub instead</TextLink>
    </Stack>
  );
}
PasteLink.propTypes = {
  link: PropTypes.string.isRequired,
  onLink: PropTypes.func.isRequired,
  branch: PropTypes.string.isRequired,
  onBranch: PropTypes.func.isRequired,
  onCommit: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
};

const stageOf = (saved) => (saved === "details" ? "details" : "pick");

const defaultName = (picked, source) =>
  picked?.name ||
  (source?.repository ? source.repository.split("/").pop() : "") ||
  "";

/**
 * Connect a GitHub agent in two steps. Pick: choose the repository and branch
 * (or paste a link), the agents in it are listed below, pick one and continue.
 * Details: give it a name and its values, connect. The agent page then shows it
 * being read.
 */
export default function GitHubConnectFlow({
  outcome,
  onConnected,
  onBusyChange,
  onComplete,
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
  const github = useGitHubConnections({ refetchOnWindowFocus: true });
  const connections = useMemo(
    () => (Array.isArray(github.data) ? github.data : []),
    [github.data],
  );
  const keepsDraft = !onComplete || !!draftKey;
  const [draft] = useState(
    () => (keepsDraft && readConnectDraft(undefined, draftKey)) || {},
  );
  const [selectedConnectionId, setSelectedConnectionId] = useState(
    draft.connectionId || null,
  );
  const connection = activeConnectionOf(connections, selectedConnectionId);
  const [mode, setMode] = useState(draft.mode || "app");
  const [repository, setRepository] = useState(draft.repository || null);
  const [branch, setBranch] = useState(draft.branch || "");
  const [link, setLink] = useState(draft.link || "");
  const [linkBranch, setLinkBranch] = useState(draft.linkBranch || "");
  const [committedLink, setCommittedLink] = useState(() => ({
    link: draft.link || "",
    branch: draft.linkBranch || "",
  }));
  const commitLink = (next) =>
    setCommittedLink({ link, branch: linkBranch, ...next });
  const resumable = !!(draft.scanId && draft.scanSource);
  const [stage, setStage] = useState(resumable ? stageOf(draft.stage) : "pick");
  const [scanId, setScanId] = useState(resumable ? draft.scanId : null);
  const [scanSource, setScanSource] = useState(
    resumable ? draft.scanSource : null,
  );
  const [picked, setPicked] = useState(draft.picked || null);
  const [manual, setManual] = useState(!!draft.manual);
  const [subfolder, setSubfolder] = useState(draft.subfolder || "");
  const [name, setName] = useState(draft.name || "");
  const [named, setNamed] = useState(draft.named || null);
  const [held, setHeld] = useState(null);
  const [scanFailed, setScanFailed] = useState(null);
  const scannedKey = useRef(resumable ? JSON.stringify(draft.scanSource) : "");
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

  useEffect(() => {
    const next = {
      mode,
      connectionId: connection?.id || null,
      repository,
      branch,
      link,
      linkBranch,
      stage,
      scanId,
      scanSource,
      picked,
      manual,
      subfolder,
      name,
      named,
      tracingProject,
    };
    if (!keepsDraft) return;
    if (draftHasProgress(next)) {
      saveConnectDraft(next, undefined, draftKey);
    } else {
      clearConnectDraft(undefined, draftKey);
    }
  }, [
    keepsDraft,
    draftKey,
    mode,
    connection?.id,
    repository,
    branch,
    link,
    linkBranch,
    stage,
    scanId,
    scanSource,
    picked,
    manual,
    subfolder,
    name,
    named,
    tracingProject,
  ]);
  const startScan = useStartScan();
  const scan = useAgentScan(scanId);
  const connect = useConnectAgent();
  useEffect(() => {
    onBusyChange?.(connect.isPending);
    return () => onBusyChange?.(false);
  }, [connect.isPending, onBusyChange]);
  const connecting = useRef(false);
  const check = useConnectPreflight();
  const [installOutcome, setInstallOutcome] = useState(null);
  const installWindow = useGitHubInstallWindow({
    onFinished: setInstallOutcome,
  });
  const message = GITHUB_INSTALL_OUTCOMES[installOutcome || outcome];
  const { role } = useAuthContext();
  const canInstall =
    !!RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role];
  const canConnect = canInstall;
  const [connectedAtInstall, setConnectedAtInstall] = useState(false);
  const [countAtInstall, setCountAtInstall] = useState(0);
  const idsAtInstall = useRef(null);
  const install = () => {
    setInstallOutcome(null);
    setConnectedAtInstall(connections.some((item) => item.status === "active"));
    setCountAtInstall(connections.length);
    idsAtInstall.current = new Set(connections.map((item) => item.id));
    installWindow.open();
  };

  useEffect(() => {
    if (!idsAtInstall.current) return;
    const added = connections.find((item) => !idsAtInstall.current.has(item.id));
    if (!added) return;
    idsAtInstall.current = null;
    setSelectedConnectionId(added.id);
    setRepository(null);
    setBranch("");
  }, [connections]);

  const selectConnection = (nextId) => {
    setSelectedConnectionId(nextId);
    setRepository(null);
    setBranch("");
  };

  const pickRepository = (next) => {
    setRepository(next);
    setBranch(next?.default_branch || "");
  };
  const source = githubSource({
    mode,
    connection,
    repository,
    branch,
    link,
    linkBranch,
  });
  const sourceKey = source ? JSON.stringify(source) : "";
  const currentSource = useRef(sourceKey);
  useEffect(() => {
    currentSource.current = sourceKey;
  }, [sourceKey]);

  const findAgents = () => {
    const scanned = source;
    const scannedFor = sourceKey;
    scannedKey.current = scannedFor;
    setScanFailed(null);
    setScanSource(null);
    setScanId(null);
    setPicked(null);
    setManual(false);
    startScan.mutate(scanned, {
      onSuccess: (data) => {
        if (currentSource.current !== scannedFor) return;
        setScanSource(scanned);
        setScanId(data.id);
      },
      onError: (e) => {
        if (currentSource.current !== scannedFor) return;
        setScanFailed({ key: scannedFor, detail: errorMessage(e) });
      },
    });
  };
  const findAgentsNow = useRef(findAgents);
  findAgentsNow.current = findAgents;
  const sourceSettled =
    mode === "link"
      ? committedLink.link === link && committedLink.branch === linkBranch
      : connection?.status === "active";
  const scanKey = sourceSettled ? sourceKey : "";
  useEffect(() => {
    if (stage !== "pick" || !scanKey || !canConnect) return;
    if (scannedKey.current === scanKey) return;
    findAgentsNow.current();
  }, [stage, scanKey, canConnect]);
  const scanCurrent = !!scanSource && JSON.stringify(scanSource) === sourceKey;
  const scanError = scanFailed?.key === sourceKey ? scanFailed.detail : null;

  const chosenFolder = manual ? subfolder.trim() : picked?.subfolder || "";
  const chosenEntry = manual ? "" : picked?.entry || "";
  const envNames = manual ? [] : picked?.envNames || [];
  const selection = selectionKey(
    scanSource,
    scanId,
    chosenFolder,
    chosenEntry,
    manual,
  );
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
    "github",
  );
  const checkSource = () => ({
    kind: "repo",
    provider: "github",
    value: scanSource?.repository,
    ref: scanSource?.ref || "",
    subfolder: chosenFolder,
    commitSha: scan.data?.commitSha || "",
    entry: chosenEntry,
    ...(chosenEntry ? { scannedEntry } : {}),
    standalone: !onComplete,
    visibility: scanSource?.visibility || "public",
    installationId: scanSource?.installation_id || null,
    displayName: name.trim(),
    envValues: shownEnvValues(credentials, envNames),
  });

  const toDetails = () => {
    if (onComplete) {
      onComplete({
        source: {
          ...scanSource,
          ...(chosenFolder ? { subfolder: chosenFolder } : {}),
          ...(scan.data?.commitSha ? { commitSha: scan.data.commitSha } : {}),
        },
        entry: chosenEntry,
        ...(manual ? {} : { scannedEntry }),
        envNames,
        connectedAgentId: manual ? null : picked?.connectedAgentId || null,
        name: defaultName(manual ? null : picked, scanSource),
      });
      return;
    }
    if (named !== selection) {
      const chosen = manual
        ? { name: "", subfolder: chosenFolder, envNames: [] }
        : picked;
      setName(defaultName(chosen, scanSource));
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
        ...scanSource,
        ...(chosenFolder ? { subfolder: chosenFolder } : {}),
        ...(chosenEntry ? { entry: chosenEntry } : {}),
        ...(scan.data?.commitSha ? { commit_sha: scan.data.commitSha } : {}),
        name: name.trim(),
        env_values: shownEnvValues(credentials, envNames),
        ...tracingProjectRequestFields(tracingProject, { confirmMove }),
      },
      {
        onSuccess: (data) => {
          clearConnectDraft(undefined, draftKey);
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
              source: "github",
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

  let appBody;
  if (github.isLoading) {
    appBody = <CircularProgress size={20} />;
  } else if (github.isError) {
    appBody = (
      <Alert
        severity="error"
        action={
          <Button size="small" color="inherit" onClick={() => github.refetch()}>
            Try again
          </Button>
        }
      >
        Couldn&apos;t check the GitHub connection.
      </Alert>
    );
  } else if (!connection) {
    appBody = (
      <InstallApp
        onInstall={install}
        onPaste={() => setMode("link")}
        canInstall={canInstall}
        waiting={installWindow.status === "waiting"}
      />
    );
  } else if (connections.length === 1 && connection.status !== "active") {
    appBody = (
      <Stack spacing={0.75}>
        <Alert
          severity="warning"
          action={
            <Button
              size="small"
              color="inherit"
              onClick={() => navigate(paths.dashboard.settings.integrations)}
            >
              Manage
            </Button>
          }
        >
          The GitHub App is suspended on GitHub. Unsuspend it to pick a
          repository.
        </Alert>
        {canInstall && (
          <TextLink onClick={install}>
            Connect another GitHub organization
          </TextLink>
        )}
      </Stack>
    );
  } else {
    appBody = (
      <PickFromGitHub
        connections={connections}
        connection={connection}
        onConnection={selectConnection}
        repository={repository}
        onRepository={pickRepository}
        branch={branch}
        onBranch={setBranch}
        onInstall={canInstall ? install : undefined}
        onManage={() => navigate(paths.dashboard.settings.integrations)}
      />
    );
  }

  let body;
  let action;
  let hint;
  if (stage === "pick") {
    let found = null;
    if (scanError) {
      found = (
        <ErrorState
          title="Couldn't read the repository"
          detail={scanError}
          onRetry={findAgents}
          sx={{ py: 2 }}
          data-testid="scan-start-error"
        />
      );
    } else if (scanCurrent && manual) {
      found = (
        <ManualAgent
          subfolder={subfolder}
          onSubfolder={setSubfolder}
          onBack={() => setManual(false)}
        />
      );
    } else if (scanCurrent || (scanKey && startScan.isPending)) {
      const logSource = scanCurrent ? scanSource : source;
      found = (
        <FoundAgents
          scan={scanCurrent ? scan.data : null}
          scanId={scanCurrent ? scanId : null}
          sourceLabel={
            logSource?.repository
              ? `${logSource.repository}${logSource.ref ? ` @ ${logSource.ref}` : ""}`
              : undefined
          }
          loadError={scanCurrent && scan.isError ? scan.error : null}
          onRetry={() => scan.refetch()}
          picked={picked}
          onPick={setPicked}
          onManual={() => setManual(true)}
          readingLabel={
            source
              ? `Reading ${source.repository}${source.ref ? ` at ${source.ref}` : ""} for agents`
              : undefined
          }
        />
      );
    }
    body = (
      <>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          Connect GitHub to pick from your repositories, or paste a repository
          link and start. We list the agents in it as soon as you pick one.
        </Typography>
        <Box
          sx={{
            display: "grid",
            gap: 1,
            gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
          }}
        >
          <OptionCard
            icon="simple-icons:github"
            label="Connect GitHub"
            short="Pick from a list · private repositories · fixes as pull requests"
            selected={mode === "app"}
            onSelect={() => setMode("app")}
          />
          <OptionCard
            icon="solar:link-linear"
            label="Paste a repo link"
            short="Start building now · public repositories"
            selected={mode === "link"}
            onSelect={() => setMode("link")}
          />
        </Box>
        {mode === "app" && (
          <InstallWindowNote
            installWindow={installWindow}
            onInstall={install}
            connected={connections.some((item) => item.status === "active")}
            connectedBefore={connectedAtInstall}
            addedOrg={connections.length > countAtInstall}
          />
        )}
        {mode === "app" ? (
          appBody
        ) : (
          <PasteLink
            link={link}
            onLink={setLink}
            branch={linkBranch}
            onBranch={setLinkBranch}
            onCommit={commitLink}
            onPick={() => setMode("app")}
          />
        )}
        {found}
      </>
    );
    const ready = scanCurrent && (manual || !!picked);
    if (!canConnect) {
      hint = "You don't have permission to connect agents";
    } else if (!source) {
      hint =
        mode === "app" ? "Choose a repository" : "Paste the repository link";
    } else if (!ready) {
      hint = "Pick the agent to connect";
    } else {
      hint = onComplete
        ? "Next: add its values"
        : "Next: name it and add its values";
    }
    action = (
      <Button
        variant="contained"
        color="primary"
        disabled={!ready || !canConnect}
        onClick={toDetails}
        endIcon={<Iconify icon="solar:alt-arrow-right-linear" width={14} />}
        sx={ACTION_SX}
      >
        Continue
      </Button>
    );
  } else {
    body = (
      <>
        <Typography
          component="div"
          sx={{ typography: "s3", color: "text.secondary" }}
        >
          <Box
            component="span"
            sx={{ fontFamily: MONO, color: "text.primary" }}
          >
            {scanSource?.repository}
          </Box>
          {chosenFolder ? ` · ${chosenFolder}/` : " · repository root"}
          {" · "}
          <TextLink onClick={() => setStage("pick")}>Change</TextLink>
        </Typography>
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
        {message && message.severity !== "success" && (
          <Alert severity={message.severity}>{message.text}</Alert>
        )}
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
        {stage === "details" && (
          <Button
            color="inherit"
            onClick={() => setStage("pick")}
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
GitHubConnectFlow.propTypes = {
  outcome: PropTypes.string,
  onComplete: PropTypes.func,
  // Embedded drawers take the new agent back instead of opening it.
  onConnected: PropTypes.func,
  onBusyChange: PropTypes.func,
  draftKey: PropTypes.string,
  prefillProjectId: PropTypes.string,
  prefillProjectName: PropTypes.string,
};
