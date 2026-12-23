import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Controller, useForm, useFormContext } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import { useLocation } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Collapse,
  Fade,
  FormControlLabel,
  IconButton,
  Radio,
  RadioGroup,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import FormProvider from "src/components/hook-form";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { useAgentDetail, useAgentVersion } from "src/api/agents/agentDetail";
import ContentSkeleton from "src/components/content-skeleton";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { HostedAgentDialog } from "src/pages/dashboard/harness/ReleaseGallery";
import {
  cancelHarnessJob,
  harnessIdempotencyKey,
} from "src/api/harness/harness";
import { useConnectAgentInPlace } from "src/api/harness/releases";
import { refreshFollowers } from "src/api/simulate-environments/versions";
import AgentVersionSelect from "src/sections/agent-playground/connected/detail/AgentVersionSelect";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import UiOnlyFlag from "../../components/UiOnlyFlag";
import { uiOnlyText } from "../../uiOnlyText";
import SyncVersionButton from "./SyncVersionButton";
import { useConnectedAgentsInfinite } from "src/api/agents/connectedAgents";
import { useInView } from "src/hooks/use-in-view";
import { useDebounce } from "src/hooks/use-debounce";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import ConnectSection from "../../buildDrawer/ConnectSection";
import {
  connectItemsFor,
  connectNoteFor,
} from "../../buildDrawer/buildDrawerCatalog";
import useConnectWays from "../../buildDrawer/useConnectWays";
import {
  ConnectModeContext,
  ConnectNewAgentContext,
  connectTitleFor,
} from "../../buildDrawer/connectNewAgent";
import { FORMS_BY_PANEL } from "../../buildDrawer/forms/formsByPanel";
import HostedForm from "../../buildDrawer/forms/HostedForm";
import { BTN_SX, T12, focusRing } from "../../buildDrawer/drawerStyles";
import {
  useAdaptedVersion,
  useFit,
} from "../../buildDrawer/starts/useAgentFit";
import WorldFitReport from "../../buildDrawer/starts/WorldFitReport";
import {
  fitVerdict,
  pairedRows,
  pairingOf,
} from "../../buildDrawer/starts/worldFit";
import ConnectReview from "./ConnectReview";
import PlatformConnectFlow from "src/sections/agent-playground/connect/PlatformConnectFlow";
import GitHubConnectFlow from "src/sections/agent-playground/connect/GitHubConnectFlow";
import UploadConnectFlow from "src/sections/agent-playground/connect/UploadConnectFlow";
import UploadDropZone from "src/sections/agent-playground/connect/UploadDropZone";
import { saveConnectDraft } from "src/sections/agent-playground/connect/connectDraft";
import { UPLOAD_SOURCE } from "src/sections/agent-playground/connect/connectSources";
import { scannedFolder } from "src/sections/agent-playground/connect/uploadKind";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { CONNECT_PARAM } from "../helpers/useWorkspaceTab";

// The ways that save a real agent here, each through the Agents page's own flow. A code agent is
// a chat agent, so GitHub and upload are live for a chat environment only. Every other way still
// finishes with a sample agent.
const LIVE_PLATFORMS = {
  retell: "retell",
  vapi: "vapi",
  chat_endpoint: "chat_endpoint",
};
const LIVE_CODE = new Set(["github", "upload"]);
// The source an agent saved by each way gets; a platform's is its own name.
const LIVE_SOURCE = { github: "github", upload: "archive" };
const liveFlowOf = (item, modality) => {
  if (
    (item?.setup?.panel === "hosted" || item?.setup?.panel === "chat_endpoint") &&
    LIVE_PLATFORMS[item.id]
  )
    return { kind: "platform", platform: LIVE_PLATFORMS[item.id] };
  if (modality === "text" && LIVE_CODE.has(item?.id)) return { kind: item.id };
  return null;
};
// Drafts of a code connect started here stay apart from the Agents page's.
const DRAFT_KEY = "environment-connect";

// LiveKit, phone and remote endpoint agents have no tools of their own to pair with a world's.
const NO_TOOLS = new Set(["livekit", "phone", "chat_endpoint", "cua_endpoint"]);

