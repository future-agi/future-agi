import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  IconButton,
  InputAdornment,
  Link,
  Radio,
  Skeleton,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";

import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { useSnackbar } from "src/components/snackbar";
import { RouterLink } from "src/routes/components";
import { useRouter } from "src/routes/hooks";
import { paths } from "src/routes/paths";
import {
  ISSUE_EPOCH_PLAN,
  isReadyEnvironment,
  useCodeAgentEnvironments,
  useCreateIssueEpoch,
  useIssueEpoch,
  useIssueEpochPlan,
  useRunIssueEpoch,
  useStopIssueEpoch,
} from "src/api/errorFeed/epochFromIssue";
import { useErrorFeedTraces } from "src/api/errorFeed/error-feed";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";
import {
  buildEnvironmentReturnHref,
  saveReturnToIssue,
} from "src/sections/simulate/environments/workspace/returnToIssue";
import EvidenceCaseCard from "src/sections/simulate/environments/evidence/EvidenceCaseCard";
import LinkProjectModal from "src/sections/simulate/environments/evidence/LinkProjectModal";
import { observeHref } from "src/sections/simulate/environments/evidence/evidence.constants";
import { Row } from "src/sections/simulate/environments/workspace/improvements/LaunchLimits";
import EpochLaunchFields from "src/sections/simulate/environments/workspace/improvements/EpochLaunchFields";
import { sheetSx } from "src/sections/simulate/environments/workspace/improvements/launchFormView";
import { useLaunchForm } from "src/sections/simulate/environments/workspace/improvements/useLaunchForm";
import {
  blockerAction,
  blockerHint,
  shipHeadline,
} from "src/sections/simulate/environments/workspace/improvements/epochBlockers";
import { fixName } from "src/sections/simulate/environments/workspace/improvements/fixRunView";

import {
  PRE_LAUNCH,
  epochHref,
  epochKey,
  epochLabel,
  epochSentence,
  isEpochLive,
} from "./issueEpochView";

const AGENT_SOURCE = {
  github: "GitHub",
  archive: "Uploaded",
  vapi: "Vapi",
  retell: "Retell",
  provider: "Hosted",
  endpoint: "Endpoint",
};
const AGENT_TYPE = { voice: "Voice", chat: "Chat" };
// Why the plan picked a trace, in words.
const PICK_REASON = {
  example: "Picked because it's a typical example of this issue",
  cited: "Picked because the root cause analysis cites it",
  recent: "Picked because it's recent",
};
// The issue's newest traces, read once for the picks' messages. A pick that isn't
// among them is named by its id.
const MESSAGE_TRACES = { limit: 100 };
const UNIT_NOUN = { call: "call", session: "session", trace: "trace" };
// No job on the issue yet: a new plan is for "none".
const NO_JOB = "none";

const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
// Above this many environments the picker gets a search box.
const SEARCH_FROM = 8;

// A step's heading and the sentence under it.
function StepIntro({ title, children }) {
  return (
    <Box sx={{ mb: 1.5 }}>
      {title ? (
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {title}
        </Typography>
      ) : null}
      {children ? (
        <Typography
          sx={{ typography: "s2", color: "text.secondary", mt: 0.25 }}
        >
          {children}
        </Typography>
      ) : null}
    </Box>
  );
}
StepIntro.propTypes = { title: PropTypes.node, children: PropTypes.node };

// A small list heading: 11/500, tertiary, sentence case.
function GroupLabel({ children }) {
  return (
    <Typography
      sx={{
        typography: "s3",
        fontWeight: 500,
        color: "text.tertiary",
        mt: 1.5,
        mb: 0.75,
        "&:first-of-type": { mt: 0 },
      }}
    >
      {children}
    </Typography>
  );
}
GroupLabel.propTypes = { children: PropTypes.node };

const scenariosHref = (envId) =>
  paths.dashboard.simulate.environments.workspaceTab(envId, "scenarios");
// A refusal's body: its code, message and any fields it names, at the top level
// (the app's axios spreads it onto the error; fixErrorOf reads the same).
const refusalOf = (error) => error?.response?.data ?? error ?? {};

// What the review can keep: drafted cases, and repeats of a scenario the suite
// still holds. A repeat whose original is gone names none, and can't run.
const isKeepable = (one) =>
  one.status === "drafted" ||
  (one.status === "duplicate" && !!one.duplicate_of);

function Footer({ note, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        position: "sticky",
        bottom: 0,
        mt: "auto",
        px: 2,
        py: 1.5,
        borderTop: 1,
        borderColor: "divider",
        bgcolor: "background.paper",
        zIndex: 1,
      }}
    >
      <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
        {note}
      </Typography>
      {children}
    </Stack>
  );
}
Footer.propTypes = { note: PropTypes.node, children: PropTypes.node };

// A step with nothing to fill in: its message and one action, centred in the drawer.
function CenteredMessage({ title, children, action, ...rest }) {
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        textAlign: "center",
        px: 4,
        py: 6,
      }}
      {...rest}
    >
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        {title}
      </Typography>
      <Typography
        sx={{
          typography: "s2",
          color: "text.secondary",
          mt: 0.5,
          maxWidth: 420,
        }}
      >
        {children}
      </Typography>
      <Box sx={{ mt: 2 }}>{action}</Box>
    </Box>
  );
}
CenteredMessage.propTypes = {
  title: PropTypes.node,
  children: PropTypes.node,
  action: PropTypes.node,
};

