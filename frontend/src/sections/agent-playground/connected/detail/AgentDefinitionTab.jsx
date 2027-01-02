import PropTypes from "prop-types";
import React, { useMemo, useState } from "react";
import { format } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  toVersion,
  useAgentEnvironments,
  useAgentVersion,
  useAgentVersionValues,
  useStoredAgent,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  isEnteredSource,
  isPlatformSource,
  sourceLabel,
} from "src/sections/common/agents/connectedAgentLabels";
import { LineSkeleton } from "./bits";
import { MONO } from "./format";
import {
  TOOL_SHAPES_DOCS_HREF,
  factsOf,
  hostedConfigurationRows,
  identityRows,
  reachRows,
  sourceRows,
  storedAgentRows,
} from "./definitionRows";
import CodeCard from "./code/CodeCard";
import AgentFlowSection from "./AgentFlowSection";
import { ConnectTracesDrawer } from "./AgentNextSteps";
import { observeProjectPath } from "./observeProject";
import ParticipantsCard from "./ParticipantsCard";
import ObservabilityToggle, {
  ObservabilityToggleSkeleton,
} from "./ObservabilityToggle";
import ToolBindingFlag from "./ToolBindingFlag";
import AgentEnvValues from "./AgentEnvValues";
import useAgentRoute from "./useAgentRoute";
import useClampOverflow from "./useClampOverflow";
import {
  STEP_LABEL,
  failureText,
  isReadingFailure,
} from "src/sections/common/agents/versionLabels";

const TRACED = new Set(["traceai", "opentelemetry"]);

const PLATFORM_SDK = "platform";

const storedNote = ({ origin, storedAt, sdkVersion }, source) => {
  const on = format(new Date(storedAt), "dd-MM-yyyy");
  if (
    isPlatformSource(source) &&
    (origin === "reading" || sdkVersion === PLATFORM_SDK)
  )
    return source === "phone"
      ? `Entered by you on ${on}`
      : `Read from ${sourceLabel(source)} on ${on}`;
  if (origin !== "reading") return `Stored by SDK ${sdkVersion} on ${on}`;
  return `Read from the code on ${on} · SDK ${sdkVersion}`;
};

function DefinitionRow({ row }) {
  const [expanded, setExpanded] = useState(false);
  const [valueRef, overflows] = useClampOverflow(
    row.multiline ? row.value : null,
    expanded,
  );
  return (
    <Stack
      direction="row"
      alignItems="flex-start"
      spacing={2}
      sx={{ px: 1.5, py: 0.25 }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.subtitle",
          width: 128,
          flexShrink: 0,
          lineHeight: "22px",
        }}
      >
        {row.label}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        {row.items ? (
          <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.75}>
            {row.items.map((item) => (
              <Box
                key={item}
                sx={{
                  px: 1,
                  height: 24,
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  borderRadius: "4px",
                  bgcolor: "action.selected",
                }}
              >
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.secondary",
                    fontFamily: row.mono ? MONO : undefined,
                  }}
                >
                  {item}
                </Typography>
                {row.flags?.[item] && (
                  <ToolBindingFlag flag={row.flags[item]} />
                )}
              </Box>
            ))}
          </Stack>
        ) : row.node ? (
          row.node
        ) : (
          <>
            <Typography
              ref={row.multiline ? valueRef : undefined}
              noWrap={!row.multiline}
              title={row.multiline ? undefined : String(row.value)}
              sx={{
                typography: "s1",
                lineHeight: "22px",
                fontFamily: row.mono ? MONO : undefined,
                ...(row.multiline && {
                  whiteSpace: "pre-wrap",
                  // Four lines until opened, by height so it holds for any text.
                  ...(!expanded && { maxHeight: 96, overflow: "hidden" }),
                }),
              }}
            >
              {row.value}
            </Typography>
            {/* Shown when the four-line clamp actually hides text. */}
            {row.multiline && (expanded || overflows) && (
              <Button
                size="small"
                color="inherit"
                onClick={() => setExpanded((v) => !v)}
                sx={{ typography: "s2", minWidth: 0, px: 0.5, mt: 0.25 }}
              >
                {expanded ? "Show less" : "Show the whole prompt"}
              </Button>
            )}
          </>
        )}
      </Box>
    </Stack>
  );
}

DefinitionRow.propTypes = { row: PropTypes.object.isRequired };

