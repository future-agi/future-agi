import React, {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import { buildMcpCallLogsHref } from "../calls/mcpAnalyticsData";
import { virtualServerNames } from "../calls/toolCalls";
import { FAB_GUTTER_VAR } from "src/sections/common/ux/useFabGutter";
import { GatewayStatusChip } from "../../components/frame";
import EventTime from "../../components/EventTime";
import GatewayEmptyState from "../../components/GatewayEmptyState";
import { GatewayIcon } from "../../shell/gateway-icons";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import {
  isPendingSaveTimeout,
  usePendingSave,
} from "../../hooks/usePendingSave";
import { useApiKeys } from "../../keys/hooks/useApiKeys";
import CopyReferenceButton from "../components/CopyReferenceButton";
import { ASSISTANT_BOTTOM_CLEARANCE } from "../components/layoutClearance";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useMCPStatus } from "../hooks/useMCPConfig";
import { toolCallFeatures } from "../hooks/useMCPToolCallFeatures";
import ActionPreview, { ExactApprovalArguments } from "./ActionPreview.jsx";
import { ApprovalStoreLink } from "./ApprovalStoreNotice";
import { NO_STORE_UNAVAILABLE } from "./approvalStore";
import { hasPrivateArgument } from "./actionPreview";
import {
  approvalRoutesReady,
  useApprovalDecision,
  useApprovals,
} from "./useApprovals";
import useLinkedApproval from "./useLinkedApproval";

const date = (value) => <EventTime value={value} fallback="Not decided" />;
const EXPIRED_HEADING = "Expired requests";
const EXPIRED_NOTICE = "This request expired.";
const EXPIRED_DECISION = `${EXPIRED_NOTICE} Ask the agent to call the tool again for a new request.`;
const ACTOR_ID = /^(?:\d+|[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12})$/i;

// Why approvals are unavailable, by status, word for word as the server sends
// it (agentcc/views/mcp_approvals.py keeps the same words; change both
// together): the gateway serves no approval route (404), or it serves them
// with no working Redis connection (503). Each says what any reader can use,
// then what the person who runs the deployment does. Shown only on an exact
// match, so no other server text reaches the tab.
const UNAVAILABLE = {
  404: "Approvals aren't available here: MCP is off on this deployment's gateway, or the gateway is older than approvals. If you run this deployment, turn MCP on in the gateway's configuration file (mcp.enabled: true, with its state keys), update the gateway if it is older, and restart it. Approval state could not be refreshed. Decisions are disabled until Refresh succeeds.",
  503: "Approvals need Redis, and this deployment's gateway has no working Redis connection. If you run this deployment, give the gateway process its Redis connection (AGENTCC_REDIS_ADDRESS, and AGENTCC_REDIS_PASSWORD if your Redis needs one), then restart the gateway. Approval state could not be refreshed. Decisions are disabled until Refresh succeeds.",
};
const unavailableText = (error) => {
  // The gateway was started without any Redis, so a working connection is not
  // what it lacks.
  if (error?.statusCode === 503 && error?.message === NO_STORE_UNAVAILABLE)
    return NO_STORE_UNAVAILABLE;
  const copy = UNAVAILABLE[error?.statusCode];
  return typeof copy === "string" && error?.message === copy ? copy : null;
};

function endUserIdOf(row) {
  return typeof row?.end_user === "string" ? row.end_user.trim() : "";
}

// Ruling A6: an end-user value is the customer's own id, so it is never shown
// as visible content. The card says the call is bound to one end user, and the
// id itself is behind Copy reference.
function endUserLabel(row) {
  return endUserIdOf(row) ? "Bound to one end user (in Copy reference)" : "";
}

// Only server-provided identifiers and the fingerprint, never raw arguments.
const bindingText = (row) => {
  const endUser = endUserIdOf(row);
  return `Argument fingerprint: ${row?.args_hash || "Unavailable"}. Requesting principal kind: ${row?.principal?.kind || "Unavailable"}. Key ID: ${row?.principal?.key_id || "Not provided"}. User ID: ${row?.principal?.user_id || "Not provided"}. Client ID: ${row?.principal?.client_id || "Not provided"}.${endUser ? ` End user ID: ${endUser}.` : ""}`;
};
const sentenceCase = (text) =>
  text ? text.charAt(0).toUpperCase() + text.slice(1) : "";
// An approval from a server that sends no summary carries only the call's
// binding: the tool, run, virtual server, argument fingerprint and requesting
// principal. The card says so; the hashes and IDs stay behind Copy reference.
const NO_ARGUMENTS =
  "The gateway keeps a fingerprint of this call's arguments, not the arguments themselves.";