// No ready code-agent environment exists yet: save return context so once the
// user builds one they can jump right back to this issue with Run Epoch open.
function NoEnvironment({
  clusterId,
  projectId,
  issueTitle,
  projectLinked,
  onLinkAgent,
  canRun,
}) {
  const router = useRouter();
  const handleBuild = () => {
    saveReturnToIssue({ clusterId, projectId, title: issueTitle ?? null });
    router.push(buildEnvironmentReturnHref(clusterId, projectId));
  };
  return (
    <CenteredMessage
      data-testid="epoch-no-environment"
      title="No environment can run an epoch yet"
      action={
        <Stack direction="row" spacing={1} justifyContent="center">
          {projectLinked === false && onLinkAgent ? (
            <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
              <Button
                size="small"
                variant="outlined"
                disabled={!canRun}
                startIcon={
                  <Iconify icon="solar:link-minimalistic-2-linear" width={13} />
                }
                onClick={onLinkAgent}
                data-testid="epoch-no-env-link-agent"
              >
                Link agent
              </Button>
            </ViewerLock>
          ) : null}
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handleBuild}
            data-testid="epoch-build-environment"
          >
            Build an environment
          </Button>
        </Stack>
      }
    >
      An epoch runs on a code agent, uploaded or from GitHub, in one of its
      environments. Build one for this issue&apos;s agent, then come back here.
    </CenteredMessage>
  );
}
NoEnvironment.propTypes = {
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  issueTitle: PropTypes.string,
  projectLinked: PropTypes.bool,
  onLinkAgent: PropTypes.func,
  canRun: PropTypes.bool.isRequired,
};

function hostedAgentExplanation(linkedAgent) {
  const name = linkedAgent?.name || "This agent";
  const source =
    AGENT_SOURCE[String(linkedAgent?.source_kind || "").toLowerCase()] ||
    linkedAgent?.source_kind ||
    "";
  const where = source ? ` (${source})` : "";
  return `${name} runs on a hosted platform${where}, so Epoch can't edit its code or run an automated search. You can still test changes you make yourself with Verify a change on its environment's Epochs tab.`;
}

// The first time per project: which environment runs this issue's epochs. The
// plan remembers the choice for the project's next ones. One bordered row per
// environment, grouped by the agent's channel.
// The picker's tabs: every environment, then one per agent type present.
const TYPE_ORDER = ["Chat", "Voice", "Other"];
const typeOf = (env) => AGENT_TYPE[env.agent_type] || "Other";

function EnvironmentPicker({ environments, value, onPick }) {
  // Keep non-ready environments visible alongside ready ones (ready first) and
  // label them Not ready using the existing status field; the server's readiness
  // check remains the final word if the state changes after selection.
  const readyEnvironments = [
    ...environments.filter(isReadyEnvironment),
    ...environments.filter((env) => !isReadyEnvironment(env)),
  ];
  const [picked, setPicked] = useState(value);
  const [query, setQuery] = useState("");
  const [tab, setTab] = useState("All");
  const types = TYPE_ORDER.filter((t) =>
    readyEnvironments.some((env) => typeOf(env) === t),
  );
  const q = query.trim().toLowerCase();
  const inTab =
    tab === "All"
      ? readyEnvironments
      : readyEnvironments.filter((env) => typeOf(env) === tab);
  const shown = q
    ? inTab.filter((env) => env.name.toLowerCase().includes(q))
    : inTab;
  // A pick that the tab or the search hides is dropped, so Continue never
  // acts on an environment the person can no longer see.
  const narrow = (nextTab, nextQuery) => {
    const nq = nextQuery.trim().toLowerCase();
    const visible = readyEnvironments.filter(
      (env) =>
        (nextTab === "All" || typeOf(env) === nextTab) &&
        (!nq || env.name.toLowerCase().includes(nq)),
    );
    setTab(nextTab);
    setQuery(nextQuery);
    if (!visible.some((env) => env.id === picked)) setPicked(null);
  };
  const meta = (env) =>
    [
      AGENT_SOURCE[env.source_kind],
      tab === "All" ? AGENT_TYPE[env.agent_type] : null,
    ]
      .filter(Boolean)
      .join(" · ");
  return (
    <>
      <Box sx={{ px: 2, pt: 2, pb: 2 }}>
        <StepIntro title="Where it runs">
          Pick the environment that tests this issue&apos;s agent. This
          project&apos;s next epochs use it too.
        </StepIntro>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1.5 }}>
          {readyEnvironments.length > SEARCH_FROM ? (
            <TextField
              size="small"
              placeholder="Search environments"
              value={query}
              onChange={(e) => narrow(tab, e.target.value)}
              inputProps={{ "aria-label": "Search environments" }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="solar:magnifer-linear"
                      width={14}
                      sx={{ color: "text.disabled" }}
                    />
                  </InputAdornment>
                ),
              }}
              sx={{ flex: 1, minWidth: 0 }}
            />
          ) : null}
          {types.length > 1 ? (
            <ToggleButtonGroup
              exclusive
              size="small"
              value={tab}
              onChange={(_, next) => next && narrow(next, query)}
              aria-label="Agent type"
              sx={{ flexShrink: 0 }}
            >
              {["All", ...types].map((t) => (
                <ToggleButton key={t} value={t}>
                  {t}
                  <Box
                    component="span"
                    sx={{ ml: 0.5, color: "text.disabled" }}
                  >
                    {t === "All"
                      ? readyEnvironments.length
                      : readyEnvironments.filter((env) => typeOf(env) === t)
                          .length}
                  </Box>
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          ) : null}
        </Stack>
        <Box
          data-testid="epoch-environments"
          role="radiogroup"
          aria-label="Environments"
          sx={
            shown.length
              ? {
                  border: 1,
                  borderColor: "divider",
                  borderRadius: 1,
                  overflow: "hidden",
                }
              : null
          }
        >
          {shown.map((env, i) => {
            const selected = picked === env.id;
            return (
              <Box
                key={env.id}
                component="label"
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1.25,
                  px: 1.25,
                  minHeight: 40,
                  borderTop: i ? 1 : 0,
                  borderColor: "divider",
                  cursor: "pointer",
                  bgcolor: selected ? "action.selected" : "transparent",
                  "&:hover": selected ? {} : { bgcolor: "action.hover" },
                }}
              >
                <Radio
                  size="small"
                  checked={selected}
                  onChange={() => setPicked(env.id)}
                  inputProps={{ "aria-label": env.name }}
                  sx={{ p: 0 }}
                />
                <Typography
                  noWrap
                  sx={{
                    typography: "s1",
                    flex: 1,
                    minWidth: 0,
                    fontWeight: selected ? 500 : 400,
                  }}
                >
                  {env.name}
                </Typography>
                {!isReadyEnvironment(env) ? (
                  <Box
                    component="span"
                    data-testid="environment-not-ready"
                    sx={{
                      typography: "s3",
                      px: 0.75,
                      py: 0.25,
                      borderRadius: 0.75,
                      bgcolor: "status.warning.bg",
                      color: "status.warning.fg",
                      flexShrink: 0,
                    }}
                  >
                    Not ready
                  </Box>
                ) : null}
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    flexShrink: 0,
                  }}
                >
                  {meta(env)}
                </Typography>
              </Box>
            );
          })}
          {!shown.length ? (
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {q
                ? `No environment matches "${query.trim()}".`
                : "No environment of this type."}
            </Typography>
          ) : null}
        </Box>
      </Box>
      <Footer note="Only environments of code agents are listed.">
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!picked}
          onClick={() => onPick(picked)}
        >
          Continue
        </Button>
      </Footer>
    </>
  );
}
EnvironmentPicker.propTypes = {
  environments: PropTypes.array.isRequired,
  value: PropTypes.string,
  onPick: PropTypes.func.isRequired,
};

