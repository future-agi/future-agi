import { useMCPReleaseFeatures } from "../hooks/useMCPReleaseFeatures";
import React, { lazy, Suspense, useId, useState } from "react";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import { GatewayDetailDrawer, GatewayStatusChip } from "../../components/frame";
import EventTime from "../../components/EventTime";
import { GatewayIcon } from "../../shell/gateway-icons";
import { formatMs } from "../../logs/logStatus";
import { useMCPToolCall } from "../hooks/useMCPToolCalls";
import { useMCPToolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import JsonBlock from "../components/JsonBlock";
import { ASSISTANT_BOTTOM_CLEARANCE } from "../components/layoutClearance";
import KeyValueList from "../components/KeyValueList";
import CopyReferenceButton from "../components/CopyReferenceButton";
import SectionTitle from "../components/SectionTitle";
import { refuserLabel, denialReason } from "../../logs/enforcement";
import { refusalSettingsLink } from "../../settings/settingsLinks";
import CallOutcomes from "./CallOutcomes";
import ReviewApprovalLink from "./ReviewApprovalLink";
import ToolCallResult from "./ToolCallResult";
import {
  billingLabel,
  callOutcomeOf,
  callerLabel,
  formatBytes,
  formatMicros,
  HELD_CALL_LABEL,
  isHeldForApproval,
  toolLabel,
} from "./toolCalls";
import { GATEWAY_MONO } from "../../utils/fonts";
import { PageLink } from "../../components/frame";

const TraceDetailDrawer = lazy(
  () => import("src/components/traceDetail/TraceDetailDrawerV2"),
);

const GUARD_LISTS = [
  ["checked", "Checked"],
  ["blocked", "Blocked"],
  ["masked", "Masked"],
  ["shadow", "Shadow"],
];

// Which credential the call used, in words. A code with no words here is
// left off the drawer rather than shown raw.
const CREDENTIAL_WORDS = {
  vault: "Stored credential",
  stored: "Stored credential",
  org_shared: "Organization's shared credential",
  user: "The caller's own credential",
  managed: "Managed credential",
};

function Section({ title, children }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      <SectionTitle title={title} component="h3" />
      {children}
    </Box>
  );
}

Section.propTypes = { title: PropTypes.string, children: PropTypes.node };

// A call refused before its tool was called (denied, never dispatched, not
// held for approval) keeps no arguments in any content mode: only the marker
// {"withheld": "refused"}, plus "hmac_sha256" (a keyed HMAC-SHA256 of their
// canonical JSON, 64 lowercase hex) when the gateway holds a digest key. A
// legacy unkeyed "sha256" is ignored.
function isRefusedCall(call) {
  return (
    call?.outcome === "denied" &&
    !call.dispatched &&
    !call.approval_id &&
    !isHeldForApproval(call)
  );
}

const HMAC_HEX = /^[0-9a-f]{64}$/;

function withheldFingerprint(args) {
  return args?.withheld === "refused" &&
    typeof args.hmac_sha256 === "string" &&
    HMAC_HEX.test(args.hmac_sha256)
    ? args.hmac_sha256
    : null;
}

function WithheldArguments({ fingerprint }) {
  return (
    <>
      <Typography typography="s2" color="text.secondary">
        {fingerprint
          ? "The arguments were withheld because the call was refused. Only their keyed fingerprint (HMAC-SHA256) is kept."
          : "The arguments were withheld because the call was refused."}
      </Typography>
      {fingerprint && (
        <Typography
          typography="s2"
          aria-label="Arguments keyed fingerprint (HMAC-SHA256)"
          sx={{ fontFamily: GATEWAY_MONO, wordBreak: "break-all" }}
        >
          {fingerprint}
        </Typography>
      )}
    </>
  );
}

WithheldArguments.propTypes = { fingerprint: PropTypes.string };

function DeveloperDetails({ children }) {
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();
  return (
    <Box>
      <Button
        aria-controls={panelId}
        aria-expanded={expanded}
        size="small"
        variant="outlined"
        onClick={() => setExpanded((open) => !open)}
        endIcon={
          <GatewayIcon
            name="chevronDown"
            sx={expanded ? { transform: "rotate(180deg)" } : undefined}
          />
        }
      >
        Developer details
      </Button>
      <Box id={panelId} hidden={!expanded} sx={{ mt: 1 }}>
        {expanded && children}
      </Box>
    </Box>
  );
}

DeveloperDetails.propTypes = { children: PropTypes.node };

function payloadSize(bytes, caption) {
  return (
    <>
      {formatBytes(bytes)}
      <Typography
        component="span"
        typography="s2"
        color="text.secondary"
        sx={{ display: "block" }}
      >
        {caption}
      </Typography>
    </>
  );
}

