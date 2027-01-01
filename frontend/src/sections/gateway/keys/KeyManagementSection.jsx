import {
  GATEWAY_AUTHENTICATION_REMEDY,
  getGatewayAuthenticationErrorMessage,
} from "src/utils/errorUtils";
import React, {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { ROW_HEIGHT } from "src/theme/sizes";
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import {
  useGuardrailPolicies,
  policiesForKey,
} from "../guardrails/hooks/useGuardrailPolicies";
import {
  DORMANT_POLICY_LABEL,
  isDormantPolicy,
} from "../guardrails/policyStatus";
import { useNavigate, useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";

import { useResponsive } from "src/hooks/use-responsive";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";

import { useOrganization } from "src/contexts/OrganizationContext";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
} from "../components/frame";
import ConfirmDialog from "../components/ConfirmDialog";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { GATEWAY_VIEWER_KEY_REASON as VIEWER_KEY_REASON } from "../constants/gatewayAdmin";
import StackedRowCards from "../components/StackedRowCards";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useKeyCreateAccess } from "../hooks/useKeyCreateAccess";
import EventTime from "../components/EventTime";
import SegmentedFilter from "../components/SegmentedFilter";
import CreditBalanceChip from "../providers/ui/CreditBalanceChip";
import { fromControl } from "../providers/grid-events";
import FaIcon from "../providers/ui/FaIcon";
import CreateKeyDialog from "./CreateKeyDialog";
import EditKeyDialog from "./EditKeyDialog";
import KeyDetailDrawer from "./KeyDetailDrawer";
import OneTimeKeyReveal from "./OneTimeKeyReveal";
import RotateSecretDialog from "./RotateSecretDialog";
import { canRotateSecret, rotateSecretRefusal } from "./secretRotation";
import { useKeyRevocation } from "./useKeyRevocation";
import {
  canRotate,
  KEY_BUDGET_NOT_MOVED,
  KEY_CANNOT_BE_REPLACED,
  KEY_CHANGED_MEANWHILE,
  ROTATE_DIALOG_MESSAGE,
  ROTATE_REVOCATION_COPY,
} from "./rotate";
import {
  useApiKeys,
  useRevokeApiKey,
  useRotateApiKey,
  useSyncApiKeys,
} from "./hooks/useApiKeys";
import {
  KEY_STATUS,
  KEY_STATUS_FILTERS,
  KEY_TIME_CELL_STYLE,
  KEY_TIME_COLUMN_MIN_WIDTH,
  accessCount,
  accessLabel,
  effectiveKeyStatus,
  keyCountSummary,
  keyDisplayName,
  keyOwnerName,
  keyPrefixLabel,
  keyReferenceName,
  liveKeysFirst,
  matchesKeySearch,
  sentenceCase,
  UNNAMED_KEY_LABEL,
} from "./key-format";
import { GATEWAY_MONO } from "../utils/fonts";
import { PLACEHOLDER_REQUEST_NOTE } from "../utils/snippetBaseUrl";
import { requestBaseUrl } from "../utils/gatewayEndpoint";
import { typography } from "src/theme/typography";

// A grid cell's monospace text at the FA s2 token (cellStyle is plain CSS).
const MONO_CELL = {
  fontFamily: GATEWAY_MONO,
  fontSize: typography.s2.fontSize,
};

// The row action is a 32px square (button rule A3); the grid rows are 40px.
const ROW_ICON_BUTTON_SX = { width: 32, height: 32, borderRadius: "6px" };

// A name or owner longer than its column wraps onto a second line inside the
// two-line row (ROW_HEIGHT.twoLine); past two lines it ends in an ellipsis, and the whole value is on
// hover.
const TWO_LINE_SX = {
  display: "-webkit-box",
  WebkitBoxOrient: "vertical",
  WebkitLineClamp: 2,
  overflow: "hidden",
  whiteSpace: "normal",
  overflowWrap: "anywhere",
  textAlign: "left",
  lineHeight: 1.3,
};

function NameCell({ data, context }) {
  const named = Boolean(String(data.name ?? "").trim());
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        height: "100%",
        minWidth: 0,
      }}
    >
      <Button
        size="small"
        title={keyDisplayName(data)}
        aria-label={`View details for ${keyReferenceName(data)}`}
        onClick={(event) => {
          event.stopPropagation();
          context?.onOpen(data);
        }}
        sx={{
          justifyContent: "flex-start",
          minWidth: 0,
          "&.Mui-focusVisible": {
            outline: (theme) => `2px solid ${theme.palette.primary.main}`,
            outlineOffset: 2,
          },
        }}
      >
        {named ? (
          <Box component="span" sx={TWO_LINE_SX}>
            {data.name}
          </Box>
        ) : (
          <Box component="span" sx={{ color: "text.secondary" }}>
            {UNNAMED_KEY_LABEL}
          </Box>
        )}
      </Button>
    </Box>
  );
}
NameCell.propTypes = {
  data: PropTypes.object.isRequired,
  context: PropTypes.object,
};