// Shown on hover or keyboard focus of the row, and out of the layout until then so the
// message has the whole row. Always there without a mouse.
const rowActionSx = {
  "@media (hover: hover)": {
    "[data-testid=epoch-pick]:not(:hover):not(:focus-within) &": {
      position: "absolute",
      opacity: 0,
      pointerEvents: "none",
    },
  },
};

// One picked trace by what the user said in it. The message opens the trace; hovering
// it says why the plan picked it.
function PickRow({ pick, message, loading, projectId, taken, onSwap }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        px: 1.25,
        position: "relative",
        minHeight: 36,
        borderTop: 1,
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0 },
        "&:hover, &:focus-within": { bgcolor: "action.hover" },
      }}
      data-testid="epoch-pick"
    >
      <Tooltip
        title={PICK_REASON[pick.reason] || ""}
        placement="top-start"
        arrow
        // The link keeps the message as its name; the reason describes it.
        describeChild
      >
        <Link
          href={observeHref(projectId, pick.unit, pick) ?? undefined}
          target="_blank"
          rel="noopener"
          underline="hover"
          color="text.primary"
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flex: 1,
            minWidth: 0,
            minHeight: 36,
          }}
        >
          {loading ? (
            <Skeleton width="60%" data-testid="epoch-pick-loading" />
          ) : (
            <Typography
              component="span"
              noWrap
              sx={{ typography: message ? "s2" : "code_sm", minWidth: 0 }}
            >
              {message || String(pick.source_id ?? "").slice(0, 12)}
            </Typography>
          )}
          <Iconify
            icon="solar:arrow-right-up-linear"
            width={14}
            sx={{
              ml: "auto",
              flexShrink: 0,
              color: "text.secondary",
              ...rowActionSx,
            }}
          />
        </Link>
      </Tooltip>
      {taken ? (
        <Typography sx={{ typography: "s3", flexShrink: 0 }}>
          In review for another epoch
        </Typography>
      ) : null}
      {onSwap ? (
        <Tooltip title="Swap for another trace" arrow>
          <IconButton
            size="small"
            aria-label="Swap"
            onClick={onSwap}
            // A trace another epoch reviews has to be swapped: always offered.
            sx={{ color: "text.secondary", ...(taken ? {} : rowActionSx) }}
          >
            <Iconify icon="solar:transfer-horizontal-linear" width={14} />
          </IconButton>
        </Tooltip>
      ) : null}
    </Stack>
  );
}
PickRow.propTypes = {
  pick: PropTypes.object.isRequired,
  message: PropTypes.string,
  loading: PropTypes.bool,
  projectId: PropTypes.string,
  taken: PropTypes.bool,
  onSwap: PropTypes.func,
};

// Why nothing can be drafted here now, and the way out: a page that fixes it, or
// another environment when this one's agent can't be changed.
function BlockedAlert({ blocked, environmentId, onChangeEnvironment }) {
  const next = blockerAction(blocked.code, environmentId);
  const hint = blockerHint(blocked.code);
  let action = null;
  if (next) {
    action = (
      <Link
        component={RouterLink}
        href={next.href}
        color="inherit"
        underline="always"
        typography="s1"
        data-testid="epoch-blocker-action"
      >
        {next.label}
      </Link>
    );
  } else if (blocked.code === "fix_agent_not_editable") {
    action = (
      <Button variant="outlined" color="inherit" size="small" onClick={onChangeEnvironment}>
        Pick another environment
      </Button>
    );
  }
  return (
    <Alert
      severity="warning"
      sx={{ mt: 1.5 }}
      action={action}
      data-testid="epoch-blocked"
    >
      {hint ? `${blocked.message} ${hint}` : blocked.message}
    </Alert>
  );
}
BlockedAlert.propTypes = {
  blocked: PropTypes.object.isRequired,
  environmentId: PropTypes.string.isRequired,
  onChangeEnvironment: PropTypes.func.isRequired,
};

// How the winner would ship, and what a pull request still needs.
function ShipsAsRow({ ship }) {
  const next = ship.blocked ? blockerAction(ship.blocked.code) : null;
  return (
    <Row even k="Ships as">
      <Typography sx={{ typography: "s2" }}>{shipHeadline(ship)}</Typography>
      {ship.blocked ? (
        <Typography
          sx={{ typography: "s3", color: "text.secondary" }}
          data-testid="epoch-ship-blocked"
        >
          {ship.blocked.message}{" "}
          {next ? (
            <Link component={RouterLink} href={next.href} underline="always">
              {next.label}
            </Link>
          ) : null}
        </Typography>
      ) : null}
    </Row>
  );
}
ShipsAsRow.propTypes = { ship: PropTypes.object.isRequired };