const TYPE_WORD = { voice: "voice", text: "chat" };
// Hosted uses the form that can finish a connect; the build drawer's own one only builds.
const CONNECT_FORMS = { ...FORMS_BY_PANEL, hosted: HostedForm };

function Header({ title, subtitle, uiOnly = false, onBack, onClose }) {
  return (
    <Stack
      direction="row"
      alignItems="flex-start"
      spacing={2}
      sx={{
        px: 2.5,
        py: 2,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      {onBack && (
        <IconButton
          aria-label="Back"
          size="small"
          onClick={onBack}
          sx={{ ml: -0.75 }}
        >
          <Iconify
            icon="solar:alt-arrow-left-linear"
            width={18}
            sx={{ color: "text.secondary" }}
          />
        </IconButton>
      )}
      <Box flex={1} minWidth={0}>
        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography
            noWrap
            sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
          >
            {title}
          </Typography>
          {uiOnly && <UiOnlyFlag feature="connectAgent" />}
        </Stack>
        <Typography
          sx={{ typography: "s2", color: "text.secondary", mt: 0.25 }}
        >
          {subtitle}
        </Typography>
      </Box>
      <IconButton aria-label="Close" size="small" onClick={onClose}>
        <Iconify
          icon="solar:close-circle-linear"
          width={18}
          sx={{ color: "text.secondary" }}
        />
      </IconButton>
    </Stack>
  );
}
Header.propTypes = {
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string,
  uiOnly: PropTypes.bool,
  onBack: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};

// Where an agent comes from, how many versions it has and where it's used.
const metaOf = (agent) =>
  [
    agent.source && sourceLabel(agent.source),
    agent.versionCount != null
      ? `${agent.versionCount} version${agent.versionCount === 1 ? "" : "s"}`
      : agent.latestLabel,
    agent.environments?.length &&
      `used in ${agent.environments.map((e) => e.name).join(", ")}`,
  ]
    .filter(Boolean)
    .join(" · ");

// Above this many agents of the type, the list gets a search box.
const SEARCH_FROM = 6;

const skeletonSx = { "& .MuiSkeleton-root": { bgcolor: "divider" } };

// The version to test: the agent's versions a page at a time, picked first as
// "Use with my agent" does (the active version, else the latest). A sample
// agent has no versions.
function VersionField({ agent }) {
  const { control, getValues, setValue } = useFormContext();
  const adapted = useAdaptedVersion(agent.sample ? null : agent.id);
  const defaultId = adapted.version?.id;
  useEffect(() => {
    if (defaultId && !getValues("versionId")) setValue("versionId", defaultId);
  }, [defaultId, getValues, setValue]);
  if (agent.sample)
    return (
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        {`Version to test: ${agent.latestLabel || "latest"}`}
      </Typography>
    );
  return (
    <Stack spacing={0.75} alignItems="flex-start">
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        Version to test
      </Typography>
      {adapted.error ? (
        <Typography sx={{ ...T12, color: "error.main" }}>
          Couldn&apos;t load this agent&apos;s versions.
        </Typography>
      ) : (
        <Stack direction="row" alignItems="center" spacing={1}>
          <Controller
            name="versionId"
            control={control}
            render={({ field }) => (
              <AgentVersionSelect
                agentId={agent.id}
                value={field.value}
                onChange={field.onChange}
              />
            )}
          />
          <SyncVersionButton
            agent={agent}
            onSynced={(id) => setValue("versionId", id)}
          />
        </Stack>
      )}
    </Stack>
  );
}
VersionField.propTypes = { agent: PropTypes.object.isRequired };

// How many agents of the type the list shows; search finds the rest.
const PAGE_SIZE = 25;
// About seven agents. Once one is picked, more scroll inside the list, keeping its version and
// fit close below; with nothing below, the list takes the room it needs.
const LIST_MAX_HEIGHT = 440;

/* First a way to connect a new agent of the environment's type, then the ones
   already connected to pick from, with the version to test. Mounted only
   while the drawer is open, so the list loads then. The server filters by type
   and searches by name. */
function PickAgent({ modality, samples, picked, onPick, onConnectNew }) {
  const word = TYPE_WORD[modality];
  const reduce = usePrefersReducedMotion();
  const [query, setQuery] = useState("");
  const search = useDebounce(query.trim(), 300);
  const { data, isLoading, hasNextPage, fetchNextPage, isFetchingNextPage } =
    useConnectedAgentsInfinite({
      pageSize: PAGE_SIZE,
      search,
      filters: { agent_type: [modality] },
    });
  // Picking caps the list's height; the picked agent stays in view.
  const listRef = useRef(null);
  useEffect(() => {
    if (!picked?.id) return;
    listRef.current
      ?.querySelector(`input[value="${CSS.escape(picked.id)}"]`)
      ?.closest("label")
      ?.scrollIntoView?.({ block: "nearest" });
  }, [picked?.id]);
  // The list's end coming into view loads the next page.
  const [endRef, atEnd] = useInView();
  useEffect(() => {
    if (atEnd && hasNextPage && !isFetchingNextPage) fetchNextPage();
  }, [atEnd, hasNextPage, isFetchingNextPage, fetchNextPage]);
  const rawListed = data?.items ?? [];
  const listed = rawListed.filter((a) => a.source !== "public_benchmark");
  const excludedCount = rawListed.length - listed.length;
  const total = Math.max(0, (data?.total ?? 0) - excludedCount);
  // Agents connected here are in this browser only, so they're matched here.
  const local = samples.filter(
    (s) => !search || s.name.toLowerCase().includes(search.toLowerCase()),
  );
  const agents = [
    ...local,
    ...listed.filter((a) => !local.some((s) => s.id === a.id)),
  ];
  const count = isLoading ? null : total + local.length;
  return (
    <Stack spacing={2.5}>
      {/* A new agent comes first: most people arriving here haven't connected theirs yet. */}
      <ButtonBase
        onClick={onConnectNew}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          width: "100%",
          px: 1.5,
          py: 1.25,
          textAlign: "left",
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          "&:hover": { bgcolor: "action.hover" },
          "&.Mui-focusVisible": focusRing,
        }}
      >
        <Iconify
          icon="solar:link-circle-linear"
          width={18}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography
            sx={{ typography: "s2_1", fontWeight: "fontWeightSemiBold" }}
          >
            {`Connect a new ${word} agent`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            From a repository, an endpoint, a framework or a hosted platform,
            wherever it runs.
          </Typography>
        </Box>
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </ButtonBase>
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{ mb: 1, minHeight: 32 }}
        >
          <Typography
            sx={{ typography: "s2", fontWeight: "fontWeightSemiBold" }}
          >
            {count == null
              ? "Or pick one you've connected"
              : `Or pick one you've connected · ${count}`}
          </Typography>
          {(query || total > SEARCH_FROM) && (
            <FormSearchField
              size="small"
              placeholder="Search"
              searchQuery={query}
              onChange={(event) => setQuery(event.target.value)}
              sx={{ width: 180 }}
            />
          )}
        </Stack>
        {isLoading ? (
          <Stack spacing={0.75} sx={skeletonSx}>
            {[0, 1, 2].map((i) => (
              <Stack
                key={i}
                direction="row"
                alignItems="center"
                spacing={1.5}
                sx={{
                  px: 1.5,
                  py: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Skeleton variant="circular" width={16} height={16} />
                <Box flex={1}>
                  <Skeleton width="40%" height={16} />
                  <Skeleton width="65%" height={14} />
                </Box>
              </Stack>
            ))}
          </Stack>
        ) : agents.length ? (
          <Box
            ref={listRef}
            sx={{
              maxHeight: picked ? LIST_MAX_HEIGHT : "none",
              overflowY: "auto",
            }}
          >
            <RadioGroup
              aria-label={`Connected ${word} agents`}
              value={picked?.id || ""}
              onChange={(event) =>
                onPick(agents.find((a) => a.id === event.target.value))
              }
              sx={{ gap: 0.75 }}
            >
              {agents.map((a) => {
                const on = a.id === picked?.id;
                const noTools = NO_TOOLS.has(a.source);
                return (
                  <FormControlLabel
                    key={a.id}
                    value={a.id}
                    disabled={noTools}
                    control={
                      <Radio
                        size="small"
                        inputProps={{ "aria-label": a.name }}
                      />
                    }
                    disableTypography
                    label={
                      <Box minWidth={0} sx={{ py: 0.75 }}>
                        <Typography
                          noWrap
                          sx={{
                            typography: "s2_1",
                            fontWeight: "fontWeightMedium",
                          }}
                        >
                          {a.name}
                        </Typography>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {metaOf(a)}
                        </Typography>
                        {noTools && (
                          <Typography
                            sx={{ typography: "s3", color: "text.secondary" }}
                          >
                            No tools of its own to pair with this world&apos;s,
                            so it can&apos;t be tested here.
                          </Typography>
                        )}
                      </Box>
                    }
                    sx={{
                      m: 0,
                      pl: 0.5,
                      pr: 1.5,
                      width: 1,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: on ? "text.primary" : "divider",
                      bgcolor: on ? "action.hover" : "transparent",
                      "& .MuiFormControlLabel-label": {
                        overflow: "hidden",
                        minWidth: 0,
                        flex: 1,
                      },
                    }}
                  />
                );
              })}
            </RadioGroup>
            <Box ref={endRef} sx={{ height: 1 }} />
            {isFetchingNextPage && (
              <ContentSkeleton rows={2} label="Loading more agents" />
            )}
          </Box>
        ) : (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {query
              ? `No ${word} agent matches "${query.trim()}".`
              : `No ${word} agents are connected yet.`}
          </Typography>
        )}
        <Collapse in={!!picked} timeout={reduce ? 0 : "auto"} unmountOnExit>
          {picked && (
            <Box sx={{ pt: 2 }}>
              <VersionField key={picked.id} agent={picked} />
            </Box>
          )}
        </Collapse>
      </Box>
    </Stack>
  );
}
PickAgent.propTypes = {
  modality: PropTypes.oneOf(["voice", "text"]).isRequired,
  samples: PropTypes.array.isRequired,
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
  onConnectNew: PropTypes.func.isRequired,
};

const NO_PICK = { agent: null, versionId: "" };

// Why a connect was refused, for the codes the request can answer with.
// The server's reasons are lowercase clauses joined by "; ". Shown as sentences.
const asSentences = (text) =>
  text
    .split("; ")
    .map((part) => `${part.charAt(0).toUpperCase()}${part.slice(1)}`)
    .join(". ")
    .replace(/([^.])$/, "$1.");

const refusalCopy = (error, word) =>
  ({
    environment_run_in_progress:
      "A run of this environment is still going. Connect your agent once it finishes.",
    agent_type_mismatch: `This environment tests ${word} agents. Pick a ${word} agent.`,
    environment_not_connectable:
      "Only a finished Build from scratch environment can take an agent this way.",
    environment_not_found: "This environment no longer exists.",
    // Its reason says what to do about this agent, so it's shown as is.
    adaptation_agent_unsupported:
      typeof error?.message === "string" && error.message
        ? asSentences(error.message)
        : "This kind of agent can't be connected to an environment yet. Pick another agent.",
    environment_connect_in_progress:
      "Another agent is being connected to this environment. Wait for it to finish, then try again.",
    agent_tools_unavailable:
      "This agent's tools haven't been read from its code yet. Confirm them on its Definition tab, then try again.",
  })[error?.error] || errorMessage(error);

// Where the GitHub install sends the browser back: this page, with the drawer open at GitHub.
const githubReturnTo = ({ pathname, search }) => {
  const query = new URLSearchParams(search);
  query.delete("github");
  query.set(CONNECT_PARAM, "github");
  return `${pathname}?${query}`;
};

/**
 * Connect agent on an environment built from a design: pick a connected agent
 * and the version to test, and Use it here starts connecting it onto this
 * environment. The check, the review and Connect follow in this same drawer,
 * which closes on the environment once the agent is on it. Connecting a new
 * agent in the second drawer saves it to Agents and brings it back picked, on
 * Retell, Vapi, GitHub and upload; the other ways are still UI only and add a
 * sample agent.
 */
export default function ConnectAgentDrawer({ open, env, resumeWay, onClose }) {
  const reduce = usePrefersReducedMotion();
  const modality =
    (env?.agentType || env?.surface) === "voice" ? "voice" : "text";
  const word = TYPE_WORD[modality];
  // The same ways as Build environment: no code ones while agent reading is off.
  const ways = useConnectWays();
  const [samples, setSamples] = useState([]);
  const methods = useForm({ defaultValues: NO_PICK });
  const { watch, getValues, reset } = methods;
  const picked = watch("agent");
  const versionId = watch("versionId");
  const version = useAgentVersion(
    picked && !picked.sample ? picked.id : null,
    versionId || null,
  );
  const setPicked = useCallback(
    (agent) => {
      if (getValues("agent")?.id === agent.id) return;
      reset({ agent, versionId: "" });
    },
    [getValues, reset],
  );
  // How the picked version fits this environment's suite, as "Use with my
  // agent" checks it; the person can change the pairing.
  const suiteId = env?.suiteId || null;
  const fitVersionId =
    picked && !picked.sample && suiteId ? versionId || null : null;
  const [edited, setEdited] = useState({ versionId: null, pairing: null });
  const pairing = edited.versionId === fitVersionId ? edited.pairing : null;
  const fitQuery = useFit({ suiteId, agentVersionId: fitVersionId, pairing });
  const fit = fitQuery.fit && {
    ...fitQuery.fit,
    rows: pairedRows(fitQuery.fit, pairing),
  };
  const noAgentTools =
    Boolean(fit && fitQuery.counted) && !(fit.agent_tools || []).length;
  // A long list leaves the version and the fit below the fold: bring them up.
  const fitRef = useRef(null);
  const fitShown = Boolean(fit || fitQuery.error);
  useEffect(() => {
    if (fitVersionId && fitShown)
      fitRef.current?.scrollIntoView?.({
        behavior: reduce ? "auto" : "smooth",
        block: "nearest",
      });
  }, [fitVersionId, fitShown, reduce]);
  const pair = (worldTool, agentTool) =>
    setEdited((was) => ({
      versionId: fitVersionId,
      pairing: {
        ...((was.versionId === fitVersionId && was.pairing) ||
          pairingOf(fit.rows)),
        [worldTool]: agentTool,
      },
    }));
  const queryClient = useQueryClient();
  const connect = useConnectAgentInPlace();
  // { jobId, agent, approved } once Use X here has started a connect.
  const [connection, setConnection] = useState(null);
  const [hostedDialogOpen, setHostedDialogOpen] = useState(false);
  // One key per attempt: sending the same pick again is the same connection.
  const [key, setKey] = useState(harnessIdempotencyKey);
  // A refusal is about the pick it was sent with.
  const { reset: clearRefusal } = connect;
  useEffect(() => clearRefusal(), [picked?.id, versionId, clearRefusal]);
  const ready =
    !!picked &&
    !picked.sample &&
    !!versionId &&
    !!version.data &&
    !version.isError &&
    !noAgentTools &&
    !!fit &&
    fitQuery.counted &&
    !connect.isPending &&
    // Sending the same pick while another connect runs gets the same refusal.
    connect.error?.error !== "environment_connect_in_progress";
  const submit = () =>
    connect.mutate(
      {
        environment_id: env.id,
        agent_version_id: versionId,
        name: `${env.name} · ${picked.name}`,
        idempotency_key: key,
        pairing: pairingOf(fit.rows),
        mode: "review",
      },
      {
        onSuccess: (created) =>
          setConnection({
            jobId: created.job.job_id,
            agent: picked,
            approved: false,
          }),
        onError: (error) => {
          if (error?.error === "idempotency_conflict")
            setKey(harnessIdempotencyKey());
        },
      },
    );
  // An agent just connected here goes straight to its review when its fit leaves nothing to
  // decide; otherwise the fit is brought to the top so the person sees what needs them.
  const [fresh, setFresh] = useState(null);
  const freshPicked = Boolean(fresh && fresh === picked?.id);
  // A repository or folder already connected comes back as that agent, so show its own name.
  const [savedId, setSavedId] = useState(null);
  const savedName = useAgentDetail(savedId).data?.name;
  useEffect(() => {
    const agent = getValues("agent");
    if (savedName && agent?.id === savedId && agent.name !== savedName)
      methods.setValue("agent", { ...agent, name: savedName });
  }, [savedName, savedId, getValues, methods]);
  const settled = Boolean(
    fitQuery.error ||
      version.isError ||
      (fit && fitQuery.counted && (noAgentTools || version.data)),
  );
  const goStraight = ready && fitVerdict(fit).verdict === "ready";
  useEffect(() => {
    if (!freshPicked || !settled) return;
    setFresh(null);
    if (goStraight) submit();
    else
      fitRef.current?.scrollIntoView?.({
        behavior: reduce ? "auto" : "smooth",
        block: "start",
      });
    // submit is rebuilt each render; this runs once, when the fresh agent's fit settles.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [freshPicked, settled]);
  const footerNote = connect.error
    ? { text: refusalCopy(connect.error, word), error: true }
    : noAgentTools
      ? {
          text: "This agent has no tools of its own to pair with this world's. Choose another agent.",
        }
      : picked?.sample
        ? {
            text: "A sample agent can't be used here. Pick an agent you've connected.",
          }
        : null;
  // { onConnected, item? } while the second drawer is open.
  const [connecting, setConnecting] = useState(null);

  const requestConnect = useCallback(
    ({ onConnected }) => setConnecting({ onConnected }),
    [],
  );
  const connectApi = useMemo(
    () => ({ requestConnect, samples }),
    [requestConnect, samples],
  );
  const connectMode = useMemo(
    () =>
      connecting?.item && {
        item: connecting.item,
        modality,
        sample: true,
        // A new agent comes back picked in the list.
        onConnected: (agent) => {
          setSamples((s) => [agent, ...s]);
          enqueueSnackbar(
            uiOnlyText(
              `UI only: ${agent.name} is connected as a sample agent.`,
              `${agent.name} was added.`,
            ),
            { variant: "info" },
          );
          connecting.onConnected?.(agent);
          setConnecting(null);
          setPicked(agent);
        },
      },
    [connecting, modality, setPicked],
  );
  // A code agent is a chat agent, so a voice environment has no code ways.
  // LiveKit and phone agents can't be connected in place yet.
  const connectWays = connectItemsFor(modality, ways.items).filter(
    (it) =>
      (modality === "text" || !LIVE_CODE.has(it.id)) && !NO_TOOLS.has(it.id),
  );
  // With one way to connect there's nothing to choose: its form opens straight away.
  const onlyWay =
    !ways.pending && connectWays.length === 1 ? connectWays[0] : null;
  // Back from the GitHub install, the drawer opens at the way it left from.
  const location = useLocation();
  const resumeItem =
    open && resumeWay ? connectWays.find((it) => it.id === resumeWay) : null;
  useEffect(() => {
    if (resumeItem) setConnecting((c) => c || { item: resumeItem });
  }, [resumeItem]);
  const wayItem = connecting && (connecting.item || onlyWay);
  const liveFlow = liveFlowOf(wayItem, modality);
  const Form =
    connecting?.item && !liveFlow && CONNECT_FORMS[connecting.item.setup.panel];
  // A real agent comes back picked in the list, as a sample one does.
  const onLiveConnected = (saved) => {
    setFresh(saved.id);
    setSavedId(saved.id);
    // A saved agent may not say where it came from; the card and Sync need it.
    const agent = {
      ...saved,
      source: saved.source || LIVE_SOURCE[liveFlow.kind] || liveFlow.platform,
    };
    connecting?.onConnected?.(agent);
    setConnecting(null);
    setPicked(agent);
  };
  // Back from a way's form to the ways, or to the agent list when there's nothing else to pick.
  const backFromConnect = () =>
    connecting?.item && !onlyWay
      ? setConnecting((c) => ({ ...c, item: null }))
      : setConnecting(null);
  // Picking a way opens its form below the list, brought into view.
  const formRef = useRef(null);
  const pickedWay = connecting?.item?.id;
  useEffect(() => {
    if (pickedWay)
      formRef.current?.scrollIntoView({
        behavior: reduce ? "auto" : "smooth",
        block: "start",
      });
  }, [pickedWay, reduce]);
  const closeAll = () => {
    setConnecting(null);
    onClose();
  };
  // A connect not yet approved has no way back once the drawer lets it go, so leaving it stops it.
  const leaveConnection = () => {
    if (connection && !connection.approved)
      cancelHarnessJob(connection.jobId).catch(() => {});
    setConnection(null);
    setKey(harnessIdempotencyKey());
  };
  const closeDrawer = () => {
    if (connection && !connection.approved) leaveConnection();
    onClose();
  };
  const onConnected = useCallback(() => {
    refreshFollowers(queryClient, env.id);
    queryClient.invalidateQueries({ queryKey: ["harness-jobs"] });
    enqueueSnackbar(`${connection?.agent.name} is connected to ${env.name}.`, {
      variant: "success",
    });
    setConnection(null);
    setKey(harnessIdempotencyKey());
    reset(NO_PICK);
    onClose();
  }, [queryClient, env.id, env.name, connection?.agent.name, reset, onClose]);

  return (
    <ConnectNewAgentContext.Provider value={connectApi}>
      {/* One drawer at a time: the picker gives way while a new agent is
          connected; closing either closes both. */}
      <SideDrawer
        open={open && !connecting}
        onClose={closeDrawer}
        width={480}
        hideClose
      >
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Header
            title={connectTitleFor(modality)}
            subtitle={
              !connection
                ? `This is a ${word} environment, so it tests a ${word} agent.`
                : connection.approved
                  ? "You can close this. Connecting carries on."
                  : "Nothing changes here until you connect."
            }
            onClose={closeDrawer}
          />
          {connection ? (
            <ConnectReview
              jobId={connection.jobId}
              agent={connection.agent}
              envId={env.id}
              envName={env.name}
              onBack={leaveConnection}
              onApproved={() =>
                setConnection((was) => was && { ...was, approved: true })
              }
              onConnected={onConnected}
            />
          ) : (
            <>
              <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
                {/* Enter in the search box must not submit the page. */}
                <FormProvider
                  methods={methods}
                  onSubmit={(event) => event.preventDefault()}
                >
                  <PickAgent
                    modality={modality}
                    samples={samples}
                    picked={picked}
                    onPick={setPicked}
                    onConnectNew={() => setConnecting({})}
                  />
                </FormProvider>
                {modality !== "voice" && env?.id && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                    sx={{
                      mt: 2,
                      px: 1.5,
                      py: 1,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Typography sx={{ ...T12, color: "text.secondary" }}>
                      No external endpoint? Run a Playground / hosted chat agent
                      directly against this environment.
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      onClick={() => setHostedDialogOpen(true)}
                      sx={{ ...BTN_SX, flexShrink: 0 }}
                    >
                      Run Playground agent
                    </Button>
                  </Stack>
                )}
                {hostedDialogOpen && (
                  <HostedAgentDialog
                    release={{
                      name: env.name || "Environment",
                      suites: suiteId
                        ? [{ id: suiteId, name: env.name || "Suite", scenario_count: 0 }]
                        : [],
                    }}
                    environmentId={env.id}
                    open={hostedDialogOpen}
                    onClose={() => {
                      setHostedDialogOpen(false);
                    }}
                  />
                )}
                <Collapse
                  in={Boolean(fitVersionId)}
                  timeout={reduce ? 0 : "auto"}
                  unmountOnExit
                >
                  <Box ref={fitRef} sx={{ pt: 2.5, scrollMarginBottom: 16 }}>
                    {fitQuery.reading ? (
                      <Stack spacing={1.5}>
                        <Typography sx={{ ...T12, color: "text.secondary" }}>
                          {`Reading ${picked.name}'s code. This takes a few minutes.`}
                        </Typography>
                        <ContentSkeleton
                          rows={3}
                          label={`Reading ${picked.name}'s code`}
                        />
                      </Stack>
                    ) : fitQuery.error ? (
                      <Alert
                        severity="error"
                        sx={T12}
                        action={
                          <Button variant="outlined"
                            size="small"
                            color="inherit"
                            onClick={() => fitQuery.retry()}
                          >
                            Retry
                          </Button>
                        }
                      >
                        {errorMessage(fitQuery.error)}
                      </Alert>
                    ) : fit ? (
                      <WorldFitReport
                        agentName={picked.name}
                        fit={fit}
                        counting={!fitQuery.counted}
                        onPair={pair}
                      />
                    ) : (
                      <ContentSkeleton
                        rows={3}
                        label="Reading your agent's tools"
                      />
                    )}
                  </Box>
                </Collapse>
              </Box>
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="flex-end"
                spacing={1}
                sx={{
                  px: 2.5,
                  py: 1.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                {footerNote && (
                  <Fade
                    in
                    key={footerNote.text}
                    timeout={reduce ? 0 : undefined}
                  >
                    <Typography
                      role={footerNote.error ? "alert" : undefined}
                      sx={{
                        ...T12,
                        flex: 1,
                        color: footerNote.error
                          ? "error.main"
                          : "text.secondary",
                      }}
                    >
                      {footerNote.text}
                    </Typography>
                  </Fade>
                )}
                <Button
                  size="small"
                  onClick={closeDrawer}
                  sx={{ ...BTN_SX, color: "text.secondary" }}
                >
                  Cancel
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={!ready}
                  onClick={submit}
                  startIcon={
                    connect.isPending ? (
                      <CircularProgress size={14} color="inherit" />
                    ) : null
                  }
                  sx={BTN_SX}
                >
                  {picked ? `Use ${picked.name} here` : "Pick an agent"}
                </Button>
              </Stack>
            </>
          )}
        </Stack>
      </SideDrawer>
      <SideDrawer open={!!connecting} onClose={closeAll} width={640} hideClose>
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Header
            title={connectTitleFor(modality)}
            subtitle={`This is a ${word} environment, so only ${word} connections are shown.`}
            uiOnly={!!wayItem && !liveFlow}
            onBack={backFromConnect}
            onClose={closeAll}
          />
          {liveFlow ? (
            <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
              {liveFlow.kind === "platform" && (
                <PlatformConnectFlow
                  key={liveFlow.platform}
                  platform={liveFlow.platform}
                  agentType={
                    modality === "voice" ? AGENT_TYPES.VOICE : AGENT_TYPES.CHAT
                  }
                  onConnected={onLiveConnected}
                />
              )}
              {liveFlow.kind === "github" && (
                <GitHubConnectFlow
                  draftKey={DRAFT_KEY}
                  outcome={
                    new URLSearchParams(location.search).get("github") ||
                    undefined
                  }
                  returnTo={githubReturnTo(location)}
                  onConnected={onLiveConnected}
                />
              )}
              {liveFlow.kind === "upload" && (
                <UploadConnectFlow
                  draftKey={DRAFT_KEY}
                  onConnected={onLiveConnected}
                />
              )}
            </Box>
          ) : (
            <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
              <ConnectSection
                items={connectWays}
                uploadSlot={({ item, onPick }) => (
                  // A dropped folder is read here; the upload opens on the agents it found.
                  <UploadDropZone
                    onScanned={({ folder, scanId, kind }) => {
                      onPick(item);
                      saveConnectDraft(
                        {
                          stage: "agents",
                          folder: scannedFolder({ folder, kind }),
                          scanId,
                        },
                        UPLOAD_SOURCE,
                        DRAFT_KEY,
                      );
                    }}
                  />
                )}
                availabilityNote={ways.note}
                availabilityHint={ways.operatorHint}
                channelNote={connectNoteFor(modality)}
                head={false}
                selectedId={pickedWay}
                onPick={(item) => setConnecting((c) => ({ ...c, item }))}
              />
              {Form && (
                <Fade
                  key={pickedWay}
                  in
                  appear
                  timeout={reduce ? 0 : undefined}
                >
                  <Box ref={formRef} sx={{ mt: 2.5, scrollMarginTop: 16 }}>
                    <ConnectModeContext.Provider value={connectMode}>
                      <Form item={connecting.item} onBusyChange={() => {}} />
                    </ConnectModeContext.Provider>
                  </Box>
                </Fade>
              )}
            </Box>
          )}
        </Stack>
      </SideDrawer>
    </ConnectNewAgentContext.Provider>
  );
}
ConnectAgentDrawer.propTypes = {
  resumeWay: PropTypes.string,
  open: PropTypes.bool,
  env: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    agentType: PropTypes.string,
    surface: PropTypes.string,
    // The design's suite, from its job's design_result.
    suiteId: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
};
