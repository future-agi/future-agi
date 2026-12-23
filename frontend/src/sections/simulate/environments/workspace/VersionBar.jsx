import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Typography, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  isVersioningDisabled,
  unsavedScenarioCount,
  useDrafts,
  useEnvironmentVersions,
  useRefreshWhenChecked,
} from "src/api/simulate-environments/versions";
import { named } from "./agents/agentVersionStatus";
import { WORKSPACE_COPY } from "./workspace.constants";
import { isBenchmarkAwaitingAgent } from "../benchmarks/benchmarkCopy";

// A version label; a long version name is cut off.
const strongSx = {
  display: "inline-block",
  maxWidth: 240,
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
  verticalAlign: "bottom",
  color: "text.primary",
  fontWeight: "fontWeightSemiBold",
};
const Strong = ({ children }) => (
  <Box component="span" sx={strongSx}>
    {children}
  </Box>
);
Strong.propTypes = { children: PropTypes.node };

// A version in the bar that opens the History tab on its kind, as the design
// does for the environment version. Plain text without somewhere to go.
function HistoryLink({ kind, onHistory, children }) {
  if (!onHistory) return children;
  return (
    <ButtonBase
      component="span"
      onClick={() => onHistory(kind)}
      sx={{
        // Inline, not the default inline-flex, so the space before the label
        // stays.
        display: "inline",
        font: "inherit",
        color: "inherit",
        verticalAlign: "baseline",
        // Quiet until hovered: it reads as part of the line, not a call to act.
        textUnderlineOffset: "3px",
        borderRadius: "2px",
        "&:hover": { color: "text.primary", textDecoration: "underline" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: 2,
        },
      }}
    >
      {children}
    </ButtonBase>
  );
}
HistoryLink.propTypes = {
  kind: PropTypes.oneOf(["agent", "environment", "suite"]).isRequired,
  onHistory: PropTypes.oneOfType([PropTypes.func, PropTypes.bool]),
  children: PropTypes.node,
};

const Dot = () => (
  <Typography sx={{ typography: "s3", color: "text.disabled", mx: 0.5 }}>
    ·
  </Typography>
);

// What is being tested, against what. A run is a pairing — this environment
// version against that agent version — and a result nobody can attribute to a
// specific pair is not reproducible, so the pairing is stated here.
//
// Stated, not selected: two dropdowns under the header would read as filters
// that scope the page and do not. The labels are the environment's defaults;
// with versioning off there is no pairing to state, so only the scenario count
// shows, after the agent under test when one is connected. Until runs are pinned
// to versions, the agent shown is the environment's default agent version, not
// a claim about which one a run used.
/**
 * @typedef {object} VersionBarProps
 * @property {import("./shell/workspaceShell.types").WorkspaceEnv | null} [env]
 * @property {import("./shell/workspaceShell.types").WorkspaceEnvState} [envState]
 * @property {(kind: string) => void} [onHistory]
 * @property {import("react").ReactNode} [action]
 * @property {boolean} [building]
 */