// The slim plan: no model call. The traces it samples and why, the one builder turn
// that drafts them, and where the epoch's budget is set.
function PlanForm({
  plan,
  clusterId,
  projectId,
  traceCount,
  onChangeEnvironment,
  onLinkAgent,
  canRun,
}) {
  const create = useCreateIssueEpoch();
  const { environment, blocked, sample } = plan;
  const [picks, setPicks] = useState(sample.picks);
  const [spares, setSpares] = useState(sample.alternates);
  const traces = useErrorFeedTraces(clusterId, MESSAGE_TRACES, {
    enabled: sample.picks.length > 0,
  });
  const messages = new Map(
    (traces.data?.traces ?? []).map((t) => [t.id, (t.input || "").trim()]),
  );
  // The fix the issue's root-cause analysis proposed starts the suggested change: open
  // (for an agent Epoch can edit) and sent as the diagnosis override unless the person
  // edits or hides it.
  const rcaFix = (plan.rca_fix || "").trim();
  const [editingDiagnosis, setEditingDiagnosis] = useState(
    Boolean(rcaFix) && plan.agent_editable !== false,
  );
  const [diagnosisOverride, setDiagnosisOverride] = useState(rcaFix);
  const failure = create.error ? fixErrorOf(create.error) : null;
  const taken = new Set(
    failure?.code === "issue_epoch_picks_in_review"
      ? refusalOf(create.error).member_ids ?? []
      : [],
  );
  const swap = (index) => {
    const [next, ...rest] = spares;
    setPicks((current) => current.map((p, i) => (i === index ? next : p)));
    setSpares(rest);
  };
  const unit = UNIT_NOUN[sample.unit] || "trace";
  const unitPlural = unit === "trace" ? "traces" : `${unit}s`;
  const totalTraces = sample.total ?? plan.issue?.trace_count ?? traceCount;
  const traceSummary = picks.length
    ? totalTraces != null && totalTraces >= picks.length
      ? `${plural(picks.length, "draft")} from ${picks.length} of ${totalTraces} failing ${unitPlural}`
      : `${plural(picks.length, "draft")} from ${picks.length} failing ${unitPlural}`
    : "No trace of this issue can be drafted in this environment.";
  const held = plan.issue_scenarios;
  const editable = plan.agent_editable !== false;
  const linkedAgent = plan.linked_agent ?? null;
  const linkedSource =
    AGENT_SOURCE[String(linkedAgent?.source_kind || "").toLowerCase()] || null;
  const diagnosis = plan.diagnosis ?? null;
  const hasDiagnosis = Boolean(
    diagnosis?.description ||
      diagnosis?.fix_hypothesis ||
      diagnosis?.falsifier ||
      rcaFix,
  );
  // Read-only unless the root-cause fix fills the field below.
  const suggested = rcaFix || diagnosis?.fix_hypothesis;
  const overrideLabel = rcaFix ? "Suggested change" : "Diagnosis override";
  const fitWarnings = plan.fit_warnings ?? [];
  const showBlockedAlert =
    Boolean(blocked) && (editable || blocked.code !== "fix_agent_not_editable");
  const trimmedOverride = diagnosisOverride.trim();

  return (
    <>
      <Box sx={{ px: 2, pt: 2, pb: 2 }} data-testid="epoch-plan">
        <StepIntro title="The plan">
          Nothing runs yet. Drafting turns these traces into scenarios you
          review next.
        </StepIntro>
        {/* The rows carry all the space, so the first and last match the rest. */}
        <Box sx={{ ...sheetSx, py: 0 }}>
          {(linkedAgent || plan.project_linked === false) && (
            <Row even k="Agent">
              {linkedAgent ? (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.75}
                  flexWrap="wrap"
                  data-testid="epoch-linked-agent"
                >
                  <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                    {linkedAgent.name}
                  </Typography>
                  {linkedSource ? (
                    <Chip size="small" label={linkedSource} />
                  ) : null}
                </Stack>
              ) : (
                <Stack direction="row" alignItems="center" spacing={1}>
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary" }}
                  >
                    No agent linked to this project
                  </Typography>
                  {onLinkAgent ? (
                    <ViewerLock
                      locked={!canRun}
                      title={WORKSPACE_COPY.viewer.run}
                    >
                      <Button
                        size="small"
                        variant="outlined"
                        disabled={!canRun}
                        startIcon={
                          <Iconify
                            icon="solar:link-minimalistic-2-linear"
                            width={13}
                          />
                        }
                        onClick={onLinkAgent}
                        data-testid="epoch-plan-link-agent"
                      >
                        Link agent
                      </Button>
                    </ViewerLock>
                  ) : null}
                </Stack>
              )}
            </Row>
          )}
          <Row even k="Runs in">
            <Stack direction="row" alignItems="baseline" spacing={1}>
              <Typography sx={{ typography: "s2" }}>
                {environment.name}
              </Typography>
              <Link
                component="button"
                type="button"
                underline="hover"
                onClick={onChangeEnvironment}
                sx={{ typography: "s3", color: "primary.main" }}
              >
                Change
              </Link>
            </Stack>
            {held ? (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {`Holds ${held.held} of at most ${held.limit} scenarios from issues.`}
              </Typography>
            ) : null}
          </Row>
          {(hasDiagnosis || editingDiagnosis) && (
            <Row even k="Diagnosis">
              <Stack spacing={0.5} data-testid="epoch-plan-diagnosis">
                {diagnosis?.description ? (
                  <Typography sx={{ typography: "s2" }}>
                    {diagnosis.description}
                  </Typography>
                ) : null}
                {suggested && !(rcaFix && editingDiagnosis) ? (
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {`Suggested change: ${suggested}`}
                  </Typography>
                ) : null}
                {diagnosis?.falsifier ? (
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {`Wrong if: ${diagnosis.falsifier}`}
                  </Typography>
                ) : null}
                {editingDiagnosis ? (
                  <TextField
                    fullWidth
                    multiline
                    minRows={2}
                    size="small"
                    label={overrideLabel}
                    placeholder="Steer what Epoch tries to fix instead of the stored diagnosis (optional)"
                    value={diagnosisOverride}
                    onChange={(e) => setDiagnosisOverride(e.target.value)}
                    inputProps={{ "aria-label": overrideLabel }}
                    data-testid="epoch-diagnosis-override"
                    sx={{ mt: 0.75 }}
                  />
                ) : null}
              </Stack>
            </Row>
          )}
          <Row even k="Traces">
            <Typography sx={{ typography: "s2" }}>{traceSummary}</Typography>
          </Row>
          {/* The full width of the sheet, so the messages have room. */}
          {picks.length > 0 ? (
            <Box
              sx={{
                // The Traces row's own space above the list, repeated below it.
                mb: 1,
                border: 1,
                borderColor: "divider",
                borderRadius: 1,
              }}
              data-testid="epoch-picks"
            >
              {picks.map((pick, i) => (
                <PickRow
                  key={pick.member_id}
                  pick={pick}
                  message={messages.get(pick.member_id)}
                  loading={traces.isLoading}
                  projectId={projectId}
                  taken={taken.has(pick.member_id)}
                  onSwap={spares.length ? () => swap(i) : undefined}
                />
              ))}
            </Box>
          ) : null}
          <Row even k="Drafting">
            <Typography sx={{ typography: "s2" }}>
              One builder turn, billed as authoring credits.
            </Typography>
          </Row>
          {editable ? (
            <Row even k="Budget" data-testid="epoch-plan-budget">
              <Typography sx={{ typography: "s2" }}>
                {`You set the epoch's budget and limits after the review, before anything runs. It stops at your budget, ${plan.defaults.budget_credits.toLocaleString("en-US")} credits by default.`}
              </Typography>
            </Row>
          ) : null}
          {editable && plan.ship ? <ShipsAsRow ship={plan.ship} /> : null}
        </Box>
        {!editable ? (
          <Alert
            severity="info"
            sx={{ mt: 1.5 }}
            action={
              <Button variant="outlined"
                color="inherit"
                size="small"
                onClick={onChangeEnvironment}
              >
                Pick another environment
              </Button>
            }
            data-testid="epoch-agent-not-editable"
          >
            {hostedAgentExplanation(linkedAgent)}
          </Alert>
        ) : null}
        {fitWarnings.length > 0 ? (
          <Alert
            severity="warning"
            sx={{ mt: 1.5 }}
            data-testid="epoch-fit-warnings"
          >
            <Stack spacing={0.5}>
              {fitWarnings.map((w) => (
                <Typography
                  key={`${w.code}:${w.message}`}
                  sx={{ typography: "s2" }}
                >
                  {w.message}
                </Typography>
              ))}
            </Stack>
          </Alert>
        ) : null}
        {!blocked && editable && !picks.length ? (
          <Alert
            severity="info"
            sx={{ mt: 1.5 }}
            action={
              <Button variant="outlined"
                color="inherit"
                size="small"
                onClick={onChangeEnvironment}
              >
                Pick another environment
              </Button>
            }
          >
            Its traces may have expired, or another import in this environment
            is still reviewing them.
          </Alert>
        ) : null}
        {showBlockedAlert ? (
          <BlockedAlert
            blocked={blocked}
            environmentId={environment.id}
            onChangeEnvironment={onChangeEnvironment}
          />
        ) : null}
        {failure ? (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {failure.message || "Could not start drafting."}
          </Alert>
        ) : null}
      </Box>
      <Footer note="You review the drafted scenarios before anything runs.">
        {editable ? (
          <Button
            size="small"
            variant="text"
            disabled={!!blocked || !picks.length}
            onClick={() => {
              // Hiding drops the override; opening again starts from the
              // root-cause fix, or empty without one.
              setDiagnosisOverride(editingDiagnosis ? "" : rcaFix);
              setEditingDiagnosis(!editingDiagnosis);
            }}
            sx={{ color: "text.secondary" }}
            data-testid="epoch-edit-plan"
          >
            {editingDiagnosis ? "Hide diagnosis" : "Edit plan"}
          </Button>
        ) : null}
        <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            // Once created, the issue's new job takes the drawer over.
            disabled={
              !canRun || !editable || !!blocked || !picks.length || create.isSuccess
            }
            loading={create.isPending}
            onClick={() =>
              create.mutate({
                cluster_id: clusterId,
                project_id: projectId,
                environment_id: environment.id,
                member_ids: picks.map((p) => p.member_id),
                ...(editingDiagnosis && trimmedOverride
                  ? { diagnosis_override: trimmedOverride }
                  : {}),
              })
            }
            data-testid="epoch-draft-scenarios"
          >
            Draft scenarios
          </LoadingButton>
        </ViewerLock>
      </Footer>
    </>
  );
}
PlanForm.propTypes = {
  plan: PropTypes.object.isRequired,
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string.isRequired,
  traceCount: PropTypes.number,
  onChangeEnvironment: PropTypes.func.isRequired,
  onLinkAgent: PropTypes.func,
  canRun: PropTypes.bool.isRequired,
};