function StatusCell({ data }) {
  const effectiveStatus = effectiveKeyStatus(data);
  const status = KEY_STATUS[effectiveStatus];
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      {status ? (
        <GatewayStatusChip tone={status.tone} label={status.label} />
      ) : effectiveStatus && effectiveStatus !== "unknown" ? (
        <GatewayStatusChip
          tone="neutral"
          label={sentenceCase(effectiveStatus)}
        />
      ) : null}
    </Box>
  );
}
StatusCell.propTypes = { data: PropTypes.object.isRequired };

// Models and Providers in the list: "All" or a count, whole at the grid's
// minimum widths; the names themselves on hover and in the key's details.
function accessCell(field, noun, everything) {
  function AccessCell({ data }) {
    const list = data?.[field];
    return (
      <Box
        component="span"
        title={accessLabel(list, everything)}
        sx={{ overflow: "hidden", textOverflow: "ellipsis" }}
      >
        {accessCount(list, noun)}
      </Box>
    );
  }
  AccessCell.propTypes = { data: PropTypes.object };
  return AccessCell;
}
// The owner's name whole: a usual name fits the column on one line, and a
// longer one wraps onto a second line (TWO_LINE_SX), whole on hover.
function OwnerCell({ data }) {
  const owner = keyOwnerName(data);
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Box component="span" title={owner || undefined} sx={TWO_LINE_SX}>
        {owner || "—"}
      </Box>
    </Box>
  );
}
OwnerCell.propTypes = { data: PropTypes.object };

const ModelsCell = accessCell("allowedModels", "model", "All models");
const ProvidersCell = accessCell(
  "allowedProviders",
  "provider",
  "All providers",
);

function GuardrailPoliciesCell({ value }) {
  const list = Array.isArray(value) ? value : [];
  if (list.length === 0) {
    return (
      <Typography typography="s2" color="text.secondary">
        —
      </Typography>
    );
  }
  return (
    <Stack
      direction="row"
      spacing={0.5}
      alignItems="center"
      sx={{ height: "100%" }}
    >
      {list.slice(0, 2).map((policy) => (
        <Chip
          key={policy.id}
          size="small"
          variant="outlined"
          data-testid={
            isDormantPolicy(policy)
              ? `key-policy-chip-dormant-${policy.id}`
              : undefined
          }
          label={
            isDormantPolicy(policy)
              ? `${policy.name} · not running`
              : policy.name
          }
          title={isDormantPolicy(policy) ? DORMANT_POLICY_LABEL : policy.name}
        />
      ))}
      {list.length > 2 && (
        <Chip size="small" variant="outlined" label={`+${list.length - 2}`} />
      )}
    </Stack>
  );
}
GuardrailPoliciesCell.propTypes = { value: PropTypes.array };

// A key nothing can change any more (revoked, expired): its menu opens its
// details, for anyone who can read the list, so the row is never a dead end.
function DetailsOnlyActions({ data, context }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <IconButton
        size="small"
        sx={ROW_ICON_BUTTON_SX}
        aria-label={`Actions for ${keyReferenceName(data)}`}
        aria-haspopup="menu"
        onClick={(event) => {
          event.stopPropagation();
          setAnchor(event.currentTarget);
        }}
      >
        <FaIcon name="more" />
      </IconButton>
      {/* Anchored to the ⋯ trigger itself, right edges aligned, so on a
          card the menu opens under the button that opened it instead of
          under the whole card, over the next one. */}
      <Menu
        anchorEl={anchor}
        slotProps={{ paper: { sx: { mt: 0.5 } } }}
        open={Boolean(anchor)}
        onClose={(event) => {
          event?.stopPropagation?.();
          setAnchor(null);
        }}
        onClick={(event) => event.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          onClick={(event) => {
            event.stopPropagation();
            setAnchor(null);
            context.onOpen(data);
          }}
        >
          View details
        </MenuItem>
      </Menu>
    </Box>
  );
}
DetailsOnlyActions.propTypes = {
  data: PropTypes.object.isRequired,
  context: PropTypes.object.isRequired,
};