/** @param {VersionBarProps} props */
export default function VersionBar({
  env,
  envState,
  onHistory,
  action = null,
  building = false,
}) {
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const unconnectedBenchmark = isBenchmarkAwaitingAgent(env);
  const subject = unconnectedBenchmark ? null : env?.testSubject;
  const enabled = !unconnectedBenchmark && Boolean(env?.versioning?.enabled);
  const { data, error } = useEnvironmentVersions(env?.id, {
    enabled,
  });
  // Shares the draft bar's query, so it reads no more than the bar already does.
  const { data: drafts } = useDrafts(env?.id, { enabled });
  // Always mounted, so a check that lands with the drawer closed still
  // refreshes what follows the default.
  useRefreshWhenChecked(env?.id, data?.agent);
  const { versionBar } = WORKSPACE_COPY;
  if (env?.designBuild) {
    return <DesignPairing env={env} action={action} />;
  }

  // Only state a pairing once the server has answered. A failed refresh keeps
  // what it last answered; before any answer only the scenario count shows.
  const showPairing = enabled && Boolean(data) && !isVersioningDisabled(error);
  const envV = data?.defaults?.environment;
  const agentV = data?.defaults?.agent;
  const suiteV = data?.defaults?.suite;
  const versioned = Boolean(envV || agentV || suiteV);
  const envLabel = envV
    ? named(envV)
    : building
      ? versionBar.beingBuilt
      : versionBar.beforeVersioning;
  const agentLabel = agentV ? named(agentV) : versionBar.noAgent;
  const fromSuite = showPairing && suiteV?.scenarioCount != null;
  // A design with no agent has no versions to state, and its count is on the
  // Scenarios tab, so the bar says what's missing instead.
  const untilAgent =
    Boolean(env?.versioning?.untilAgent) && !subject && !building;
  const scenarioCount = fromSuite
    ? suiteV.scenarioCount
    : env?.counts?.scenarios ?? envState?.scenarios?.length ?? 0;
  // The table already lists unsaved scenarios while the count is the saved
  // version's, so say how many are still waiting to be saved.
  const unsaved = unsavedScenarioCount(
    drafts,
    fromSuite ? scenarioCount : null,
  );

  return (
    // No gap of its own: the dots between the parts carry the spacing.
    <Stack
      direction="row"
      alignItems="center"
      sx={{
        px: 2,
        py: 0.875,
        // Tall enough for the unsaved edits' buttons, so the page doesn't shift
        // when they appear or go.
        minHeight: 43,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
        flexWrap: "wrap",
        rowGap: 1,
      }}
    >
      {showPairing && (
        <>
          {/* One line, agent first: the agent version under test against the
              environment and scenario versions it runs on. */}
          <Tooltip
            arrow
            title={
              versioned
                ? [
                    versionBar.pairingTooltip(
                      envV ? envLabel : null,
                      envV?.summary,
                      agentV ? agentLabel : null,
                    ),
                    onHistory && versionBar.historyHint,
                  ]
                    .filter(Boolean)
                    .join(" ")
                : versionBar.noVersionsTooltip
            }
          >
            <Typography
              noWrap
              sx={{
                typography: "s2",
                color: "text.secondary",
                cursor: "default",
                minWidth: 0,
              }}
            >
              <Iconify
                icon="solar:box-linear"
                width={13}
                sx={{ color: "text.subtitle", verticalAlign: "-2px", mr: 0.75 }}
              />
              <HistoryLink kind="agent" onHistory={agentV && onHistory}>
                {versionBar.agentPrefix} <Strong>{agentLabel}</Strong>
              </HistoryLink>
              <Box
                component="span"
                sx={{ typography: "s3", color: "text.disabled", mx: 0.5 }}
              >
                ×
              </Box>
              <HistoryLink kind="environment" onHistory={envV && onHistory}>
                {versionBar.envPrefix} <Strong>{envLabel}</Strong>
              </HistoryLink>
            </Typography>
          </Tooltip>
          {suiteV && (
            <>
              <Dot />
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                <HistoryLink kind="suite" onHistory={onHistory}>
                  {benchmarkLocked ? "tasks" : versionBar.suitePrefix}{" "}
                  <OverflowTooltip title={named(suiteV)}>
                    <Box component="span" sx={strongSx}>
                      {named(suiteV)}
                    </Box>
                  </OverflowTooltip>
                </HistoryLink>
              </Typography>
            </>
          )}
          <Dot />
        </>
      )}

      {!showPairing && subject && (
        <>
          {/* A long agent name ends in "…": the tooltip leads with it whole. */}
          <Tooltip
            arrow
            title={
              <>
                <Box sx={{ fontWeight: "fontWeightSemiBold" }}>
                  {subject.name || versionBar.unnamedAgent}
                </Box>
                {versionBar.subjectTooltip}
              </>
            }
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{ cursor: "default", minWidth: 0 }}
            >
              <Iconify
                icon="solar:cpu-bolt-linear"
                width={13}
                sx={{ color: "text.subtitle" }}
              />
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.subtitle",
                  fontWeight: "fontWeightSemiBold",
                }}
              >
                {versionBar.testSubject}
              </Typography>
              <Typography
                noWrap
                sx={{
                  typography: "s2",
                  color: "text.primary",
                  fontWeight: "fontWeightSemiBold",
                  maxWidth: 240,
                }}
              >
                {subject.name || versionBar.unnamedAgent}
              </Typography>
              {subject.active_version && (
                <Box
                  component="span"
                  sx={{
                    typography: "s2",
                    color: "text.secondary",
                    fontWeight: "fontWeightSemiBold",
                  }}
                >
                  {subject.active_version}
                </Box>
              )}
            </Stack>
          </Tooltip>
          <Typography
            sx={{ typography: "s3", color: "text.disabled", mx: 0.5 }}
          >
            ·
          </Typography>
        </>
      )}

      {untilAgent ? (
        <Stack direction="row" alignItems="center" sx={{ minWidth: 0 }}>
          <Iconify
            icon="solar:cpu-bolt-linear"
            width={13}
            sx={{ color: "text.subtitle", flexShrink: 0, mr: 0.75 }}
          />
          <Typography
            noWrap
            sx={{
              typography: "s3",
              color: "text.subtitle",
              fontWeight: "fontWeightSemiBold",
              mr: 0.75,
            }}
          >
            {versionBar.testSubject}
          </Typography>
          <Typography
            noWrap
            sx={{
              typography: "s2",
              color: "text.secondary",
              fontWeight: "fontWeightSemiBold",
            }}
          >
            {versionBar.noSubject}
          </Typography>
          <Dot />
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.subtitle", minWidth: 0 }}
          >
            {versionBar.untilAgent}
          </Typography>
        </Stack>
      ) : (
        <Tooltip
          arrow
          title={
            benchmarkLocked
              ? "Tasks belong to the locked benchmark release, so the same set runs against any agent version"
              : fromSuite
                ? versionBar.defaultSuiteTooltip(named(suiteV))
                : versionBar.scenariosTooltip
          }
        >
          <Typography
            sx={{ typography: "s3", color: "text.subtitle", cursor: "default" }}
          >
            {building && !fromSuite && scenarioCount > 0
              ? `Building ${scenarioCount} ${benchmarkLocked ? "task" : "scenario"}${scenarioCount === 1 ? "" : "s"}`
              : benchmarkLocked
                ? `${scenarioCount} task${scenarioCount === 1 ? "" : "s"}`
                : versionBar.scenariosShared(scenarioCount, unsaved)}
          </Typography>
        </Tooltip>
      )}
      <Box flex={1} />
      {action}
    </Stack>
  );
}

