import {
  isValidSubfolder,
  normalizeSubfolder,
} from "src/api/simulate-environments/preflightPayload";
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
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { paths } from "src/routes/paths";
import { useDebounce } from "src/hooks/use-debounce";
import { fToNow } from "src/utils/format-time";
import {
  useGitHubConnection,
  useGitHubInstallRequest,
  useSourceBranches,
  useSourceRepositories,
} from "src/api/integrations";
import {
  useAgentScan,
  useConnectAgent,
  useConnectAvailability,
  useStartScan,
  useStopReplacedScan,
} from "src/api/agents/agentConnect";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { parseGitHubInput } from "src/utils/githubRepository";
import { GITHUB_INSTALL_OUTCOMES } from "src/sections/settings/integrations/constants";
import useGitHubInstallWindow from "src/sections/settings/integrations/useGitHubInstallWindow";
import Field from "src/sections/simulate/environments/components/Field";
import { PREFLIGHT_FIELD } from "src/sections/common/agents/preflightChecks";
import RunWithAlk from "src/sections/simulate/environments/buildDrawer/forms/shared/RunWithAlk";
import { alkRepoPath } from "src/sections/simulate/environments/buildDrawer/forms/shared/runWithAlk.constants";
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
import { AgentDetails, FoundAgents, ManualAgent } from "./ConnectAgentSteps";
import EntryPicker from "src/sections/common/agents/EntryPicker";
import {
  REPO_ENTRY_HELP,
  entryError,
  entryOptionsOf,
  pickedEntry,
} from "src/sections/common/agents/entryFile";
import useSoleAgentPick from "./useSoleAgentPick";
import { githubSource } from "./githubSource";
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
import { LogoTile, OptionCard, TextLink } from "./connectBits";
import { ACTION_SX, MONO } from "./connectStyles";
import useConnectPreflight from "./useConnectPreflight";
import ConnectTracingProjectLine from "./ConnectTracingProjectLine";
import {
  PROJECT_KEPT_ON_RECONNECT,
  parseProjectLinkConflict,
  tracingProjectRequestFields,
} from "../connected/detail/autoTracerCatalog";

const keepAll = (options) => options;
const VIEWER_CONNECT_LOCK = "You don't have permission to connect agents.";
const VIEWER_GITHUB_LOCK = "You don't have permission to connect GitHub.";

const requirementNames = (result) => [
  ...new Set(
    (result?.credentials?.requirements || [])
      .filter(
        (item) =>
          item.kind !== "file" &&
          (item.required || item.status === "configured"),
      )
      .map((item) => item.environment_name)
      .filter(Boolean),
  ),
];

const closedNote = (connected, connectedBefore) => {
  if (connected && !connectedBefore) return GITHUB_INSTALL_OUTCOMES.connected;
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
      ? closedNote(connected, connectedBefore)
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
};

function InstallApp({ onInstall, onPaste, canInstall, waiting, requestedAt }) {
  const requested = Boolean(requestedAt);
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
            {requested
              ? "Connection requested"
              : "Install the GitHub App to pick the agent"}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {requested
              ? `Waiting for a GitHub organization owner to approve. Requested ${fToNow(requestedAt)}.`
              : "Read only. We find the agents in the repositories you choose."}
          </Typography>
        </Box>
        {!canInstall ? (
          <ViewerLock locked title={VIEWER_GITHUB_LOCK}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled
              startIcon={<Iconify icon="simple-icons:github" width={13} />}
              sx={{ flexShrink: 0, borderColor: "divider" }}
            >
              Install GitHub App
            </Button>
          </ViewerLock>
        ) : (
          <CustomTooltip
            show={requested}
            title="A GitHub organization owner needs to approve the request first."
            placement="top"
            arrow
            size="small"
          >
            <span>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={waiting || requested}
                onClick={onInstall}
                startIcon={<Iconify icon="simple-icons:github" width={13} />}
                sx={{ flexShrink: 0, borderColor: "divider" }}
              >
                Install GitHub App
              </Button>
            </span>
          </CustomTooltip>
        )}
      </Stack>
      {canInstall && (
        <TextLink onClick={onPaste} sx={{ mt: 0.75 }}>
          Can&apos;t install the app? Paste the repository link instead
        </TextLink>
      )}
    </Box>
  );
}
InstallApp.propTypes = {
  onInstall: PropTypes.func.isRequired,
  onPaste: PropTypes.func.isRequired,
  canInstall: PropTypes.bool.isRequired,
  waiting: PropTypes.bool,
  requestedAt: PropTypes.string,
};