// The prompt, read like a document: its own panel, six lines until opened.
function PromptPanel({ row }) {
  const [open, setOpen] = useState(false);
  const text = String(row.value || "");
  const [textRef, overflows] = useClampOverflow(text, open);
  if (!text.trim()) return null;
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        px: 2,
        py: 1.5,
      }}
    >
      <Typography sx={{ typography: "s2", color: "text.subtitle", mb: 0.5 }}>
        {row.label}
      </Typography>
      <Typography
        ref={textRef}
        data-testid="prompt-text"
        sx={{
          typography: "s1",
          lineHeight: "22px",
          whiteSpace: "pre-wrap",
          ...(!open && { maxHeight: 144, overflow: "hidden" }),
        }}
      >
        {text}
      </Typography>
      {/* Shown when the six-line clamp actually hides text. */}
      {(open || overflows) && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() => setOpen((v) => !v)}
          endIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={14}
            />
          }
          sx={{ mt: 1 }}
        >
          {open ? "Show less" : "Show the whole prompt"}
        </Button>
      )}
    </Box>
  );
}

PromptPanel.propTypes = { row: PropTypes.object.isRequired };

// A loading row in the shape of DefinitionRow: label column, then the value.
const SKELETON_VALUES = [72, 96, 180, "70%"];
function DefinitionRowSkeleton({ value }) {
  return (
    <Stack
      data-testid="definition-row-skeleton"
      direction="row"
      spacing={2}
      sx={{
        px: 1.5,
        py: 0.75,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none" },
      }}
    >
      <Typography
        sx={{ typography: "s1", lineHeight: "22px", width: 150, flexShrink: 0 }}
      >
        <LineSkeleton width={80} />
      </Typography>
      <Typography sx={{ typography: "s1", lineHeight: "22px", flex: 1 }}>
        <LineSkeleton width={value} />
      </Typography>
    </Stack>
  );
}

DefinitionRowSkeleton.propTypes = {
  value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
};

const Note = ({ children, tone }) => (
  <Typography
    sx={{
      px: 1.5,
      py: 1,
      // A line only between items; under the card title, which already
      // draws one, there's none.
      "* + &": { borderTop: "1px solid", borderColor: "divider" },
      typography: "s3",
      color: tone === "warning" ? "status.warning.fg" : "text.subtitle",
    }}
  >
    {children}
  </Typography>
);

Note.propTypes = { children: PropTypes.node, tone: PropTypes.string };

// A row with nothing in it: listed once as "Not set: …", not as its own row.
const EMPTY_VALUES = new Set(["", "—", "-", "None", "None yet"]);
const isEmptyRow = (row) =>
  !row.items?.length &&
  !row.node &&
  (row.value == null || EMPTY_VALUES.has(String(row.value).trim()));

/**
 * Definition: what we hold for the selected version, read-only. Identity,
 * Source and Reach come from the version's own snapshot and stored Agent;
 * Configuration is the stored Agent for code, the model and prompt for a
 * hosted agent; Links points at the environments testing it.
 */
