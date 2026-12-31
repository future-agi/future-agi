import React, {
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { isCancelledError, useQueryClient } from "@tanstack/react-query";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Tab from "@mui/material/Tab";
import Tooltip from "@mui/material/Tooltip";

import { SegmentedTabs } from "src/components/tabs/tabs";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";

import { useHostUpdateAccess } from "src/api/hostUpdates/host-update-status";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import { RouterLink } from "src/routes/components";
import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";
import { isReauthNeeded } from "src/sections/omega/shared/omegaStates";
import { useOmegaReauth } from "src/sections/omega/shared/reauth/reauthContext";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import {
  capsCanOffer,
  createRecoveryQuerySource,
  readLegacyRecoveryTicket,
  recoveryCapFor,
  sandboxKeys,
  settingsOfferFor,
  useSandboxList,
  useSandboxSettings,
  useScope,
} from "./api/queries";
import { useSandboxesApi } from "./api/SandboxesApiContext";
import CreateRefusalBanner from "./components/CreateRefusalBanner";
import {
  RecoveryCheckResult,
  useRecoveryFocusReturn,
} from "./components/OffActions";
import SandboxErrorState from "./components/SandboxErrorState";
import SandboxIcon from "./components/SandboxIcon";
import SandboxInstrumentStrip from "./components/SandboxInstrumentStrip";
import SandboxPageFrame from "./components/SandboxPageFrame";
import SandboxSdkModal from "./components/SandboxSdkModal";
import ImageRegistryView from "./images/ImageRegistryView";
import { isSandboxRouteEnabled } from "./lib/routeCapabilities";
import SandboxesUnavailable, {
  useListRecoveryViewer,
} from "./components/SandboxesUnavailable";
import SessionGate, { LoadingRows } from "./components/SessionGate";
import StatePanel from "./components/StatePanel";
import CreateSandboxDrawer, {
  createCapsStatus,
} from "./create/CreateSandboxDrawer";
import {
  CUSTOM_SIZE,
  LIMIT_FIELDS,
  canUseCustomLimits,
  extraImages,
  sizeRank,
  validateForm,
} from "./lib/createForm";
import {
  SANDBOX_SETTINGS_PATH,
  sandboxPath,
  sandboxSettingsHref as settingsHref,
} from "./lib/links";
import {
  capReason,
  createRefusalText,
  isSandboxesOff,
  SANDBOXES_UNAVAILABLE,
} from "./lib/offerCopy";
import { guardRecovery } from "./lib/recoveryGuard";
import { createRecoveryRead } from "./lib/recoveryRead";
import { runningLimitOf } from "./lib/runningLimit";
import { useMayEditSandboxSettings } from "./lib/settingsRole";
import { absentInstallAnswer } from "./lib/useListRecovery";
import { usePlanPath } from "./lib/usePlanPath";
import ListRecoveryOff, { GuardedRecoveryPanel } from "./list/ListRecoveryOff";
import {
  STATE_FILTERS,
  availableLabelFilters,
  filterSandboxes,
} from "./list/listView";
import RunningLine from "./list/RunningLine";
import SandboxesTable, { useCardLayout } from "./list/SandboxesTable";
import SandboxesToolbar from "./list/SandboxesToolbar";

const DESCRIPTION = "Isolated cloud compute for agents & code execution";
const SETTINGS_PATH = SANDBOX_SETTINGS_PATH;
const CREATE_UNCONFIRMED =
  "Can't create sandboxes: availability could not be confirmed.";
const ENTRY_REASON_ID = "sandboxes-new-reason";
const CAP_REASON_ID = "sandboxes-at-cap";
const REFUSAL_REASON_ID = "sandboxes-create-refusal";

// Check an ordinary selectable source and size using the existing form rules.
// Settings offer membership and environments fetched after opening are not
// entry evidence. A valid alternative is enough even if a default is stale.
function admitsOrdinaryForm(caps) {
  const offered = (item) => item.available === true && item.refusedBy == null;
  const templates = (caps.templates ?? [])
    .filter(offered)
    .filter((item) => !item.minSize || sizeRank(item.minSize) >= 0);
  const sizes = (caps.sizes ?? [])
    .filter(
      (item) =>
        offered(item) &&
        LIMIT_FIELDS.every(
          ({ key }) => Number.isFinite(item[key]) && item[key] > 0,
        ),
    )
    .map((item) => item.id);
  if (canUseCustomLimits(caps)) sizes.push(CUSTOM_SIZE);
  const images = extraImages(caps);
  const sources = [
    ...templates.map(({ id }) => ({ source: "catalog", template: id })),
    ...(images.length ? [{ source: "image", image: images[0] }] : []),
  ];
  // If custom limits are permitted, test the upper bound for template fit.
  const custom = Object.fromEntries(
    LIMIT_FIELDS.map(({ key }) => [key, String(caps.limits.max[key])]),
  );
  return sources.some((source) =>
    sizes.some(
      (size) =>
        Object.keys(
          validateForm({ name: "", size, ...source, ...custom }, caps),
        ).length === 0,
    ),
  );
}

function NewButton({
  onClick,
  disabled,
  reason,
  describedBy,
  secondary,
  recoveryEntry,
}) {
  const button = (
    <Button
      variant={secondary ? "outlined" : "contained"}
      color={secondary ? "inherit" : "primary"}
      size="small"
      onClick={onClick}
      disabled={disabled}
      startIcon={<SandboxIcon name="plus" size={16} />}
      data-testid="new-sandbox"
      aria-describedby={describedBy}
      sx={
        recoveryEntry
          ? { minHeight: { xs: 44, sm: undefined }, flexShrink: 0 }
          : undefined
      }
    >
      New sandbox
    </Button>
  );
  if (!disabled || describedBy === REFUSAL_REASON_ID) return button;
  if (describedBy === CAP_REASON_ID) {
    // Keep the legacy tooltip alongside the visible cap notice.
    return (
      <Tooltip title={reason} arrow>
        <span>{button}</span>
      </Tooltip>
    );
  }
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: recoveryEntry ? { xs: "row", sm: "column" } : "column",
        alignItems: "center",
        gap: recoveryEntry ? { xs: 1, sm: 0.5 } : 0.5,
      }}
    >
      {button}
      <Typography
        id={describedBy}
        component="p"
        typography="s2"
        color="text.secondary"
        sx={{
          maxWidth: { xs: recoveryEntry ? 220 : 160, sm: 220 },
          textAlign: recoveryEntry ? { xs: "left", sm: "center" } : "center",
          textWrap: "balance",
        }}
      >
        {reason}
      </Typography>
    </Box>
  );
}