// The server leaves out the arguments of other people's calls for anyone but
// an Owner or Admin (agentcc/views/mcp_approvals.py).
const NOT_YOURS =
  "Only an organization Owner or Admin sees the arguments of other people's calls.";
// Why the call's arguments are not listed (agentcc/services/
// mcp_approval_summary.py): plain strings, rendered as text only.
const NOT_RECORDED =
  "This call's arguments were not recorded. Turn on full content capture to see them here.";
// A new request whose call's row has not reached the console yet: the
// gateway sends it with its log batch, so the list asks again shortly.
const AWAITING_RECORD =
  "The gateway is still sending this call's record. Its arguments appear here in a few seconds.";
const NOT_MATCHED =
  "The recorded arguments of this call don't match its fingerprint (they may have been redacted), so they are not shown.";
const REASONS = {
  not_matched: NOT_MATCHED,
  awaiting_record: AWAITING_RECORD,
};
// Over the server's size limit (LEAF_LIMIT, TOTAL_LIMIT): no lines, and no
// approving here. The full arguments are in Tool calls when the tool-call
// explorer is on (the capability that enables the Tool calls tab).
const TOO_LARGE = "The arguments exceed the review size limit.";
const TOO_LARGE_PENDING =
  "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.";
const tooLarge = (row) => row?.call?.recorded && row.call.over_limit === true;
// Recorded and matched lines whose fingerprint is not the request's own (or
// that the server says cannot be approved) are not what the approval binds.
const UNCONFIRMED =
  "These arguments can't be confirmed as the ones this request would send, so they are not shown.";
// Why a pending request offers Deny only.
const NO_APPROVE =
  "This request can't be approved here because its arguments are not shown.";
const FINGERPRINT = /^[a-f0-9]{64}$/i;
// Approve is offered only while the arguments the approval binds are shown in
// full: the stored call is recorded and matched, every line is text, nothing
// is over the size limit, its fingerprint is the request's own, and the
// server has not said it cannot be approved (a hidden or redacted leaf).
// Anything else offers Deny only; an approve sends this call's fingerprint.
const argumentsShown = (row) => {
  const call = row?.call;
  return (
    Boolean(call) &&
    call.recorded === true &&
    call.reason === "recorded" &&
    call.over_limit !== true &&
    call.approvable !== false &&
    FINGERPRINT.test(call.args_hash || "") &&
    call.args_hash === row.args_hash &&
    Array.isArray(call.fields) &&
    call.fields.every(
      (field) =>
        typeof field?.name === "string" && typeof field?.value === "string",
    ) &&
    // Do not offer approval for a subset if a private field cannot be shown.
    !hasPrivateArgument(call.fields)
  );
};
const STATUS_TONES = {
  pending: "warning",
  approved: "healthy",
  denied: "error",
  used: "pending",
  expired: "neutral",
};
// Prefer the display names supplied with the request. When a deployment
// doesn't send them, only use a key name that matches the bound gateway key.
function requesterLabel(row, keyNames) {
  const who = row?.requested_by || {};
  const {
    kind,
    key_id: keyId,
    user_id: userId,
    client_id: clientId,
  } = row?.principal || {};
  const parts = [];
  if (who.key_name)
    parts.push(
      who.key_owner
        ? `API key "${who.key_name}" (owner: ${who.key_owner})`
        : `API key "${who.key_name}"`,
    );
  if (who.client_name) parts.push(`MCP client "${who.client_name}"`);
  if (who.user_name && who.user_name !== who.key_owner)
    parts.push(`user ${who.user_name}`);

  let fallback = "";
  if (kind === "oauth") fallback = "an MCP client";
  else if (kind === "user") fallback = "a user";
  else if (keyId || kind === "key") {
    const name = keyNames.get(keyId);
    fallback = name ? `${name} (API key)` : "an API key";
  } else if (kind === "runtime") {
    fallback = userId ? "a user via the agent runtime" : "the agent runtime";
  } else if (clientId) fallback = "an MCP client";
  else if (userId) fallback = "a user";

  if (parts.length || who.agent_name) {
    if (!parts.length && fallback) parts.push(fallback);
    if (who.agent_name) parts.push(`agent ${who.agent_name}`);
    return `Requested by: ${parts.join(" · ")}`;
  }
  return fallback ? `Requested by ${fallback}` : "Requester not identified";
}

