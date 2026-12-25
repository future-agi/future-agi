import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Link from "@mui/material/Link";
import CircularProgress from "@mui/material/CircularProgress";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";

import { paths } from "src/routes/paths";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

import { GatewayEmptyState, GatewayStatusChip } from "../../components/frame";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { formatLatency } from "../../utils/formatters";
import {
  useMCPStatus,
  useMCPTools,
  useTestMCPTool,
} from "../hooks/useMCPConfig";
import { isMCPRuntimeOff } from "../hooks/mcpRuntimeState";
import { useMCPToolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import { useConnectorCatalog } from "../../connectors/hooks/useConnectorCatalog";
import { ownAppRoutes } from "../../connectors/hooks/useOwnOAuthApp";
import { connectableApps } from "../../connectors/catalog-model";
import { catalogSignInReleased } from "../../connectors/readiness-cutover";
import {
  argumentsJson,
  formFields,
  missingRequired,
  runCaution,
  startingValues,
  toolAccess,
  toolDisplayName,
  validateToolArguments,
  valuesFromArguments,
} from "../../connectors/tool-form";
import JsonBlock from "../components/JsonBlock";
import KeyValueList from "../components/KeyValueList";
import { ASSISTANT_BOTTOM_CLEARANCE } from "../components/layoutClearance";
import McpIcon from "../components/McpIcon";
import SectionTitle from "../components/SectionTitle";
import { GATEWAY_MONO } from "../../utils/fonts";
import RuntimeNotice from "../runtimeNotice";
import { MCP_PREVIOUS_RESULT } from "../runtimeStrings";
import { startingArguments, toolFacts, toolSchema } from "./toolFacts";
import { didNotRun, NOT_SENT_CODES, RUN_UNCONFIRMED } from "./toolRun";
import { forgetCarriedRun, hasCarriedRun, readCarriedRun } from "./carriedRun";
import {
  connectorHref,
  readConnectorFilters,
  readConnectorReturn,
} from "../../connectors/links";
import { PageLink } from "../../components/frame";

const TraceDetailDrawer = lazy(
  () => import("src/components/traceDetail/TraceDetailDrawerV2"),
);

function annotationBadges(annotations) {
  if (!annotations || typeof annotations !== "object") return [];
  const badges = [];
  if (annotations.destructiveHint === true) {
    badges.push({ tone: "error", label: "Destructive" });
  } else if (annotations.readOnlyHint === true) {
    badges.push({ tone: "healthy", label: "Read-only" });
  } else if (annotations.readOnlyHint === false) {
    badges.push({ tone: "warning", label: "Write" });
  }
  if (annotations.idempotentHint === true) {
    badges.push({ tone: "neutral", label: "Idempotent", showIcon: false });
  }
  return badges;
}

function Panel({ children }) {
  return (
    <Box
      sx={{
        p: 2,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        minWidth: 0,
      }}
    >
      {children}
    </Box>
  );
}

Panel.propTypes = { children: PropTypes.node };

// The text a run's error shows: a string as it is, an error object's message
// (else its code), never "[object Object]".
function errorText(error) {
  if (typeof error === "string") return error;
  if (typeof error?.message === "string" && error.message) return error.message;
  if (typeof error?.code === "string" && error.code) return error.code;
  return "Request failed";
}

function useHandoffApp(gatewayId, fromApp, active) {
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useSafeAuthContext();
  const status = useMCPStatus(gatewayId);
  const upstreamOAuth =
    !status.isError && status.data?.features?.upstream_oauth === true;
  const k2Apps = !status.isError && status.data?.features?.k2_apps === true;
  const { data, isError } = useConnectorCatalog({
    enabled: active && Boolean(gatewayId) && !isMCPRuntimeOff(status.data),
    gatewayId,
    orgId,
    viewerId: user?.id,
    upstreamOAuth,
    k2Apps,
  });
  if (isError || !fromApp) return null;
  return (
    connectableApps(data?.apps, {
      ownAppStorable: upstreamOAuth && Boolean(ownAppRoutes()),
      upstreamOAuth,
      k2Apps,
      oauthSetupOnly: !catalogSignInReleased(status),
    }).find((app) => app.id === fromApp) || null
  );
}

function HandoffField({ field, value, problem, onChange }) {
  const helper = problem || field.description || undefined;
  if (field.kind === "boolean") {
    return (
      <Box>
        <FormControlLabel
          control={
            <Checkbox
              size="small"
              checked={value === true}
              onChange={(event) => onChange(event.target.checked)}
            />
          }
          label={field.label}
        />
        {helper && (
          <Typography typography="s3" color="text.secondary">
            {helper}
          </Typography>
        )}
      </Box>
    );
  }
  const numeric = field.kind === "number" || field.kind === "integer";
  return (
    <TextField
      size="small"
      fullWidth
      select={field.kind === "enum"}
      label={field.label}
      required={field.required}
      value={value ?? ""}
      onChange={(event) => onChange(event.target.value)}
      error={Boolean(problem)}
      helperText={helper}
      inputProps={numeric ? { inputMode: "decimal" } : undefined}
    >
      {field.kind === "enum" && [
        ...(!field.required
          ? [
              <MenuItem key="unset" value="">
                Not set
              </MenuItem>,
            ]
          : []),
        ...field.options.map((option) => (
          <MenuItem key={`option:${option}`} value={String(option)}>
            {String(option)}
          </MenuItem>
        )),
      ]}
    </TextField>
  );
}

HandoffField.propTypes = {
  field: PropTypes.object.isRequired,
  value: PropTypes.any,
  problem: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

function formDraft(fields, text) {
  if (!fields) return null;
  if (text == null) return startingValues(fields);
  try {
    return valuesFromArguments(fields, JSON.parse(text));
  } catch {
    return null;
  }
}

// Run one of the org's tools through the gateway's admin test path
// (test-mcp-tool) and see its answer. A chosen tool shows what its server
// sends about it: description, version, deprecation and input schema.
// Arguments are typed as JSON, starting from the schema's property types when
// there is one; a typed draft is kept per tool. A ?tool= link (a server's
// "Try a tool") opens on that tool; an app drawer's "Open in MCP tools" also
// brings the arguments typed there and its last run of the tool, in memory
// (carriedRun.js). Running a tool goes through the
// gateway's admin path: Owner or Admin only (useGatewayAdmin); picking a
// tool and reading it stay open.
const PlaygroundTab = (props) => {
  const [searchParams] = useSearchParams();
  const fromApp = searchParams.get("from");
  return fromApp ? (
    <CatalogHandoff {...props} fromApp={fromApp} />
  ) : (
    <PlaygroundRunner {...props} />
  );
};

function CatalogHandoff({ fromApp, gatewayId, active = true, runtimeOff }) {
  const { key: locationKey, state: locationState } = useLocation();
  const [handoffKey, setHandoffKey] = useState(locationKey);
  const app = useHandoffApp(gatewayId, fromApp, active && !runtimeOff);
  // A new carry starts a new editor, even for the same tool. Replacing the
  // history entry to clear its carry ID must not reset the editor again.
  if (hasCarriedRun(locationState) && handoffKey !== locationKey) {
    setHandoffKey(locationKey);
  }
  return (
    <PlaygroundRunner
      key={handoffKey}
      gatewayId={gatewayId}
      active={active}
      runtimeOff={runtimeOff}
      fromApp={fromApp}
      app={app}
    />
  );
}

CatalogHandoff.propTypes = {
  fromApp: PropTypes.string.isRequired,
  gatewayId: PropTypes.string,
  active: PropTypes.bool,
  runtimeOff: PropTypes.bool,
};

const PlaygroundRunner = ({
  gatewayId,
  runtimeOff = false,
  active = true,
  fromApp,
  app,
}) => {
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const { canEdit } = useGatewayAdmin();
  const { explorer: callLog } = useMCPToolCallFeatures(gatewayId);
  const { currentOrganizationId } = useOrganization();
  const [returnApp] = useState(() =>
    readConnectorReturn(
      location.state?.carriedRun,
      currentOrganizationId,
      gatewayId,
      fromApp,
    ),
  );
  const knownReturn =
    returnApp?.orgId === currentOrganizationId &&
    returnApp?.gatewayId === gatewayId &&
    returnApp?.id === fromApp
      ? returnApp
      : app?.name
        ? app
        : null;
  const returnLink = fromApp && (
    <Box>
      <Link
        component={RouterLink}
        to={connectorHref(knownReturn?.id, readConnectorFilters(searchParams))}
        typography="s2"
        color="text.link"
        underline="hover"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          minHeight: 44,
          minWidth: 44,
          maxWidth: "100%",
          overflowWrap: "anywhere",
        }}
      >
        {knownReturn ? `Back to ${knownReturn.name}` : "Back to Connectors"}
      </Link>
    </Box>
  );
  const {
    data: mcpTools,
    isLoading,
    isError,
    isFetching,
    refetch,
  } = useMCPTools(gatewayId, { enabled: active && !runtimeOff });
  // The result below words each failure: no toast beside it, which would call a
  // run that may have happened a failure.
  const testMutation = useTestMCPTool({ meta: { errorHandled: true } });
  const [selectedTool, setSelectedTool] = useState(
    () => searchParams.get("tool") || null,
  );
  const [carriedTool] = useState(() => searchParams.get("tool"));
  const [carried] = useState(() => readCarriedRun(location.state, carriedTool));
  // Read once: forget the carry and drop its id from the history entry, so a
  // reload or a restored session opens the runner without it.
  const navigate = useNavigate();
  useEffect(() => {
    if (!hasCarriedRun(location.state)) return;
    forgetCarriedRun(location.state);
    navigate(location.pathname + location.search, {
      replace: true,
      state: null,
    });
  }, [location.state, location.pathname, location.search, navigate]);
  const [drafts, setDrafts] = useState(
    () =>
      new Map(
        carried?.argsText != null
          ? [[searchParams.get("tool"), carried.argsText]]
          : [],
      ),
  );
  const setArgsJson = (value) =>
    setDrafts((previous) => new Map(previous).set(selectedTool, value));
  const [jsonError, setJsonError] = useState("");
  const linkedTool = searchParams.get("tool");
  const previousLink = useRef(linkedTool);
  const refreshedLink = useRef(null);
  useEffect(() => {
    if (!fromApp || !linkedTool) {
      refreshedLink.current = null;
      return;
    }
    if (!active || runtimeOff || !gatewayId || !refetch) return;
    const key = JSON.stringify([gatewayId, fromApp, linkedTool]);
    if (refreshedLink.current === key) return;
    // A drawer may have filled the shared inventory cache just before navigating.
    // Use the live inventory, folding into any read already in progress.
    refreshedLink.current = key;
    if (!isLoading && !isFetching) refetch();
  }, [
    active,
    runtimeOff,
    gatewayId,
    fromApp,
    linkedTool,
    isLoading,
    isFetching,
    refetch,
  ]);
  useEffect(() => {
    if (!active || linkedTool === previousLink.current) return;
    previousLink.current = linkedTool;
    if (linkedTool) {
      setSelectedTool(linkedTool);
      setJsonError("");
    }
  }, [active, linkedTool]);
  const [execution, setExecution] = useState(() =>
    carried?.result
      ? {
          request: {
            gatewayId,
            name: searchParams.get("tool"),
            arguments: carried.result.arguments,
          },
          response: carried.result.response,
        }
      : null,
  );
  const result = execution?.response;
  const requestSequence = useRef(0);
  // Set at once, so a second click before the next render sends nothing.
  const inFlight = useRef(false);
  useEffect(
    () => () => {
      requestSequence.current += 1;
    },
    [gatewayId],
  );

  const tools = useMemo(() => mcpTools || [], [mcpTools]);
  const toolsByName = useMemo(
    () => new Map(tools.map((tool) => [tool.name, tool])),
    [tools],
  );
  const toolNames = useMemo(
    () => [...toolsByName.keys()].sort(),
    [toolsByName],
  );
  // A ?tool= link to a tool no server lists (renamed, removed) opens with no
  // tool chosen rather than an invalid value.
  const toolName = toolsByName.has(selectedTool) ? selectedTool : null;
  const selected = toolsByName.get(toolName);
  const schema = toolSchema(selected);
  const facts = toolFacts(selected);
  const [formEdits, setFormEdits] = useState(() => new Map());
  const [fieldProblems, setFieldProblems] = useState({});
  const [traceId, setTraceId] = useState(null);
  const [resultCopied, setResultCopied] = useState(false);
  const fields = formFields(schema);
  const edit = formEdits.get(toolName);
  const draft = drafts.get(selectedTool);
  const values = edit?.values ?? formDraft(fields, draft);
  const defaultJsonMode = !fromApp;
  const jsonMode =
    !fields ||
    (edit?.json !== undefined ? edit.json === true : defaultJsonMode) ||
    !values;
  const argsJson = draft ?? startingArguments(schema) ?? "{}";
  const waitingFor = !jsonMode ? missingRequired(fields, values) : null;
  const postureBadges = annotationBadges(selected?.annotations);
  const resultTraceId = result?.trace_id || result?.agent_trace_id || null;
  const copyResultJson = async () => {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(result, null, 2));
      setResultCopied(true);
      setTimeout(() => setResultCopied(false), 1500);
    } catch {
      setResultCopied(false);
    }
  };
  const inventoryUnverified = Boolean(
    fromApp && (isLoading || isFetching || isError),
  );
  const toolLabel = (name) => {
    if (!fromApp) return name;
    const tool = toolsByName.get(name);
    return tool ? toolDisplayName(tool, tool.server_id) : name;
  };
  const label = toolLabel(toolName);
  const fromName = app?.name;
  const server = app?.servers?.find(
    (entry) => entry.server_id === selected?.server_id,
  );
  const upstreamName =
    selected?.upstream_name ||
    toolDisplayName({ name: toolName }, selected?.server_id);
  const listed = server?.tools?.find((entry) => entry.name === upstreamName);
  const declared = app?.providers
    ?.find((entry) => entry.id === server?.provider)
    ?.tools?.find((entry) => entry.name === upstreamName);
  const access =
    fromApp && selected
      ? toolAccess({
          listed,
          declared,
          annotations: selected.annotations,
        })
      : null;
  const [confirmingTool, setConfirmingTool] = useState(null);
  const policyCode =
    fromApp && execution?.request.name === toolName
      ? result?.error?.code
      : null;
  const blocked =
    access?.kind === "blocked" || policyCode === "mcp_access_default_deny"
      ? `The gateway blocks ${label}, so it can't run here.`
      : access?.kind === "approval" || policyCode === "mcp_approval_required"
        ? "An agent's call needs approval. You can't run this tool in this test."
        : policyCode === "mcp_tool_not_found"
          ? "This tool isn't in the gateway's current list. Choose another tool or go back."
          : null;
  const appLabel = server && fromName ? fromName : "the app";
  const caution =
    !blocked &&
    access &&
    (runCaution(access, label, appLabel) ||
      (access.kind === "write" && `${label} can change data in ${appLabel}.`));
  const runDisabled =
    !active ||
    runtimeOff ||
    !canEdit ||
    !toolName ||
    testMutation.isPending ||
    inventoryUnverified ||
    Boolean(waitingFor || blocked);
  const patchForm = (change) =>
    setFormEdits((previous) =>
      new Map(previous).set(toolName, { ...previous.get(toolName), ...change }),
    );
  const toggleJson = () => {
    if (jsonMode) {
      const next = formDraft(fields, argsJson);
      if (!next) {
        setJsonError(
          "These arguments cannot be shown as a form. Keep editing them as JSON.",
        );
        return;
      }
      patchForm({ json: false, values: next });
    } else {
      setArgsJson(argumentsJson(fields, values));
      patchForm({ json: true });
    }
    setJsonError("");
    setFieldProblems({});
  };

  const handleExecute = (confirmed = false) => {
    if (runDisabled || inFlight.current) return;
    let args;
    if (fields) {
      const parsed = validateToolArguments(
        fields,
        jsonMode ? { json: argsJson } : { values },
      );
      const problems = parsed.problems || {};
      setFieldProblems(problems);
      const first = fields.find((field) => problems[field.name]);
      setJsonError(
        parsed.error ||
          (jsonMode && first ? `${first.label}: ${problems[first.name]}` : ""),
      );
      if (parsed.error || first) return;
      args = parsed.args;
    } else {
      try {
        args = JSON.parse(argsJson);
        if (!args || typeof args !== "object" || Array.isArray(args)) {
          throw new Error("arguments must be a JSON object");
        }
        setJsonError("");
      } catch (e) {
        setJsonError(`Invalid JSON: ${e.message}`);
        return;
      }
    }
    if (caution && !confirmed) {
      setConfirmingTool(toolName);
      return;
    }
    // Keep the submitted identity separate from the editable next request.
    // Editing inputs does not cancel an upstream invocation or run it again.
    const request = { gatewayId, name: toolName, arguments: args };
    const sequence = ++requestSequence.current;
    setExecution({ request, response: null });
    inFlight.current = true;
    const complete = (response) => {
      inFlight.current = false;
      if (sequence === requestSequence.current)
        setExecution({ request, response });
    };
    testMutation.mutate(request, {
      onSuccess: complete,
      onError: (err) =>
        complete(
          didNotRun(err)
            ? {
                error: { message: err.message, code: err.code },
                is_error: true,
              }
            : RUN_UNCONFIRMED,
        ),
    });
  };

  if (
    !runtimeOff &&
    !isLoading &&
    !isError &&
    tools.length === 0 &&
    !selectedTool &&
    !fromApp &&
    !execution &&
    !drafts.size
  ) {
    return (
      <>
        {returnLink}
        <GatewayEmptyState
          icon="mcp"
          title="No tools to run"
          description="Tools appear here once the gateway connects to one of the organization's MCP servers."
        />
      </>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        pb: ASSISTANT_BOTTOM_CLEARANCE,
      }}
    >
      {returnLink}
      {runtimeOff && <RuntimeNotice />}
      {!runtimeOff && isError && (
        <Alert
          severity={mcpTools ? "warning" : "error"}
          action={
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              disabled={isFetching}
              onClick={() => refetch()}
            >
              Try again
            </Button>
          }
        >
          {mcpTools
            ? "Tool inventory is stale. The refresh failed; showing the last loaded tools."
            : "Tool inventory is unavailable. Try again to load tools; this does not run a tool."}
        </Alert>
      )}
      <Panel>
        <SectionTitle
          title="Run a tool"
          note="Choose a tool and edit its arguments here. Running a tool requires MCP to be on and an organization Owner or Admin. A run invokes the tool on its server. This runs as an organization admin, not as one of your keys."
        />
        <Autocomplete
          options={toolNames}
          getOptionLabel={toolLabel}
          renderOption={({ key, ...props }, name) => (
            <li key={name ?? key} {...props}>
              {toolLabel(name)}
            </li>
          )}
          value={toolName}
          onChange={(_, value) => {
            setSelectedTool(value);
            setJsonError("");
            setFieldProblems({});
          }}
          loading={isLoading}
          size="small"
          renderInput={(params) => (
            <TextField {...params} label="Tool" placeholder="Choose a tool" />
          )}
        />
        {selectedTool &&
          !toolName &&
          !isLoading &&
          !runtimeOff &&
          !inventoryUnverified && (
            <Alert severity="info">
              {fromApp
                ? "This tool isn't in the gateway's current list. Choose another tool or go back."
                : "The selected tool is not in the loaded inventory. Your draft is kept; choose an available tool to run."}
            </Alert>
          )}
        {selected && (
          <Typography typography="s2" color="text.secondary">
            {`Server ${selected.server_id}${selected.upstream_name ? `, upstream name ${selected.upstream_name}` : ""}${selected.quarantined ? ". Marked quarantined in this inventory." : ""}`}
          </Typography>
        )}
        {selected && facts.description && (
          <Typography typography="s2">{facts.description}</Typography>
        )}
        {selected &&
          (facts.version || facts.deprecated || postureBadges.length > 0) && (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
              {postureBadges.map((badge) => (
                <GatewayStatusChip
                  key={badge.label}
                  tone={badge.tone}
                  label={badge.label}
                  showIcon={badge.showIcon}
                />
              ))}
              {facts.version && (
                <GatewayStatusChip
                  tone="neutral"
                  label={facts.version}
                  showIcon={false}
                />
              )}
              {facts.deprecated && (
                <GatewayStatusChip tone="warning" label="Deprecated" />
              )}
            </Box>
          )}
        {selected && facts.deprecated && facts.deprecationNote && (
          <Typography typography="s2" color="text.secondary">
            {facts.deprecationNote}
          </Typography>
        )}
        {schema &&
          (fromApp ? (
            <Box component="details" key={toolName}>
              <Typography component="summary" typography="s2">
                Input schema
              </Typography>
              <JsonBlock
                value={schema}
                label="Input schema details"
                maxHeight={200}
              />
            </Box>
          ) : (
            <>
              <Typography typography="s2" color="text.secondary">
                Input schema
              </Typography>
              <JsonBlock value={schema} label="Input schema" maxHeight={200} />
            </>
          ))}
        {jsonMode ? (
          <TextField
            label="Arguments (JSON)"
            multiline
            minRows={4}
            maxRows={14}
            fullWidth
            value={argsJson}
            onChange={(e) => {
              setArgsJson(e.target.value);
              if (fields) patchForm({ json: true });
              setJsonError("");
            }}
            error={Boolean(jsonError)}
            helperText={
              jsonError || 'An object, for example {"query": "refund"}.'
            }
            InputProps={{ sx: { fontFamily: GATEWAY_MONO } }}
          />
        ) : (
          fields.map((field) => (
            <HandoffField
              key={field.name}
              field={field}
              value={values[field.name]}
              problem={fieldProblems[field.name]}
              onChange={(value) => {
                patchForm({ values: { ...values, [field.name]: value } });
                setFieldProblems({ ...fieldProblems, [field.name]: undefined });
              }}
            />
          ))
        )}
        {fields && (
          <Box>
            <Button size="small" variant="outlined" onClick={toggleJson}>
              {jsonMode ? "Edit as a form" : "Edit as JSON"}
            </Button>
          </Box>
        )}
        {waitingFor && <Typography typography="s2">{waitingFor}</Typography>}
        {carried?.requiresSensitiveReentry && selectedTool === carriedTool && (
          <Typography typography="s2">
            Enter sensitive values again before running.
          </Typography>
        )}
        {blocked && <Alert severity="info">{blocked}</Alert>}
        {caution && <Alert severity="warning">{caution}</Alert>}
        {!blocked && (
          <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                size="small"
                startIcon={
                  testMutation.isPending ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : (
                    <McpIcon name="play" size={14} />
                  )
                }
                onClick={() => handleExecute()}
                disabled={runDisabled}
              >
                {testMutation.isPending ? "Running" : "Run"}
              </Button>
            </GatewayAdminOnly>
          </Box>
        )}
        {caution && (
          <ConfirmDialog
            open={confirmingTool === toolName && !runDisabled}
            onClose={() => setConfirmingTool(null)}
            onConfirm={() => {
              setConfirmingTool(null);
              handleExecute(true);
            }}
            title={`Run ${label}?`}
            message={`This calls ${label} in ${appLabel} with the arguments you entered. ${caution}`}
            confirmLabel={`Run ${label}`}
            confirmColor={access?.destructive ? "error" : "primary"}
          />
        )}
      </Panel>

      {execution && (
        <Panel>
          <SectionTitle
            title={
              result
                ? runtimeOff
                  ? MCP_PREVIOUS_RESULT
                  : "Result"
                : "Submitted request"
            }
          />
          <Typography typography="s2">
            {`Submitted tool: ${fromApp && !toolsByName.has(execution.request.name) ? "Tool no longer listed" : toolLabel(execution.request.name)}`}
          </Typography>
          <JsonBlock
            value={execution.request.arguments}
            label="Submitted arguments"
          />
          {!result && (
            <Typography role="status" typography="s2" color="text.secondary">
              Waiting for this request to finish. Editing inputs does not cancel
              it or run another tool.
            </Typography>
          )}
          {result && (
            <>
              <Box>
                {result.code === RUN_UNCONFIRMED.code ? (
                  <GatewayStatusChip tone="warning" label="Run not confirmed" />
                ) : (
                  <GatewayStatusChip
                    tone={result.is_error || result.error ? "error" : "healthy"}
                    label={
                      result.is_error || result.error ? "Error" : "Success"
                    }
                  />
                )}
              </Box>
              <KeyValueList
                rows={[
                  {
                    label: "Latency",
                    value:
                      result.duration_ms != null
                        ? formatLatency(result.duration_ms)
                        : null,
                  },
                  {
                    label: "Server",
                    value: result.server_id || result.server || null,
                    mono: true,
                  },
                  {
                    label: "Operator guard, pre",
                    value:
                      result.guardrail_pre && result.guardrail_pre !== "skipped"
                        ? result.guardrail_pre
                        : null,
                  },
                  {
                    label: "Operator guard, post",
                    value:
                      result.guardrail_post &&
                      result.guardrail_post !== "skipped"
                        ? result.guardrail_post
                        : null,
                  },
                ]}
              />
              {result.error && (
                <Alert
                  severity={
                    result.code === RUN_UNCONFIRMED.code ? "warning" : "error"
                  }
                >
                  {errorText(result.error)}
                </Alert>
              )}
              {(result.content || []).map((part, index) => (
                <JsonBlock
                  // Content parts have no id; their order is the answer's.
                  // eslint-disable-next-line react/no-array-index-key
                  key={index}
                  value={part.type === "text" ? part.text : part}
                  maxHeight={400}
                  label={`Result part ${index + 1}`}
                />
              ))}
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  flexWrap: "wrap",
                  pt: 0.5,
                }}
              >
                {resultTraceId && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setTraceId(resultTraceId)}
                  >
                    Open trace
                  </Button>
                )}
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={
                    <McpIcon name={resultCopied ? "check" : "copy"} size={14} />
                  }
                  onClick={copyResultJson}
                >
                  {resultCopied ? "Copied JSON" : "Copy result JSON"}
                </Button>
                {callLog && !NOT_SENT_CODES.has(result.error?.code) && (
                  <PageLink
                    to={`${paths.dashboard.gateway.mcp}?tab=calls&sub=log`}
                  >
                    View in Tool calls
                  </PageLink>
                )}
              </Box>
            </>
          )}
        </Panel>
      )}
      {traceId && (
        <Suspense
          fallback={<Typography role="status">Loading trace…</Typography>}
        >
          <TraceDetailDrawer
            open
            readOnly
            traceId={traceId}
            onClose={() => setTraceId(null)}
            hasPrev={false}
            hasNext={false}
          />
        </Suspense>
      )}
    </Box>
  );
};

PlaygroundRunner.propTypes = {
  fromApp: PropTypes.string,
  app: PropTypes.object,
  active: PropTypes.bool,
  runtimeOff: PropTypes.bool,
  gatewayId: PropTypes.string,
};

export default PlaygroundTab;