function PickFromGitHub({
  connection,
  refreshing,
  repository,
  onRepository,
  branch,
  onBranch,
  onInstall,
}) {
  const [query, setQuery] = useState("");
  const search = useDebounce(repository ? "" : query.trim(), 300);
  const repositories = useSourceRepositories(connection.id, search, {
    enabled: !refreshing,
  });
  const branches = useSourceBranches(connection.id, repository?.id, {
    enabled: !refreshing,
  });
  const branchOptions = branches.data || [];
  const hasSelectedBranch = branchOptions.some((item) => item.name === branch);
  const displayedBranches =
    repository && branch && !hasSelectedBranch
      ? [{ name: branch, is_default: true }, ...branchOptions]
      : branchOptions;

  return (
    <Stack spacing={1}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={1.5}
        alignItems="flex-start"
      >
        <Box sx={{ flex: 1, minWidth: 0, width: "100%" }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ minHeight: 20, mb: 0.5 }}
          >
            <Typography sx={{ typography: "s3", fontWeight: 600 }}>
              Repository
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {`· from GitHub (${connection.display_name})`}
            </Typography>
          </Stack>
          <Autocomplete
            size="small"
            options={repositories.data || []}
            value={repository}
            onChange={(_event, picked) => {
              onRepository(picked);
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
                inputProps={{
                  ...params.inputProps,
                  "aria-label": "Repository",
                }}
                placeholder="Choose a repository"
                sx={{
                  "& .MuiInputBase-root": { height: 40, py: 0 },
                  "& .MuiInputBase-input": {
                    typography: "s1",
                    fontFamily: MONO,
                  },
                }}
              />
            )}
          />
        </Box>
        <Box
          data-testid="github-branch-picker"
          sx={{
            width: { xs: "100%", sm: 280, md: 320 },
            minWidth: 0,
            flexShrink: 0,
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            sx={{ minHeight: 20, mb: 0.5 }}
          >
            <Typography sx={{ typography: "s3", fontWeight: 600 }}>
              Branch
            </Typography>
          </Stack>
          <Select
            size="small"
            fullWidth
            displayEmpty
            disabled={!repository}
            SelectDisplayProps={{ "aria-label": "Branch" }}
            inputProps={{ "aria-label": "Branch" }}
            value={repository ? branch || "" : ""}
            onChange={(event) => onBranch(event.target.value)}
            renderValue={(value) =>
              value ? (
                <Box
                  component="span"
                  title={value}
                  sx={{
                    fontFamily: MONO,
                    display: "block",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {value}
                </Box>
              ) : (
                <Box component="span" sx={{ color: "text.disabled" }}>
                  Default branch
                </Box>
              )
            }
            sx={{
              typography: "s1",
              height: 40,
              "& .MuiSelect-select": {
                py: 0,
                height: "100%",
                display: "flex",
                alignItems: "center",
              },
            }}
          >
            {branches.isFetching && (
              <MenuItem disabled value="__loading__">
                <CircularProgress size={14} sx={{ mr: 1 }} />
                Loading branches
              </MenuItem>
            )}
            {displayedBranches.map((item) => (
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
          {repository && branches.isError && !branches.isFetching && (
            <Typography
              component="div"
              sx={{ typography: "s3", color: "status.danger.fg", mt: 0.5 }}
            >
              {"Couldn't load the branches from GitHub. "}
              <TextLink onClick={() => branches.refetch()}>Try again</TextLink>
            </Typography>
          )}
        </Box>
      </Stack>
      {(repository || onInstall) && (
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ sm: "center" }}
          spacing={0.75}
        >
          {repository && (
            <Typography
              component="div"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              A fix merged to this branch counts as released.
            </Typography>
          )}
          <Box sx={{ flex: 1, display: { xs: "none", sm: "block" } }} />
          {onInstall && (
            <TextLink onClick={onInstall}>
              Missing a repository or an account? Add it on GitHub
            </TextLink>
          )}
        </Stack>
      )}
    </Stack>
  );
}
PickFromGitHub.propTypes = {
  refreshing: PropTypes.bool,
  connection: PropTypes.shape({
    id: PropTypes.string.isRequired,
    display_name: PropTypes.string,
  }).isRequired,
  repository: PropTypes.object,
  onRepository: PropTypes.func.isRequired,
  branch: PropTypes.string,
  onBranch: PropTypes.func.isRequired,
  onInstall: PropTypes.func,
};

function PasteLink({
  link,
  onLink,
  branch,
  onBranch,
  onCommit,
  onPick,
  showPick = true,
  disabled = false,
}) {
  const pasted = useRef(null);
  const typed = (field, onValue) => (value) => {
    if (disabled) return;
    onValue(value);
    if (pasted.current !== field) return;
    pasted.current = null;
    onCommit({ [field]: value });
  };
  const commitOn = (field, value) => ({
    disabled,
    onPaste: () => {
      pasted.current = field;
    },
    onBlur: () => {
      if (!disabled) onCommit({ [field]: value });
    },
    onKeyDown: (event) => {
      if (disabled || event.key !== "Enter") return;
      event.preventDefault();
      onCommit({ [field]: value });
    },
  });
  return (
    <Stack spacing={1.5}>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={1.5}
        alignItems="flex-start"
      >
        <Box sx={{ flex: 1, minWidth: 0, width: "100%" }}>
          <Field
            id={PREFLIGHT_FIELD.repo}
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
            helper="Public repositories only. Private ones need the GitHub App. Paste the link, press Enter or leave the field to find its agents."
          />
        </Box>
        <Box
          data-testid="github-link-branch-picker"
          sx={{
            width: { xs: "100%", sm: 280, md: 320 },
            minWidth: 0,
            flexShrink: 0,
          }}
        >
          <Field
            label="Branch or tag"
            mono
            placeholder="Default branch"
            value={branch}
            onChange={typed("branch", onBranch)}
            inputProps={commitOn("branch", branch)}
          />
        </Box>
      </Stack>
      {showPick && !disabled && (
        <TextLink onClick={onPick} sx={{ alignSelf: "flex-start" }}>
          Pick from GitHub instead
        </TextLink>
      )}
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
  showPick: PropTypes.bool,
  disabled: PropTypes.bool,
};

const NO_REQUIRED = { key: "", names: [] };
const NO_FEEDBACK = { key: "", missing: [], missingFiles: [], rejected: [] };

const stageOf = (saved) => (saved === "details" ? "details" : "pick");

const lastSegment = (path) =>
  (path || "").split("/").filter(Boolean).pop() || "";

const defaultName = (picked, source) =>
  picked?.name ||
  lastSegment(picked?.subfolder) ||
  lastSegment(source?.repository) ||
  "";

const sameFolder = (a, b) =>
  (a || "").replace(/^\/+|\/+$/g, "") === (b || "").replace(/^\/+|\/+$/g, "");

const scannedEnvNames = (agents, folder) => [
  ...new Set(
    (agents || [])
      .filter((agent) => sameFolder(agent.subfolder, folder))
      .flatMap((agent) => agent.envNames || []),
  ),
];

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
  showLocalAlk = false,
}) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const prefillProjectId =
    prefillProjectIdProp || searchParams.get("projectId") || null;
  const prefillProjectName =
    prefillProjectNameProp || searchParams.get("projectName") || null;
  const { enqueueSnackbar } = useSnackbar();
  const availability = useConnectAvailability();
  const githubAppConfigured = availability?.data?.githubAppConfigured !== false;
  const github = useGitHubConnection({
    enabled: githubAppConfigured,
    refetchOnWindowFocus: true,
  });
  const connection = githubAppConfigured ? github.data : null;
  const { data: installRequest } = useGitHubInstallRequest({
    enabled: githubAppConfigured && github.isSuccess && !connection,
  });
  const requestedAt = installRequest?.requested
    ? installRequest.requested_at
    : null;
  const wasRequested = useRef(false);
  const refetchGitHub = github.refetch;
  useEffect(() => {
    if (wasRequested.current && !requestedAt) refetchGitHub();
    wasRequested.current = Boolean(requestedAt);
  }, [requestedAt, refetchGitHub]);
  const keepsDraft = !onComplete || !!draftKey;
  const [draft] = useState(
    () => (keepsDraft && readConnectDraft(undefined, draftKey)) || {},
  );
  const [mode, setMode] = useState(
    githubAppConfigured ? draft.mode || "app" : "link",
  );
  useEffect(() => {
    if (!githubAppConfigured && mode === "app") {
      setMode("link");
    }
  }, [githubAppConfigured, mode]);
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
  const [entryPick, setEntryPick] = useState(draft.entryPick || null);
  const [name, setName] = useState(draft.name || "");
  const [named, setNamed] = useState(draft.named || null);
  const [held, setHeld] = useState(null);
  const [preflightRequired, setPreflightRequired] = useState(NO_REQUIRED);
  const [preflightFeedback, setPreflightFeedback] = useState(NO_FEEDBACK);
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
      entryPick,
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
    entryPick,
    name,
    named,
    tracingProject,
  ]);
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
  const [installOutcome, setInstallOutcome] = useState(null);
  const installWindow = useGitHubInstallWindow({
    onFinished: setInstallOutcome,
  });
  const message = GITHUB_INSTALL_OUTCOMES[installOutcome || outcome];
  const { canEdit } = useSimulationAccess();
  const canInstall = canEdit;
  const canConnect = canEdit;
  const [connectedAtInstall, setConnectedAtInstall] = useState(false);
  const install = () => {
    if (!canInstall) return;
    setInstallOutcome(null);
    setConnectedAtInstall(connection?.status === "active");
    installWindow.open();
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
        if (currentSource.current !== scannedFor) {
          stopScan(data.id);
          return;
        }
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
  useSoleAgentPick({
    scan: scanCurrent ? scan.data : null,
    scanId,
    picked,
    manual,
    onPick: setPicked,
    settledScanId: resumable ? draft.scanId : null,
  });

  const subfolderError =
    scanCurrent && manual && !isValidSubfolder(subfolder)
      ? "Enter a path inside the repository, like agents/support."
      : null;
  const chosenFolder = normalizeSubfolder(
    manual ? subfolder : picked?.subfolder,
  );
  const scanEntry = manual ? "" : picked?.entry || "";
  const entryOptions = manual ? [] : entryOptionsOf(picked);
  const entryKey = JSON.stringify([
    scanId,
    manual,
    manual ? "" : picked?.name,
    manual ? "" : picked?.subfolder,
    scanEntry,
  ]);
  const typedEntry = entryPick?.key === entryKey ? entryPick.path : scanEntry;
  const chosenEntry = pickedEntry(typedEntry, scanEntry);
  const entryProblem = entryError(typedEntry, {
    folder: chosenFolder,
    options: entryOptions,
  });
  const pickEntry = (path) => setEntryPick({ key: entryKey, path });
  const scannedAgents = scan.data?.agents;
  const folderEnvNames = useMemo(
    () => (manual ? scannedEnvNames(scannedAgents, chosenFolder) : []),
    [manual, scannedAgents, chosenFolder],
  );
  const [learnedEnv, setLearnedEnv] = useState(null);
  const scanRequiredEnvNames = manual ? [] : picked?.requiredEnvNames || [];
  const scanRequiredEnvChoices = choicesPayload(
    manual ? [] : picked?.requiredEnvChoices,
  );
  const selection = selectionKey(
    scanSource,
    scanId,
    chosenFolder,
    scanEntry,
    manual,
  );
  let envNames = picked?.envNames || [];
  if (manual) {
    envNames = folderEnvNames.length
      ? folderEnvNames
      : learnedEnv?.key === selection
        ? learnedEnv.names
        : [];
  }
  const checkResult = check.result;
  useEffect(() => {
    if (!manual || folderEnvNames.length || !checkResult) return;
    const names = requirementNames(checkResult);
    if (!names.length) return;
    setLearnedEnv((prev) => ({
      key: selection,
      names: [
        ...new Set([...(prev?.key === selection ? prev.names : []), ...names]),
      ],
    }));
  }, [manual, folderEnvNames.length, checkResult, selection]);
  useEffect(() => {
    if (!checkResult) return;
    const found = preflightRequiredNames(checkResult);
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
      missing: preflightMissingNames(checkResult),
      missingFiles: preflightMissingFileNames(checkResult),
      rejected: preflightRejectedNames(checkResult),
    });
  }, [checkResult, selection]);
  const rememberedRequired =
    preflightRequired.key === selection ? preflightRequired.names : [];
  const requiredEnvNames = [
    ...new Set([
      ...scanRequiredEnvNames,
      ...rememberedRequired,
      ...preflightRequiredNames(checkResult),
    ]),
  ];
  const missingEnvNames = [
    ...new Set([
      ...(preflightFeedback.key === selection ? preflightFeedback.missing : []),
      ...preflightMissingNames(checkResult),
    ]),
  ];
  const missingFileNames = [
    ...new Set([
      ...(preflightFeedback.key === selection
        ? preflightFeedback.missingFiles
        : []),
      ...preflightMissingFileNames(checkResult),
    ]),
  ];
  const rejectedEnvNames = [
    ...new Set([
      ...(preflightFeedback.key === selection
        ? preflightFeedback.rejected
        : []),
      ...preflightRejectedNames(checkResult),
    ]),
  ];
  const allEnvNames = [
    ...new Set([
      ...envNames,
      ...requiredEnvNames,
      ...choiceNames(
        mergeChoices(
          scanRequiredEnvChoices,
          preflightChoiceGroups(checkResult),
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
    kind: "repo",
    provider: "github",
    value: scanSource?.repository,
    ref: scanSource?.ref || "",
    subfolder: chosenFolder,
    commitSha: scan.data?.commitSha || "",
    entry: chosenEntry,
    visibility: scanSource?.visibility || "public",
    installationId: scanSource?.installation_id || null,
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
        source: {
          ...scanSource,
          ...(chosenFolder ? { subfolder: chosenFolder } : {}),
          ...(scan.data?.commitSha ? { commitSha: scan.data.commitSha } : {}),
        },
        entry: chosenEntry,
        entryOptions,
        envNames,
        requiredEnvNames: scanRequiredEnvNames,
        requiredEnvChoices: scanRequiredEnvChoices,
        connectedAgentId: manual ? null : picked?.connectedAgentId || null,
        name: defaultName(
          manual ? { subfolder: chosenFolder } : picked,
          scanSource,
        ),
      });
      return;
    }
    if (named !== selection) {
      const chosen = manual ? { name: "", subfolder: chosenFolder } : picked;
      setName(defaultName(chosen, scanSource));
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
        ...scanSource,
        ...(chosenFolder ? { subfolder: chosenFolder } : {}),
        ...(chosenEntry ? { entry: chosenEntry } : {}),
        ...(scan.data?.commitSha ? { commit_sha: scan.data.commitSha } : {}),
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
          clearConnectDraft(undefined, draftKey);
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
        requestedAt={requestedAt}
      />
    );
  } else if (connection.status !== "active") {
    appBody = (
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
    );
  } else {
    appBody = (
      <PickFromGitHub
        connection={connection}
        refreshing={github.isFetching}
        repository={repository}
        onRepository={pickRepository}
        branch={branch}
        onBranch={setBranch}
        onInstall={canInstall ? install : undefined}
      />
    );
  }

  let body;
  let action;
  let hint;
  let actionDisabled;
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
          error={subfolderError}
          entry={typedEntry}
          onEntry={pickEntry}
          entryError={subfolderError ? null : entryProblem}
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
          {githubAppConfigured
            ? "Connect GitHub to pick from your repositories, or paste a repository link and start. We list the agents in it as soon as you pick one."
            : "Paste a public repository link to start. We list the agents in it as soon as you enter one."}
        </Typography>
        {githubAppConfigured ? (
          <Box
            sx={{
              display: "grid",
              gap: 1,
              gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
            }}
          >
            <ViewerLock locked={!canConnect} title={VIEWER_GITHUB_LOCK}>
              <OptionCard
                icon="simple-icons:github"
                label="Connect GitHub"
                short="Pick from a list · private repositories · fixes as pull requests"
                selected={mode === "app"}
                disabled={!canConnect}
                onSelect={() => {
                  if (canConnect) setMode("app");
                }}
              />
            </ViewerLock>
            <ViewerLock locked={!canConnect} title={VIEWER_CONNECT_LOCK}>
              <OptionCard
                icon="solar:link-linear"
                label="Paste a repo link"
                short="Start building now · public repositories"
                selected={mode === "link"}
                disabled={!canConnect}
                onSelect={() => {
                  if (canConnect) setMode("link");
                }}
              />
            </ViewerLock>
          </Box>
        ) : (
          <Alert severity="info">
            This installation has no GitHub App configured. An admin can
            configure one (GITHUB_APP_* settings) to connect private
            repositories.
          </Alert>
        )}
        {githubAppConfigured && mode === "app" && (
          <InstallWindowNote
            installWindow={installWindow}
            onInstall={install}
            connected={connection?.status === "active"}
            connectedBefore={connectedAtInstall}
          />
        )}
        {githubAppConfigured && mode === "app" ? (
          appBody
        ) : (
          <PasteLink
            link={link}
            onLink={setLink}
            branch={linkBranch}
            onBranch={setLinkBranch}
            onCommit={commitLink}
            onPick={() => setMode("app")}
            showPick={githubAppConfigured}
            disabled={!canConnect}
          />
        )}
        {found}
        {showLocalAlk && <RunWithAlk path={alkRepoPath(source?.repository)} />}
      </>
    );
    const ready =
      scanCurrent && (manual ? !subfolderError && !entryProblem : !!picked);
    actionDisabled = !ready || !canConnect;
    if (!canConnect) {
      hint = "You don't have permission to connect agents";
    } else if (!source) {
      hint =
        mode === "app" ? "Choose a repository" : "Paste the repository link";
    } else if (subfolderError) {
      hint = subfolderError;
    } else if (manual && scanCurrent && entryProblem) {
      hint = entryProblem;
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
        <SourceLine
          where={`${scanSource?.repository || ""}${scanSource?.ref ? ` at ${scanSource.ref}` : ""}${chosenFolder ? ` · ${chosenFolder}/` : ""}${chosenEntry ? ` · ${chosenEntry}` : ""}`}
          onChange={backToPick}
        />
        <EntryPicker
          value={typedEntry}
          onChange={pickEntry}
          options={entryOptions}
          error={entryProblem}
          placeholder={chosenFolder ? `${chosenFolder}/main.py` : "main.py"}
          helper={REPO_ENTRY_HELP}
          disabled={connect.isPending}
        />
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
            preflightEnvSources(checkResult),
          )}
          choiceGroups={preflightChoiceGroups(checkResult)}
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
            onSelectSubfolder={(folder) => {
              setManual(true);
              setSubfolder(folder);
              setPicked(null);
              check.reset();
            }}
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
        {message && message.severity !== "success" && (
          <Alert severity={message.severity}>{message.text}</Alert>
        )}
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
GitHubConnectFlow.propTypes = {
  outcome: PropTypes.string,
  onComplete: PropTypes.func,
  // Embedded drawers take the new agent back instead of opening it.
  onConnected: PropTypes.func,
  onBusyChange: PropTypes.func,
  draftKey: PropTypes.string,
  prefillProjectId: PropTypes.string,
  prefillProjectName: PropTypes.string,
  showLocalAlk: PropTypes.bool,
};