const strong = (text) => (
  <Box
    component="span"
    sx={{ color: "text.primary", fontWeight: "fontWeightSemiBold" }}
  >
    {text}
  </Box>
);
const quiet = (text) => (
  <Box component="span" sx={{ typography: "s3", color: "text.subtitle" }}>
    {text}
  </Box>
);

// A design's environment: its one version, the agent if one is connected,
// and the scenarios the design makes, as the prototype states them.
function DesignPairing({ env, action }) {
  const copy = WORKSPACE_COPY.versionBar.design;
  const agent = env.testSubject;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        px: 2,
        py: 0.875,
        minHeight: 43,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
        flexWrap: "wrap",
        rowGap: 1,
      }}
    >
      <Typography
        noWrap
        sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
      >
        <Iconify
          icon="solar:box-linear"
          width={13}
          sx={{ color: "text.subtitle", verticalAlign: "-2px", mr: 0.75 }}
        />
        {agent ? (
          <>
            {`${copy.agent} `}
            {strong(
              [agent.name, agent.active_version].filter(Boolean).join(" "),
            )}
          </>
        ) : (
          copy.noAgent
        )}
        <Box
          component="span"
          sx={{ typography: "s3", color: "text.disabled", mx: 0.5 }}
        >
          ×
        </Box>
        {`${copy.environment} `}
        {strong("v1")}
        {quiet(` · ${copy.notRun}`)}
        {quiet(` · ${copy.scenarios(env.designScenarioCount ?? 0)}`)}
      </Typography>
      <Box flex={1} />
      {action}
    </Stack>
  );
}
DesignPairing.propTypes = {
  env: PropTypes.shape({
    testSubject: PropTypes.shape({
      name: PropTypes.string,
      active_version: PropTypes.string,
    }),
    designScenarioCount: PropTypes.number,
  }).isRequired,
  action: PropTypes.node,
};

VersionBar.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    designBuild: PropTypes.object,
    versioning: PropTypes.shape({
      enabled: PropTypes.bool,
      untilAgent: PropTypes.bool,
    }),
    testSubject: PropTypes.shape({
      name: PropTypes.string,
      active_version: PropTypes.string,
    }),
    counts: PropTypes.shape({ scenarios: PropTypes.number }),
    source: PropTypes.shape({ kind: PropTypes.string }),
    benchmarkRelease: PropTypes.shape({ isLocked: PropTypes.bool }),
  }),
  // Opens the History tab on a kind; the versions stay plain text without it.
  onHistory: PropTypes.func,
  envState: PropTypes.shape({
    scenarios: PropTypes.arrayOf(PropTypes.any),
  }),
  // What sits at the bar's right: the unsaved edits.
  action: PropTypes.node,
  building: PropTypes.bool,
};