export default function AgentDefinitionTab() {
  const { agentId, agent, versionId } = useAgentRoute();
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const [connecting, setConnecting] = useState(false);
  const {
    data: version,
    isLoading,
    isError,
  } = useAgentVersion(agentId, versionId);
  const versionsList = useAgentDefinitionVersions({
    selectedAgentId: agent && !versionId ? agentId : undefined,
  });
  const newest = useMemo(() => {
    const first = (versionsList.data?.pages?.[0]?.results ?? []).map(toVersion);
    return first.find((v) => v.check !== "discarded") ?? null;
  }, [versionsList.data]);
  const environments = useAgentEnvironments(agentId);

  const kind = version?.agentKind ?? agent?.agentKind ?? null;
  // Only an agent with a kind ever stored an Agent; asking for the others
  // would always 404.
  const stored = useStoredAgent(agentId, versionId, { enabled: !!kind });
  const versionValues = useAgentVersionValues(
    kind === "source" ? agentId : null,
    kind === "source" ? versionId : null,
  );
  const configuredEnvNames = useMemo(
    () => (versionValues.data?.names ?? []).map((one) => one.name),
    [versionValues.data],
  );

  const loading =
    !agent ||
    isLoading ||
    stored.isLoading ||
    versionValues.isLoading ||
    (!versionId && versionsList.isLoading);
  const versionLabel = version?.label ?? newest?.label ?? null;
  const isCode = kind === "source";
  const details = stored.data;
  const traced = TRACED.has(details?.agent?.instrumentation);
  const tracingUnknown = isCode && stored.isError;
  const traceMode = traced ? "link" : tracingUnknown ? "both" : "setup";
  const facts = factsOf(agent ?? {}, version ?? {}, details?.agent);
  const source = agent?.source ?? version?.config?.provider;
  const isPhone = source === "phone";
  const readFrom = source ? sourceLabel(source) : null;
  const provenance = isEnteredSource(source)
    ? "Read-only · entered by you"
    : readFrom
      ? `Read-only · read from ${readFrom}`
      : "Read-only";
  // Facts wait for the selected version, so another version's never show
  // under its label.
  const factsNote =
    isError && !version ? "Couldn't load this version" : undefined;
  const factRows = (rows) => (version ? rows : []);

  // What the configuration holds: its rows, a provenance note, or (when
  // there's nothing to show) one message in their place.
  let configRows = [];
  let configNote = null;
  let configuration = null;
  if (!versionId) {
    if (newest?.check === "pending") {
      configuration = (
        <Note>{`${STEP_LABEL[newest.checkStep] || "Checking"} ${newest.label} — its definition will appear here once reading finishes.`}</Note>
      );
    } else if (newest?.check === "failed") {
      configuration = (
        <Note tone="warning">
          {newest.checkFailure
            ? `${
                isReadingFailure(newest.checkFailure)
                  ? `Couldn't read ${newest.label}`
                  : `Check failed for ${newest.label}`
              }: ${failureText(newest.checkFailure)}`
            : `Reading ${newest.label} failed before a definition could be stored.`}
        </Note>
      );
    } else {
      configuration = <Note>No definition stored for this version</Note>;
    }
    if (isPlatformSource(source) || isEnteredSource(source)) {
      configRows = hostedConfigurationRows({
        description: agent?.description,
      });
    }
  } else if (isError && !version) {
    configuration = <Note>Couldn&apos;t load this version</Note>;
  } else if (stored.isError) {
    configuration = (
      <Note>{stored.error?.message || "Couldn't load the stored Agent"}</Note>
    );
  } else if (details) {
    const isCurrentVersion =
      version?.isActive === true ||
      (agent?.activeVersionId != null && versionId === agent.activeVersionId);
    configRows = storedAgentRows(details, {
      observeProject: isCurrentVersion ? agent?.observeProject ?? null : null,
      configuredEnvNames,
    });
    configNote = (
      <>
        <Note>{storedNote(details, source)}</Note>
        {details.setupStale && (
          <Note tone="warning">
            This setup may be out of date. The agent changed after it was
            stored.
          </Note>
        )}
      </>
    );
  } else if (isCode) {
    configuration = <Note>No definition stored for this version</Note>;
  } else {
    configRows = hostedConfigurationRows(facts);
    if (!configRows.length)
      configuration = <Note>No definition stored for this version</Note>;
  }

  const envs = environments.data ?? [];
  const observe = agent?.observeProject;
  const observeRow = {
    label: "Observe project",
    node: observe ? (
      <Typography
        data-testid="observe-project-link"
        sx={{ typography: "s2_1", lineHeight: "22px" }}
      >
        {observe.name}
        <Box component="span" sx={{ color: "text.secondary" }}>
          {" · linked · "}
        </Box>
        <Link
          href={observeProjectPath(observe.id)}
          target="_blank"
          rel="noopener"
          underline="hover"
          sx={{ fontWeight: 500 }}
        >
          Open in Observe
        </Link>
      </Typography>
    ) : (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        data-testid="observe-project-link"
      >
        <Typography
          sx={{
            typography: "s2_1",
            lineHeight: "22px",
            color: "text.secondary",
          }}
        >
          {!isCode
            ? "Not linked · turn observability on to pull its calls in"
            : traced || tracingUnknown
              ? "Not linked"
              : "Not traced · its code has no traceAI or OpenTelemetry"}
        </Typography>
        {isCode && (
          <CustomTooltip
            show={!canEdit || Boolean(agent?.managedByEnvironment)}
            title={
              agent?.managedByEnvironment
                ? "An environment manages this agent; change it from there."
                : "You don't have permission to link a project."
            }
            size="small"
            arrow
          >
            <span>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={!canEdit || Boolean(agent?.managedByEnvironment)}
                onClick={() => setConnecting(true)}
              >
                {traced
                  ? "Link a project"
                  : tracingUnknown
                    ? "Connect traces"
                    : "Set up tracing"}
              </Button>
            </span>
          </CustomTooltip>
        )}
      </Stack>
    ),
  };
  const links = [
    ...(isPhone ? [] : [observeRow]),
    {
      label: "Environments",
      node: environments.isLoading ? (
        <Typography sx={{ typography: "s2", lineHeight: "22px" }}>
          <LineSkeleton width={120} />
        </Typography>
      ) : envs.length ? (
        <Stack
          direction="row"
          flexWrap="wrap"
          useFlexGap
          columnGap={1.5}
          rowGap={0.5}
          sx={{ lineHeight: "22px" }}
        >
          {envs.map((env) => (
            <Link
              key={env.id}
              component={RouterLink}
              to={paths.dashboard.simulate.environments.detail(env.id)}
              underline="hover"
              sx={{ typography: "s2_1", fontWeight: 500 }}
            >
              {env.name}
            </Link>
          ))}
        </Stack>
      ) : (
        <Typography
          sx={{
            typography: "s2_1",
            lineHeight: "22px",
            color: "text.secondary",
          }}
        >
          None yet
        </Typography>
      ),
    },
  ];

  // Prompt first, tools under it, everything else in one two-column table.
  const isPrompt = (row) => !!row.multiline;
  const isTools = (row) => String(row.label).startsWith("Tools");
  const isFlow = (row) => !!row.flow;
  const promptRow = configRows.find(isPrompt);
  const flowRow = configRows.find(isFlow);
  const toolsRow = configRows.find(isTools);
  const flaggedToolsCount = Object.keys(toolsRow?.flags ?? {}).length;
  const seen = new Set();
  const detailRows = [
    ...configRows.filter(
      (row) => !isPrompt(row) && !isTools(row) && !isFlow(row),
    ),
    ...factRows(sourceRows(facts, { isCode })),
    // The name is the page title, so it isn't repeated here.
    ...factRows(identityRows(facts)).filter((row) => row.label !== "Name"),
    ...factRows(reachRows(facts)),
    ...(agent ? links : []),
  ].filter((row) => {
    // Type is in both the configuration and the identity: show it once.
    const key = `${row.label}|${row.node ? "" : String(row.value ?? row.items)}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const shownDetails = detailRows.filter((row) => !isEmptyRow(row));
  const unsetDetails = detailRows.filter(isEmptyRow).map((row) => row.label);

  return (
    <Stack spacing={2}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {loading || versionLabel ? "Definition of" : "Definition"}
        </Typography>
        {loading ? (
          <LineSkeleton width={28} />
        ) : (
          versionLabel && (
            <Typography
              sx={{ typography: "s2_1", fontFamily: MONO, fontWeight: 500 }}
            >
              {versionLabel}
            </Typography>
          )
        )}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {provenance}
        </Typography>
      </Stack>
      {loading ? (
        SKELETON_VALUES.map((value) => (
          <DefinitionRowSkeleton key={value} value={value} />
        ))
      ) : (
        <>
          {configuration}
          {factsNote && <Note>{factsNote}</Note>}
          {promptRow && <PromptPanel row={promptRow} />}
          {flowRow && (
            <AgentFlowSection
              key={versionId}
              behaviour={flowRow.flow.behaviour}
              gaps={flowRow.flow.gaps}
              flowEntry={flowRow.flow.flowEntry}
              toolFlags={toolsRow?.flags}
            />
          )}
          {toolsRow && !isEmptyRow(toolsRow) && (
            <Box sx={{ mx: -1.5 }}>
              <DefinitionRow row={toolsRow} />
              <Note>
                External tools and APIs the agent can call during a run.
              </Note>
              {flaggedToolsCount > 0 && (
                <Note tone="warning">
                  {flaggedToolsCount === 1
                    ? "1 tool can't be bound to the test world. Builds that need it will stop at Validating environment."
                    : `${flaggedToolsCount} tools can't be bound to the test world. Builds that need them will stop at Validating environment.`}{" "}
                  <Link
                    href={TOOL_SHAPES_DOCS_HREF}
                    target="_blank"
                    rel="noopener noreferrer"
                    underline="hover"
                    sx={{ fontWeight: 500 }}
                  >
                    Supported tool shapes
                  </Link>
                </Note>
              )}
            </Box>
          )}
          {/* Every other field, as one dense two-column table. */}
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                md: "repeat(2, minmax(0, 1fr))",
              },
              columnGap: 4,
              borderTop: "1px solid",
              borderColor: "divider",
              pt: 1,
              mx: -1.5,
            }}
          >
            {shownDetails.map((row) => (
              <DefinitionRow key={row.label} row={row} />
            ))}
          </Box>
          {(unsetDetails.length > 0 || configNote) && (
            <Box sx={{ mx: -1.5, mt: -1 }}>
              {unsetDetails.length > 0 && (
                <Note>{`Not set: ${unsetDetails.join(", ")}`}</Note>
              )}
              {configNote}
            </Box>
          )}
        </>
      )}
      {agent && !isPhone && (
        <AgentEnvValues
          key={agentId}
          agentId={agentId}
          agent={agent}
          versionId={versionId}
          canEdit={canEdit}
        />
      )}
      {version?.participants ? (
        <ParticipantsCard participants={version.participants} />
      ) : null}
      {!agent || (isCode && stored.isLoading) ? (
        <ObservabilityToggleSkeleton />
      ) : (
        !isPhone &&
        (!isCode || traced || agent.observabilityEnabled) && (
          <ObservabilityToggle agent={agent} isCode={isCode} />
        )
      )}
      {isCode && versionId && (
        <CodeCard
          agentId={agentId}
          versionId={versionId}
          versionLabel={version?.label || "this version"}
        />
      )}
      {agent && isCode && (
        <ConnectTracesDrawer
          agent={agent}
          mode={traceMode}
          open={connecting}
          onClose={() => setConnecting(false)}
          canEdit={canEdit && !agent?.managedByEnvironment}
        />
      )}
    </Stack>
  );
}