// Edit remains administrative; Rotate additionally requires personal ownership.
function ActionsCell({ data, context }) {
  const [anchor, setAnchor] = useState(null);
  const rotateReasonId = useId();
  const effectiveStatus = effectiveKeyStatus(data);
  if (!["active", "pending", "failed"].includes(effectiveStatus)) {
    return <DetailsOnlyActions data={data} context={context} />;
  }
  const canRevoke = context.canRevoke(data);
  const canAct = context.canWrite || canRevoke;
  const rotatable = canRotateSecret(data, context.canRevoke, context.userId);
  const rotateRefusal = rotateSecretRefusal(data, context.userId);
  const run = (allowed, fn) => (event) => {
    event.stopPropagation();
    setAnchor(null);
    if (allowed) fn(data);
  };
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <GatewayAdminOnly allowed={Boolean(canAct)}>
        <IconButton
          size="small"
          sx={ROW_ICON_BUTTON_SX}
          aria-label={`Actions for ${keyReferenceName(data)}`}
          aria-haspopup="menu"
          disabled={!canAct}
          onClick={(event) => {
            event.stopPropagation();
            setAnchor(event.currentTarget);
          }}
        >
          <FaIcon name="more" />
        </IconButton>
      </GatewayAdminOnly>
      {/* Anchored to the ⋯ trigger itself, right edges aligned, so on a
          card the menu opens under the button that opened it instead of
          under the whole card, over the next one. */}
      <Menu
        anchorEl={anchor}
        slotProps={{ paper: { sx: { mt: 0.5 } } }}
        open={Boolean(anchor)}
        onClose={(event) => {
          event?.stopPropagation?.();
          setAnchor(null);
        }}
        onClick={(event) => event.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {effectiveStatus === "active" && (
          <MenuItem
            disabled={!context.canWrite}
            onClick={run(context.canWrite, context.onEdit)}
          >
            Edit
          </MenuItem>
        )}
        {canRotate(data, context.userId) && canRevoke && (
          <MenuItem
            disabled={!context.canWrite}
            onClick={run(context.canWrite, context.onRotate)}
          >
            Rotate
          </MenuItem>
        )}
        {effectiveStatus === "active" && canRevoke && (
          <MenuItem
            disabled={!rotatable}
            aria-describedby={rotateRefusal ? rotateReasonId : undefined}
            onClick={run(rotatable, context.onRotateSecret)}
          >
            Rotate secret
          </MenuItem>
        )}
        {/* A disabled item shows no tooltip, so its reason is a line below. */}
        {effectiveStatus === "active" && canRevoke && rotateRefusal && (
          <Typography
            id={rotateReasonId}
            component="li"
            role="none"
            typography="s3"
            color="text.secondary"
            sx={{ px: 2, py: 0.75, maxWidth: 260 }}
          >
            {rotateRefusal}
          </Typography>
        )}
        <MenuItem
          disabled={!canRevoke}
          onClick={run(canRevoke, context.onRevoke)}
        >
          Revoke
        </MenuItem>
      </Menu>
    </Box>
  );
}
ActionsCell.propTypes = {
  data: PropTypes.object.isRequired,
  context: PropTypes.object.isRequired,
};

// The API's error text (Django answers { result: "..." }) or axios's.
function readError(error) {
  const remedy = getGatewayAuthenticationErrorMessage(error);
  if (remedy) return remedy;
  if (typeof error?.result === "string") return error.result;
  return error?.message || "";
}

// A time cell: the ruled absolute time in <time>, the full timestamp on
// hover. The column still sorts by the stored time.
function timeCell(empty) {
  function TimeCell({ value }) {
    return <EventTime value={value} fallback={empty} />;
  }
  TimeCell.propTypes = { value: PropTypes.string };
  return TimeCell;
}
const CreatedCell = timeCell("—");
const LastUsedCell = timeCell("Never");
const ExpiresCell = timeCell("Never");

function rotationFeedback(result) {
  // A locally revoked key isn't necessarily rejected by the gateway, and a
  // warning takes precedence over an apparently positive confirmation.
  const confirmed =
    result.oldRevoked &&
    result.gatewayRevoked === true &&
    !result.revokeWarning;
  const state = confirmed
    ? "confirmed"
    : result.oldRevoked
      ? "local"
      : "pending";
  const rotationStatus = {
    severity: confirmed ? "success" : "warning",
    text: ROTATE_REVOCATION_COPY[state],
    // An acknowledgement is not evidence that every replica rejects the key.
    detail: confirmed
      ? "Some requests using the old key may still be accepted. Switch your apps to the new key."
      : undefined,
  };
  const notes = [];
  if (!result.expiryCopied) {
    notes.push({
      severity: "warning",
      text: "The old key's expiry could not be confirmed on the new key. Check the new key's expiry and edit it if needed.",
    });
  }
  // Keep the safe operator remedy from a partial failure. Other server
  // warning text stays behind the reply-derived status above.
  if (
    [result.expiryWarning, result.revokeWarning].includes(
      GATEWAY_AUTHENTICATION_REMEDY,
    )
  ) {
    notes.push({ severity: "warning", text: GATEWAY_AUTHENTICATION_REMEDY });
  }
  return { rotationStatus, notes };
}