function NewPlan({ clusterId, projectId, issueTitle, traceCount, canRun }) {
  const queryClient = useQueryClient();
  const [environmentId, setEnvironmentId] = useState(null);
  const [choosing, setChoosing] = useState(false);
  const [linking, setLinking] = useState(false);
  const plan = useIssueEpochPlan(
    { clusterId, projectId, environmentId },
    { enabled: true },
  );
  const handleLinked = (linkedEnvId) => {
    setLinking(false);
    setEnvironmentId(linkedEnvId);
    setChoosing(false);
    queryClient.invalidateQueries({ queryKey: [ISSUE_EPOCH_PLAN] });
  };
  const linkModal =
    linking && canRun ? (
      <LinkProjectModal
        projectId={projectId}
        onClose={() => setLinking(false)}
        onLinked={handleLinked}
      />
    ) : null;
  const unpicked = !!plan.data && !plan.data.environment;
  const hostedOnly =
    unpicked && plan.data.agent_editable === false && !!plan.data.linked_agent;
  // The plan says whether any of the caller's environments can run an epoch.
  const none = unpicked && plan.data.blocked?.code === "environment_none";
  const picking = choosing || (unpicked && !none && !hostedOnly);
  const environments = useCodeAgentEnvironments({ enabled: picking });
  if (hostedOnly && !choosing) {
    return (
      <>
        <CenteredMessage
          data-testid="epoch-agent-not-editable"
          title="Epoch can't edit this hosted agent"
          action={
            <Button
              size="small"
              variant="outlined"
              onClick={() => setChoosing(true)}
            >
              Pick another environment
            </Button>
          }
        >
          {hostedAgentExplanation(plan.data.linked_agent)}
        </CenteredMessage>
        {linkModal}
      </>
    );
  }
  if (none && !choosing) {
    return (
      <>
        <NoEnvironment
          clusterId={clusterId}
          projectId={projectId}
          issueTitle={issueTitle}
          projectLinked={plan.data?.project_linked}
          onLinkAgent={() => setLinking(true)}
          canRun={canRun}
        />
        {linkModal}
      </>
    );
  }
  if (picking) {
    if (environments.isLoading) {
      return (
        <Box sx={{ px: 2, pt: 2 }}>
          <ContentSkeleton variant="rows" rows={3} />
        </Box>
      );
    }
    // A failed read is not an empty list: building an environment would not help.
    if (environments.isError) {
      return (
        <Box sx={{ mx: 2, mt: 2 }}>
          <ErrorState
            title="Could not load your environments."
            onRetry={() => environments.refetch()}
          />
        </Box>
      );
    }
    if (!environments.data?.length) {
      return (
        <>
          <NoEnvironment
            clusterId={clusterId}
            projectId={projectId}
            issueTitle={issueTitle}
            projectLinked={plan.data?.project_linked}
            onLinkAgent={() => setLinking(true)}
            canRun={canRun}
          />
          {linkModal}
        </>
      );
    }
    return (
      <>
        {plan.data?.project_linked === false ? (
          <Alert
            severity="info"
            sx={{ mx: 2, mt: 2 }}
            action={
              <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  disabled={!canRun}
                  onClick={() => setLinking(true)}
                  data-testid="epoch-picker-link-agent"
                >
                  Link agent
                </Button>
              </ViewerLock>
            }
            data-testid="epoch-link-agent-banner"
          >
            This project isn&apos;t linked to an agent yet. Link its agent so
            future epochs pick the right environment automatically.
          </Alert>
        ) : null}
        <EnvironmentPicker
          environments={environments.data}
          value={environmentId ?? plan.data?.environment?.id ?? null}
          onPick={(id) => {
            setEnvironmentId(id);
            setChoosing(false);
          }}
        />
        {linkModal}
      </>
    );
  }
  if (plan.isLoading) {
    return (
      <Box sx={{ px: 2, pt: 2 }}>
        <ContentSkeleton variant="rows" rows={4} label="Reading the issue" />
      </Box>
    );
  }
  if (plan.error || !plan.data) {
    // The picked environment may not take evidence from this issue's project: offer
    // another one beside the retry, which can't succeed then.
    return (
      <Stack alignItems="center" spacing={1} sx={{ mx: 2, mt: 2 }}>
        <ErrorState
          title={
            fixErrorOf(plan.error).message ||
            "Could not plan an epoch for this issue."
          }
          onRetry={() => plan.refetch()}
        />
        <Button
          size="small"
          variant="outlined"
          onClick={() => setChoosing(true)}
        >
          Pick another environment
        </Button>
      </Stack>
    );
  }
  return (
    <>
      <PlanForm
        key={plan.data.environment.id}
        plan={plan.data}
        clusterId={clusterId}
        projectId={projectId}
        traceCount={traceCount}
        onChangeEnvironment={() => setChoosing(true)}
        onLinkAgent={() => setLinking(true)}
        canRun={canRun}
      />
      {linkModal}
    </>
  );
}
NewPlan.propTypes = {
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string.isRequired,
  issueTitle: PropTypes.string,
  traceCount: PropTypes.number,
  canRun: PropTypes.bool.isRequired,
};