function VirtualServerLabel({ id, config }) {
  if (!id) return "Virtual server not identified";
  // The same lookup as Tool calls: a stored id first, then the server's name,
  // and its title when it has one, else its name.
  const name = virtualServerNames(config?.mcp)[id];
  const match = name !== undefined;
  if (match) return `Virtual server: ${name}`;
  return (
    <Tooltip describeChild title="This server was removed or you can't see it.">
      <Box
        component="span"
        tabIndex={0}
        sx={{
          alignItems: "center",
          cursor: "help",
          display: { xs: "inline-flex", sm: "inline" },
          minHeight: { xs: 44, sm: "auto" },
          textDecoration: "underline dotted",
        }}
      >
        {config && !match
          ? "Virtual server: Deleted virtual server"
          : "Unknown server"}
      </Box>
    </Tooltip>
  );
}
VirtualServerLabel.propTypes = {
  id: PropTypes.string,
  config: PropTypes.object,
};

// Why no lines are listed: plain text, and for a request still waiting, that
// it offers Deny only.
function NotShown({ text, pending }) {
  return (
    <Typography typography="s2" color="text.secondary">
      {text}
      {pending && ` ${NO_APPROVE}`}
    </Typography>
  );
}
NotShown.propTypes = { text: PropTypes.string, pending: PropTypes.bool };

function CallSummary({
  row,
  toolCalls = false,
  pending = false,
  willSend = false,
}) {
  const { canEdit } = useGatewayAdmin();
  const call = row?.call;
  // A summary (requested_by) without its call was withheld from this member. An
  // Owner or Admin may still approve it, so the text doesn't say otherwise.
  if (!call && !canEdit && row?.requested_by)
    return <NotShown text={NOT_YOURS} />;
  if (!call) return <NotShown text={NO_ARGUMENTS} pending={pending} />;
  if (!call.recorded)
    return (
      <NotShown text={REASONS[call.reason] || NOT_RECORDED} pending={pending} />
    );
  if (call.over_limit !== true && !argumentsShown(row))
    return <NotShown text={UNCONFIRMED} pending={pending} />;
  const link = toolCalls && call.call_id != null && (
    <Link
      component={RouterLink}
      color="text.link"
      underline="hover"
      to={buildMcpCallLogsHref({ callId: call.call_id })}
    >
      See the full arguments in Tool calls
    </Link>
  );
  if (call.over_limit === true)
    return (
      <Typography
        data-testid="approval-call-summary"
        typography="s2"
        color="text.secondary"
        sx={{ my: 1 }}
      >
        {pending ? TOO_LARGE_PENDING : TOO_LARGE}
        {link && <> {link}</>}
      </Typography>
    );
  return (
    <Box
      data-testid="approval-call-summary"
      sx={{
        my: 1,
        pt: 1.5,
        borderTop: 1,
        borderColor: "divider",
        overflowWrap: "anywhere",
      }}
    >
      <ActionPreview
        approvalId={row.approval_id}
        tool={row.tool}
        fields={call.fields}
      />
      <ExactApprovalArguments
        tool={row.tool}
        fields={call.fields}
        pending={pending}
        willSend={willSend}
      />
      {link && (
        <Typography typography="s2" sx={{ mt: 0.5 }}>
          {link}
        </Typography>
      )}
    </Box>
  );
}
CallSummary.propTypes = {
  row: PropTypes.object,
  toolCalls: PropTypes.bool,
  pending: PropTypes.bool,
  willSend: PropTypes.bool,
};

// The call the agent made with this approval, from its stored row. Its link
// to Tool calls shows only when the tool-call explorer is on (the capability
// that enables the Tool calls tab), as the card's full-arguments link does.
function UsedCall({ used, toolCalls = false }) {
  if (!used) return null;
  const href = buildMcpCallLogsHref({ callId: used.call_id });
  let detail = "Its result was not recorded.";
  if (used.recorded)
    detail = [
      used.message_id && `Message ID: ${used.message_id}`,
      used.summary && `Result: ${used.summary}`,
    ]
      .filter(Boolean)
      .join(" · ");
  return (
    <Typography typography="s2">
      The agent made this call afterwards (
      {used.outcome === "success"
        ? "succeeded"
        : "the tool answered with an error"}
      ). {detail && `${detail} `}
      {toolCalls && used.call_id != null && (
        <Link
          color="text.link"
          underline="hover"
          component={RouterLink}
          to={href}
        >
          Open in Tool calls
        </Link>
      )}
    </Typography>
  );
}
UsedCall.propTypes = { used: PropTypes.object, toolCalls: PropTypes.bool };

