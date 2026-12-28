import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import CircularProgress from "@mui/material/CircularProgress";
import FormControlLabel from "@mui/material/FormControlLabel";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { Link as RouterLink } from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
import { paths } from "src/routes/paths";

import { GatewayStatusChip } from "../../components/frame";
import ConfirmDialog from "../../components/ConfirmDialog";
import { GATEWAY_MONO } from "../../utils/fonts";
import { formatLatency } from "../../utils/formatters";
import JsonBlock from "../../mcp/components/JsonBlock";
import { useMCPTools, useTestMCPTool } from "../../mcp/hooks/useMCPConfig";
import { useMCPReleaseFeatures } from "../../mcp/hooks/useMCPReleaseFeatures";
import { isMcpTabHidden } from "../../shell/page-status";
import { toolSchema } from "../../mcp/playground/toolFacts";
import { didNotRun, RUN_UNCONFIRMED } from "../../mcp/playground/toolRun";
import {
  carriedRunLinkState,
  carryRun,
  newCarryId,
} from "../../mcp/playground/carriedRun";
import {
  argumentsJson,
  formFields,
  missingRequired,
  startingValues,
  toolAccess,
  toolAnswer,
  toolDisplayName,
  validateToolArguments,
  valuesFromArguments,
} from "../tool-form";
import { currentProvider, toolRuns } from "../catalog-model";
import { rememberConnectorReturn, runnerHref } from "../links";
import { serverStartTarget } from "../connect-flow";
import {
  accountToolsFailure,
  accountToolsUnavailableReason,
  useAccountTools,
} from "../hooks/useAccountTools";
import { PageLink } from "../../components/frame";

function ArgumentField({ field, value, problem, disabled, onChange }) {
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
          disabled={disabled}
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
      sx={fieldTarget}
      disabled={disabled}
      select={field.kind === "enum"}
      label={field.label}
      required={field.required}
      value={value ?? ""}
      onChange={(event) => onChange(event.target.value)}
      error={Boolean(problem)}
      helperText={helper}
      inputProps={numeric ? { inputMode: "decimal" } : undefined}
    >
      {field.kind === "enum" &&
        [
          ...(field.required ? [] : [{ value: "", label: "Not set" }]),
          ...field.options.map((option) => ({
            value: String(option),
            label: String(option),
          })),
        ].map((option) => (
          <MenuItem key={option.value || "unset"} value={option.value}>
            {option.label}
          </MenuItem>
        ))}
    </TextField>
  );
}

ArgumentField.propTypes = {
  field: PropTypes.object.isRequired,
  value: PropTypes.any,
  problem: PropTypes.string,
  disabled: PropTypes.bool.isRequired,
  onChange: PropTypes.func.isRequired,
};

// Where a run's next step is set: which tools agents can call, and which
// need an approval (the MCP page's Virtual servers tab).
const VIRTUAL_SERVERS_HREF = `${paths.dashboard.gateway.mcp}?tab=virtual`;

// The tool's name on the app's server card and in the catalog.
const upstreamName = (tool, server) =>
  tool.upstream_name || toolDisplayName({ name: tool.name }, server.server_id);

// Whether the app's server lists the tool as allowed with no approval step.
function runsFreely(tool, server) {
  const name = upstreamName(tool, server);
  const listed = (server.tools || []).find((entry) => entry.name === name);
  return (
    Boolean(listed) &&
    toolRuns(listed) &&
    (listed.access || listed.reason) !== "approval_required"
  );
}

// A human name, policy/effect badge and (independently) the strongest effect.
function ToolName({ label, access }) {
  return (
    <Box
      component="span"
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 0.5,
        width: "100%",
        minWidth: 0,
      }}
    >
      <Box
        component="span"
        sx={{
          flex: "1 1 8rem",
          minWidth: 0,
          whiteSpace: "normal",
          overflowWrap: "anywhere",
        }}
      >
        {label}
      </Box>
      {access && (
        <Box
          component="span"
          sx={{ display: "inline-flex", flexWrap: "wrap", maxWidth: "100%" }}
        >
          <GatewayStatusChip
            tone={access.tone}
            label={access.label}
            showIcon={false}
          />
        </Box>
      )}
      {access?.destructive && (
        <Typography
          component="span"
          typography="s3"
          color="text.secondary"
          sx={{ flexBasis: "100%", whiteSpace: "normal" }}
        >
          May delete or overwrite data
        </Typography>
      )}
    </Box>
  );
}