NewButton.propTypes = {
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  secondary: PropTypes.bool,
  recoveryEntry: PropTypes.bool,
  reason: PropTypes.string,
  /** The id of the visible notice that says why the button is off. */
  describedBy: PropTypes.string,
};

// A server's own limit is nobody's to change from here.
const LIMIT_WHO = {
  workspace: " A workspace admin can review the limit in Settings.",
  plan: " An owner or admin can change the plan.",
  server: "",
};

function AtCapNotice({ limit, reason, canEdit, mayOnlyLook, onSettings }) {
  const planPath = usePlanPath();
  const canChange = {
    workspace: canEdit,
    plan: planPath !== null,
    server: false,
  }[limit.by];
  return (
    <Alert
      severity="info"
      id={CAP_REASON_ID}
      sx={{ mb: 2 }}
      data-testid="sandboxes-at-cap"
      action={
        !canChange ? null : limit.by === "plan" ? (
          <Button
            size="small"
            color="inherit"
            component={RouterLink}
            href={planPath}
            data-testid="sandboxes-at-cap-plans"
          >
            See plans
          </Button>
        ) : (
          <Button
            size="small"
            color="inherit"
            onClick={onSettings}
            data-testid="sandboxes-at-cap-settings"
          >
            Change the limit
          </Button>
        )
      }
    >
      {reason}
      {canChange || canEdit || mayOnlyLook ? "" : LIMIT_WHO[limit.by]}
    </Alert>
  );
}

AtCapNotice.propTypes = {
  limit: PropTypes.shape({
    max: PropTypes.number.isRequired,
    by: PropTypes.string.isRequired,
  }).isRequired,
  reason: PropTypes.string.isRequired,
  canEdit: PropTypes.bool,
  mayOnlyLook: PropTypes.bool,
  onSettings: PropTypes.func.isRequired,
};

/**
 * The list with its toolbar: search, state chips, Sort by for the cards and
 * counts above the rows, and a clear way back when nothing matches. The sort
 * lives here, so it outlives the no-match panel and a switch between table
 * and cards.
 */