function CaseList({ evidence, cases, dropped, onToggle }) {
  return (
    <Stack spacing={1.25}>
      {cases.map((one) => (
        <Stack key={one.id} direction="row" spacing={1} alignItems="flex-start">
          {onToggle ? (
            <Checkbox
              size="small"
              checked={!dropped.includes(one.id)}
              onChange={() => onToggle(one.id)}
              inputProps={{ "aria-label": "Keep this scenario" }}
              sx={{ mt: 1 }}
            />
          ) : null}
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <EvidenceCaseCard
              item={one}
              kind={evidence.source_kind}
              simulated={Boolean(evidence.simulated)}
              production={Boolean(evidence.production)}
              observeHref={
                observeHref(evidence.project_id, evidence.source_kind, one) ??
                undefined
              }
            />
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}
CaseList.propTypes = {
  evidence: PropTypes.object.isRequired,
  cases: PropTypes.array.isRequired,
  dropped: PropTypes.array,
  onToggle: PropTypes.func,
};

function runFailure(error, environmentId) {
  if (!error) return null;
  const failure = fixErrorOf(error);
  if (failure.code !== "issue_scenarios_limit") {
    const hint = blockerHint(failure.code);
    const next = blockerAction(failure.code, environmentId, refusalOf(error));
    return (
      <Alert
        severity="error"
        action={
          next ? (
            <Link
              component={RouterLink}
              href={next.href}
              color="inherit"
              underline="always"
              typography="s1"
            >
              {next.label}
            </Link>
          ) : null
        }
      >
        {[failure.message || "Could not start.", hint]
          .filter(Boolean)
          .join(" ")}
      </Alert>
    );
  }
  const { held, limit } = refusalOf(error);
  return (
    <Alert
      severity="warning"
      action={
        <Link
          component={RouterLink}
          href={scenariosHref(environmentId)}
          color="inherit"
          underline="always"
          typography="s1"
        >
          Open scenarios
        </Link>
      }
    >
      {`This environment already holds ${held} of at most ${limit} scenarios from issues. Remove some on its Scenarios tab, then run the epoch.`}
    </Alert>
  );
}

// The one review stop: keep or drop each drafted scenario, set what the epoch is held
// to, then Run Epoch saves the kept ones and starts it.
function ReviewStep({ status, canRun }) {
  const evidence = status.evidenceImport;
  const keepable = evidence.cases.filter(isKeepable);
  const initialOverride = status.diagnosisOverride || "";
  const [dropped, setDropped] = useState([]);
  const [editingDiagnosis, setEditingDiagnosis] = useState(
    Boolean(initialOverride),
  );
  const [diagnosisOverride, setDiagnosisOverride] = useState(initialOverride);
  const kept = keepable.filter((one) => !dropped.includes(one.id));
  const launch = useLaunchForm(status.defaults);
  const run = useRunIssueEpoch(status.jobId);
  const stop = useStopIssueEpoch(status.jobId);
  const toggle = (id) =>
    setDropped((current) =>
      current.includes(id) ? current.filter((x) => x !== id) : [...current, id],
    );
  const trimmedOverride = diagnosisOverride.trim();
  return (
    <>
      <Box sx={{ px: 2, pt: 2, pb: 2 }} data-testid="epoch-step-review">
        <StepIntro>
          {`${plural(keepable.length, "scenario")} to review. Keep the ones that show the issue. Run Epoch adds the kept ones to the environment's scenarios and runs them on the current version first.`}
        </StepIntro>
        <GroupLabel>{`Scenarios · ${kept.length} of ${keepable.length} kept`}</GroupLabel>
        <CaseList
          evidence={evidence}
          cases={keepable}
          dropped={dropped}
          onToggle={toggle}
        />
        <GroupLabel>What the epoch is held to</GroupLabel>
        <EpochLaunchFields defaults={status.defaults} form={launch} />
        <Box sx={{ mt: 1 }}>
          <Link
            component="button"
            type="button"
            underline="hover"
            onClick={() =>
              setEditingDiagnosis((open) => {
                if (open) setDiagnosisOverride("");
                return !open;
              })
            }
            sx={{ typography: "s3", color: "text.secondary" }}
            data-testid="epoch-review-edit-diagnosis"
          >
            {editingDiagnosis ? "Hide diagnosis" : "Edit plan"}
          </Link>
          {editingDiagnosis ? (
            <TextField
              fullWidth
              multiline
              minRows={2}
              size="small"
              label="Diagnosis override"
              placeholder="Steer what Epoch tries to fix (optional)"
              value={diagnosisOverride}
              onChange={(e) => setDiagnosisOverride(e.target.value)}
              inputProps={{ "aria-label": "Diagnosis override" }}
              data-testid="epoch-review-diagnosis-override"
              sx={{ mt: 1 }}
            />
          ) : null}
        </Box>
        <Box sx={{ mt: 1.5 }}>
          {runFailure(run.error, status.environmentId)}
          {stop.error ? (
            <Alert severity="error">
              {fixErrorOf(stop.error).message || "Could not discard it."}
            </Alert>
          ) : null}
        </Box>
      </Box>
      <Footer note={launch.error || "Nothing runs until you start it."}>
        <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.stop}>
          <Button
            variant="outlined"
            size="small"
            onClick={() => stop.mutate()}
            disabled={!canRun || stop.isPending}
            sx={{ color: "text.secondary" }}
          >
            Discard
          </Button>
        </ViewerLock>
        <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun || !kept.length || !!launch.error}
            loading={run.isPending}
            onClick={() => {
              const overridePayload =
                editingDiagnosis && trimmedOverride
                  ? { diagnosis_override: trimmedOverride }
                  : initialOverride
                    ? { diagnosis_override: "" }
                    : {};
              run.mutate({
                case_ids: kept.map((one) => one.id),
                ...launch.body,
                ...overridePayload,
              });
            }}
            data-testid="epoch-run"
          >
            {`Use ${kept.length} and run Epoch`}
          </LoadingButton>
        </ViewerLock>
      </Footer>
    </>
  );
}
ReviewStep.propTypes = {
  status: PropTypes.object.isRequired,
  canRun: PropTypes.bool.isRequired,
};

const PROGRESS_NOTE = {
  drafting: "Drafting goes on if you close this.",
  blocked: "Each scenario says why it can't run.",
  measuring: "The epoch starts on its own when this run ends.",
};

// Drafting, a blocked draft and the run on the current version: what is happening,
// and the one way out of each.
function JobProgress({ status, onPlan, canRun }) {
  const key = epochKey(status);
  const evidence = status.evidenceImport;
  const stop = useStopIssueEpoch(status.jobId);
  const baseline = status.baseline;
  return (
    <>
      <Box sx={{ px: 2, pt: 2, pb: 2 }} data-testid={`epoch-step-${key}`}>
        <Alert
          severity={key === "blocked" ? "warning" : "info"}
          sx={{ mb: 1.5 }}
        >
          {key === "measuring" && baseline
            ? `Ran ${baseline.completed_count} of ${plural(baseline.scenarios, "scenario")} on the current version, ${baseline.failed_count} failing so far. The epoch starts when this run ends.`
            : epochSentence(status)}
        </Alert>
        <GroupLabel>{`Scenarios · ${evidence.cases.length}`}</GroupLabel>
        <CaseList evidence={evidence} cases={evidence.cases} />
        {stop.error ? (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {fixErrorOf(stop.error).message || "Could not stop it."}
          </Alert>
        ) : null}
      </Box>
      <Footer note={PROGRESS_NOTE[key]}>
        {key === "blocked" ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={onPlan}
          >
            Plan again
          </Button>
        ) : (
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.stop}>
            <Button
              variant="outlined"
              size="small"
              onClick={() => stop.mutate()}
              disabled={!canRun || stop.isPending}
              sx={{ color: "text.secondary" }}
            >
              {key === "measuring" ? "Stop" : "Discard"}
            </Button>
          </ViewerLock>
        )}
      </Footer>
    </>
  );
}
JobProgress.propTypes = {
  status: PropTypes.object.isRequired,
  onPlan: PropTypes.func.isRequired,
  canRun: PropTypes.bool.isRequired,
};