ToolName.propTypes = {
  label: PropTypes.string.isRequired,
  access: PropTypes.object,
};

const namedTool = (list, name) =>
  Array.isArray(list) ? list.find((entry) => entry?.name === name) : undefined;

const methodTools = (app, server) =>
  (server.provider
    ? app.providers?.find(({ id }) => id === server.provider)
    : currentProvider(app)
  )?.tools;

function effectAccess(discovered, listed, declared) {
  const annotations = discovered.annotations;
  const readOnly =
    discovered.read_only ?? declared?.read_only ?? annotations?.readOnlyHint;
  const destructive =
    discovered.destructive ??
    declared?.destructive ??
    annotations?.destructiveHint;
  // Absent metadata is not a policy. If a tool does report writes without
  // ruling out deletion, mirror the listing API's conservative effect hint.
  return toolAccess({
    listed,
    declared,
    discovered: {
      ...discovered,
      destructive: destructive ?? readOnly === false,
    },
    annotations,
  });
}

const runnerHelp = (appName) =>
  `Run one of ${appName}'s tools once to check the connection works. This runs as an organization admin, not as one of your keys.`;

const buttonTarget = {
  minHeight: 44,
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};
const fieldTarget = {
  "& .MuiOutlinedInput-notchedOutline": { borderColor: "border.control" },
  "& .Mui-focused .MuiOutlinedInput-notchedOutline": {
    borderColor: "border.focus",
    borderWidth: 2,
  },
  "& .Mui-error .MuiOutlinedInput-notchedOutline": {
    borderColor: "error.main",
  },
};
const runnerLink = {
  display: "inline-flex",
  alignItems: "center",
  minHeight: 44,
  overflowWrap: "anywhere",
  "&:focus-visible": { outline: "2px solid", outlineColor: "border.focus" },
};

const approvalReason =
  "An agent's call needs approval. You can't run this tool in this test.";

const RUN_CHIPS = {
  ran: { tone: "healthy", label: "Ran" },
  failed: { tone: "error", label: "Ran and returned an error" },
  withheld: { tone: "warning", label: "Ran, no result" },
  refused: { tone: "error", label: "Did not run" },
  notRun: { tone: "error", label: "Did not run" },
  unknown: { tone: "warning", label: "Run not confirmed" },
};

// "refused" holds for every run of this tool; after "notRun" another run may
// work, for example with other arguments or when the gateway is back.
function runOutcome({ args, response, error, label }) {
  const answer = toolAnswer(response);
  if (answer) {
    const duration = Number.isFinite(response.duration_ms)
      ? response.duration_ms
      : null;
    return {
      args,
      kind: "ran",
      answer,
      duration,
      response: {
        content: response.content,
        is_error: false,
        ...(duration != null ? { duration_ms: duration } : {}),
      },
    };
  }
  // The tool's own error: no code of the gateway's beside it.
  if (response?.is_error === true && !response.code) {
    const failure = toolAnswer({ ...response, is_error: false });
    if (failure) return { args, kind: "failed", answer: failure };
  }
  if (response?.code === "mcp_result_withheld")
    return { args, kind: "withheld", reason: response.error };
  const refusal = error?.response?.data ?? error ?? response?.error;
  const code = refusal?.code ?? refusal?.error?.code;
  let reason;
  if (code === "mcp_access_default_deny")
    reason = "The organization's access rules don't allow this test to run.";
  else if (code === "mcp_approval_required") reason = approvalReason;
  else if (code === "mcp_tool_not_found")
    reason = `The gateway no longer lists ${label}. Choose another tool.`;
  else if (code === "mcp_access_denied" || code === "mcp_tool_ambiguous")
    reason = refusal.message;
  if (reason) return { args, kind: "refused", reason };
  return didNotRun(refusal)
    ? { args, kind: "notRun", reason: refusal.message }
    : { args, kind: "unknown", reason: RUN_UNCONFIRMED.error };
}

function CopyAnswer({ raw }) {
  const [feedback, setFeedback] = useState(null);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async () => {
    clearTimeout(timer.current);
    try {
      await navigator.clipboard.writeText(raw);
      setFeedback("copied");
      timer.current = setTimeout(() => setFeedback(null), 1500);
    } catch {
      setFeedback("failed");
    }
  };
  return (
    <>
      <Button variant="outlined" size="small" onClick={copy} sx={buttonTarget}>
        {feedback === "copied" ? "Copied" : "Copy raw result"}
      </Button>
      {feedback === "failed" && (
        <Alert severity="error">Couldn&apos;t copy the result.</Alert>
      )}
    </>
  );
}