const reviewable = (row) =>
  /^[a-f0-9]{64}$/i.test(row?.args_hash || "") &&
  Boolean(row?.principal?.kind) &&
  Boolean(
    row?.principal?.key_id ||
      row?.principal?.user_id ||
      row?.principal?.client_id,
  );
// A request nobody can decide any more: the server says so, or its expiry has
// passed while it was still waiting. A decided request keeps its decision.
const isExpired = (row) =>
  row?.status !== "approved" &&
  row?.status !== "denied" &&
  (row?.status === "expired" || !(Date.parse(row?.expires_at) > Date.now()));
const requestBinding = (row) =>
  JSON.stringify([
    row?.approval_id,
    row?.org_id,
    row?.tool,
    row?.virtual_server_id,
    row?.agent_run_id,
    row?.expires_at,
    row?.args_hash,
    row?.principal?.kind,
    row?.principal?.key_id,
    row?.principal?.user_id,
    row?.principal?.client_id,
    endUserIdOf(row),
  ]);
const bindingKey = (row) =>
  JSON.stringify([
    requestBinding(row),
    row?.call?.args_hash,
    tooLarge(row),
    argumentsShown(row),
    row?.call?.fields,
  ]);

function staleConfirmationNotice(row, readFailed, timedOut) {
  if (readFailed)
    return "Confirmation closed because the request could not be checked.";
  if (!row) return "This request is no longer available.";
  if (row.status === "approved" || row.status === "used")
    return "This request was already approved.";
  if (row.status === "denied") return "This request was already denied.";
  if (isExpired(row)) return timedOut ? EXPIRED_DECISION : EXPIRED_NOTICE;
  return "This request changed. Review it again before deciding.";
}

function decisionBlockReason(row, selection, readFailed) {
  if (readFailed) return "Approval state could not be refreshed.";
  if (["approved", "denied", "used"].includes(row?.status)) {
    const decision = row.status === "used" ? "approved" : row.status;
    return (
      <>
        This request was {decision}
        {row.decided_by_name && ` by ${row.decided_by_name}`}
        {row.decided_at && <> at {date(row.decided_at)}</>}.
      </>
    );
  }
  // Expiry is automatic. Any decider still on the record made an earlier
  // approval or denial, not the expiry.
  if (row && isExpired(row))
    return (
      <>
        This request expired
        {row.expires_at && <> at {date(row.expires_at)}</>}.
      </>
    );
  if (
    !selection ||
    row?.status !== "pending" ||
    !reviewable(row) ||
    bindingKey(row) !== selection.binding ||
    (selection.decision === "approve" &&
      (!argumentsShown(row) || !argumentsShown(selection.row)))
  )
    return selection?.decision === "approve"
      ? "This request changed and can't be approved here any more."
      : "This request changed. Review it again before deciding.";
  return "";
}