// Providers & keys > Gateway keys: the keys apps use to call the gateway, on the
// gateway page frame. Personal creation belongs to every active org Member or
// above who can write to the current workspace. For a read-only role, Create
// key is disabled and the page says why, with a key list or without one.
// Configuration controls retain their admin gate; the server checks live
// membership and authenticated session provenance.
export default function KeyManagementSection() {
  const { canEdit: canWrite } = useGatewayAdmin();
  const { canRevoke, userId, organizationId } = useKeyRevocation();
  const { currentOrganizationId } = useOrganization();
  const createAccess = useKeyCreateAccess();
  const { canCreate } = createAccess;
  const {
    gatewayId,
    gateway,
    isLoading: gatewayLoading,
    hosted,
    deploymentModeConfirmed,
  } = useGatewayContext();
  // The address this browser calls the gateway at (utils/gatewayEndpoint.js).
  const requestEndpoint = requestBaseUrl(gateway?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();

  const [statusFilter, setStatusFilter] = useState("");
  const [search, setSearch] = useState("");
  const [openId, setOpenId] = useState(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState(null);
  const [rotateTarget, setRotateTarget] = useState(null);
  const [rotateSecretTarget, setRotateSecretTarget] = useState(null);
  const [revokeTarget, setRevokeTarget] = useState(null);
  const [revokeWarning, setRevokeWarning] = useState(null);
  const detailRef = useRef(null);
  const createButtonRef = useRef(null);
  const syncButtonRef = useRef(null);
  const completedRotation = useRef(null);
  const [reveal, setReveal] = useState(null);

  // The page shows its own error state for this read, so no app-wide toast.
  const keysQuery = useApiKeys(gatewayId, { meta: { errorHandled: true } });
  const { data: guardrailPolicies = [] } = useGuardrailPolicies();
  const syncMutation = useSyncApiKeys();
  const revokeMutation = useRevokeApiKey();
  const rotateMutation = useRotateApiKey();
  const isPhone = useResponsive("down", "sm");
  // Below 640px the rows are stacked cards (shell contract section 5).
  const theme = useTheme();
  const stacked = useMediaQuery(theme.breakpoints.down(640));

  // /dashboard/gateway/keys?create=1 opens Create key (the public model
  // pages link here); the parameter is dropped once the dialog closes.
  const createRequested = searchParams.get("create") === "1";
  // While the roles load, the link opens nothing. A form that is already open
  // stays open, so a new check of the roles does not clear it.
  const createShown = canCreate
    ? createOpen || createRequested
    : createAccess.isLoading && createOpen;
  const closeCreate = useCallback(() => {
    setCreateOpen(false);
    if (createRequested) {
      const next = new URLSearchParams(searchParams);
      next.delete("create");
      const query = next.toString();
      // No pathname: the URL stays on this page, only the query changes.
      navigate({ search: query ? `?${query}` : "" }, { replace: true });
    }
  }, [createRequested, navigate, searchParams]);

  // A form the link opened counts as open too.
  useEffect(() => {
    if (canCreate && createRequested) setCreateOpen(true);
  }, [canCreate, createRequested]);

  // Preserve the link while the organization level and the workspace role load;
  // unavailable membership never opens a dialog. A later org
  // switch/deactivation also closes a local open.
  useEffect(() => {
    if (!createAccess.isLoading && !canCreate) closeCreate();
  }, [canCreate, closeCreate, createAccess.isLoading]);
  const prevScopeRef = useRef({
    gatewayId,
    organizationId: currentOrganizationId,
  });
  useEffect(() => {
    const prev = prevScopeRef.current;
    if (
      prev.gatewayId === gatewayId &&
      prev.organizationId === currentOrganizationId
    ) {
      return;
    }
    prevScopeRef.current = { gatewayId, organizationId: currentOrganizationId };
    setCreateOpen(false);
    setReveal(null);
    setRotateSecretTarget(null);
    rotateMutation.reset?.();
    // rotateMutation.reset is stable; only clear when scope actually changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gatewayId, currentOrganizationId]);

  // A sign-in or sign-out in another tab invalidates the session that issued
  // the one-time secret; drop any revealed key immediately.
  useEffect(() => {
    const handleStorage = (event) => {
      if (event.key !== null && event.key !== "accessToken") return;
      setReveal(null);
      setCreateOpen(false);
      setRotateSecretTarget(null);
      rotateMutation.reset?.();
    };
    window.addEventListener("storage", handleStorage);
    return () => window.removeEventListener("storage", handleStorage);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const scopedReveal =
    reveal &&
    reveal.issuedScope?.gatewayId === gatewayId &&
    reveal.issuedScope?.organizationId === currentOrganizationId
      ? reveal
      : null;

  const keys = keysQuery.data;
  const rows = useMemo(() => {
    if (!keys) return undefined;
    return liveKeysFirst(
      keys.filter(
        (key) =>
          (!statusFilter || effectiveKeyStatus(key) === statusFilter) &&
          matchesKeySearch(key, search),
      ),
    );
  }, [keys, statusFilter, search]);

  const handleSync = () => {
    if (!gatewayId || !canWrite || syncMutation.isPending) return;
    syncMutation.mutate(gatewayId, {
      onSuccess: (result) => {
        enqueueSnackbar(`Synced ${result?.synced ?? 0} keys from the gateway`, {
          variant: "success",
        });
      },
      onError: (error) => {
        enqueueSnackbar(
          getGatewayAuthenticationErrorMessage(error) ||
            "Failed to sync keys from the gateway",
          {
            variant: "error",
          },
        );
      },
    });
  };

  const requestRevoke = useCallback(
    (key) => {
      if (canRevoke(key)) {
        setRevokeTarget({
          ...key,
          requestedBy: userId,
          requestedIn: organizationId,
        });
      }
    },
    [canRevoke, userId, organizationId],
  );

  const confirmRevoke = () => {
    const target = revokeTarget;
    // A dialog may outlive an identity, role, organization or key-data change.
    // Re-evaluate current server IDs and membership, not the opening-time grant.
    const currentKey = keys?.find((key) => key.id === target?.id);
    if (
      !target ||
      target.requestedBy !== userId ||
      target.requestedIn !== organizationId ||
      !canRevoke(currentKey) ||
      keysQuery.isError ||
      revokeMutation.isPending
    )
      return;
    revokeMutation.mutate(target.id, {
      onSuccess: (result) => {
        enqueueSnackbar(
          result?.warning || `Key "${keyReferenceName(target)}" revoked`,
          {
            variant: result?.warning ? "warning" : "success",
          },
        );
        setRevokeWarning(
          result?.warning
            ? { keyId: target.id, message: result.warning }
            : null,
        );
        setOpenId(result?.warning ? target.id : null);
        setRevokeTarget(null);
      },
      onError: (error) => {
        enqueueSnackbar(
          getGatewayAuthenticationErrorMessage(error) ||
            `Failed to revoke "${keyReferenceName(target)}"`,
          {
            variant: "error",
          },
        );
      },
    });
  };

  const requestRotate = useCallback(
    (key) => {
      if (canWrite && canRotate(key, userId) && canRevoke(key)) {
        setRotateTarget({
          ...key,
          requestedBy: userId,
          requestedIn: organizationId,
        });
      }
    },
    [canWrite, canRevoke, userId, organizationId],
  );

  const confirmRotate = () => {
    const target = rotateTarget;
    const currentKey = keys?.find((key) => key.id === target?.id);
    if (
      !canWrite ||
      !target ||
      target.requestedBy !== userId ||
      target.requestedIn !== organizationId ||
      !canRotate(currentKey, userId) ||
      !canRevoke(currentKey) ||
      keysQuery.isError ||
      rotateMutation.isPending
    )
      return;
    // The source may have been refreshed since the confirmation opened.
    // Use the same grants for the examples as for the replacement command.
    const requestedModels =
      currentKey.allowedModels ?? currentKey.allowed_models;
    const requestedProviders =
      currentKey.allowedProviders ?? currentKey.allowed_providers;
    rotateMutation.mutate(currentKey, {
      onSuccess: (result) => {
        setRotateTarget(null);
        setOpenId(null);
        setReveal({
          name: result.created?.name || keyReferenceName(target),
          secret: result.secret,
          id: result.created?.id,
          gatewayKeyId:
            result.created?.gatewayKeyId ?? result.created?.gateway_key_id,
          allowedModels:
            result.created?.allowedModels ??
            result.created?.allowed_models ??
            requestedModels,
          allowedProviders:
            result.created?.allowedProviders ??
            result.created?.allowed_providers ??
            requestedProviders,
          requestedModels,
          requestedProviders,
          issuedScope: { gatewayId, organizationId: currentOrganizationId },
          ...rotationFeedback(result),
        });
      },
      onError: (err) => {
        if (
          err?.code === KEY_CANNOT_BE_REPLACED ||
          err?.code === KEY_CHANGED_MEANWHILE ||
          err?.code === KEY_BUDGET_NOT_MOVED
        ) {
          // Nothing changed. The dialog is still open: it says why, and stays.
          setRotateTarget((open) => open && { ...open, refused: err });
          return;
        }
        enqueueSnackbar(
          getGatewayAuthenticationErrorMessage(err) ||
            `Rotation could not be confirmed: ${err?.message || "the new key could not be retrieved"}. Check the key list before you try again.`,
          { variant: "error" },
        );
      },
    });
  };

  const clearReveal = () => {
    setReveal(null);
    rotateMutation.reset();
  };

  const finishReveal = () => {
    // Retain only the non-secret outcome for the exit transition.
    if (!reveal) return;
    completedRotation.current = reveal.rotationStatus ?? null;
    clearReveal();
  };

  const afterRevealExit = () => {
    const outcome = completedRotation.current;
    completedRotation.current = null;
    if (!outcome) return;

    // The refetched list may no longer contain the row that opened Rotate.
    const target = [createButtonRef.current, syncButtonRef.current].find(
      (button) => button && !button.disabled,
    );
    target?.focus();
    enqueueSnackbar(`New key created. ${outcome.text}`, {
      variant: outcome.severity,
    });
  };

  // Rotate secret takes the permission of Revoke, but not on another person's
  // key (TH-14033).
  const requestRotateSecret = useCallback(
    (key) => {
      if (canRotateSecret(key, canRevoke, userId)) setRotateSecretTarget(key);
    },
    [canRevoke, userId],
  );

  // The server refused a new key for this one: a new secret is what is left.
  const onlySecret =
    rotateTarget?.refused?.code === KEY_CANNOT_BE_REPLACED &&
    canRotateSecret(rotateTarget, canRevoke, userId);

  const gridContext = useMemo(
    () => ({
      canWrite,
      canRevoke,
      userId,
      onOpen: (key) => setOpenId(key.id),
      onEdit: (key) => setEditTarget(key),
      onRotate: requestRotate,
      onRotateSecret: requestRotateSecret,
      onRevoke: requestRevoke,
    }),
    [
      canWrite,
      canRevoke,
      userId,
      requestRotate,
      requestRotateSecret,
      requestRevoke,
    ],
  );

  const columnDefs = useMemo(
    () => [
      {
        colId: "name",
        headerName: "Name",
        field: "name",
        cellRenderer: NameCell,
        // Room goes to the Key column first; a longer name wraps onto a
        // second line and has its title.
        // Pinned columns do not flex, so the width is set outright.
        width: 118,
        minWidth: 100,
        // Below 1440 the columns scroll sideways; the name stays in view.
        pinned: isPhone ? undefined : "left",
      },
      {
        // The whole two-ended prefix, "sk-agentcc-4f2a…9c1d", at its
        // narrowest: the tail is what tells two keys apart.
        colId: "key",
        headerName: "Key",
        valueGetter: ({ data }) => keyPrefixLabel(data?.keyPrefix),
        // 146 px of mono prefix and the cell padding.
        minWidth: 178,
        cellStyle: MONO_CELL,
      },
      {
        colId: "status",
        headerName: "Status",
        field: "status",
        cellRenderer: StatusCell,
        minWidth: 108,
        maxWidth: 140,
      },
      {
        colId: "owner",
        headerName: "Owner",
        valueGetter: ({ data }) => keyOwnerName(data),
        valueFormatter: ({ value }) => value || "—",
        cellRenderer: OwnerCell,
        // "Alex Rivera" (65 px in the cell font) and the cell padding; a
        // longer name wraps (OwnerCell). The 4 px came from nowhere else:
        // every column still fits 1440 at its minimum.
        minWidth: 100,
        tooltipValueGetter: ({ value }) => value || undefined,
      },
      {
        colId: "models",
        headerName: "Models",
        // Sorts by the list; shows "All" or "2 models" ("2 models" and the
        // header both fit 84 px).
        valueGetter: ({ data }) =>
          accessLabel(data?.allowedModels, "All models"),
        cellRenderer: ModelsCell,
        minWidth: 84,
      },
      {
        colId: "providers",
        headerName: "Providers",
        valueGetter: ({ data }) =>
          accessLabel(data?.allowedProviders, "All providers"),
        cellRenderer: ProvidersCell,
        minWidth: 96,
      },
      {
        colId: "guardrailPolicies",
        headerName: "Guardrail policies",
        valueGetter: ({ data }) => policiesForKey(guardrailPolicies, data?.id),
        cellRenderer: GuardrailPoliciesCell,
        sortable: false,
        minWidth: 140,
      },
      {
        colId: "created",
        headerName: "Created",
        field: "created_at",
        cellRenderer: CreatedCell,
        minWidth: KEY_TIME_COLUMN_MIN_WIDTH,
        cellStyle: KEY_TIME_CELL_STYLE,
      },
      {
        colId: "lastUsed",
        headerName: "Last used",
        field: "last_used_at",
        cellRenderer: LastUsedCell,
        minWidth: KEY_TIME_COLUMN_MIN_WIDTH,
        cellStyle: KEY_TIME_CELL_STYLE,
      },
      {
        colId: "expires",
        headerName: "Expires",
        field: "expires_at",
        cellRenderer: ExpiresCell,
        minWidth: KEY_TIME_COLUMN_MIN_WIDTH,
        cellStyle: KEY_TIME_CELL_STYLE,
      },
      {
        colId: "actions",
        headerName: "",
        cellRenderer: ActionsCell,
        sortable: false,
        resizable: false,
        // The 32px ⋯ with 8px each side, so Models and Providers get room.
        width: 48,
        minWidth: 48,
        maxWidth: 48,
        flex: 0,
        cellStyle: { paddingLeft: 8, paddingRight: 8 },
        // At phone width a pinned column eats the little room there is.
        pinned: isPhone ? undefined : "right",
      },
    ],
    [isPhone, guardrailPolicies],
  );

  const loading = gatewayLoading || keysQuery.isLoading;
  const failed = keysQuery.isError;
  const noKeys =
    !loading && !failed && Array.isArray(keys) && keys.length === 0;

  let body;
  if (failed) {
    body = (
      <GatewayEmptyState
        variant="error"
        icon="keys"
        title="Gateway keys could not be loaded"
        description={`The key list did not load${
          readError(keysQuery.error) ? `: ${readError(keysQuery.error)}` : ""
        }. Try again in a moment.`}
        actionLabel="Try again"
        onAction={() => keysQuery.refetch()}
      />
    );
  } else if (noKeys) {
    body = (
      <GatewayEmptyState
        icon="keys"
        title="No gateway keys yet"
        description={
          canCreate
            ? "Create a key for each app or service that calls the gateway, so its requests, spend and limits are tracked on their own."
            : "No gateway keys have been created for this organization yet."
        }
        // The header's Create key is hidden while the list is empty, so this
        // is the one Create key action.
        actionLabel={canCreate ? "Create key" : undefined}
        onAction={canCreate ? () => setCreateOpen(true) : undefined}
      />
    );
  } else {
    body = (
      <>
        <GatewayFilterBar
          search={search}
          onSearchChange={setSearch}
          searchPlaceholder="Search name, owner or key prefix"
          actions={
            keys?.length ? (
              <Typography role="status" typography="s2" color="text.secondary">
                {keyCountSummary(keys, rows?.length ?? 0)}
              </Typography>
            ) : null
          }
        >
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 0.5,
              minWidth: 0,
              maxWidth: "100%",
            }}
          >
            <Typography
              id="key-status-filter-label"
              component="span"
              typography="s2"
              color="text.secondary"
            >
              Status
            </Typography>
            <SegmentedFilter
              options={KEY_STATUS_FILTERS}
              value={statusFilter}
              onChange={setStatusFilter}
              aria-label="Status"
            />
          </Box>
        </GatewayFilterBar>
        {stacked && loading ? (
          <StackedCardsSkeleton />
        ) : stacked && rows?.length > 0 ? (
          <StackedRowCards
            aria-label="Gateway keys"
            rows={rows}
            getId={(key) => key.id}
            onOpen={(key) => setOpenId(key.id)}
            renderTitle={(key) => keyDisplayName(key)}
            renderMeta={(key) => [
              <Box
                key="prefix"
                component="span"
                sx={{ fontFamily: GATEWAY_MONO }}
              >
                {keyPrefixLabel(key.keyPrefix)}
              </Box>,
              `Owner: ${keyOwnerName(key) || "—"}`,
              <span key="last-used">
                Last used{" "}
                <EventTime value={key.last_used_at} fallback="never" />
              </span>,
            ]}
            renderStatus={(key) => <StatusCell data={key} />}
            renderAction={(key) => (
              <ActionsCell data={key} context={gridContext} />
            )}
          />
        ) : (
          <GatewayGrid
            rowData={rows}
            loading={loading}
            columnDefs={columnDefs}
            context={gridContext}
            stateKey="gateway-api-keys"
            getRowId={(p) => p.data.id}
            // Names wrap to two lines, and the row menu is a 32px control.
            rowHeight={ROW_HEIGHT.twoLine}
            onRowClicked={(event) => {
              // A click on the row menu is not a click on the row.
              if (fromControl(event)) return;
              setOpenId(event.data.id);
            }}
            rowStyle={{ cursor: "pointer" }}
            tooltipShowDelay={400}
            emptyState={{
              variant: "no-results",
              onAction: () => {
                setSearch("");
                setStatusFilter("");
              },
            }}
          />
        )}
      </>
    );
  }

  const createKeyButton = (
    <Button
      ref={createButtonRef}
      variant="contained"
      color="primary"
      startIcon={<FaIcon name="add" />}
      onClick={() => canCreate && setCreateOpen(true)}
      disabled={!canCreate}
    >
      Create key
    </Button>
  );

  return (
    <GatewayPageFrame
      title="Gateway keys"
      description="Keys your apps use to call the gateway. A key's secret is shown once, when it is created."
      testId="gateway-keys-page"
      actions={
        <>
          <CreditBalanceChip />
          <GatewayAdminOnly allowed={canWrite}>
            <Button
              ref={syncButtonRef}
              variant="outlined"
              startIcon={<FaIcon name="reload" />}
              onClick={handleSync}
              disabled={!canWrite || !gatewayId || syncMutation.isPending}
            >
              {syncMutation.isPending ? "Syncing..." : "Sync from gateway"}
            </Button>
          </GatewayAdminOnly>
          {/* A Viewer's reason shows once, as the line under the header. */}
          {!noKeys && createKeyButton}
        </>
      }
    >
      {createAccess.denied && (
        <Typography
          component="p"
          typography="s2"
          color="text.secondary"
          data-testid="gateway-keys-viewer-reason"
          sx={{ mb: 1.5 }}
        >
          {VIEWER_KEY_REASON}
        </Typography>
      )}
      {body}

      <KeyDetailDrawer
        paperRef={detailRef}
        keyId={openId}
        open={Boolean(openId)}
        onClose={() => {
          setOpenId(null);
          setRevokeWarning(null);
        }}
        gatewayId={gatewayId}
        requestBaseUrl={requestEndpoint.url}
        revokeWarning={
          revokeWarning?.keyId === openId ? revokeWarning.message : null
        }
        onEdit={(key) => setEditTarget(key)}
        onRotate={requestRotate}
        onRotateSecret={requestRotateSecret}
        onRevoke={requestRevoke}
      />

      {rotateSecretTarget && (
        <RotateSecretDialog
          open
          keyData={rotateSecretTarget}
          onClose={(rotated) => {
            const target = rotateSecretTarget;
            setRotateSecretTarget(null);
            // Show the key's page, where the switch to the new secret is followed.
            if (rotated && target) setOpenId(target.id);
          }}
        />
      )}

      <CreateKeyDialog
        open={createShown}
        onClose={closeCreate}
        onCreated={(created) =>
          setReveal({
            ...created,
            notes: [],
            issuedScope: { gatewayId, organizationId: currentOrganizationId },
          })
        }
        gatewayId={gatewayId}
        organizationId={currentOrganizationId}
      />

      <EditKeyDialog
        open={Boolean(editTarget)}
        onClose={() => setEditTarget(null)}
        keyData={editTarget}
        gatewayId={gatewayId}
      />

      <ConfirmDialog
        open={Boolean(rotateTarget)}
        onClose={() => setRotateTarget(null)}
        title={
          rotateTarget
            ? `Rotate ${keyReferenceName(rotateTarget)}?`
            : "Rotate key"
        }
        message={rotateTarget?.refused ? undefined : ROTATE_DIALOG_MESSAGE}
        confirmLabel={onlySecret ? "Rotate secret" : "Rotate key"}
        isLoading={rotateMutation.isPending}
        onConfirm={
          onlySecret
            ? () => {
                setRotateTarget(null);
                requestRotateSecret(rotateTarget);
              }
            : confirmRotate
        }
        showClose
      >
        {rotateTarget?.refused && (
          <Alert severity="warning">{rotateTarget.refused.message}</Alert>
        )}
      </ConfirmDialog>

      <ConfirmDialog
        open={Boolean(revokeTarget)}
        onClose={() => setRevokeTarget(null)}
        title={
          revokeTarget
            ? `Revoke ${keyReferenceName(revokeTarget)}?`
            : "Revoke key"
        }
        message="Apps using this key stop working and this cannot be undone; if the gateway is unreachable, the key is updated on its next sync."
        confirmLabel="Revoke key"
        confirmColor="error"
        isLoading={revokeMutation.isPending}
        onConfirm={confirmRevoke}
        showClose
        onExited={() => {
          // Revocation removes the trigger button. MUI cannot restore focus to
          // that detached node; give keyboard control back to the retained drawer.
          if (openId && revokeWarning?.keyId === openId)
            detailRef.current?.focus();
        }}
      />

      <OneTimeKeyReveal
        reveal={scopedReveal}
        // The confirmed public address, or the marked placeholder: never a
        // loopback, in-cluster or unconfirmed address as the base URL.
        baseUrl={requestEndpoint.url}
        requestBaseUrl={requestEndpoint.url}
        requestBaseUrlNote={
          requestEndpoint.kind === "configured" ? "" : PLACEHOLDER_REQUEST_NOTE
        }
        gatewayId={gatewayId}
        onDone={finishReveal}
        onNavigate={clearReveal}
        onExited={afterRevealExit}
      />
    </GatewayPageFrame>
  );
}