function FilteredList({ sandboxes, running, runningRuns }) {
  const [query, setQuery] = useState("");
  const [states, setStates] = useState([]);
  const [labels, setLabels] = useState([]);
  // No sort until one is chosen: rows keep the API's order.
  const [sort, setSort] = useState(null);
  const frame = useRef(null);
  const cards = useCardLayout(frame);
  const shown = filterSandboxes(sandboxes, { query, states, labels });
  const labelOptions = availableLabelFilters(sandboxes);
  const counts = Object.fromEntries(
    STATE_FILTERS.map((state) => [
      state,
      sandboxes.filter((sandbox) => sandbox.state === state).length,
    ]),
  );
  const clear = () => {
    setQuery("");
    setStates([]);
    setLabels([]);
  };
  const everything =
    sandboxes.length === 1
      ? "the one sandbox"
      : `all ${sandboxes.length} sandboxes`;
  return (
    <Box ref={frame} sx={{ display: "flex", flexDirection: "column" }}>
      <SandboxesToolbar
        query={query}
        onQuery={setQuery}
        states={states}
        onStates={setStates}
        labels={labels}
        labelOptions={labelOptions}
        onLabels={setLabels}
        counts={counts}
        shown={shown.length}
        total={sandboxes.length}
        running={running}
        runningRuns={runningRuns}
        sort={sort}
        onSort={setSort}
        sortMenu={cards}
      />
      {shown.length > 0 ? (
        <SandboxesTable
          sandboxes={shown}
          sort={sort}
          onSort={setSort}
          cards={cards}
        />
      ) : (
        <StatePanel
          compact
          testId="sandboxes-no-match"
          title="No sandboxes match these filters"
          description={`Clear the search and state filters to see ${everything} again.`}
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={clear}
            >
              Clear filters
            </Button>
          }
        />
      )}
    </Box>
  );
}

FilteredList.propTypes = {
  sandboxes: PropTypes.arrayOf(PropTypes.object).isRequired,
  /** Running sandboxes of the workspace's own, as the header counts them. */
  running: PropTypes.number.isRequired,
  /** Running agent runs, which the header names apart. */
  runningRuns: PropTypes.number.isRequired,
};

const requiresSettings = (refusal) =>
  refusal?.field === "size" || refusal?.field === "template";

function WorkspaceList() {
  const workspaceId = useScope();
  return <ListOwner key={workspaceId} workspaceId={workspaceId} />;
}

function ListOwner({ workspaceId }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const canEditByRole = useMayEditSandboxSettings();
  const roleCanEdit = useRef(canEditByRole);
  roleCanEdit.current = canEditByRole;
  const owner = useMemo(
    () =>
      createRecoveryRead({
        source: createRecoveryQuerySource({ queryClient, api }),
        now: () => Date.now(),
        isMember: () => {
          // The Settings leg can settle before React is notified by Query. Apply
          // the live route gate to the current list bit, not to the held answer.
          const result = queryClient.getQueryState(
            sandboxKeys.list(workspaceId),
          );
          const listRefusal = result?.data?.caps?.createRefusal;
          const isDeploymentOff =
            result?.data?.facts?.marker === "deployment-off" ||
            (listRefusal?.code === "sandboxes_unavailable" &&
              (!listRefusal.field || listRefusal.field === "deployment"));
          return (
            !roleCanEdit.current ||
            (!isDeploymentOff &&
              result?.status === "success" &&
              result.data?.caps?.settings?.canEdit === false)
          );
        },
      }),
    [api, queryClient, workspaceId],
  );
  const snapshot = useSyncExternalStore(owner.subscribe, owner.getSnapshot);
  useLayoutEffect(() => {
    owner.enter({ workspaceId, kind: "list", recordId: null });
    return owner.dispose;
  }, [owner, workspaceId]);

  // Register the generation before mounting the query observer. Reads from a
  // previous visit may still be draining or cached under this same key.
  if (!snapshot.scope) {
    return (
      <SandboxPageFrame
        testId="omega-tab-sandboxes"
        title="Sandboxes"
        description={DESCRIPTION}
      >
        <LoadingRows rows={6} label="Loading sandboxes" />
      </SandboxPageFrame>
    );
  }
  return <ListAccess owner={owner} snapshot={snapshot} />;
}

ListOwner.propTypes = { workspaceId: PropTypes.string.isRequired };

const ownerProps = {
  owner: PropTypes.object.isRequired,
  snapshot: PropTypes.object.isRequired,
};