// The job ended before any epoch, with the drawer open: say how, and plan again
// only on a click.
function Ended({ status, onPlan }) {
  return (
    <CenteredMessage
      data-testid="epoch-ended"
      title={epochLabel(status)}
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={onPlan}
        >
          Run Epoch again
        </Button>
      }
    >
      {epochSentence(status)}
    </CenteredMessage>
  );
}
Ended.propTypes = {
  status: PropTypes.object.isRequired,
  onPlan: PropTypes.func.isRequired,
};

const TITLES = {
  drafting: "Drafting scenarios",
  review: "Review the drafted scenarios",
  blocked: "None of the drafts can run",
  measuring: "Measuring the current version",
};

// A new plan only follows a click: opening Run Epoch on an issue whose job ended (or
// has none), Run Epoch again, or Plan again. It is for the job the click was on.
const planningFor = (status) => {
  const key = epochKey(status);
  return PRE_LAUNCH[key] || isEpochLive(status)
    ? null
    : status?.jobId ?? NO_JOB;
};

// Mounted while the drawer is open, so what it opened on decides the first view.
function DrawerBody({
  status,
  clusterId,
  projectId,
  issueTitle,
  traceCount,
  onClose,
}) {
  const { canRun } = useSimulationAccess();
  const [planFor, setPlanFor] = useState(() => planningFor(status));
  const jobId = status?.jobId ?? NO_JOB;
  const key = epochKey(status);
  const planning = planFor === jobId;
  const plan = () => setPlanFor(jobId);
  // Once the job launched its epoch, the epoch's own page takes over: the drawer
  // closes and a toast links there. It never navigates on its own, since the
  // launch follows a background read, not a click. A job that ended before any
  // epoch keeps its ending here, with Run Epoch again.
  const handoff = !planning && !!status?.epoch;
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const router = useRouter();
  const handedOff = useRef(null);
  useEffect(() => {
    if (!handoff || handedOff.current === status.epoch.id) return;
    const fix = status.epoch;
    handedOff.current = fix.id;
    const live = isEpochLive(status);
    enqueueSnackbar(live ? `${fixName(fix)} started.` : epochSentence(status), {
      variant: live ? "success" : "info",
      action: (id) => (
        <Link
          component="button"
          type="button"
          color="inherit"
          underline="always"
          typography="s1"
          onClick={() => {
            closeSnackbar(id);
            router.push(epochHref(fix));
          }}
        >
          {`View ${fixName(fix)}`}
        </Link>
      ),
    });
    onClose();
  }, [handoff, status, enqueueSnackbar, closeSnackbar, router, onClose]);
  let body;
  if (handoff) {
    body = null;
  } else if (planning) {
    body = (
      <NewPlan
        clusterId={clusterId}
        projectId={projectId}
        issueTitle={issueTitle}
        traceCount={traceCount}
        canRun={canRun}
      />
    );
  } else if (PRE_LAUNCH[key]) {
    // The job's own read carries its drafts and defaults; the list's summary doesn't.
    if (!status.evidenceImport || !status.defaults) {
      body = (
        <Box sx={{ px: 2, pt: 2 }}>
          <ContentSkeleton variant="rows" rows={3} />
        </Box>
      );
    } else if (key === "review") {
      body = <ReviewStep key={status.jobId} status={status} canRun={canRun} />;
    } else {
      body = (
        <JobProgress
          key={status.jobId}
          status={status}
          onPlan={plan}
          canRun={canRun}
        />
      );
    }
  } else {
    body = <Ended status={status} onPlan={plan} />;
  }
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}
      data-testid="run-epoch-drawer"
    >
      <Box
        sx={{
          px: 2,
          pt: 2,
          pb: 1.5,
          pr: 6,
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Typography sx={{ typography: "m2", fontWeight: 600 }}>
          {(!planning && TITLES[key]) || "Run Epoch"}
        </Typography>
        {issueTitle ? (
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.tertiary", mt: 0.25 }}
          >
            {issueTitle}
          </Typography>
        ) : null}
      </Box>
      {body}
    </Box>
  );
}
DrawerBody.propTypes = {
  status: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string.isRequired,
  issueTitle: PropTypes.string,
  traceCount: PropTypes.number,
};

// Run Epoch from an issue, in one drawer: the environment the first time, the slim
// plan, then drafting, the one review stop and the run that starts the epoch.
export default function RunEpochDrawer({
  open,
  onClose,
  clusterId,
  projectId,
  issueTitle,
  traceCount,
}) {
  const { allowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const { status, known } = useIssueEpoch({ clusterId, projectId });
  if (!allowed || !known || !projectId) return null;
  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
      <DrawerBody
        status={status}
        clusterId={clusterId}
        projectId={projectId}
        issueTitle={issueTitle}
        traceCount={traceCount}
        onClose={onClose}
      />
    </SideDrawer>
  );
}

RunEpochDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  issueTitle: PropTypes.string,
  traceCount: PropTypes.number,
};