CopyAnswer.propTypes = { raw: PropTypes.string.isRequired };

// Formatted display, raw display and the clipboard all share the same answer.
// Timing and outcome are part of the test receipt, not the tool payload.
function RunResult({ run, toolLabel, active }) {
  const [showRaw, setShowRaw] = useState(false);
  const rawId = useId();
  const heading = useRef(null);
  const { answer, duration, kind, reason } = run;
  useEffect(() => {
    setShowRaw(false);
    if (active) heading.current?.focus();
  }, [run, active]);
  return (
    <Box
      role="status"
      aria-label="Result"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography component="h4" tabIndex={-1} ref={heading} typography="s1">
        Result for {toolLabel}
      </Typography>
      <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
        <GatewayStatusChip
          tone={RUN_CHIPS[kind].tone}
          label={RUN_CHIPS[kind].label}
        />
        {duration != null && (
          <Typography typography="s3" color="text.secondary">
            {formatLatency(duration)}
          </Typography>
        )}
      </Box>
      {reason && <Alert severity={RUN_CHIPS[kind].tone}>{reason}</Alert>}
      {answer && (
        <>
          {answer.raw === "[]" ? (
            <Typography typography="s2" color="text.secondary">
              The tool ran and returned nothing.
            </Typography>
          ) : (
            <JsonBlock
              value={answer.text}
              label="Formatted result"
              maxHeight={280}
            />
          )}
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <Button
              variant="outlined"
              size="small"
              sx={buttonTarget}
              aria-expanded={showRaw}
              aria-controls={rawId}
              onClick={() => setShowRaw((value) => !value)}
            >
              {showRaw ? "Hide raw result" : "Show raw result"}
            </Button>
            {showRaw && <CopyAnswer raw={answer.raw} />}
          </Box>
          <Box
            id={rawId}
            hidden={!showRaw}
            sx={{ "& pre": { overflowWrap: "anywhere" } }}
          >
            {showRaw && (
              <JsonBlock
                value={answer.raw}
                label="Raw result"
                maxHeight={480}
              />
            )}
          </Box>
        </>
      )}
    </Box>
  );
}

RunResult.propTypes = {
  run: PropTypes.object.isRequired,
  toolLabel: PropTypes.string.isRequired,
  active: PropTypes.bool.isRequired,
};