function ListAccess(props) {
  const { authenticated } = useSafeAuthContext();
  const { isReady } = useOrganization();
  const [updatesAllowed, setUpdatesAllowed] = useState(false);
  const canProbeUpdates = authenticated && isReady;
  return (
    <>
      <ListBody {...props} updatesAllowed={canProbeUpdates && updatesAllowed} />
      {canProbeUpdates && <UpdatesAccessProbe onAccess={setUpdatesAllowed} />}
    </>
  );
}

// Don't start the Updates access hook until auth and organization are ready.
// It must not own ListBody: losing readiness must not discard a drawer draft.
function UpdatesAccessProbe({ onAccess }) {
  const { allowed } = useHostUpdateAccess();
  useLayoutEffect(() => {
    onAccess(allowed === true);
  }, [allowed, onAccess]);
  useLayoutEffect(() => () => onAccess(false), [onAccess]);
  return null;
}

ListAccess.propTypes = ownerProps;
UpdatesAccessProbe.propTypes = { onAccess: PropTypes.func.isRequired };

function ListBody({ owner, snapshot, updatesAllowed = false }) {
  const navigate = useNavigate();
  const list = useSandboxList({ recovery: true });
  const { answer, check, checking, generation, scope } = snapshot;
  // Keep raw data for the legacy healthy list, cap, banner and drawer. Cache
  // hydration is not an answer for this visit and must not enable creation.
  const data = list.isFetchedAfterMount ? list.data : undefined;
  const caps = data?.caps;
  const refusal = caps?.createRefusal;
  const { marker, formUsable } = createCapsStatus(caps);
  const field = refusal?.field;
  const catalog =
    field === "size"
      ? caps?.sizes
      : field === "template"
        ? caps?.templates
        : null;
  const { needed } = useOmegaReauth();
  const [creating, setCreating] = useState(false);
  const [launchImage, setLaunchImage] = useState(null);
  const [sdkOpen, setSdkOpen] = useState(false);
  const pythonSdkReleased = useOmegaPart(OMEGA_PART.SDK_PYTHON);
  const cliReleased = pythonSdkReleased;
  const [activeSurface, setActiveSurface] = useState("fleet");
  const [openedSetupFor, setOpenedSetupFor] = useState(null);
  const [dismissedCheck, setDismissedCheck] = useState(null);
  const visibleCheck = check === dismissedCheck ? null : check;
  const frameFocus = useRef(null);
  const pageFrame = useRef(null);
  const offHadFocus = useRef(false);
  const heldOffFallback = useRef(false);
  const confirmedOff = answer?.wire.marker === "deployment-off";
  const rawOff =
    data?.facts?.marker === "deployment-off" ||
    (refusal?.code === "sandboxes_unavailable" &&
      (!field || field === "deployment"));
  // On deployment-off, EE's unavailableSandboxCaps sets settings.canEdit=false
  // unconditionally (even for Owners) because no settings can be saved while
  // the backend is off. Let the viewer's own workspace/org role decide admin
  // vs member guidance so Owners are never told to ask their workspace admin.
  const editBit =
    confirmedOff || rawOff
      ? undefined
      : list.isSuccess || answer?.wire.status === 200
        ? caps?.settings?.canEdit
        : undefined;
  const viewer = useListRecoveryViewer(editBit, updatesAllowed);
  const listError = list.isFetchedAfterMount ? list.error : null;
  // An unverified off shape only permits the neutral fallback. Keep even
  // that shell mounted through a pending, paused or failed replacement.
  const unverifiedOff =
    !answer &&
    (rawOff ||
      isSandboxesOff(listError) ||
      (heldOffFallback.current && !list.isSuccess));
  useLayoutEffect(() => {
    heldOffFallback.current = unverifiedOff;
  }, [unverifiedOff]);
  const off = confirmedOff || unverifiedOff;
  const held = checking || check?.kind === "failure";
  const evidence = {
    scope,
    generation,
    component: check?.component ?? "list",
    surface: "list",
    current: held ? null : answer,
    held: held ? answer : null,
    check,
    interactions: {
      checking,
      hasStartedManualCheck: snapshot.hasStartedManualCheck,
      openedSetup: answer !== null && openedSetupFor === answer.identity,
      bodyVisible: off,
      workspaceAdminDefined: false,
      returnCheck: false,
    },
  };
  const guarded = unverifiedOff
    ? { model: null, fallback: true }
    : guardRecovery(evidence, viewer);
  const recovery = {
    ...guarded,
    checking,
    onCheck: () => owner.checkAgain("list"),
    onInteraction: (name) => {
      if (name === "openedSetup" && answer) setOpenedSetupFor(answer.identity);
    },
    surface: "list",
    scopeKey: JSON.stringify([scope.workspaceId, scope.kind, generation]),
  };

  useLayoutEffect(() => {
    if (off) return;
    pageFrame.current = frameFocus.current?.closest(
      '[data-testid="omega-tab-sandboxes"]',
    );
    const heading = pageFrame.current?.querySelector("h1");
    if (!heading) return;
    heading.tabIndex = -1;
    heading.setAttribute("data-recovery-heading", "true");
    return () => heading.removeAttribute("data-recovery-heading");
  }, [off]);
  // The off panel consumes its own intent; a fresh ordinary list instead
  // falls back to the page heading (an ordinary error only clears the intent).
  useRecoveryFocusReturn(
    pageFrame,
    Boolean(answer) && !recovery.fallback,
    !off && Boolean(answer || listError),
  );
  useLayoutEffect(() => {
    setOpenedSetupFor((opened) =>
      opened === answer?.identity ? opened : null,
    );
  }, [answer?.identity]);
  useLayoutEffect(() => {
    if (off || !offHadFocus.current) return;
    offHadFocus.current = false;
    if (document.activeElement !== document.body) return;
    const heading = frameFocus.current
      ?.closest('[data-testid="omega-tab-sandboxes"]')
      ?.querySelector("h1");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus();
    }
  }, [off]);

  // The owner starts a fresh Settings leg when a typed list answer needs a
  // join. The observer can revalidate the same key after that join. Untyped
  // Phase 1 reads can't complete a recovery join: keep ordinary replacement
  // semantics so a cancelled Settings transport cannot hold up a refresh.
  const legacyScopedRefusal = !data?.facts && requiresSettings(refusal);
  const settings = useSandboxSettings({
    recovery: !legacyScopedRefusal,
    enabled:
      legacyScopedRefusal ||
      (() => requiresSettings(owner.getSnapshot().answer?.caps?.createRefusal)),
  });
  const offer = settingsOfferFor(field, caps, settings);
  const failedSettingsJoin =
    requiresSettings(refusal) && snapshot.failedSettingsFor === field;
  const staging =
    data?.facts &&
    requiresSettings(refusal) &&
    !failedSettingsJoin &&
    !requiresSettings(answer?.caps?.createRefusal);
  // Filter for display, but never turn malformed rows into a verified count.
  const { visibleActiveCount } = recoveryCapFor(data);
  const listKnown = visibleActiveCount !== null;
  const limit = runningLimitOf(caps);
  // Deployment-off copy belongs to the guarded panel, never the legacy banner.
  // A usable list can show the generic network notice, even with wire facts.
  // This marker does not authorize recovery copy or a server-supplied reason.
  const networkNotice =
    field === "network" &&
    refusal.code === SANDBOXES_UNAVAILABLE &&
    list.isSuccess &&
    listKnown;
  const hasBannerReason =
    !off &&
    !staging &&
    (requiresSettings(refusal) || networkNotice) &&
    (catalog == null || (Array.isArray(catalog) && catalog.every(Boolean)));
  // Banner and drawer still consume the Phase 1 result shape. The banner
  // can adopt an in-flight pair, but a replacement cannot impersonate a
  // cancelled leg and the owner must not publish a second check result.
  const checkLegacyRefusal = async (pendingJoin) => {
    // A legacy check now owns the visible result; retire a migrated result
    // carried over from the deployment-off page.
    setDismissedCheck(owner.getSnapshot().check);
    // Cancellation is not a fresh answer. Without throwOnError, refetch
    // can report the cached refusal while its replacement is still running.
    const read = (refetch) =>
      refetch({ throwOnError: true }).catch((error) => ({
        isError: true,
        cancelled: isCancelledError(error),
        error,
      }));
    const [result, settingsResult] = await Promise.all(
      pendingJoin
        ? pendingJoin.map(readLegacyRecoveryTicket)
        : [read(list.refetch), read(settings.refetch)],
    );
    return { ...result, settingsResult };
  };
  // EE already drops deleted customer sandboxes; a finished run's sandbox comes
  // back as destroyed, and a list of past desks is not useful here.
  const sandboxes = Array.isArray(data?.sandboxes)
    ? data.sandboxes.filter(
        (sandbox) =>
          typeof sandbox?.state === "string" && sandbox.state !== "destroyed",
      )
    : [];
  const active = sandboxes.filter(
    (s) => s.origin !== "agent_run" && s.state === "active" && !s.pausedAt,
  ).length;
  // An agent run's computer shows as a Running row but is not one of the
  // workspace's sandboxes, so the limit does not count it (EE counts the
  // workspace's own). The line names both, so it agrees with the rows.
  const runningRuns = sandboxes.filter(
    (s) => s.origin === "agent_run" && s.state === "active",
  ).length;
  // A member's list holds only their own sandboxes; the server says how many
  // run in all. An older one does not, and then what can be seen decides.
  const running = Number.isSafeInteger(caps?.activeSandboxes)
    ? Math.max(caps.activeSandboxes, visibleActiveCount ?? 0)
    : visibleActiveCount;
  const atCap = listKnown && limit !== null && running >= limit.max;
  const mayOnlyLook = refusal?.field === "role";
  const atCapReason = atCap
    ? capReason(limit, {
        own: visibleActiveCount,
        others: running - visibleActiveCount,
        isAdmin: Boolean(caps?.settings?.canEdit),
        roleText: mayOnlyLook ? createRefusalText(refusal) : "",
      })
    : "";
  const explicitCanCreate =
    caps?.canCreate === true && !off && marker === null && !atCap && formUsable;
  const canCreate =
    explicitCanCreate ||
    (!off &&
      !recovery.fallback &&
      (answer ? recovery.model?.canCreateNow === true : !data?.facts) &&
      marker === null &&
      !atCap &&
      list.isSuccess &&
      listKnown &&
      formUsable &&
      admitsOrdinaryForm(caps));
  const entryReason = canCreate
    ? []
    : recovery.fallback || off
      ? [ENTRY_REASON_ID, recovery.model?.createReason ?? CREATE_UNCONFIRMED]
      : atCap
        ? [CAP_REASON_ID, atCapReason]
        : visibleCheck && recovery.model?.createReason
          ? [ENTRY_REASON_ID, recovery.model.createReason]
          : hasBannerReason
            ? [REFUSAL_REASON_ID]
            : [ENTRY_REASON_ID, CREATE_UNCONFIRMED];
  const [entryReasonId, entryReasonText] = entryReason;
  // Keep the legacy drawer and its draft mounted, but use its neutral blocked
  // state for rejected list data. A held off answer doesn't validate new rows.
  const hasConfirmedOffCaps =
    confirmedOff &&
    answer.wire.status === 200 &&
    data?.facts?.marker === "deployment-off";
  // An open form stays while Omega only waits for a confirmation.
  const usableDrawerList =
    (list.isSuccess || (creating && isReauthNeeded(list.error))) &&
    (off
      ? hasConfirmedOffCaps && (listKnown || data.sandboxes === undefined)
      : listKnown);
  // An older marker-free Query result cannot reopen submit on a refusal.
  const acceptedMarker = answer?.caps?.createRefusal;
  const drawerCaps =
    explicitCanCreate ||
    (usableDrawerList && (!acceptedMarker || marker !== null))
      ? caps
      : undefined;
  const newButton = (
    <NewButton
      onClick={() => {
        if (canCreate) {
          setLaunchImage(null);
          setCreating(true);
          owner.setDrawerOpen(true);
        }
      }}
      disabled={!canCreate}
      secondary={
        off ||
        marker !== null ||
        ["SIZE_SOME", "TEMPLATE_SOME"].includes(recovery.model?.cause)
      }
      recoveryEntry={off}
      reason={entryReasonText}
      describedBy={entryReasonId}
    />
  );

  let content;
  // No data and no error yet is still loading, also when the read is paused
  // offline (isLoading is false then).
  if (off) {
    content = (
      <Box
        sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}
        onFocusCapture={() => {
          offHadFocus.current = true;
        }}
        onBlurCapture={(event) => {
          if (
            event.relatedTarget &&
            !event.currentTarget.contains(event.relatedTarget)
          )
            offHadFocus.current = false;
        }}
      >
        {/* The redesign renders only a model that passed guardRecovery for
            this workspace, read and viewer. An unverified off shape or a
            refused model keeps the neutral shell, which shows no cause, no
            reason and no action but Check again. */}
        {!recovery.fallback && recovery.model?.cause ? (
          <GuardedRecoveryPanel
            model={recovery.model}
            evidence={evidence}
            viewer={viewer}
            checking={checking}
            onCheckAgain={recovery.onCheck}
            onOpenedSetup={() => recovery.onInteraction("openedSetup")}
          />
        ) : (
          <SandboxesUnavailable
            recovery={recovery}
            evidence={evidence}
            viewer={viewer}
          />
        )}
      </Box>
    );
  } else if (!data && !listError)
    content = <LoadingRows rows={6} label="Loading sandboxes" />;
  else if (listError && !data)
    content = (
      <SandboxErrorState error={listError} onRetry={() => list.refetch()} />
    );
  else if (
    activeSurface === "images" &&
    isSandboxRouteEnabled(caps, "images")
  ) {
    content = (
      <ImageRegistryView
        caps={caps}
        pythonSdkReleased={pythonSdkReleased}
        onLaunchWithImage={(chosenImage) => {
          if (canCreate) {
            setLaunchImage(chosenImage ?? null);
            setCreating(true);
            owner.setDrawerOpen(true);
          }
        }}
      />
    );
  } else if (sandboxes.length === 0) {
    content = (
      <StatePanel
        testId="sandboxes-empty"
        title={hasBannerReason ? "No sandboxes" : "No sandboxes yet"}
        description={
          hasBannerReason || entryReasonId === ENTRY_REASON_ID
            ? undefined
            : "A sandbox is a container of its own for running commands, with files, snapshots and an idle timeout. Create one here, or start one from your code with the requests under Code."
        }
        action={newButton}
      />
    );
  } else {
    content = (
      <>
        <SandboxInstrumentStrip
          sandboxes={sandboxes}
          provider={data?.provider}
          caps={caps}
        />
        <FilteredList
          sandboxes={sandboxes}
          running={active}
          runningRuns={runningRuns}
        />
      </>
    );
  }

  return (
    <SandboxPageFrame
      testId="omega-tab-sandboxes"
      title="Sandboxes"
      description={DESCRIPTION}
      meta={
        !off && listKnown && (limit || sandboxes.length > 0) ? (
          <RunningLine
            active={sandboxes.length > 0 ? active : null}
            runs={runningRuns}
            limit={limit}
            running={running}
          />
        ) : null
      }
      action={
        off ? (
          newButton
        ) : caps || sandboxes.length > 0 ? (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              ...(entryReasonId === ENTRY_REASON_ID && {
                flexWrap: "wrap",
                alignItems: "flex-start",
              }),
            }}
          >
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={() => setSdkOpen(true)}
              startIcon={<SandboxIcon name="terminal" size={15} />}
              data-testid="sandbox-sdk-quickstart"
            >
              {pythonSdkReleased ? "SDK Quickstart" : "API Quickstart"}
            </Button>
            {caps?.settings?.canEdit && (
              // The same outlined secondary button as Code beside it.
              <Button
                variant="outlined"
                size="small"
                color="inherit"
                onClick={() => navigate(SETTINGS_PATH)}
                data-testid="sandbox-settings-link"
              >
                Settings
              </Button>
            )}
            {sandboxes.length > 0 && newButton}
          </Box>
        ) : null
      }
    >
      {!off && Boolean(data) && list.isError && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          data-testid="sandboxes-stale-banner"
          action={
            list.error?.signInExpired ? (
              <Button
                size="small"
                color="inherit"
                onClick={() => window.location.reload()}
              >
                {SIGN_IN_EXPIRED_ACTION}
              </Button>
            ) : needed && isReauthNeeded(list.error) ? null : (
              <Button
                size="small"
                color="inherit"
                onClick={() => list.refetch()}
                data-testid="sandboxes-stale-retry"
              >
                Retry
              </Button>
            )
          }
        >
          {list.error?.signInExpired
            ? `${SIGN_IN_EXPIRED_TITLE}. ${SIGN_IN_EXPIRED_DESCRIPTION}`
            : "Could not refresh sandboxes. Showing the last loaded list."}
        </Alert>
      )}
      {hasBannerReason && (
        <CreateRefusalBanner
          refusal={networkNotice ? { field, code: refusal.code } : refusal}
          caps={caps}
          canEdit={Boolean(caps.settings?.canEdit)}
          canOffer={offer.canOffer}
          kept={offer.kept}
          stored={offer.stored}
          runnable={capsCanOffer(caps, refusal.field)}
          onSection={(section) => navigate(settingsHref(section))}
          onCheckAgain={() =>
            checkLegacyRefusal(
              data?.facts && requiresSettings(refusal)
                ? owner.pendingListJoin()
                : null,
            )
          }
          retrySettings={failedSettingsJoin}
          primary={!creating}
          id={REFUSAL_REASON_ID}
          testId={REFUSAL_REASON_ID}
          actionTestId="sandboxes-create-refusal-settings"
          sx={{ mb: 2 }}
        />
      )}
      {!off && atCap && (
        <AtCapNotice
          limit={limit}
          reason={atCapReason}
          canEdit={Boolean(caps.settings?.canEdit)}
          mayOnlyLook={mayOnlyLook}
          onSettings={() => navigate(SETTINGS_PATH)}
        />
      )}
      <Box
        ref={frameFocus}
        sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}
      >
        {!off &&
          !listError &&
          data &&
          isSandboxRouteEnabled(caps, "images") && (
            <SegmentedTabs
              value={activeSurface}
              onChange={(_e, next) => next && setActiveSurface(next)}
              aria-label="Sandboxes surface"
              data-testid="sandboxes-surface-switch"
              sx={{ mb: 1.5 }}
            >
              <Tab
                value="fleet"
                label="Fleet"
                data-testid="surface-tab-fleet"
              />
              <Tab
                value="images"
                label="Images & templates"
                data-testid="surface-tab-images"
              />
            </SegmentedTabs>
          )}
        {!off && !creating && visibleCheck && recovery.model?.check.outcome && (
          <RecoveryCheckResult recovery={recovery} />
        )}
        {content}
        <SandboxSdkModal
          open={sdkOpen}
          onClose={() => setSdkOpen(false)}
          caps={caps}
          canCreate={canCreate}
          pythonSdkReleased={pythonSdkReleased}
          cliReleased={cliReleased}
        />
      </Box>
      {(caps || creating) && (
        <CreateSandboxDrawer
          open={creating}
          caps={drawerCaps}
          initialImage={launchImage}
          onCheckAgain={checkLegacyRefusal}
          onClose={() => {
            setCreating(false);
            setLaunchImage(null);
            owner.setDrawerOpen(false);
          }}
          onCreated={(sandbox) => {
            setCreating(false);
            setLaunchImage(null);
            owner.setDrawerOpen(false);
            list.refetch();
            navigate(sandboxPath(sandbox.id));
          }}
        />
      )}
    </SandboxPageFrame>
  );
}