function Content({
  call,
  detail,
  refused,
  detailLoading,
  detailUnavailable,
  detailMissing,
  detailFetching,
  retryDetail,
  virtualServerName,
  keyName,
  virtualServers,
}) {
  const outcome = callOutcomeOf(call);
  const held = isHeldForApproval(call);
  // A denied call says why in words, from its code and the layer that
  // refused it (denied_by) only, and names that layer. A call held for
  // approval is not a refusal and keeps its own label.
  const denied = call.outcome === "denied" && !held;
  const hasError =
    denied ||
    call.error_class ||
    call.error_code ||
    call.error_message ||
    call.error_origin;
  const settingsLink = denied ? refusalSettingsLink(call) : null;
  const errors = hasError && (
    <KeyValueList
      rows={[
        ...(denied
          ? [
              { label: "Reason", value: denialReason(call) },
              {
                label: "Refused by",
                value: refuserLabel(call.error_code, call.denied_by) || undefined,
              },
              {
                label: "Setting",
                value: settingsLink ? (
                  <PageLink
                    to={settingsLink.href}
                    data-testid="refusal-settings-link"
                  >
                    {settingsLink.label}
                  </PageLink>
                ) : undefined,
              },
            ]
          : []),
        // A paused run's refusal is recorded as approval_required, but it
        // created no approval; its Reason says so, and the class is left out.
        {
          label: "Class",
          value:
            denied && call.error_code === "agent_run_paused"
              ? undefined
              : call.error_class || undefined,
        },
        { label: "Origin", value: call.error_origin || undefined },
        { label: "Code", value: call.error_code || undefined, mono: true },
        // A denied call's Reason says why in plain words; its free-form
        // message is left out.
        ...(denied
          ? []
          : [{ label: "Message", value: call.error_message || undefined }]),
      ]}
    />
  );
  const guard =
    call.guardrail && typeof call.guardrail === "object" ? call.guardrail : {};
  const guardRows = GUARD_LISTS.filter(
    ([key]) => Array.isArray(guard[key]) && guard[key].length > 0,
  ).map(([key, label]) => ({ label, value: guard[key].join(", ") }));
  const stored = call.content_mode === "full" || refused;
  // The ids and stored codes behind one Copy reference, for a support request
  // (never content).
  const reference = [
    ["Tool call", call.tool_call_id],
    ["Request", call.request_id],
    ["Agent run", call.agent_run_id],
    ["Key", call.api_key_id],
    ["Approval", call.outcomes?.approval?.approval_id],
    ["Protocol", call.protocol_version || call.era],
    ["Content mode", call.content_mode],
  ]
    .filter(([, id]) => id)
    .map(([label, id]) => `${label}: ${id}`)
    .join("\n");

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2.5,
        pb: ASSISTANT_BOTTOM_CLEARANCE,
      }}
    >
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}
      >
        <GatewayStatusChip
          tone={outcome.tone}
          label={held ? HELD_CALL_LABEL : outcome.label}
        />
        {held && <ReviewApprovalLink call={call} />}
        <Typography typography="s2" color="text.secondary">
          {call.started_at ? <EventTime value={call.started_at} /> : ""}
        </Typography>
      </Box>

      <Section title="Call">
        <KeyValueList
          rows={[
            { label: "Tool", value: toolLabel(call) },
            { label: "Server", value: call.server_id || "—" },
            ...(virtualServers
              ? [
                  {
                    label: "Virtual server",
                    // The recorded value, as the list column shows it,
                    // whether or not the switch is on now.
                    value: call.virtual_server_id
                      ? virtualServerName || "Deleted virtual server"
                      : "None (the org's default view)",
                  },
                ]
              : []),
            {
              label: "Key",
              value: keyName || (call.api_key_id ? "Unnamed key" : undefined),
            },
            { label: "Caller", value: callerLabel(call.principal_kind) },
            { label: "Agent step", value: call.agent_step || undefined },
          ]}
        />
      </Section>

      {hasError &&
        (held ? (
          <DeveloperDetails key={call.id}>{errors}</DeveloperDetails>
        ) : (
          <Section title="Error">{errors}</Section>
        ))}

      <CallOutcomes outcomes={call.outcomes} held={held} />

      <Section title="Timing and size">
        <KeyValueList
          rows={[
            { label: "Total", value: formatMs(call.latency_ms) },
            {
              label: "Upstream",
              value: formatMs(call.upstream_latency_ms),
            },
            {
              label: "Gateway",
              value: formatMs(call.gateway_overhead_ms),
            },
            {
              label: "Request size",
              value: payloadSize(
                call.bytes_in,
                "Tool arguments as processed by the gateway.",
              ),
            },
            {
              label: "Result size",
              value: payloadSize(
                call.bytes_out,
                "Result from the tool, if any.",
              ),
            },
          ]}
        />
      </Section>

      <Section title="Billing">
        <KeyValueList
          rows={[
            { label: "Billing mode", value: billingLabel(call.billing_mode) },
            {
              label: "Credential",
              value: Object.hasOwn(CREDENTIAL_WORDS, call.credential_source)
                ? CREDENTIAL_WORDS[call.credential_source]
                : undefined,
            },
            // One amount, as the calls list's Cost: what the org pays on the
            // call's route. Upstream cost and margin are never shown apart.
            { label: "Cost", value: formatMicros(call.billed_cost_micros) },
          ]}
        />
      </Section>

      {guardRows.length > 0 && (
        <Section title="Guardrail result">
          <KeyValueList rows={guardRows} />
        </Section>
      )}

      {reference && (
        <Section title="Support">
          <Box>
            <CopyReferenceButton value={reference} />
          </Box>
        </Section>
      )}

      <Divider />

      {!stored ? (
        <Typography typography="s2" color="text.secondary">
          Arguments and result are not stored for this call.
        </Typography>
      ) : detailLoading ? (
        <Skeleton variant="rounded" height={120} />
      ) : detailUnavailable ? (
        <Alert
          severity="warning"
          action={
            <Button
              variant="outlined"
              aria-label="Try loading call details again"
              disabled={detailFetching}
              onClick={retryDetail}
            >
              Try again
            </Button>
          }
        >
          {detailMissing
            ? "This tool-call record was not found. Its details may no longer be available."
            : "Call details are unavailable. This does not mean the arguments or result were not recorded."}
          {
            " Trying again only reads this call's details; it does not run the tool again."
          }
        </Alert>
      ) : (
        <>
          <Section title="Arguments">
            {refused ? (
              <WithheldArguments
                fingerprint={withheldFingerprint(detail?.arguments)}
              />
            ) : detail?.arguments !== undefined ? (
              <JsonBlock value={detail.arguments} label="Arguments" />
            ) : (
              <Typography typography="s2" color="text.secondary">
                No arguments were recorded.
              </Typography>
            )}
          </Section>
          <Section title="Result">
            <ToolCallResult
              key={call.id}
              tool={toolLabel(call)}
              args={refused ? undefined : detail?.arguments}
              result={detail?.result}
            />
          </Section>
        </>
      )}
    </Box>
  );
}