// This is the gateway's admin test path. Opening, changing a tool, and
// canceling a review are reads or local edits only; only Run can dispatch.
function TryToolPanel({
  gatewayId,
  app,
  server,
  active,
  heading,
  onClose,
  returnFilters,
}) {
  const { currentOrganizationId } = useOrganization();
  const { data, isLoading, isError, isFetching, refetch } = useMCPTools(
    gatewayId,
    { enabled: active, meta: { errorHandled: true } },
  );
  const test = useTestMCPTool({ meta: { errorHandled: true } });
  const { virtualServers } = useMCPReleaseFeatures(gatewayId);
  const showNext =
    Boolean(server.virtual_server?.slug) &&
    virtualServers &&
    !isMcpTabHidden("virtual");
  const tools = useMemo(
    () => (data || []).filter((tool) => tool.server_id === server.server_id),
    [data, server.server_id],
  );
  const [chosen, setChosen] = useState(null);
  const inFlight = useRef(false);
  const [pendingTool, setPendingTool] = useState(null);
  const pending = Boolean(pendingTool) || test.isPending;
  const tool =
    pendingTool ||
    tools.find((entry) => entry.name === chosen) ||
    tools.find((entry) => runsFreely(entry, server)) ||
    tools[0] ||
    null;
  const label = tool ? toolDisplayName(tool, server.server_id) : "";
  const schema = toolSchema(tool);
  const fields = useMemo(() => formFields(schema), [schema]);
  const [state, setState] = useState({});
  const mine = state[tool?.name] || {};
  const values = mine.values || startingValues(fields);
  const jsonMode = mine.json ?? !fields;
  const problems = mine.problems || {};
  const [runs, setRuns] = useState({});
  const run = tool ? runs[tool.name] : null;
  const pickId = useId();
  const whyId = useId();
  const section = useRef(null);
  const draft = useRef(null);
  const trigger = useRef(null);
  const [carryId] = useState(newCarryId);
  const [confirming, setConfirming] = useState(null);
  const declared = methodTools(app, server);
  const accessOf = (entry) => {
    const name = upstreamName(entry, server);
    return effectAccess(
      entry,
      namedTool(server.tools, name),
      namedTool(declared, name),
    );
  };
  const access = tool ? accessOf(tool) : null;
  const policyReason =
    access?.kind === "blocked"
      ? `The gateway blocks ${label}, so it can't run here.`
      : access?.kind === "approval"
        ? approvalReason
        : null;
  const refused = run?.kind === "refused";
  const unknown = run?.kind === "unknown";
  const caution =
    !policyReason && !refused && access?.destructive
      ? `${label} can delete or overwrite data in ${app.name}.`
      : !policyReason && !refused && access?.kind === "write"
        ? `${label} can change data in ${app.name}.`
        : null;
  const waitingFor =
    !jsonMode && fields ? missingRequired(fields, values) : null;
  // An ordinary poll must not hide the focused form. An initial read or a
  // refresh of failed/empty inventory has no current tool to show.
  const loadingInventory =
    isLoading || (isFetching && (isError || tools.length === 0));
  const guard =
    !active ||
    pending ||
    inFlight.current ||
    policyReason ||
    refused ||
    waitingFor ||
    !tool ||
    loadingInventory ||
    isError;

  const patch = (change) =>
    setState((current) => ({
      ...current,
      [tool.name]: { ...current[tool.name], ...change },
    }));

  const focusDraft = (invalid = false) => {
    const target =
      invalid && draft.current?.querySelector('[aria-invalid="true"]');
    (
      target ||
      draft.current?.querySelector('input, textarea, [role="combobox"]') ||
      draft.current
    )?.focus();
  };
  const toggleJson = () => {
    if (pending || inFlight.current) return;
    if (jsonMode) {
      let parsed;
      try {
        parsed = JSON.parse(mine.text ?? "{}");
      } catch {
        patch({ jsonError: "Fix the JSON and try again." });
        focusDraft();
        return;
      }
      const next = fields ? valuesFromArguments(fields, parsed) : null;
      if (!next) {
        patch({
          jsonError:
            "These arguments can't be shown as a form. Keep editing them as JSON.",
        });
        focusDraft();
        return;
      }
      patch({ json: false, values: next, jsonError: null, problems: {} });
    } else {
      patch({
        json: true,
        text: argumentsJson(fields, values),
        jsonError: null,
      });
    }
  };

  const typed =
    tool && state[tool.name]
      ? jsonMode
        ? mine.text ?? argumentsJson(fields || [], values)
        : argumentsJson(fields, values)
      : undefined;
  const readDraft = () => {
    const {
      args,
      error,
      problems: issues = {},
    } = validateToolArguments(fields, {
      values,
      ...(jsonMode && { json: typed ?? argumentsJson(fields || [], values) }),
    });
    if (jsonMode) {
      const reason =
        error ||
        fields
          ?.filter(({ name }) => issues[name])
          .map(
            ({ name, label: fieldLabel }) => `${fieldLabel}: ${issues[name]}`,
          )
          .join(" ");
      patch({ jsonError: reason || null });
      if (reason) {
        focusDraft();
        return null;
      }
    } else {
      patch({ problems: issues });
      const first = fields.find(({ name }) => issues[name]);
      if (first) {
        const index = fields.indexOf(first);
        const row = draft.current?.children[index];
        row
          ?.querySelector('input:not([aria-hidden="true"]), [role="combobox"]')
          ?.focus();
        return null;
      }
    }
    return args;
  };
  const execute = (confirmed = false) => {
    if (guard || inFlight.current || (confirmed && confirming !== tool.name))
      return;
    const args = readDraft();
    if (!args) return;
    if (caution && !confirmed) {
      setConfirming(tool.name);
      return;
    }
    const name = tool.name;
    inFlight.current = true;
    setPendingTool(tool);
    setRuns((current) => ({ ...current, [name]: null }));
    const settle = (outcome) => {
      inFlight.current = false;
      setPendingTool(null);
      setRuns((current) => ({
        ...current,
        [name]: runOutcome({ args, label, ...outcome }),
      }));
    };
    test.mutate(
      { gatewayId, name, arguments: args },
      {
        onSuccess: (response) => settle({ response }),
        onError: (error) => settle({ error }),
      },
    );
  };

  const inventory =
    !pending && loadingInventory
      ? "loading"
      : !pending && isError
        ? "error"
        : !tool
          ? "empty"
          : "listed";
  const hasAlternatives = tools.length > 1;
  const chooseAnother = () =>
    section.current?.querySelector('[role="combobox"]')?.focus();
  const reviewArguments = () => {
    setRuns((current) => ({ ...current, [tool.name]: null }));
    focusDraft();
  };

  return (
    <Box
      ref={section}
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minWidth: 0,
        "& :focus": { scrollMarginBlockStart: "144px" },
      }}
    >
      <Box
        sx={{
          position: "sticky",
          top: -16,
          py: 0.5,
          zIndex: 1,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: 0.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            gap: 0.5,
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          {heading}
          <Button
            variant="outlined"
            size="small"
            sx={buttonTarget}
            onClick={onClose}
          >
            Close tool runner
          </Button>
        </Box>
        {inventory === "listed" &&
          (hasAlternatives ? (
            <TextField
              select
              size="small"
              fullWidth
              sx={fieldTarget}
              id={pickId}
              label="Tool"
              value={tool.name}
              disabled={pending}
              onChange={(event) => {
                if (!inFlight.current) setChosen(event.target.value);
              }}
              SelectProps={{
                renderValue: () => (
                  <ToolName label={label} access={access || UNKNOWN_ACCESS} />
                ),
                sx: {
                  "& .MuiSelect-select": {
                    whiteSpace: "normal",
                    minHeight: "28px !important",
                  },
                },
                MenuProps: {
                  marginThreshold: 16,
                  PaperProps: {
                    sx: {
                      width: "min-content",
                      maxWidth: "calc(100% - 32px)",
                      overflowX: "hidden",
                    },
                  },
                },
              }}
            >
              {tools.map((entry) => (
                <MenuItem
                  key={entry.name}
                  value={entry.name}
                  sx={{ whiteSpace: "normal" }}
                >
                  <ToolName
                    label={toolDisplayName(entry, server.server_id)}
                    access={accessOf(entry) || UNKNOWN_ACCESS}
                  />
                </MenuItem>
              ))}
            </TextField>
          ) : (
            <Typography
              component="div"
              typography="s1"
              fontWeight="fontWeightMedium"
            >
              <ToolName label={label} access={access || UNKNOWN_ACCESS} />
            </Typography>
          ))}
      </Box>
      <Typography typography="s2" color="text.secondary">
        {runnerHelp(app.name)}
      </Typography>
      {inventory === "loading" && (
        <Typography role="status" typography="s2" color="text.secondary">
          Loading {app.name}&apos;s tools…
        </Typography>
      )}
      {inventory === "error" && (
        <Alert
          severity="error"
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              sx={buttonTarget}
              onClick={() => refetch()}
            >
              Try again
            </Button>
          }
        >
          The gateway&apos;s tool list couldn&apos;t be loaded. Try again.
        </Alert>
      )}
      {inventory === "empty" && (
        <Alert
          severity="info"
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              sx={buttonTarget}
              onClick={() => refetch()}
            >
              Refresh
            </Button>
          }
        >
          The gateway hasn&apos;t listed any tools for {app.name}.
        </Alert>
      )}
      {inventory === "listed" && (
        <>
          {typeof tool.description === "string" && tool.description.trim() && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {tool.description.trim()}
            </Typography>
          )}
          <Box
            ref={draft}
            tabIndex={-1}
            sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
          >
            {jsonMode ? (
              <TextField
                label="Arguments (JSON)"
                multiline
                minRows={3}
                maxRows={12}
                fullWidth
                disabled={pending}
                value={mine.text ?? argumentsJson(fields || [], values)}
                onChange={(event) => {
                  if (!inFlight.current)
                    patch({ text: event.target.value, jsonError: null });
                }}
                error={Boolean(mine.jsonError)}
                helperText={
                  mine.jsonError ||
                  'Enter a JSON object, for example {"query": "refund"}.'
                }
                sx={fieldTarget}
                InputProps={{
                  sx: {
                    fontFamily: GATEWAY_MONO,
                    fontSize: 11,
                    "& textarea": { overflowWrap: "anywhere" },
                  },
                }}
              />
            ) : (
              fields.map((field) => (
                <Box key={field.name}>
                  <ArgumentField
                    field={field}
                    value={values[field.name]}
                    problem={problems[field.name]}
                    disabled={pending}
                    onChange={(value) => {
                      if (!inFlight.current)
                        patch({
                          values: { ...values, [field.name]: value },
                          problems: { ...problems, [field.name]: undefined },
                        });
                    }}
                  />
                </Box>
              ))
            )}
          </Box>
          {caution && <Alert severity="warning">{caution}</Alert>}
          {policyReason && !refused && (
            <Alert severity="warning">{policyReason}</Alert>
          )}
          <Box
            sx={{
              display: "flex",
              gap: 1,
              alignItems: "center",
              flexWrap: "wrap",
            }}
          >
            {(refused || policyReason) && !pending ? (
              <Button
                variant="contained"
                color="primary"
                size="small"
                disabled={!hasAlternatives}
                onClick={chooseAnother}
                sx={buttonTarget}
              >
                Choose another tool
              </Button>
            ) : unknown && !pending ? (
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={reviewArguments}
                sx={buttonTarget}
              >
                Review arguments
              </Button>
            ) : (
              <Button
                ref={trigger}
                variant="contained"
                color="primary"
                size="small"
                sx={buttonTarget}
                disabled={pending || Boolean(waitingFor)}
                aria-busy={pending || undefined}
                aria-describedby={waitingFor ? whyId : undefined}
                onClick={() => execute()}
                startIcon={
                  pending ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : null
                }
              >
                {pending
                  ? "Running…"
                  : ["ran", "failed", "withheld"].includes(run?.kind)
                    ? "Run again"
                    : "Run"}
              </Button>
            )}
            {waitingFor &&
              !pending &&
              !policyReason &&
              !refused &&
              !unknown && (
                <Typography id={whyId} typography="s2" color="text.secondary">
                  {waitingFor}
                </Typography>
              )}
            {fields && (
              <Button
                variant="outlined"
                size="small"
                sx={buttonTarget}
                disabled={pending}
                onClick={toggleJson}
              >
                {jsonMode ? "Edit as a form" : "Edit as JSON"}
              </Button>
            )}
            {!pending && (
              <PageLink
                color="text.link"
                to={runnerHref(app, tool.name, returnFilters)}
                state={carriedRunLinkState(carryId)}
                onClick={() => {
                  rememberConnectorReturn(
                    carryId,
                    currentOrganizationId,
                    gatewayId,
                    app,
                  );
                  carryRun(carryId, {
                    tool: tool.name,
                    argsText: typed,
                    run: run?.kind === "ran" ? run : null,
                  });
                }}
                sx={runnerLink}
              >
                Open in MCP tools
              </PageLink>
            )}
          </Box>
          {run && <RunResult run={run} toolLabel={label} active={active} />}
          {run?.kind === "ran" && showNext && (
            <Typography typography="s2" color="text.secondary">
              Next: You can choose which of {app.name}&apos;s tools agents can
              call and which need approval under{" "}
              <Link
                component={RouterLink}
                to={VIRTUAL_SERVERS_HREF}
                color="text.link"
                underline="always"
                sx={runnerLink}
              >
                Virtual servers in MCP
              </Link>
              .
            </Typography>
          )}
          {caution && (
            <ConfirmDialog
              open={active && !pending && confirming === tool.name}
              onClose={() => setConfirming(null)}
              onConfirm={() => {
                execute(true);
                setConfirming(null);
              }}
              onExited={() => {
                if (!inFlight.current && !runs[tool.name])
                  trigger.current?.focus();
              }}
              title={`Run ${label}?`}
              message={`This calls ${label} in ${app.name} with the arguments you entered. ${caution}`}
              confirmLabel={`Run ${label}`}
              confirmColor={access?.destructive ? "error" : "primary"}
            />
          )}
        </>
      )}
    </Box>
  );
}

