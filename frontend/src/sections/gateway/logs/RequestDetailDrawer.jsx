import React, {
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useLocation } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Button from "@mui/material/Button";
import Collapse from "@mui/material/Collapse";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Tab from "@mui/material/Tab";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { CustomTabs } from "src/components/tabs/tabs";
import { isPhoneToastWidth } from "src/components/snackbar/toastPlacement";

import {
  GatewayDetailDrawer,
  GatewayEmptyState,
  GatewayStatusChip,
} from "../components/frame";
import { GatewayIcon } from "../shell/gateway-icons";
import { copyText } from "../models/copyText";
import FeedbackWidget from "../guardrails/FeedbackWidget";
import {
  EMPTY,
  ESTIMATED_COST_HINT,
  isEstimatedCost,
  unknownCostText,
} from "../utils/formatters";
import useRequestDetail from "./hooks/useRequestDetail";
import {
  AutoRoutingSection,
  BillingSection,
  isAutoRouted,
} from "./RequestRoutingDetails";
import { PolicyRows } from "./RoutingContextRows";
import AttemptsTimeline from "./attempts/AttemptsTimeline";
import RequestAgentSection from "./RequestAgentSection";
import CopyIdsButton from "./CopyIdsButton";
import CopyReference from "./CopyReference";
import { callEndOf } from "./callEnd";
import { errorSourceLabel } from "./errorSource";
import { NO_CHARGE, formatLogCost, noChargeComputed } from "./logCost";
import RequestTimeline from "./timeline/RequestTimeline";
import {
  BILLING_MODES,
  ERROR_CLASSES,
  apiKeyLabel,
  labelOf,
} from "./explorerLabels";
import { DetailRow, DetailSection } from "../components/frame/DetailRows";
import EventTime from "../components/EventTime";
import { formatMs, statusOf } from "./logStatus";
import { deniedLayerOf, deniedToolOf, denialReason } from "./enforcement";
import { refusalSettingsLink } from "../settings/settingsLinks";
import { GATEWAY_MONO } from "../utils/fonts";
import MetricStrip from "src/components/metric-strip";
import { actionName } from "../guardrails/catalog/actions";
import { ruleLabel } from "../guardrails/catalog/rule-model";
import { CopyRuleId } from "../guardrails/logs/RuleIdentity";
import { BILLING_MODE_LABEL, providerLabel } from "../utils/providerLabel";
import { GatewayContext } from "../context/GatewayContext";
import { useApiKeys } from "../keys/hooks/useApiKeys";

// The request drawer: what happened to one request, Vercel-style. A summary
// strip (status, duration, tokens, cost, billing), then the timeline of
// guardrail actions, cache and upstream attempts on one time axis, the
// attempts in detail, cost, routing, agent and identity; request and
// response bodies, headers, metadata and guardrail checks in their own tabs.
// A tool call the gateway denied never reached a model: its drawer says why
// and which layer refused it, with its metadata, and has no bodies.

const TABS = ["overview", "request", "response", "headers", "metadata"];
const DENIED_TABS = ["overview", "metadata"];

// Metadata keys the gateway writes with a credits charge's split: its
// provider part and the markup percent (agentcc-gateway
// internal/plugins/cost/request_billing.go, internal/capability/evidence.go).
// A request's cost is one number, the Billing block's; the Metadata tab
// lists every other key, the caller's included.
const SPLIT_METADATA_KEYS = new Set(["cost_base", "cost_markup_percent"]);
const shownMetadata = (metadata) =>
  Object.entries(metadata || {}).filter(
    ([key]) => !SPLIT_METADATA_KEYS.has(key),
  );
const TAB_LABELS = {
  overview: "Overview",
  request: "Request",
  response: "Response",
  headers: "Headers",
  metadata: "Metadata",
  guardrails: "Guardrails",
};

function Heading({ children }) {
  return (
    <Typography
      component="h3"
      typography="s1"
      fontWeight="fontWeightMedium"
      sx={{ mb: 0.75 }}
    >
      {children}
    </Typography>
  );
}

Heading.propTypes = { children: PropTypes.node };