export default function ApprovalsTab({ gatewayId }) {
  const status = useMCPStatus(gatewayId);
  const config = useGatewayConfig(gatewayId);
  const enabled = !status.isError && status.data?.features?.approvals === true;
  const { explorer: toolCallExplorer } = toolCallFeatures(
    gatewayId ? status : undefined,
  );
  const query = useApprovals(gatewayId, enabled);
  const { hasLinkedApproval, linkedApprovalId, linkedApprovalRef } =
    useLinkedApproval();
  const routesReady = approvalRoutesReady();
  const rows = query.data || [];
  const linkedUnavailable =
    hasLinkedApproval &&
    (!linkedApprovalId ||
      (Array.isArray(query.data) &&
        !rows.some((row) => row.approval_id === linkedApprovalId)));
  // On a linked visit, a bad link or failed list request must not reveal
  // unrelated rows, cached approval details or an old confirmation dialog.
  const showApprovals =
    !hasLinkedApproval || (!linkedUnavailable && !query.isError);
  const keyLookupEnabled = Boolean(
    gatewayId &&
      enabled &&
      routesReady &&
      !query.isError &&
      showApprovals &&
      rows.some((row) => row.principal?.key_id && !row.requested_by?.key_name),
  );
  const { data: keys, isError: keyLookupFailed } = useApiKeys(gatewayId, {
    enabled: keyLookupEnabled,
    placeholderData: undefined,
    meta: { errorHandled: true },
  });
  const keyNames = useMemo(() => {
    const names = new Map();
    if (!keyLookupEnabled || keyLookupFailed) return names;
    for (const key of keys ?? []) {
      const name = typeof key?.name === "string" ? key.name.trim() : "";
      if (
        key?.gatewayKeyId &&
        name &&
        name !== key.gatewayKeyId &&
        name !== key.id
      ) {
        names.set(key.gatewayKeyId, name);
      }
    }
    return names;
  }, [keyLookupEnabled, keyLookupFailed, keys]);
  const { mutateAsync } = useApprovalDecision(gatewayId);
  const { pending: saving, timedOut, run, reset } = usePendingSave();
  const { canEdit } = useGatewayAdmin();
  const canConfirm =
    enabled && routesReady && Boolean(canEdit) && showApprovals;
  const [selection, setSelection] = useState(null);
  const [blockedReason, setBlockedReason] = useState("");
  const [decisionError, setError] = useState(null);
  // A retry refusal must not mask a later acknowledgment from the first POST.
  const error =
    decisionError?.gatewayId === gatewayId &&
    !query.acknowledged?.has(decisionError?.approvalId)
      ? decisionError
      : null;
  const [staleNotice, setStaleNotice] = useState("");
  const noticeRef = useRef(null);
  const decisionErrorRef = useRef(null);
  const decisionErrorId = useId();
  const expiredHeadingId = useId();
  const focusAfterDecision = useRef(null);
  const messageId = useId();
  const selectedRow =
    selection &&
    rows.find((item) => item.approval_id === selection.row.approval_id);
  const approvalProblem =
    selection && decisionBlockReason(selectedRow, selection, query.isError);
  const closeConfirmation = useCallback(() => {
    reset();
    setBlockedReason("");
    setSelection(null);
  }, [reset]);
  const dismissStale = useCallback(
    (reason) => {
      setStaleNotice(reason);
      closeConfirmation();
    },
    [closeConfirmation],
  );
  const acknowledged = query.acknowledged?.has(selection?.row.approval_id);
  const keepBlockedReview = Boolean(
    selection?.row.call &&
      selectedRow &&
      !query.isError &&
      !timedOut &&
      (requestBinding(selectedRow) === requestBinding(selection.row) ||
        selectedRow.status === "expired"),
  );
  const staleReason = approvalProblem
    ? staleConfirmationNotice(selectedRow, query.isError, timedOut)
    : "";
  const selectedCard = selection?.card;
  const selectionCanConfirm =
    canConfirm && Boolean(selection) && selection.gatewayId === gatewayId;
  useEffect(() => {
    if (selection && !selectionCanConfirm) {
      // Restoring a capability, permission, or link must not reopen a review.
      closeConfirmation();
    } else if (acknowledged) {
      // The original POST can be acknowledged while its retry is pending.
      focusAfterDecision.current = selectedCard;
      closeConfirmation();
    } else if (approvalProblem && !saving) {
      if (keepBlockedReview) {
        // Keep changes to the reviewed evidence and concurrent decision
        // details visible, but never re-enable the old confirmation.
        if (!blockedReason) setBlockedReason(approvalProblem);
      } else {
        dismissStale(staleReason);
      }
    }
  }, [
    acknowledged,
    approvalProblem,
    blockedReason,
    closeConfirmation,
    dismissStale,
    keepBlockedReview,
    saving,
    selectedCard,
    selection,
    selectionCanConfirm,
    staleReason,
  ]);
  if (!enabled)
    return (
      <Alert severity="warning">
        Approval capability could not be confirmed. Refresh the gateway status
        before reviewing a request.
      </Alert>
    );
  if (!routesReady)
    return (
      <Alert severity="warning">
        Approval routes are not installed on this console. No decision can be
        submitted.
      </Alert>
    );
  const approving = selection?.decision === "approve";
  const toolUnderReview = selectionCanConfirm ? selection.row.tool : null;
  const selectionEndUser = selectionCanConfirm
    ? endUserLabel(selection.row)
    : "";
  const approvalBlocked =
    selectionCanConfirm && !saving && (approvalProblem || blockedReason);
  const dismiss = () => {
    if (!saving) closeConfirmation();
  };
  const decide = () => {
    if (!selection || !selectionCanConfirm || error || saving || blockedReason)
      return;
    const row = selectedRow;
    const currentProblem = decisionBlockReason(row, selection, query.isError);
    if (currentProblem) {
      if (keepBlockedReview) setBlockedReason(currentProblem);
      else dismissStale(staleConfirmationNotice(row, query.isError, timedOut));
      return;
    }
    const submitted = {
      approvalId: row.approval_id,
      decision: selection.decision,
      ...(selection.decision === "approve" && { argsHash: row.call.args_hash }),
    };
    run(submitted, () => mutateAsync(submitted), {
      onSuccess: (result) => {
        if (result?.status === "approved" || result?.status === "denied") {
          enqueueSnackbar(
            result.status === "approved"
              ? "Request approved"
              : "Request denied",
            { variant: "success" },
          );
        }
        focusAfterDecision.current = selection.card;
        closeConfirmation();
      },
      onError: (failure) => {
        if (isPendingSaveTimeout(failure)) return;
        setError({
          gatewayId,
          approvalId: submitted.approvalId,
          conflict: failure?.statusCode === 409,
          expiredAtReply: failure?.statusCode === 409 && isExpired(row),
          refusal:
            failure?.statusCode === 409 && typeof failure.message === "string"
              ? failure.message.trim()
              : "",
        });
        focusAfterDecision.current = selection.card;
        closeConfirmation();
      },
    });
  };
  const focusAfterConfirmation = () => {
    const errorElement = decisionErrorRef.current;
    const target =
      noticeRef.current ||
      errorElement?.closest("article") ||
      errorElement ||
      focusAfterDecision.current;
    focusAfterDecision.current = null;
    target?.focus();
  };
  const unavailable = unavailableText(query.error);
  const conflictRow = error?.conflict
    ? rows.find((row) => row.approval_id === error.approvalId)
    : undefined;
  const conflictStatus = conflictRow?.status;
  const competingDecision =
    conflictStatus === "approved" ||
    conflictStatus === "denied" ||
    conflictStatus === "used" ||
    (conflictStatus === "expired" &&
      Date.parse(conflictRow.decided_at) < Date.parse(conflictRow.expires_at));
  const expiryConflict =
    conflictStatus === "expired" ||
    ((!conflictRow || conflictStatus === "pending") && error?.expiredAtReply);
  let errorMessage =
    "The decision could not be confirmed, so refresh before you try again.";
  if (competingDecision)
    errorMessage =
      "Someone already decided this request. Refresh to see the latest.";
  else if (expiryConflict) errorMessage = EXPIRED_DECISION;
  else if (error?.refusal) errorMessage = error.refusal;
  // Requests that can still be decided come first; expired ones follow in
  // their own group, greyed and without decision buttons.
  const active = rows.filter((row) => !isExpired(row));
  const expiredRows = rows.filter(isExpired);
  const refreshApprovals = async () => {
    const result = await query.refetch();
    if (result?.isSuccess) {
      setError(null);
      setStaleNotice("");
    }
  };
  const tryAgain = (
    <Button
      variant="outlined"
      size="small"
      color="inherit"
      onClick={refreshApprovals}
      disabled={query.isFetching}
    >
      Try again
    </Button>
  );
  const renderCard = (row) => {
    const hasConflict = row === conflictRow;
    const linked = Boolean(
      linkedApprovalId && row.approval_id === linkedApprovalId,
    );
    const expired = isExpired(row);
    const currentStatus = expired ? "expired" : row.status;
    const pending = currentStatus === "pending";
    const overCap = pending && tooLarge(row);
    const statusLabel = sentenceCase(currentStatus);
    // Reusable approvals stay approved after a retry. A missing used_call
    // only means no matching log was found, not that nothing was dispatched.
    const chipLabel =
      currentStatus === "approved"
        ? "Approved · runs only when the agent calls again"
        : statusLabel;
    const decisionLabel = pending ? "Decided" : statusLabel;
    const actor =
      typeof row.decided_by === "string" ? row.decided_by.trim() : "";
    const legacyDecider =
      !row.call && actor && !ACTOR_ID.test(actor) ? actor : "";
    const decider = row.decided_by_name || (pending ? "Former member" : "");
    const endUser = endUserLabel(row);
    const disabled =
      !canEdit ||
      query.isError ||
      saving ||
      Boolean(error) ||
      !reviewable(row) ||
      !(Date.parse(row.expires_at) > Date.now()) ||
      !pending;
    const select = (decision) => (event) => {
      setStaleNotice("");
      setSelection({
        row,
        binding: bindingKey(row),
        decision,
        gatewayId,
        card: event.currentTarget.closest("article"),
      });
    };
    return (
      <Box
        component="article"
        aria-label={`Approval for ${row.tool}`}
        key={row.approval_id}
        aria-describedby={hasConflict ? decisionErrorId : undefined}
        ref={linked ? linkedApprovalRef : null}
        tabIndex={-1}
        data-linked-approval={linked ? "true" : undefined}
        data-expired={expired ? "true" : undefined}
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
          p: 2,
          overflowWrap: "anywhere",
          // Greyed, so a closed request never reads as one to act on.
          ...(expired && {
            bgcolor: "background.neutral",
            borderStyle: "dashed",
          }),
          ...(linked && {
            outline: "2px solid",
            outlineColor: "text.link",
            scrollMarginTop: 8,
          }),
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 2,
          },
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 1,
          }}
        >
          <Typography
            typography="s1"
            color={expired ? "text.secondary" : "text.primary"}
            sx={{ minWidth: 0 }}
          >
            {row.tool}
          </Typography>
          <GatewayStatusChip
            tone={STATUS_TONES[currentStatus] || "neutral"}
            label={overCap ? "Can't approve here" : chipLabel}
          />
        </Box>
        <Typography typography="s2" color="text.secondary">
          <VirtualServerLabel
            id={row.virtual_server_id}
            config={config?.data}
          />
        </Typography>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 0.5,
          }}
        >
          <Typography typography="s2" color="text.secondary">
            {requesterLabel(row, keyNames)}
          </Typography>
          <CopyReferenceButton
            value={`${bindingText(row)} Run: ${row.agent_run_id || "No run id"}. Virtual server: ${row.virtual_server_id || "None"}. Approval: ${row.approval_id}.`}
          />
        </Box>
        {endUser && (
          <Typography typography="s2" color="text.secondary">
            {endUser}
          </Typography>
        )}
        {/* Another person's request comes without its fingerprint to a person
            who cannot decide it, so only an Owner or Admin is told. */}
        {canEdit && !reviewable(row) && (
          <Alert severity="warning">
            Request identity is incomplete. Refresh before deciding.
          </Alert>
        )}
        <Typography typography="s2" color="text.secondary">
          Requested: {date(row.requested_at)} · Expires: {date(row.expires_at)}
        </Typography>
        {row.decided_at && !expired && (
          <Typography typography="s2">
            {!row.call && !row.decided_by_name
              ? legacyDecider
                ? `Decided by ${legacyDecider} at`
                : "Decision recorded at"
              : `${currentStatus === "used" ? "Approved" : decisionLabel}${decider ? ` by ${decider}` : ""} at`}{" "}
            {date(row.decided_at)}
          </Typography>
        )}
        {row.note && <Typography typography="s2">{row.note}</Typography>}
        {hasConflict && (
          <Alert
            id={decisionErrorId}
            ref={decisionErrorRef}
            severity="error"
            aria-live="polite"
            sx={{ mt: 1.5 }}
          >
            {errorMessage}
          </Alert>
        )}
        <CallSummary
          row={row}
          toolCalls={toolCallExplorer}
          pending={pending}
          willSend={pending}
        />
        {!expired && (
          <UsedCall used={row.used_call} toolCalls={toolCallExplorer} />
        )}
        {pending && (
          <Stack direction="row" spacing={1} sx={{ mt: 1.5 }}>
            {argumentsShown(row) && (
              <Button
                variant="outlined"
                disabled={disabled}
                onClick={select("approve")}
              >
                Approve
              </Button>
            )}
            <Button
              variant="outlined"
              disabled={disabled}
              onClick={select("deny")}
            >
              Deny
            </Button>
          </Stack>
        )}
      </Box>
    );
  };
  return (
    <Stack
      spacing={2}
      sx={{
        pb: ASSISTANT_BOTTOM_CLEARANCE,
        // Leave the launcher a side lane while approval cards scroll past it.
        pr: `var(${FAB_GUTTER_VAR}, 0px)`,
      }}
    >
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 2,
        }}
      >
        <Typography
          component="h2"
          typography="s1"
          fontWeight="fontWeightMedium"
        >
          Tool approvals
        </Typography>
        <Button
          variant="outlined"
          onClick={refreshApprovals}
          disabled={query.isFetching}
        >
          Refresh
        </Button>
      </Box>
      {showApprovals && (
        <>
          <Typography typography="s2" color="text.secondary">
            Decisions apply only to the original tool, arguments, requester, and
            run; the agent must call the tool again after approval.
          </Typography>
          {staleNotice && (
            <Alert ref={noticeRef} role="status" severity="info" tabIndex={-1}>
              {staleNotice}
            </Alert>
          )}
          {error && !conflictRow && (
            <Alert
              ref={decisionErrorRef}
              severity="error"
              aria-live="polite"
              tabIndex={-1}
            >
              {errorMessage}
            </Alert>
          )}
        </>
      )}
      {query.isError &&
        (unavailable ? (
          <Alert severity="error" action={tryAgain}>
            {unavailable}
            {unavailable === NO_STORE_UNAVAILABLE && (
              <>
                {" "}
                <ApprovalStoreLink />
              </>
            )}
          </Alert>
        ) : (
          <Alert severity="error" action={tryAgain}>
            Approval state could not be refreshed. Decisions are disabled until
            Refresh succeeds.
          </Alert>
        ))}
      {!query.isError && linkedUnavailable && (
        <Typography typography="s2" role="status">
          This approval is not available.
        </Typography>
      )}
      {showApprovals && query.isLoading && (
        <Stack role="status" aria-label="Loading approvals" spacing={2}>
          <Skeleton variant="rounded" height={140} />
          <Skeleton variant="rounded" height={140} />
        </Stack>
      )}
      {showApprovals &&
        !query.isLoading &&
        !query.isError &&
        query.data?.length === 0 && (
          <GatewayEmptyState
            title="No approval requests"
            description={
              <>
                Requests appear here when an agent calls a tool that needs
                approval. To choose which tools need approval, open{" "}
                <Link
                  component={RouterLink}
                  color="text.link"
                  underline="hover"
                  to={`${paths.dashboard.gateway.mcp}?tab=virtual`}
                >
                  Virtual servers
                </Link>{" "}
                and look for Require approval in the server settings.
              </>
            }
          />
        )}
      {showApprovals && active.map(renderCard)}
      {showApprovals && expiredRows.length > 0 && (
        <Stack
          component="section"
          aria-labelledby={expiredHeadingId}
          spacing={2}
        >
          <Typography
            id={expiredHeadingId}
            component="h3"
            typography="s1"
            fontWeight="fontWeightMedium"
          >
            {EXPIRED_HEADING}
          </Typography>
          {expiredRows.map(renderCard)}
        </Stack>
      )}
      <ClosableDialog
        open={Boolean(selection) && selectionCanConfirm}
        onClose={saving ? undefined : dismiss}
        disableEscapeKeyDown={saving}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
        aria-describedby={messageId}
        TransitionProps={{ onExited: focusAfterConfirmation }}
      >
        <DialogTitle>
          {approving ? "Approve tool call?" : "Deny tool call?"}
        </DialogTitle>
        {saving && (
          <IconButton
            aria-label="Close"
            size="small"
            onClick={dismiss}
            disabled
            sx={{ position: "absolute", top: 12, right: 12, zIndex: 1 }}
          >
            <GatewayIcon name="close" size={16} />
          </IconButton>
        )}
        <DialogContent sx={{ overflowWrap: "anywhere" }}>
          <DialogContentText id={messageId} aria-live="polite">
            {approvalBlocked ||
              (approving
                ? `Approving lets the agent call ${toolUnderReview || "this tool"} again once the gateway rechecks status and expiry; it does not run the tool.`
                : `Denying rejects this request for ${toolUnderReview || "this tool"}.`)}
            {timedOut && (
              <Box component="span" role="status" sx={{ display: "block" }}>
                The gateway did not reply. You can try again or close this
                confirmation.
              </Box>
            )}
          </DialogContentText>
          {selectionCanConfirm && selection && (
            <Box data-testid="approval-dialog-summary" sx={{ mt: 2 }}>
              <Typography typography="s1">{selection.row.tool}</Typography>
              <Typography typography="s2" color="text.secondary">
                <VirtualServerLabel
                  id={selection.row.virtual_server_id}
                  config={config?.data}
                />
              </Typography>
              <CallSummary
                row={selection.row}
                pending={!approvalBlocked}
                willSend={approving && !approvalBlocked}
                toolCalls={toolCallExplorer}
              />
              <Typography typography="s2" color="text.secondary">
                {requesterLabel(selection.row, keyNames)}
              </Typography>
              {selectionEndUser && (
                <Typography typography="s2" color="text.secondary">
                  {selectionEndUser}
                </Typography>
              )}
              <Typography typography="s2" color="text.secondary">
                Requested: {date(selection.row.requested_at)}
              </Typography>
            </Box>
          )}
        </DialogContent>
        <DialogActions>
          <Button variant="outlined" onClick={dismiss} disabled={saving}>
            Cancel
          </Button>
          <Button
            color={approving ? "primary" : "error"}
            variant="contained"
            onClick={decide}
            disabled={saving || Boolean(approvalBlocked) || Boolean(error)}
            aria-busy={saving || undefined}
            startIcon={
              saving ? (
                <CircularProgress size={14} color="inherit" thickness={5} />
              ) : undefined
            }
          >
            {saving
              ? "Saving…"
              : timedOut
                ? "Try again"
                : approving
                  ? "Approve tool call"
                  : "Deny request"}
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
}
ApprovalsTab.propTypes = { gatewayId: PropTypes.string };