ListBody.propTypes = { ...ownerProps, updatesAllowed: PropTypes.bool };

export default function SandboxesListPage() {
  return (
    <SessionGateFrame>
      <WorkspaceList />
    </SessionGateFrame>
  );
}

// The Standalone recovery frame. `model` is null when the guard refused it.
function recoveryFrame(model, panel) {
  return (
    <SandboxPageFrame
      testId="omega-tab-sandboxes"
      title="Sandboxes"
      description={DESCRIPTION}
      action={
        <NewButton
          onClick={() => {}}
          disabled
          secondary
          recoveryEntry
          reason={model?.createReason ?? CREATE_UNCONFIRMED}
          describedBy={ENTRY_REASON_ID}
        />
      }
    >
      {panel}
    </SandboxPageFrame>
  );
}

/**
 * An install with no Omega gateway (the documented Standalone install): the
 * same recovery screen as a confirmed no-host list answer. Check again asks
 * the session and the install again; a ready session leaves this screen.
 */
function AbsentInstall({ session, install }) {
  // The same scope key the list read uses, so the guard always has a scope.
  const workspaceId = useScope();
  const reread = async () => {
    const next = await session.recheck?.();
    if (next?.state === "ready") return { cancelled: true };
    const answer = await install.recheck();
    return answer.state === "absent"
      ? { answer: absentInstallAnswer(answer.checkedAt, workspaceId) }
      : { failure: { kind: "session-unavailable", retryAfter: null } };
  };
  return (
    <ListRecoveryOff
      answer={absentInstallAnswer(install.checkedAt, workspaceId)}
      reread={reread}
      renderFrame={recoveryFrame}
    />
  );
}

AbsentInstall.propTypes = {
  session: PropTypes.object.isRequired,
  install: PropTypes.object.isRequired,
};

// The gate's own states sit inside the same frame, so the title never jumps.
function SessionGateFrame({ children }) {
  return (
    <SessionGate
      renderAbsent={(props) => <AbsentInstall {...props} />}
      fallbackFrame={(node) => (
        <SandboxPageFrame
          testId="omega-tab-sandboxes"
          title="Sandboxes"
          description={DESCRIPTION}
        >
          {node}
        </SandboxPageFrame>
      )}
    >
      {children}
    </SessionGate>
  );
}

SessionGateFrame.propTypes = { children: PropTypes.node };