function CodeBlock({ data, label }) {
  const raw =
    data == null
      ? ""
      : typeof data === "string"
        ? data
        : JSON.stringify(data, null, 2);
  return (
    <Box>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          mb: 0.5,
        }}
      >
        <Heading>{label}</Heading>
        {raw && (
          <Tooltip title={`Copy ${label.toLowerCase()}`}>
            <IconButton
              size="small"
              aria-label={`Copy ${label.toLowerCase()}`}
              onClick={() => copyText(raw, `${label} copied`)}
            >
              <GatewayIcon name="copy" size={16} />
            </IconButton>
          </Tooltip>
        )}
      </Box>
      {raw ? (
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 1.5,
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
            overflow: "auto",
            maxHeight: 420,
            typography: "s2",
            fontFamily: GATEWAY_MONO,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            {raw}
          </Box>
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          The gateway did not store this body. Body logging is off for this
          organization, or the request carried none.
        </Typography>
      )}
    </Box>
  );
}

CodeBlock.propTypes = {
  data: PropTypes.any,
  label: PropTypes.string.isRequired,
};

function KeyValueTable({ entries, keyLabel = "Header", empty }) {
  if (!entries.length) {
    return (
      <Typography typography="s2" color="text.secondary">
        {empty}
      </Typography>
    );
  }
  return (
    <Table size="small" sx={{ tableLayout: "fixed" }}>
      <TableHead>
        <TableRow>
          <TableCell sx={{ width: "38%" }}>{keyLabel}</TableCell>
          <TableCell>Value</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {entries.map(([key, value]) => (
          <TableRow key={key}>
            <TableCell
              sx={{
                fontFamily: GATEWAY_MONO,
                typography: "s2",
                wordBreak: "break-all",
              }}
            >
              {key}
            </TableCell>
            <TableCell
              sx={{
                fontFamily: GATEWAY_MONO,
                typography: "s2",
                wordBreak: "break-all",
              }}
            >
              {typeof value === "object"
                ? JSON.stringify(value)
                : String(value)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

KeyValueTable.propTypes = {
  entries: PropTypes.array.isRequired,
  keyLabel: PropTypes.string,
  empty: PropTypes.string,
};

const FLAGS = [
  ["is_stream", "Streaming"],
  ["cache_hit", "Cache hit"],
  ["fallback_used", "Fallback used"],
  ["guardrail_triggered", "Guardrail triggered"],
];

function logsLink(params) {
  return `${paths.dashboard.gateway.logs}?${new URLSearchParams(params).toString()}`;
}

// A user or session row: its requests in the logs, and its id to copy.
function IdentityLinks({ href, linkLabel, value, noun }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="center"
      flexWrap="wrap"
      useFlexGap
    >
      {/* Never broken mid-phrase. */}
      <Box component="span" sx={{ whiteSpace: "nowrap" }}>
        <Link
          color="text.link"
          underline="hover"
          component={RouterLink}
          href={href}
          typography="s2"
        >
          {linkLabel}
        </Link>
      </Box>
      <CopyReference value={value} noun={noun} />
    </Stack>
  );
}

IdentityLinks.propTypes = {
  href: PropTypes.string.isRequired,
  linkLabel: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  noun: PropTypes.string.isRequired,
};

// The timeline already shows each attempt; the full cards (credential,
// error text, tokens, per-attempt cost) open on request.
function AttemptDetails({ log }) {
  const [open, setOpen] = useState(false);
  const { attempts } = log;
  if (!Array.isArray(attempts) || attempts.length === 0) return null;
  return (
    <Box>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        endIcon={
          <GatewayIcon name={open ? "chevronUp" : "chevronDown"} size={16} />
        }
      >
        {open ? "Hide attempt details" : "Show attempt details"}
      </Button>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ pt: 1 }}>
          <AttemptsTimeline attempts={attempts} log={log} />
        </Box>
      </Collapse>
    </Box>
  );
}

AttemptDetails.propTypes = { log: PropTypes.object.isRequired };

// A call that ended before its answer finished reads as how it ended, in
// the same words as its row and timeline (callEnd.js), not as an error
// banner. The gateway's error text stays on the page under it.
function CallEndNote({ callEnd, errorMessage }) {
  return (
    <Box
      component="section"
      aria-label="How this call ended"
      sx={{
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        display: "flex",
        flexDirection: "column",
        gap: 0.5,
      }}
    >
      <Typography component="h3" typography="s1" fontWeight="fontWeightMedium">
        {callEnd.label}
      </Typography>
      <Typography typography="s2" color="text.secondary">
        {callEnd.description}
      </Typography>
      {errorMessage && (
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {"Error text: "}
          <Box component="span" sx={{ fontFamily: GATEWAY_MONO }}>
            {errorMessage}
          </Box>
        </Typography>
      )}
    </Box>
  );
}

CallEndNote.propTypes = {
  callEnd: PropTypes.shape({
    label: PropTypes.string.isRequired,
    description: PropTypes.string.isRequired,
  }).isRequired,
  errorMessage: PropTypes.string,
};

function RefusalSettingsLink({ link }) {
  return (
    <Box>
      <Link
        color="text.link"
        underline="hover"
        component={RouterLink}
        href={link.href}
        typography="s2"
        data-testid="refusal-settings-link"
      >
        {link.label}
      </Link>
    </Box>
  );
}

RefusalSettingsLink.propTypes = {
  link: PropTypes.shape({
    href: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
  }).isRequired,
};

// Why a denied tool call was refused, in words built from its code and
// refusing layer only (enforcement.js); the denial's free-form message is
// never shown. The code is beside the status above.
function DeniedNote({ log }) {
  const tool = deniedToolOf(log);
  const layer = deniedLayerOf(log);
  const settingsLink = refusalSettingsLink(log);
  return (
    <Alert
      severity="error"
      component="section"
      role="region"
      aria-label="Why this call was denied"
      sx={{ "& .MuiAlert-message": { width: 1 } }}
    >
      <Typography component="h3" typography="s1" fontWeight="fontWeightMedium">
        Tool call denied
      </Typography>
      <Typography typography="s2" color="text.primary">
        {denialReason({
          error_code: log.error_code,
          denied_by: log.metadata?.denied_by,
        })}
      </Typography>
      <Box>
        {tool && (
          <DetailRow label="Tool" mono>
            {tool}
          </DetailRow>
        )}
        {layer && <DetailRow label="Refused by">{layer}</DetailRow>}
      </Box>
      {settingsLink && <RefusalSettingsLink link={settingsLink} />}
    </Alert>
  );
}

DeniedNote.propTypes = { log: PropTypes.object.isRequired };

// A denied MCP tool call's row carries the key's id but no auth_key_name, so
// its key is named from the gateway's key list (as on Tool calls); a key with
// no name stays "Unnamed key".
function ListedKeyName({ gatewayId, apiKeyId }) {
  const { data: keys } = useApiKeys(gatewayId);
  const key = (keys || []).find(
    (k) => (k.gatewayKeyId || k.gateway_key_id) === apiKeyId,
  );
  return key?.name || "Unnamed key";
}

ListedKeyName.propTypes = {
  gatewayId: PropTypes.string.isRequired,
  apiKeyId: PropTypes.string.isRequired,
};

function OverviewTab({ log }) {
  const flags = FLAGS.filter(([key]) => log[key]);
  const keyName = apiKeyLabel(log.metadata?.auth_key_name);
  const gatewayId = useContext(GatewayContext)?.gatewayId;
  const callEnd = callEndOf(log);
  const { withheld, denied } = statusOf(log);
  return (
    <Stack spacing={2.5}>
      {flags.length > 0 && (
        <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
          {flags.map(([key, label]) => (
            <Chip key={key} size="small" variant="outlined" label={label} />
          ))}
        </Stack>
      )}

      {withheld && (
        <Alert severity="info" role="note">
          A guardrail withheld the model&apos;s answer; its cost is recorded as
          for an answered request.
        </Alert>
      )}

      {denied && <DeniedNote log={log} />}

      {!denied && callEnd && (
        <CallEndNote callEnd={callEnd} errorMessage={log.error_message} />
      )}

      {!denied && !callEnd && log.is_error && log.error_message && (
        <Alert severity="error" sx={{ overflowWrap: "anywhere" }}>
          {errorSourceLabel(log) && (
            <Typography
              component="p"
              typography="s2"
              fontWeight="fontWeightMedium"
              data-testid="error-source"
              sx={{ mb: 0.5 }}
            >
              {errorSourceLabel(log)}
            </Typography>
          )}
          {log.error_message}
          {refusalSettingsLink(log) && (
            <RefusalSettingsLink link={refusalSettingsLink(log)} />
          )}
        </Alert>
      )}

      {!denied && (
        <>
          <Box>
            <RequestTimeline log={log} />
            <AttemptDetails log={log} />
          </Box>

          <BillingSection log={log} />

          <DetailSection title="Routing">
            <Box>
              <DetailRow label="Strategy">
                {log.routing_strategy || "Default"}
              </DetailRow>
              <DetailRow label="Resolved model">
                {log.resolved_model || log.model || EMPTY}
              </DetailRow>
              {/* The auto block shows these itself. */}
              {!isAutoRouted(log) && <PolicyRows routing={log.routing} />}
              {/* What the Error class filter matches: a request that was
                  answered can have had a failed attempt too. */}
              {log.error_classes?.length > 0 && (
                <DetailRow label="Error class">
                  {log.error_classes
                    .map((value) => labelOf(ERROR_CLASSES, value))
                    .join(", ")}
                </DetailRow>
              )}
            </Box>
          </DetailSection>

          <AutoRoutingSection log={log} />
        </>
      )}

      <RequestAgentSection log={log} />

      <DetailSection title="Identity">
        <Box>
          <DetailRow label="API key">
            {log.api_key_id ? (
              <>
                {keyName ||
                  (gatewayId ? (
                    <ListedKeyName
                      gatewayId={gatewayId}
                      apiKeyId={String(log.api_key_id)}
                    />
                  ) : (
                    "Unnamed key"
                  ))}
                {/* On its own line, never broken mid-phrase. */}
                <Box component="span" sx={{ display: "block" }}>
                  <Link
                    color="text.link"
                    underline="hover"
                    component={RouterLink}
                    href={logsLink({ api_key_id: log.api_key_id })}
                    typography="s2"
                  >
                    All requests with this key
                  </Link>
                </Box>
              </>
            ) : (
              EMPTY
            )}
          </DetailRow>
          {/* The caller's user and session ids are ids, not content (1122
              ruling, A6): a link to their requests, the id behind Copy
              reference. */}
          <DetailRow label="User">
            {log.user_id ? (
              <IdentityLinks
                href={logsLink({ user_id: log.user_id })}
                linkLabel="All requests from this user"
                value={String(log.user_id)}
                noun="user"
              />
            ) : (
              EMPTY
            )}
          </DetailRow>
          <DetailRow label="Session">
            {log.session_id ? (
              <IdentityLinks
                href={logsLink({ session_id: log.session_id })}
                linkLabel="All requests in this session"
                value={String(log.session_id)}
                noun="session"
              />
            ) : (
              EMPTY
            )}
          </DetailRow>
        </Box>
      </DetailSection>
    </Stack>
  );
}

OverviewTab.propTypes = { log: PropTypes.object.isRequired };

function readGuardrailChecks(raw) {
  let value = raw;
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      value = null;
    }
  }
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return {
      action: value.action || null,
      checks: Array.isArray(value.checks) ? value.checks : [],
    };
  }
  return { action: null, checks: Array.isArray(value) ? value : [] };
}