TryToolPanel.propTypes = {
  returnFilters: PropTypes.object,
  gatewayId: PropTypes.string,
  app: PropTypes.object.isRequired,
  server: PropTypes.object.isRequired,
  active: PropTypes.bool.isRequired,
  heading: PropTypes.node,
  onClose: PropTypes.func.isRequired,
};

// A sign-in app's tools, as the person's own account lists them. The
// gateway's organization tool list never holds them (it lists a sign-in app's
// tools only for a caller with the person's account), so they are read with
// that account, fresh each time this opens: right after a sign-in they are
// the new account's. The console's runner carries no person, so these tools
// are run by the person's agents, not from here.
const UNKNOWN_ACCESS = { label: "Access not listed", tone: "neutral" };

function AccountToolsPanel({
  app,
  server,
  scope,
  onSignIn,
  onRetryAvailable,
  startingSignIn,
  onNeedsSignIn,
}) {
  const { data, isError, error, isFetching, isPending, refetch } =
    useAccountTools(server.server_id, scope);
  const notice = useRef(null);
  const said = useRef(false);
  const listing = isFetching || isPending;
  const canStart =
    Boolean(onSignIn) &&
    server.start?.state !== "unavailable" &&
    (!server.start_url ||
      Boolean(serverStartTarget(server.start_url, server.server_id)));
  const failure = isError ? accountToolsFailure(error, { canStart }) : null;
  const primaryAvailable =
    !listing &&
    (failure === "retry" ||
      failure === "signin" ||
      (!failure && data?.length === 0));
  useEffect(() => {
    onRetryAvailable(primaryAvailable);
  }, [onRetryAvailable, primaryAvailable]);
  useEffect(() => {
    if (!listing && failure && failure !== "retry") notice.current?.focus();
    const needsSignIn = isError && accountToolsFailure(error) === "signin";
    if (!needsSignIn) said.current = false;
    else if (!listing && !said.current) {
      said.current = true;
      onNeedsSignIn?.();
    }
  }, [listing, failure, error, isError, onNeedsSignIn]);
  if (listing) {
    return (
      <Box role="status" sx={{ display: "flex", gap: 1, alignItems: "center" }}>
        <CircularProgress size={14} />
        <Typography typography="s2" color="text.secondary">
          Listing the tools on your {app.name} account…
        </Typography>
      </Box>
    );
  }

  if (failure && failure !== "retry") {
    const unavailable = accountToolsUnavailableReason(error);
    return (
      <Alert severity="warning" ref={notice} tabIndex={-1}>
        {unavailable || `Your ${app.name} account needs a new sign-in.`}
        {!unavailable && failure === "unavailable" && (
          <Box>
            Ask an admin to check whether this app can accept a new sign-in.
          </Box>
        )}
        {failure === "signin" && (
          <Box sx={{ mt: 0.5 }}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={startingSignIn}
              aria-busy={startingSignIn}
              onClick={onSignIn}
            >
              {startingSignIn ? "Starting sign-in…" : "Sign in again"}
            </Button>
          </Box>
        )}
      </Alert>
    );
  }

  if (failure || !data?.length) {
    return (
      <Alert severity={failure ? "error" : "info"}>
        {failure
          ? `We couldn't list the tools on your ${app.name} account. Try again in a moment.`
          : `${app.name} lists no tools for your account.`}
        <Box sx={{ mt: 0.5 }}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => refetch()}
          >
            Try again
          </Button>
        </Box>
      </Alert>
    );
  }

  const declared = methodTools(app, server);
  const tools = data.map((entry) => {
    const name = upstreamName(entry, server);
    const catalog = namedTool(declared, name);
    return {
      name: entry.name,
      label: toolDisplayName(entry, server.server_id),
      description:
        (typeof entry.description === "string" && entry.description.trim()) ||
        catalog?.description ||
        "No description provided.",
      access: effectAccess(entry, namedTool(server.tools, name), catalog),
    };
  });
  const approvals = tools.filter(
    ({ access }) => access?.kind === "approval",
  ).length;
  const blocked = tools.filter(
    ({ access }) => access?.kind === "blocked",
  ).length;
  const counts = [
    approvals > 0 &&
      `${approvals} ${approvals === 1 ? "needs" : "need"} approval`,
    blocked > 0 && `${blocked} blocked`,
  ].filter(Boolean);
  const total = `${tools.length} ${tools.length === 1 ? "tool" : "tools"}`;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <Typography typography="s2" color="text.secondary">
        {counts.length ? `${total}: ${counts.join(", ")}` : total}
      </Typography>
      <Box
        component="ul"
        aria-label="Tools on your account"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {tools.map(({ name, label, description, access }, index) => (
          <Box
            component="li"
            key={name}
            sx={{
              px: 1.5,
              py: 1,
              borderTop: index ? 1 : 0,
              borderColor: "divider",
            }}
          >
            <Typography
              component="div"
              typography="s1"
              fontWeight="fontWeightMedium"
            >
              <ToolName label={label} access={access || UNKNOWN_ACCESS} />
            </Typography>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ mt: 0.5, overflowWrap: "anywhere" }}
            >
              {description}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

AccountToolsPanel.propTypes = {
  app: PropTypes.object.isRequired,
  server: PropTypes.object.isRequired,
  scope: PropTypes.object.isRequired,
  onSignIn: PropTypes.func,
  onRetryAvailable: PropTypes.func.isRequired,
  startingSignIn: PropTypes.bool,
  onNeedsSignIn: PropTypes.func,
};

// A connected app's tool section: personal sign-ins can view their account's
// tools, while shared connections can try a tool. Fetch only on request.
export default function TryTool(props) {
  if (props.server.credential_mode === "per_user")
    return <ScopedAccountTools {...props} />;
  return props.canManage ? (
    <ToolSection key={props.server.server_id} {...props} />
  ) : null;
}

function ScopedAccountTools(props) {
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useAuthContext();
  const viewerId = user?.id;
  if (!orgId || !viewerId) return null;
  const scopeKey = JSON.stringify([orgId, viewerId, props.server.server_id]);
  return <ToolSection key={scopeKey} {...props} scope={{ orgId, viewerId }} />;
}

function ToolSection({
  gatewayId,
  app,
  server,
  onSignIn,
  returnFilters,
  scope,
  startingSignIn,
  onNeedsSignIn,
  onHideAccountTools,
}) {
  const [open, setOpen] = useState(false);
  const [opened, setOpened] = useState(false);
  const disclosure = useRef(null);
  const ownAccount = server.credential_mode === "per_user";
  const [recoveryPrimary, setRecoveryPrimary] = useState(false);
  const headingId = useId();
  const panelId = useId();
  const title = ownAccount ? "Your account's tools" : "Try a tool";
  const action = ownAccount
    ? open
      ? "Hide tools"
      : "View your account's tools"
    : title;
  const heading = (
    <Typography
      id={headingId}
      component="h3"
      typography={ownAccount ? "s1" : "m1"}
      fontWeight="fontWeightMedium"
      color="text.primary"
    >
      {title}
    </Typography>
  );
  useEffect(() => {
    if (!ownAccount && opened && !open) disclosure.current?.focus();
  }, [ownAccount, opened, open]);
  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}
    >
      {(ownAccount || !open) && heading}
      {ownAccount ? (
        <Typography typography="s2" color="text.secondary">
          You can view tools here. An agent can call them only after gateway
          access is set up.
        </Typography>
      ) : (
        !open && (
          <Typography typography="s2" color="text.secondary">
            {runnerHelp(app.name)}
          </Typography>
        )
      )}
      {(!open || ownAccount) && (
        <Box>
          {open && recoveryPrimary ? (
            <Button
              ref={disclosure}
              size="small"
              sx={buttonTarget}
              variant="outlined"
              aria-controls={panelId}
              aria-expanded={open}
              onClick={() => {
                if (open && ownAccount) onHideAccountTools?.();
                setRecoveryPrimary(false);
                setOpened(true);
                setOpen((previous) => !previous);
              }}
            >
              {action}
            </Button>
          ) : (
            <Button
              ref={disclosure}
              size="small"
              sx={buttonTarget}
              variant="outlined"
              aria-controls={panelId}
              aria-expanded={open}
              onClick={() => {
                if (open && ownAccount) onHideAccountTools?.();
                setRecoveryPrimary(false);
                setOpened(true);
                setOpen((previous) => !previous);
              }}
            >
              {action}
            </Button>
          )}
        </Box>
      )}
      <Box id={panelId} hidden={!open}>
        {ownAccount
          ? open && (
              <AccountToolsPanel
                app={app}
                server={server}
                scope={scope}
                onSignIn={onSignIn}
                onRetryAvailable={setRecoveryPrimary}
                startingSignIn={startingSignIn}
                onNeedsSignIn={onNeedsSignIn}
              />
            )
          : opened && (
              <TryToolPanel
                gatewayId={gatewayId}
                app={app}
                server={server}
                returnFilters={returnFilters}
                active={open}
                heading={open ? heading : null}
                onClose={() => setOpen(false)}
              />
            )}
      </Box>
    </Box>
  );
}

TryTool.propTypes = ToolSection.propTypes = {
  returnFilters: PropTypes.object,
  scope: PropTypes.object,
  gatewayId: PropTypes.string,
  app: PropTypes.object.isRequired,
  server: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onSignIn: PropTypes.func,
  startingSignIn: PropTypes.bool,
  onNeedsSignIn: PropTypes.func,
  onHideAccountTools: PropTypes.func,
};

ScopedAccountTools.propTypes = { server: PropTypes.object.isRequired };