Content.propTypes = {
  refused: PropTypes.bool,
  virtualServers: PropTypes.bool,
  call: PropTypes.object.isRequired,
  detail: PropTypes.object,
  detailLoading: PropTypes.bool,
  detailUnavailable: PropTypes.bool,
  detailMissing: PropTypes.bool,
  detailFetching: PropTypes.bool,
  retryDetail: PropTypes.func,
  virtualServerName: PropTypes.string,
  keyName: PropTypes.string,
};

// One tool call: what was called, by whom, how it ended (its attempts,
// approval and limits), its timing and cost, and (content mode "full" only)
// its arguments and result.
export default function ToolCallDrawer(props) {
  const { explorer } = useMCPToolCallFeatures(props.gatewayId);
  return explorer ? <EnabledToolCallDrawer {...props} /> : null;
}

function EnabledToolCallDrawer({
  gatewayId,
  call,
  onClose,
  virtualServerName,
  keyName,
}) {
  const features = useMCPReleaseFeatures(gatewayId);
  // The list's rule: the recorded virtual server stays readable while the
  // status loads or fails, and after the switch is turned off.
  const virtualServers =
    (features.shown?.virtualServers ?? features.virtualServers) ||
    features.off?.virtualServers === true;
  const [traceId, setTraceId] = useState(null);
  const refused = isRefusedCall(call);
  const stored = call?.content_mode === "full" || refused;
  const {
    data: detail,
    isLoading,
    isError,
    error,
    isFetching,
    refetch,
  } = useMCPToolCall(stored ? call?.id : null, gatewayId);
  return (
    <>
      <GatewayDetailDrawer
        open={Boolean(call)}
        onClose={onClose}
        title={call?.tool || ""}
        subtitle="Tool call"
        actions={
          call?.agent_trace_id ? (
            <Button
              variant="outlined"
              onClick={() => setTraceId(call.agent_trace_id)}
            >
              Open trace
            </Button>
          ) : undefined
        }
      >
        {call && (
          <Content
            call={call}
            detail={detail}
            refused={refused}
            detailLoading={isLoading}
            detailUnavailable={isError || !detail}
            detailMissing={
              // src/utils/axios rejects with statusCode and no `response`.
              isError && (error?.statusCode ?? error?.response?.status) === 404
            }
            detailFetching={isFetching}
            retryDetail={() => refetch()}
            virtualServers={virtualServers}
            virtualServerName={virtualServerName}
            keyName={keyName}
          />
        )}
      </GatewayDetailDrawer>
      {traceId && (
        <Suspense
          fallback={
            <Box role="status" aria-label="Loading trace">
              <Skeleton variant="rectangular" height={120} />
            </Box>
          }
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
    </>
  );
}

ToolCallDrawer.propTypes = {
  gatewayId: PropTypes.string,
  call: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  virtualServerName: PropTypes.string,
  keyName: PropTypes.string,
};

EnabledToolCallDrawer.propTypes = ToolCallDrawer.propTypes;