function GuardrailsTab({ log }) {
  const { action, checks } = readGuardrailChecks(log.guardrail_results);
  const overall =
    action || (checks.some((c) => c.action === "block") ? "block" : null);

  if (checks.length === 0) {
    return (
      <Typography typography="s2" color="text.secondary">
        A guardrail acted on this request, but the gateway sent no check
        details.
      </Typography>
    );
  }

  const monitorOnly = checks.every((entry) => entry.mode === "monitor");
  const outcomeLabels = {
    blocked: "Blocked",
    redacted: "Redacted",
    warned: "Warned",
    logged: "Logged",
    would_block: "Would block",
    would_redact: "Would redact",
    would_warn: "Would warn",
  };

  return (
    <Stack spacing={1.5}>
      {monitorOnly ? (
        <Typography typography="s1">
          Guardrails observed this request in <strong>monitor</strong> mode
          without blocking.
        </Typography>
      ) : (
        overall && (
          <Typography typography="s1">
            Request was{" "}
            <strong>{overall === "block" ? "blocked" : "warned"}</strong> by
            guardrails.
          </Typography>
        )
      )}
      {checks.map((check, idx) => {
        const modeLabel =
          check.mode === "monitor"
            ? "Monitor"
            : check.mode === "enforce"
              ? "Enforce"
              : null;
        const outcomeLabel =
          outcomeLabels[check.outcome] ||
          (check.mode === "monitor" && check.would_action
            ? outcomeLabels[`would_${check.would_action}`]
            : null) ||
          (check.action ? actionName(check.action) : "Flagged");
        const policySource = [check.policy_name, check.policy_scope]
          .filter(Boolean)
          .join(" · ");
        return (
          <Box
            key={`${check.name}-${idx}`}
            sx={{ pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}
          >
            <Stack spacing={0.5}>
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                justifyContent="space-between"
              >
                <Stack
                  direction="row"
                  spacing={0.5}
                  alignItems="center"
                  sx={{ minWidth: 0 }}
                >
                  <Typography typography="s1" fontWeight="fontWeightMedium">
                    {ruleLabel(check.name)}
                  </Typography>
                  {check.name && <CopyRuleId id={check.name} />}
                </Stack>
                <Stack direction="row" spacing={0.75} alignItems="center">
                  {modeLabel && (
                    <GatewayStatusChip
                      tone={check.mode === "monitor" ? "pending" : "neutral"}
                      label={modeLabel}
                      showIcon={false}
                    />
                  )}
                  <GatewayStatusChip
                    tone={
                      check.outcome === "blocked" || check.action === "block"
                        ? "error"
                        : "warning"
                    }
                    label={outcomeLabel}
                    showIcon={false}
                  />
                </Stack>
              </Stack>
              {policySource && (
                <Typography typography="s2" color="text.secondary">
                  Policy: {policySource}
                </Typography>
              )}
              {(check.score != null || check.confidence != null) && (
                <Typography typography="s2" color="text.secondary">
                  Score: {check.score ?? check.confidence}
                  {check.threshold != null
                    ? ` / Threshold: ${check.threshold}`
                    : ""}
                </Typography>
              )}
              {check.latency_ms != null && (
                <Typography typography="s2" color="text.secondary">
                  Latency: {check.latency_ms}ms
                </Typography>
              )}
              {(check.message || check.details) && (
                <Typography typography="s2" color="text.secondary">
                  {check.message || check.details}
                </Typography>
              )}
              <FeedbackWidget requestLogId={log.id} checkName={check.name} />
            </Stack>
          </Box>
        );
      })}
    </Stack>
  );
}

GuardrailsTab.propTypes = { log: PropTypes.object.isRequired };

const NO_HEADERS = "The gateway recorded no headers for this request.";

function HeadersTab({ log }) {
  return (
    <Stack spacing={2.5}>
      <Box>
        <Heading>Request headers</Heading>
        <KeyValueTable
          entries={Object.entries(log.request_headers || {})}
          empty={NO_HEADERS}
        />
      </Box>
      <Box>
        <Heading>Response headers</Heading>
        <KeyValueTable
          entries={Object.entries(log.response_headers || {})}
          empty={NO_HEADERS}
        />
      </Box>
    </Stack>
  );
}

HeadersTab.propTypes = { log: PropTypes.object.isRequired };

function DrawerSkeleton() {
  return (
    <Stack spacing={2} aria-busy="true" aria-label="Loading request">
      <Stack direction="row" spacing={3}>
        {[0, 1, 2, 3].map((i) => (
          <Box key={i}>
            <Skeleton variant="text" width={56} />
            <Skeleton variant="text" width={80} />
          </Box>
        ))}
      </Stack>
      <Skeleton variant="rounded" height={28} />
      {[0, 1, 2, 3].map((i) => (
        <Skeleton key={i} variant="rounded" height={36} />
      ))}
    </Stack>
  );
}

const COPY_FEEDBACK_MS = 4000;

function RequestCopyActions({ logId, requestId, generationId }) {
  const location = useLocation();
  const [feedback, setFeedback] = useState(null);
  const currentCopy = useRef(null);
  useLayoutEffect(
    () => () => {
      currentCopy.current = null;
    },
    [],
  );
  useEffect(() => {
    if (!feedback) return undefined;
    const timer = setTimeout(() => setFeedback(null), COPY_FEEDBACK_MS);
    return () => clearTimeout(timer);
  }, [feedback]);

  const copy = (text, message) => {
    const operation = {};
    currentCopy.current = operation;
    setFeedback(null);
    copyText(text, message, (notice, options) => {
      // Desktop reports each copy; only the latest copy in this drawer
      // session can update the shared inline feedback on phones.
      const latest = currentCopy.current === operation;
      if (latest) currentCopy.current = null;
      if (!isPhoneToastWidth(window.innerWidth)) {
        enqueueSnackbar(notice, options);
      } else if (latest) {
        setFeedback({ notice, variant: options.variant });
      }
    });
  };
  const copyRequestLink = () => {
    // A drawer on Runs still links to Logs, without carrying run-page UI state.
    const query = new URLSearchParams(
      location.pathname === paths.dashboard.gateway.logs ? location.search : "",
    );
    query.set("log", logId);
    const url = new URL(logsLink(query), window.location.origin);
    copy(url.href, "Request link copied");
  };

  return (
    <>
      {logId && (
        <Button variant="outlined" onClick={copyRequestLink}>
          Copy request link
        </Button>
      )}
      {requestId != null && (
        <CopyIdsButton
          requestId={requestId}
          generationId={generationId}
          onCopy={copy}
        />
      )}
      <Typography
        role="status"
        aria-label="Copy feedback"
        typography="s2"
        color={feedback?.variant === "error" ? "error.main" : "text.secondary"}
        sx={{ flexBasis: "100%", "&:empty": { position: "absolute" } }}
      >
        {feedback?.notice}
      </Typography>
    </>
  );
}

RequestCopyActions.propTypes = {
  logId: PropTypes.string,
  requestId: PropTypes.string,
  generationId: PropTypes.string,
};

const RequestDetailDrawer = ({
  logId,
  open,
  onClose,
  navigation,
  onNavigate,
}) => {
  const { pathname } = useLocation();
  const { data, isLoading, isFetching, error, refetch } =
    useRequestDetail(logId);
  const [tab, setTab] = useState("overview");

  useEffect(() => {
    setTab("overview");
  }, [logId]);

  // A 404 takes precedence over any older detail retained by React Query.
  const missing = error?.statusCode === 404;
  const log = missing ? null : data?.result ?? data ?? null;
  const status = statusOf(log);
  const tabs = status.denied
    ? DENIED_TABS
    : log?.guardrail_triggered
      ? [...TABS, "guardrails"]
      : TABS;
  const id = log?.request_id || log?.id || "";
  const billingMode = log?.billing?.mode || log?.metadata?.billing_mode;
  const resolved =
    log?.resolved_model && log.resolved_model !== log.model
      ? `${log.model} routed to ${log.resolved_model}`
      : log?.model;

  // A human title: the request id is behind "Copy reference", not on screen.
  const model = log?.resolved_model || log?.model;
  const tool = deniedToolOf(log);
  const requestTitle = model
    ? `Request to ${model}`
    : tool
      ? `Tool call to ${tool}`
      : "Request";
  const title = missing ? (
    "Request not found"
  ) : !log && error ? (
    "Request unavailable"
  ) : isLoading ? (
    <Skeleton width={200} aria-label="Loading request" />
  ) : (
    requestTitle
  );

  return (
    <GatewayDetailDrawer
      open={open}
      onClose={onClose}
      width={640}
      title={title}
      subtitle={
        log ? (
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 1,
              flexWrap: "wrap",
            }}
          >
            <GatewayStatusChip
              tone={status.tone}
              label={status.blocked ? `${status.label} blocked` : status.label}
              showIcon={false}
            />
            {/* The gateway's error code (agentcc error_code), beside its
                status; the message stays in the error box below. */}
            {log.error_code && (
              <Box
                component="span"
                aria-label="Error code"
                title="The gateway's error code"
                sx={{ fontFamily: GATEWAY_MONO, color: "text.primary" }}
              >
                {log.error_code}
              </Box>
            )}
            <span>{resolved}</span>
            {log.provider && (
              <span>· {providerLabel(log.provider, billingMode)}</span>
            )}
            <span>
              · <EventTime value={log.started_at} />
            </span>
          </Box>
        ) : null
      }
      actions={
        !missing && (logId || log) ? (
          <RequestCopyActions
            key={`${open}:${logId ?? id}`}
            logId={logId}
            requestId={log ? id : null}
            generationId={log?.generation_id}
          />
        ) : null
      }
    >
      {!missing && navigation && onNavigate && (
        <Box
          role="group"
          aria-label="Requests on this page"
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 1,
            mb: 2,
          }}
        >
          <Button
            variant="outlined"
            aria-label="Previous request"
            disabled={!navigation.ready || !navigation.previousId}
            onClick={() => onNavigate(navigation.previousId)}
          >
            Previous
          </Button>
          <Button
            variant="outlined"
            aria-label="Next request"
            disabled={!navigation.ready || !navigation.nextId}
            onClick={() => onNavigate(navigation.nextId)}
          >
            Next
          </Button>
          <Typography typography="s2" color="text.secondary" role="status">
            {!navigation.ready
              ? "Page results are unavailable or updating. Navigation is paused."
              : navigation.position
                ? `${navigation.position} of ${navigation.count} on this page`
                : "This request is not in the loaded page."}
          </Typography>
        </Box>
      )}
      {missing && (
        <GatewayEmptyState
          icon="alertCircle"
          title="This request is no longer available"
          description="The link may have expired, or the request may have been deleted."
          actionLabel={
            pathname === paths.dashboard.gateway.logs
              ? "Back to request logs"
              : "Back to requests"
          }
          onAction={onClose}
          sx={{ "& .MuiButton-root": { minHeight: { xs: 44, sm: 32 } } }}
        />
      )}
      {!missing && error && !log && (
        <Alert
          severity="error"
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              disabled={isFetching}
              onClick={() => refetch()}
            >
              Try again
            </Button>
          }
        >
          <AlertTitle>This request could not be loaded</AlertTitle>
          {error.message ||
            "The gateway did not respond. Try again in a moment."}
        </Alert>
      )}
      {isLoading && <DrawerSkeleton />}
      {!isLoading && log && (
        <Stack spacing={2}>
          {error && (
            <Alert
              severity="warning"
              action={
                <Button
                  variant="outlined"
                  color="inherit"
                  disabled={isFetching}
                  onClick={() => refetch()}
                >
                  Try again
                </Button>
              }
            >
              Request could not be refreshed. Showing the last loaded details.
            </Alert>
          )}
          <Box role="group" aria-label="Summary">
            <MetricStrip
              size="sm"
              wrap
              items={[
                {
                  key: "duration",
                  label: "Duration",
                  value: formatMs(log.latency_ms),
                },
                {
                  key: "tokens",
                  label: "Tokens",
                  value: `${log.input_tokens ?? 0} in / ${log.output_tokens ?? 0} out`,
                },
                {
                  key: "cost",
                  label: "Cost",
                  value:
                    unknownCostText(log) || noChargeComputed(log)
                      ? EMPTY
                      : formatLogCost(log.cost),
                  hint:
                    unknownCostText(log) ??
                    (noChargeComputed(log)
                      ? NO_CHARGE
                      : isEstimatedCost(log)
                        ? ESTIMATED_COST_HINT
                        : undefined),
                },
                {
                  key: "billing",
                  label: BILLING_MODE_LABEL,
                  value: billingMode
                    ? BILLING_MODES[billingMode] || billingMode
                    : EMPTY,
                },
              ]}
            />
          </Box>

          <CustomTabs
            value={tab}
            onChange={(_event, value) => setTab(value)}
            aria-label="Request details"
            variant="scrollable"
            scrollButtons="auto"
          >
            {tabs.map((value) => (
              <Tab key={value} value={value} label={TAB_LABELS[value]} />
            ))}
          </CustomTabs>

          <Box>
            {tab === "overview" && <OverviewTab log={log} />}
            {tab === "request" && (
              <CodeBlock data={log.request_body} label="Request body" />
            )}
            {tab === "response" && (
              <CodeBlock data={log.response_body} label="Response body" />
            )}
            {tab === "headers" && <HeadersTab log={log} />}
            {tab === "metadata" && (
              <KeyValueTable
                entries={shownMetadata(log.metadata)}
                keyLabel="Key"
                empty="No metadata on this request."
              />
            )}
            {tab === "guardrails" && <GuardrailsTab log={log} />}
          </Box>
        </Stack>
      )}
    </GatewayDetailDrawer>
  );
};

RequestDetailDrawer.propTypes = {
  logId: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  navigation: PropTypes.shape({
    ready: PropTypes.bool.isRequired,
    position: PropTypes.number,
    count: PropTypes.number.isRequired,
    previousId: PropTypes.string,
    nextId: PropTypes.string,
  }),
  onNavigate: PropTypes.func,
};

export default RequestDetailDrawer;
