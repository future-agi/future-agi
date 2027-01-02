/* eslint-disable react/prop-types */
import React, { useState, useEffect, useId, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { isEqual, pickBy } from "lodash";
import {
  Alert,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Tab,
  Box,
  Stack,
  TextField,
  Typography,
  CircularProgress,
  IconButton,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { fDate } from "src/utils/format-time";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import { useOrganization } from "src/contexts/OrganizationContext";
import AdmissionCapEditor from "../budgets/admission/AdmissionCapEditor";
import { normalizeBudgets } from "../budgets/admission/admissionAliases";
import { orgBudgetAlert } from "../budgets/alertThreshold";

import {
  GUARDRAILS_OFF_BANNER,
  guardrailsAreOff,
} from "../utils/guardrailPipeline";
import ConfirmDialog from "../components/ConfirmDialog";
import useCardLayout from "../components/useCardLayout";
import { GatewayIcon } from "../shell/gateway-icons";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import {
  buildConfigPatch,
  guardrailsForSave,
  isConfigConflict,
  ORG_CONFIG_QUERY_KEY,
  useConfigPatch,
} from "../hooks/useConfigPatch";
import {
  useGatewayConfig,
  useReloadConfig,
} from "../providers/hooks/useGatewayConfig";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { isOrgConfigTabHidden } from "../shell/page-status";
import { editorTabId, editorTabsFor } from "./orgConfigTabs";
import ProviderConfigTab from "./ProviderConfigTab";
import {
  MODEL_GUARDRAIL_CHECKS,
  enabledChecksMissingCredentials,
} from "../guardrails/catalog";
import GuardrailConfigTab from "./GuardrailConfigTab";
import RoutingConfigTab from "./RoutingConfigTab";
import CacheConfigTab from "./CacheConfigTab";
import RateLimitingConfigTab from "./RateLimitingConfigTab";
import BudgetsConfigTab from "./BudgetsConfigTab";
import SecurityConfigTab from "./SecurityConfigTab";
import AlertingConfigTab from "./AlertingConfigTab";
import ModelDatabaseConfigTab from "./ModelDatabaseConfigTab";
import ModelMapConfigTab from "./ModelMapConfigTab";
import ReadOnlyOrgConfigTab from "./ReadOnlyOrgConfigTab";
import {
  enteredLogDays,
  logDeletionToConfirm,
  withStartedLogDeletion,
} from "./logRetention";
import {
  gatewayCacheEnabled as gatewayCacheOn,
  notEnforcedReason,
  sectionEnforcement,
} from "./sectionEnforcement";
import SectionEnforcementNotes from "./ui/SectionEnforcementNotes";
import { normalizeFallbackRouting } from "../fallbacks/normalizeFallbackRouting";
import {
  NOTHING_TYPED,
  unfinishedEntry,
  withTypedEntries,
} from "./typedEntries";
import { valueProblem } from "./valueProblems";

// The sections the editor edits, each with the camelCase name an older payload
// may carry. Providers are not among them: they are managed on the Providers
// page, and update-config does not accept them. MCP is managed on its own page.
const SECTIONS = [
  ["guardrails"],
  ["routing"],
  ["cache"],
  ["rate_limiting", "rateLimiting"],
  ["budgets"],
  ["cost_tracking", "costTracking"],
  ["ip_acl", "ipAcl"],
  ["alerting"],
  ["privacy"],
  ["tool_policy", "toolPolicy"],
  ["model_database", "modelDatabase"],
  ["model_map", "modelMap"],
  ["a2a"],
  ["audit"],
].filter(([key]) => !isOrgConfigTabHidden(key));
const SECTION_KEYS = SECTIONS.map(([key]) => key);

function readSections(config) {
  const sections = Object.fromEntries(
    SECTIONS.map(([key, alias]) => [
      key,
      config?.[key] || (alias && config?.[alias]) || {},
    ]),
  );
  return { ...sections, routing: normalizeFallbackRouting(sections.routing) };
}

// Reload pushes the stored config; it must never create another version. Keep
// its outcome inline even when the shared hook's warning toast has expired.
function RetryConfigApply({ receipt, disabled, onApplied, onBusyChange }) {
  const reload = useReloadConfig();
  const { refetch } = useOrgConfig();
  const [checking, setChecking] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState(false);
  const active = useRef(false);
  const inFlight = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
      onBusyChange(false);
    };
  }, [onBusyChange]);

  const matchesReceipt = (read) =>
    !read.isError &&
    receipt.version != null &&
    read.data?.version === receipt.version &&
    (read.data.organization == null ||
      String(read.data.organization) === String(receipt.organizationId));
  const retry = async () => {
    if (disabled || inFlight.current || reload.isPending) return;
    inFlight.current = true;
    onBusyChange(true);
    setChecking(true);
    setUnconfirmed(false);
    try {
      // Reload applies the active version, not the version on our receipt.
      // A retained pre-save read is enough to keep a draft, not to choose
      // which version to push. Check again after reload, whose response
      // currently confirms sync but does not identify a version.
      const before = await refetch();
      if (!active.current) return;
      if (!matchesReceipt(before)) {
        setUnconfirmed(true);
        return;
      }
      const result = await reload.mutateAsync(receipt.gatewayId);
      if (!active.current) return;
      const after = await refetch();
      if (!active.current) return;
      if (
        result?.gateway_synced === true &&
        (result.version == null || result.version === receipt.version) &&
        matchesReceipt(after)
      ) {
        onApplied({ ...receipt, applyState: "applied" });
      } else {
        setUnconfirmed(true);
      }
    } catch {
      // Includes stored-but-not-applied responses rejected by the shared hook.
      if (active.current) setUnconfirmed(true);
    } finally {
      inFlight.current = false;
      if (active.current) {
        setChecking(false);
        onBusyChange(false);
      }
    }
  };

  return (
    <Stack spacing={1} alignItems="flex-start">
      <Button
        size="small"
        variant="outlined"
        onClick={retry}
        disabled={disabled || checking || reload.isPending}
      >
        {checking || reload.isPending ? "Applying…" : "Apply again"}
      </Button>
      {unconfirmed && (
        <Typography variant="body2">
          Applying again did not confirm application. The saved configuration is
          still stored.
        </Typography>
      )}
    </Stack>
  );
}

const draftBlockedControlSx = {
  '&[aria-disabled="true"]': {
    color: "text.secondary",
    cursor: "not-allowed",
  },
};

const ScopedOrgConfigEditor = ({
  open,
  onClose,
  initialConfig,
  initialConfigUpdatedAt,
  defaultTab = 0,
  focusAdmission = false,
  focusLogStorage = false,
  onSaved,
  savedReceipt = null,
  gatewayId,
  onFindGateway,
  managedOffered,
  currentOrganizationId,
  gatewayCacheEnabled,
}) => {
  // Anyone may open the editor to read the config; saving it is Owner or
  // Admin only (useGatewayAdmin).
  const { canEdit } = useGatewayAdmin();
  const [admissionActivity, setAdmissionActivity] = useState(null);
  const draftOpen = admissionActivity?.draftOpen === true;
  const admissionSaving = admissionActivity?.saving === true;
  const admissionBusy = draftOpen || admissionSaving;
  const draftNoticeId = useId();
  const alertErrorId = useId();
  const unfinishedId = useId();
  const [applyBusy, setApplyBusy] = useState(false);
  const [receipt, setReceipt] = useState(savedReceipt);
  const queryClient = useQueryClient();
  const [savedVersion, setSavedVersion] = useState(null);
  // Sections whose values here are from an older version than savedVersion,
  // each with that version.
  const [olderBases, setOlderBases] = useState({});
  const [saveUnconfirmed, setSaveUnconfirmed] = useState(false);
  // Somebody asked to delete by the days that were saved before the update.
  const [startsLogDeletion, setStartsLogDeletion] = useState(false);
  // The days and the oldest log of the question before such a save. They stay
  // until the dialog has closed.
  const [logDeletion, setLogDeletion] = useState(null);
  const [asksLogDeletion, setAsksLogDeletion] = useState(false);
  const [asksToClose, setAsksToClose] = useState(false);
  const [changeNote, setChangeNote] = useState("");
  const savedSnapshot = useRef(null);
  const active = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  const saveConfig = useConfigPatch({
    action: "Saving org config",
    successMessage: "Org config saved",
  });
  const [tab, setTab] = useState(() => editorTabId(defaultTab));
  const wasOpenRef = useRef(false);
  const admissionPanelRef = useRef(null);
  const admissionHeadingRef = useRef(null);
  const logStorageRef = useRef(null);
  // What the draft was opened from: the save sends only what differs from it.
  const [saved, setSaved] = useState(() => readSections(null));
  const [draft, setDraft] = useState(() => readSections(null));
  // Keep the input separate from the payload, including while on other tabs.
  const [alertEntry, setAlertEntry] = useState(null);
  const latestAlertEntry = useRef(alertEntry);
  latestAlertEntry.current = alertEntry;
  const [typed, setTyped] = useState(NOTHING_TYPED);
  const latestDraft = useRef(draft);
  latestDraft.current = draft;
  // The gateway's own report of what it enforces and how it runs guardrails.
  const gatewayConfigQuery = useGatewayConfig(open ? gatewayId : null);
  const cacheOff =
    sectionEnforcement(gatewayConfigQuery, "cache") === "not_enforced";
  const tabs = editorTabsFor();
  const phone = useCardLayout();
  // IP access control is off while the gateway does not run it, or names a
  // reason it does not: its reason, or true.
  const ipAclReason = notEnforcedReason(gatewayConfigQuery, "ip_acl");
  const ipAclOff =
    ipAclReason ||
    sectionEnforcement(gatewayConfigQuery, "ip_acl") === "not_enforced";

  // Retain only over the exact pre-save read. A confirmed read or history
  // activation wins regardless of version ordering: rollback activates an
  // existing lower version rather than creating a higher one.
  const retained = savedSnapshot.current;
  const unchangedRead =
    retained &&
    initialConfig === retained.baseConfig &&
    initialConfigUpdatedAt === retained.baseReadAt;

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      const belongs =
        !initialConfig?.organization ||
        String(initialConfig.organization) === String(currentOrganizationId);
      const useRetained = belongs && unchangedRead;
      const sections = useRetained
        ? retained.sections
        : readSections(belongs ? initialConfig : null);
      setSaved(sections);
      setDraft(sections);
      setAlertEntry(null);
      setStartsLogDeletion(false);
      setTyped(NOTHING_TYPED);
      setChangeNote("");
      setSavedVersion(
        useRetained
          ? retained.version
          : belongs
            ? initialConfig?.version
            : null,
      );
      setOlderBases(useRetained ? retained.olderBases : {});
      setTab(editorTabId(defaultTab));
    }

    wasOpenRef.current = open;
  }, [
    open,
    defaultTab,
    initialConfig,
    currentOrganizationId,
    unchangedRead,
    retained,
  ]);

  // Active admission caps require legacy enforcement to stay on, and the
  // backend fences any budgets.enabled change behind the policy revision
  // (409 otherwise). Ignore a pending enabled edit in both the save and dirty
  // check: it must neither reach update-config nor strand the user behind a
  // disabled deactivation button. Caps are read from the newest read, never
  // from the draft's base, which is not refreshed while the editor is open:
  // the admission panel's own read (its load, Reload, or the read after an
  // admission change) until the page reads again, else the page's read of
  // this organization, else the base (an editor opened before its config
  // loaded). The panel's load and Reload count only over a loaded page read.
  // Normalize only the read, not the patch, to preserve stored alias spellings.
  const latestLoaded = useRef(null);
  latestLoaded.current = {
    config: initialConfig,
    readAt: initialConfigUpdatedAt,
  };
  const [admissionRead, setAdmissionRead] = useState(null);
  const loadedBelongs =
    Boolean(initialConfig) &&
    (!initialConfig.organization ||
      String(initialConfig.organization) === String(currentOrganizationId));
  const ownReadIsNewest =
    admissionRead !== null &&
    admissionRead.config === initialConfig &&
    admissionRead.readAt === initialConfigUpdatedAt &&
    (!admissionRead.panelRead || loadedBelongs);
  const policyBudgets = ownReadIsNewest
    ? admissionRead.budgets
    : loadedBelongs
      ? initialConfig.budgets
      : saved.budgets;
  const admissionActive =
    normalizeBudgets(policyBudgets).admission_caps_enabled === true;
  const budgetsForSave =
    admissionActive && draft.budgets.enabled !== saved.budgets.enabled
      ? { ...draft.budgets, enabled: saved.budgets.enabled }
      : draft.budgets;
  const budgetAlert = orgBudgetAlert(budgetsForSave, alertEntry);
  const admissionBlocked =
    budgetAlert.invalidEntry ||
    saveConfig.isPending ||
    applyBusy ||
    JSON.stringify(budgetsForSave) !== JSON.stringify(saved.budgets) ||
    JSON.stringify(draft.routing) !== JSON.stringify(saved.routing);
  // After a write of `written` made `version`, those sections are based on it.
  // Another section is too when `config`, the read of that version, still holds
  // what the draft was opened from. If not, someone else changed it: it keeps
  // its older version, so a save of it is refused instead of undoing that.
  const moveBase = (version, written, config) => {
    const read =
      version != null && config?.version === version
        ? readSections(config)
        : null;
    const older = Object.fromEntries(
      SECTION_KEYS.filter(
        (key) =>
          !written.includes(key) && !(read && isEqual(read[key], saved[key])),
      ).map((key) => [key, olderBases[key] ?? savedVersion]),
    );
    setOlderBases(older);
    setSavedVersion(version);
    return older;
  };
  // After a refused save: a section that changed since it was read here takes
  // its newest values, and its edits go. The other edits stay. A failed read
  // changes nothing.
  const loadChangedSections = () => {
    const query = queryClient.getQueryState([ORG_CONFIG_QUERY_KEY]);
    const config = query?.data;
    if (
      !config ||
      query.isInvalidated ||
      (config.organization &&
        String(config.organization) !== String(currentOrganizationId))
    )
      return;
    const read = readSections(config);
    const changed = pickBy(read, (value, key) => !isEqual(value, saved[key]));
    setSaved(read);
    setDraft((current) => ({ ...current, ...changed }));
    if (changed.budgets) setAlertEntry(null);
    setSavedVersion(config.version ?? null);
    setOlderBases({});
    savedSnapshot.current = null;
  };
  const admissionApplied = (config) => {
    const current = readSections(config);
    const rebase = (value) => ({
      ...value,
      budgets: current.budgets,
      routing: current.routing,
    });
    setSaved(rebase);
    setDraft(rebase);
    setAlertEntry(null);
    moveBase(config?.version ?? null, ["budgets", "routing"], config);
    savedSnapshot.current = null;
    // Newer than the page read current now (not when the change started),
    // and outranked by the page's next read.
    setAdmissionRead({ budgets: current.budgets, ...latestLoaded.current });
  };
  // Guard only: a routine panel read never rebases the draft, so pending
  // budget and routing edits stay. Ignore a read of another organization.
  const admissionPanelRead = (config) => {
    if (config && String(config.organization) !== String(currentOrganizationId))
      return;
    setAdmissionRead({
      budgets: readSections(config).budgets,
      panelRead: true,
      ...latestLoaded.current,
    });
  };

  // An entry typed into a list and not added is saved with the rest.
  const entered = withTypedEntries(draft, typed);
  const unfinished =
    unfinishedEntry({ ...draft, budgets: budgetsForSave }, typed) ??
    valueProblem({ ...entered, budgets: budgetsForSave }, saved);
  const toSave = {
    ...entered,
    // A pending budgets on/off edit is ignored while admission caps are active.
    budgets: budgetsForSave,
    guardrails: guardrailsForSave(draft.guardrails, saved.guardrails),
  };
  const logRetention = gatewayConfigQuery.data?.log_retention;
  const changes = buildConfigPatch(saved, toSave, SECTION_KEYS);
  const savedLogDays = enteredLogDays(saved.privacy);
  const patch =
    startsLogDeletion &&
    savedLogDays !== null &&
    savedLogDays === enteredLogDays(draft.privacy)
      ? withStartedLogDeletion(changes, saved.privacy)
      : changes;
  const dirty = Object.keys(patch).length > 0;
  const receiptIsCurrent =
    receipt &&
    receipt.version != null &&
    savedVersion === receipt.version &&
    (initialConfig?.version === receipt.version || unchangedRead);
  const latestReceiptIsCurrent = useRef(receiptIsCurrent);
  latestReceiptIsCurrent.current = receiptIsCurrent;
  const publishReceipt = (next) => {
    if (!active.current) return;
    setReceipt(next);
    onSaved?.(next);
  };

  const missingGuardrailCredentials = useMemo(
    () =>
      enabledChecksMissingCredentials(draft.guardrails, MODEL_GUARDRAIL_CHECKS),
    [draft.guardrails],
  );
  const guardrailCredentialsInvalid = missingGuardrailCredentials.length > 0;

  const handleSave = () => {
    const asked = canEdit ? logDeletionToConfirm(patch, logRetention) : null;
    if (asked) {
      setLogDeletion(asked);
      setAsksLogDeletion(true);
    } else {
      save();
    }
  };

  const save = () => {
    if (
      !canEdit ||
      budgetAlert.blocksSave ||
      guardrailCredentialsInvalid ||
      unfinished ||
      admissionBusy ||
      applyBusy ||
      saveConfig.isPending
    )
      return;
    setSaveUnconfirmed(false);
    setDraft(entered);
    setTyped(NOTHING_TYPED);
    const submittedDraft = entered;
    // One version goes with the patch. Of several bases the lowest is sent. It
    // is the oldest one, unless a rollback made a lower version active since.
    const bases = Object.keys(patch)
      .map((key) => olderBases[key])
      .filter(Boolean);
    saveConfig.mutate(
      {
        gatewayId,
        patch,
        saved: {
          ...saved,
          version: bases.length ? Math.min(...bases) : savedVersion,
        },
        changeDescription: changeNote,
      },
      {
        onSuccess: (result) => {
          if (!active.current) return;
          if (!dirty) {
            onClose();
            return;
          }
          // update-config's version or explicit sync result confirms storage,
          // including a failed push. Older responses may omit the version.
          const version =
            Number.isInteger(result?.version) && result.version > 0
              ? result.version
              : null;
          if (version === null && typeof result?.gateway_synced !== "boolean") {
            setSaveUnconfirmed(true);
            return;
          }
          const hasRevision =
            Number.isInteger(result.policy_revision) &&
            result.policy_revision >= 0;
          const withRevision = (sections) =>
            hasRevision
              ? {
                  ...sections,
                  budgets: {
                    ...sections.budgets,
                    policy_revision: result.policy_revision,
                  },
                }
              : sections;
          setStartsLogDeletion(false);
          setChangeNote(""); // it belongs to the version just saved
          const stored = withRevision(toSave);
          // Budgets and guardrails unchanged since Save are stored as saved,
          // including an ignored enabled edit; later edits are kept.
          const rebaseDraft = (current) =>
            withRevision({
              ...current,
              budgets: isEqual(current.budgets, submittedDraft.budgets)
                ? stored.budgets
                : current.budgets,
              guardrails: isEqual(current.guardrails, submittedDraft.guardrails)
                ? stored.guardrails
                : current.guardrails,
            });
          const remaining = rebaseDraft(latestDraft.current);
          setSaved(stored);
          setDraft(rebaseDraft);
          const older = moveBase(
            version,
            Object.keys(patch),
            queryClient.getQueryData([ORG_CONFIG_QUERY_KEY]),
          );
          savedSnapshot.current = {
            version,
            olderBases: older,
            sections: stored,
            baseConfig: initialConfig,
            baseReadAt: initialConfigUpdatedAt,
          };
          publishReceipt({
            organizationId: currentOrganizationId,
            gatewayId,
            version,
            applyState:
              result.gateway_synced === true
                ? "applied"
                : result.gateway_synced === false
                  ? "not_applied"
                  : "unconfirmed",
          });
          // Preserve the existing confirmed-success close, but never dismiss
          // a failed/unknown apply or discard edits made while Save was pending.
          if (
            result.gateway_synced === true &&
            isEqual(remaining, stored) &&
            !orgBudgetAlert(remaining.budgets, latestAlertEntry.current)
              .invalidEntry
          )
            onClose();
        },
        onError: (err) =>
          active.current && isConfigConflict(err) && loadChangedSections(),
      },
    );
  };

  const isSaving = saveConfig.isPending;
  const index = Math.max(
    0,
    tabs.findIndex((item) => item.id === tab),
  );
  const shownTab = tabs[index].id;
  const enforced = tabs[index].enforced;
  const closeBlocked = admissionSaving || isSaving || applyBusy;
  const focusDraftNotice = () =>
    document.getElementById(draftNoticeId)?.focus();
  const hasEdits =
    canEdit && (dirty || Boolean(unfinished) || budgetAlert.invalidEntry);
  const handleClose = () => {
    if (closeBlocked) return;
    if (draftOpen) focusDraftNotice();
    else if (hasEdits) setAsksToClose(true);
    else onClose();
  };
  const handleTabChange = (_, next) => {
    if (!admissionBusy && !isSaving) setTab(tabs[next].id);
  };
  const renderTab = (item) => (
    <Tab
      key={item.id}
      label={item.label}
      disabled={admissionSaving || isSaving}
      aria-disabled={draftOpen || undefined}
      aria-describedby={draftOpen ? draftNoticeId : undefined}
      onClick={draftOpen ? focusDraftNotice : undefined}
      sx={draftBlockedControlSx}
    />
  );

  return (
    <ClosableDialog
      open={open}
      onClose={closeBlocked || draftOpen ? undefined : handleClose}
      onKeyDown={(event) => {
        if (event.key === "Escape" && draftOpen && !closeBlocked) {
          event.stopPropagation();
          focusDraftNotice();
        }
      }}
      TransitionProps={{
        // Wait for the dialog's initial focus trap before placing focus.
        onEntered: () => {
          if (focusLogStorage) {
            logStorageRef.current?.scrollIntoView?.({ block: "center" });
          }
          if (!focusAdmission) return;
          admissionPanelRef.current?.scrollIntoView?.({ block: "start" });
          admissionHeadingRef.current?.focus({ preventScroll: true });
        },
      }}
      maxWidth={false}
      fullWidth
      fullScreen={phone}
      PaperProps={{
        sx: phone ? undefined : { maxWidth: 960, height: "85vh" },
      }}
    >
      {/* The dialog title is the largest text in the editor (16/600); the
          tab section headings sit under it at 14/600. */}
      <DialogTitle>
        {canEdit ? "Edit organization config" : "View organization config"}
      </DialogTitle>
      {(closeBlocked || draftOpen) && (
        <IconButton
          aria-label="Close"
          size="small"
          onClick={handleClose}
          disabled={closeBlocked}
          aria-disabled={draftOpen || undefined}
          aria-describedby={draftOpen ? draftNoticeId : undefined}
          sx={{
            position: "absolute",
            top: 12,
            right: 12,
            zIndex: 1,
            ...draftBlockedControlSx,
          }}
        >
          <GatewayIcon name="close" size={16} />
        </IconButton>
      )}
      <DialogContent dividers sx={phone ? { px: 2 } : undefined}>
        {receipt && (
          <Alert
            severity={receipt.applyState === "applied" ? "success" : "warning"}
            sx={{ mb: 2 }}
          >
            <Stack spacing={1}>
              <Typography variant="subtitle2">
                {receipt.applyState === "applied"
                  ? "Saved and applied to the gateway"
                  : receipt.applyState === "not_applied"
                    ? "Saved, not applied"
                    : "Saved, application not confirmed"}
              </Typography>
              <Typography variant="body2">
                {receipt.version == null
                  ? "Last save: version not reported."
                  : `Last save: version ${receipt.version}.`}
              </Typography>
              <Typography variant="body2">
                {dirty || budgetAlert.invalidEntry
                  ? "This receipt describes the stored configuration. Unsaved changes are not applied."
                  : "All edits stored."}
              </Typography>
              {receipt.applyState !== "applied" && (
                <>
                  <RetryConfigApply
                    key={receipt.version}
                    receipt={receipt}
                    disabled={
                      dirty ||
                      !receiptIsCurrent ||
                      !gatewayId ||
                      !canEdit ||
                      isSaving ||
                      admissionBusy
                    }
                    onApplied={(next) => {
                      if (latestReceiptIsCurrent.current) publishReceipt(next);
                    }}
                    onBusyChange={setApplyBusy}
                  />
                  {!receiptIsCurrent && (
                    <Typography variant="body2">
                      This receipt belongs to another saved version. Review the
                      current configuration before applying it.
                    </Typography>
                  )}
                </>
              )}
            </Stack>
          </Alert>
        )}
        {saveUnconfirmed && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            Storage was not confirmed. Reload the organization configuration
            before trying to save again.
          </Alert>
        )}
        {phone ? (
          // On a phone the twelve tabs wrap onto the screen instead of
          // scrolling sideways behind arrows.
          <SegmentedTabs
            wrap
            value={index}
            onChange={handleTabChange}
            sx={{ mb: 2 }}
          >
            {tabs.map(renderTab)}
          </SegmentedTabs>
        ) : (
          <CustomTabs
            value={index}
            onChange={handleTabChange}
            variant="scrollable"
            scrollButtons="auto"
            sx={{
              boxShadow: "none",
              mb: 2,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            {tabs.map(renderTab)}
          </CustomTabs>
        )}

        <Box sx={{ minHeight: 300 }}>
          {enforced && !(shownTab === "cache" && cacheOff) && (
            <SectionEnforcementNotes
              sections={enforced}
              gatewayConfigQuery={gatewayConfigQuery}
              sx={{ mb: 2 }}
            />
          )}
          {(shownTab === "a2a" || shownTab === "audit") && (
            <ReadOnlyOrgConfigTab section={shownTab} config={saved[shownTab]} />
          )}
          {shownTab === "providers" && <ProviderConfigTab />}
          {shownTab === "guardrails" &&
            guardrailsAreOff(gatewayConfigQuery) && (
              <Alert severity="warning" sx={{ mb: 2 }}>
                {GUARDRAILS_OFF_BANNER}
              </Alert>
            )}
          {shownTab === "guardrails" && (
            <GuardrailConfigTab
              guardrails={draft.guardrails}
              saved={saved.guardrails}
              nodePipeline={gatewayConfigQuery?.data?.guardrail_pipeline}
              onChange={(guardrails) => setDraft((d) => ({ ...d, guardrails }))}
            />
          )}
          {shownTab === "routing" && (
            <RoutingConfigTab
                saved={saved.routing}
              routing={draft.routing}
              onChange={(routing) => setDraft((d) => ({ ...d, routing }))}
              managedOffered={managedOffered}
              gatewayConfig={gatewayConfigQuery?.data}
              typed={typed}
              onTypedChange={setTyped}
            />
          )}
          {shownTab === "cache" && (
            <Stack spacing={2}>
              {cacheOff && (
                // NEW: site claims review required; shown only while off.
                <Typography typography="s2" color="text.secondary">
                  Response caching is off on this gateway. Changes you save
                  apply when response caching is turned on.
                </Typography>
              )}
              <CacheConfigTab
                cache={draft.cache}
                onChange={(cache) => setDraft((d) => ({ ...d, cache }))}
                gatewayCacheEnabled={
                  gatewayCacheEnabled ?? gatewayCacheOn(gatewayConfigQuery)
                }
              />
            </Stack>
          )}
          {shownTab === "rate_limiting" && (
            <RateLimitingConfigTab
              rateLimiting={draft.rate_limiting}
              onChange={(rate_limiting) =>
                setDraft((d) => ({ ...d, rate_limiting }))
              }
            />
          )}
          {shownTab === "budgets" && (
            <>
              <Box
                component="fieldset"
                disabled={!canEdit || admissionBusy}
                sx={{ border: 0, p: 0, m: 0, minWidth: 0 }}
              >
                <BudgetsConfigTab
                  budgets={budgetsForSave}
                  savedBudgets={saved.budgets}
                  gatewayId={gatewayId}
                  budgetKeyMatches={
                    gatewayConfigQuery.data?.budget_key_matches ??
                    initialConfig?.budget_key_matches
                  }
                  budgetKeyMatchesLoading={
                    !(
                      gatewayConfigQuery.data?.budget_key_matches ??
                      initialConfig?.budget_key_matches
                    ) &&
                    Boolean(
                      gatewayConfigQuery.isLoading ||
                        gatewayConfigQuery.isPending,
                    )
                  }
                  budgetKeyMatchesError={
                    !(
                      gatewayConfigQuery.data?.budget_key_matches ??
                      initialConfig?.budget_key_matches
                    ) && Boolean(gatewayConfigQuery.isError)
                  }
                  effectiveOrgBudget={
                    draft.budgets === saved.budgets
                      ? gatewayConfigQuery.data?.effective_org_budget ??
                        initialConfig?.effective_org_budget
                      : undefined
                  }
                  waitingTags={gatewayConfigQuery.data?.waiting_tag_budgets}
                  admissionActive={admissionActive}
                  alertEntry={alertEntry}
                  onAlertEntryChange={setAlertEntry}
                  costTracking={draft.cost_tracking}
                  onBudgetsChange={(budgets) =>
                    setDraft((d) => ({ ...d, budgets }))
                  }
                  onCostTrackingChange={(cost_tracking) =>
                    setDraft((d) => ({ ...d, cost_tracking }))
                  }
                  typed={typed}
                  onTypedChange={setTyped}
                />
              </Box>
              {/* The admission panel follows the budgets switch so the tab
                  opens on its main control, not a stack of notices. */}
              <Box
                sx={{
                  mt: 3,
                  // The last panel needs enough scroll space to align its top
                  // even if the policy is short or still loading.
                  minHeight: focusAdmission ? "80dvh" : undefined,
                }}
              >
                <AdmissionCapEditor
                  gatewayId={gatewayId}
                  panelRef={admissionPanelRef}
                  headingRef={admissionHeadingRef}
                  blocked={admissionBlocked}
                  onApplied={admissionApplied}
                  onRead={admissionPanelRead}
                  onActivityChange={setAdmissionActivity}
                  draftNoticeId={draftNoticeId}
                />
              </Box>
            </>
          )}
          {shownTab === "security" && (
            <SecurityConfigTab
              ipAcl={draft.ip_acl}
              privacy={draft.privacy}
              toolPolicy={draft.tool_policy}
              onIpAclChange={(ip_acl) => setDraft((d) => ({ ...d, ip_acl }))}
              onPrivacyChange={(privacy) =>
                setDraft((d) => ({ ...d, privacy }))
              }
              onToolPolicyChange={(tool_policy) =>
                setDraft((d) => ({ ...d, tool_policy }))
              }
              ipAclOff={ipAclOff || null}
              gatewayConfigQuery={gatewayConfigQuery}
              onFindGateway={onFindGateway}
              logStorageRef={logStorageRef}
              savedPrivacy={saved.privacy}
              startsLogDeletion={startsLogDeletion}
              onStartsLogDeletionChange={setStartsLogDeletion}
              typed={typed}
              onTypedChange={setTyped}
            />
          )}
          {shownTab === "alerting" && (
            <AlertingConfigTab
              alerting={draft.alerting}
              onChange={(alerting) => setDraft((d) => ({ ...d, alerting }))}
              typed={typed}
              onTypedChange={setTyped}
            />
          )}
          {shownTab === "model_database" && (
            <ModelDatabaseConfigTab
              modelDatabase={draft.model_database}
              onChange={(model_database) =>
                setDraft((d) => ({ ...d, model_database }))
              }
              managedOffered={managedOffered}
              typed={typed}
              onTypedChange={setTyped}
            />
          )}
          {shownTab === "model_map" && (
            <ModelMapConfigTab
              gatewayId={gatewayId}
              modelMap={draft.model_map}
              onChange={(model_map) => setDraft((d) => ({ ...d, model_map }))}
              typed={typed}
              onTypedChange={setTyped}
            />
          )}
        </Box>
      </DialogContent>
      <DialogActions sx={{ px: 3, py: 2, gap: 1.5, flexWrap: "wrap" }}>
        {canEdit && (
          <TextField
            size="small"
            label="Change note"
            helperText="Optional"
            value={changeNote}
            onChange={(e) => setChangeNote(e.target.value)}
            inputProps={{
              maxLength: 500,
              "data-testid": "org-config-change-note",
            }}
            sx={{ flex: 1, minWidth: 220, mr: "auto" }}
          />
        )}
        {/* Why Save is off. It is in the page before a sentence comes, so that
            a screen reader says the sentence: Save itself cannot be reached. */}
        <Box
          role="status"
          sx={{
            minWidth: 0,
            mr: "auto",
            "&:empty": { position: "absolute" },
            "& > *": { display: "block" },
          }}
        >
          {canEdit && budgetAlert.blocksSave && (
            <Typography id={alertErrorId} variant="caption" color="error.main">
              {budgetAlert.showLegacyAlert
                ? "Fix the alert threshold in Budgets."
                : "Turn budgets back on to fix the alert threshold."}
            </Typography>
          )}
          {canEdit && unfinished && (
            <Typography id={unfinishedId} variant="caption" color="error.main">
              {unfinished}
            </Typography>
          )}
        </Box>
        {canEdit && !budgetAlert.blocksSave && guardrailCredentialsInvalid && (
          <Alert
            severity="error"
            data-testid="org-config-guardrail-missing-credentials"
            sx={{ mx: 3, mb: 1.5 }}
          >
            Configure required credentials before saving:{" "}
            {missingGuardrailCredentials
              .map((item) => `${item.label} (${item.missingLabels.join(", ")})`)
              .join("; ")}
            .
          </Alert>
        )}
        <Button
          variant={canEdit ? "text" : "outlined"}
          color={canEdit ? "inherit" : "primary"}
          onClick={handleClose}
          disabled={closeBlocked}
          aria-disabled={draftOpen || undefined}
          aria-describedby={draftOpen ? draftNoticeId : undefined}
          sx={{
            ...draftBlockedControlSx,
            flexShrink: 0,
          }}
        >
          {canEdit ? "Cancel" : "Close"}
        </Button>
        {canEdit && (
          <Button
            variant="contained"
            color="primary"
            onClick={handleSave}
            aria-describedby={
              [
                budgetAlert.blocksSave && alertErrorId,
                unfinished && unfinishedId,
              ]
                .filter(Boolean)
                .join(" ") || undefined
            }
            sx={{ flexShrink: 0 }}
            disabled={
              budgetAlert.blocksSave ||
              guardrailCredentialsInvalid ||
              Boolean(unfinished) ||
              isSaving ||
              admissionBusy ||
              applyBusy ||
              (Boolean(receipt) && !dirty)
            }
            startIcon={isSaving ? <CircularProgress size={16} /> : null}
          >
            {isSaving ? "Saving..." : "Save and activate"}
          </Button>
        )}
      </DialogActions>
      <ConfirmDialog
        open={asksToClose}
        title="Discard your changes?"
        message="What you changed in this window and did not save is lost."
        confirmLabel="Discard changes"
        cancelLabel="Keep editing"
        confirmColor="error"
        onClose={() => setAsksToClose(false)}
        onConfirm={() => {
          setAsksToClose(false);
          onClose();
        }}
      />
      <ConfirmDialog
        open={asksLogDeletion}
        title={`Delete gateway logs older than ${logDeletion?.days} days?`}
        message={[
          logDeletion?.oldest &&
            `The oldest log is from ${fDate(logDeletion.oldest)}.`,
          `Everything older than ${logDeletion?.days} days is deleted in the next night, and every night after it.`,
          "Deleted logs cannot be brought back. Spend totals are kept.",
        ]
          .filter(Boolean)
          .join(" ")}
        confirmLabel="Save and delete logs"
        confirmColor="error"
        onClose={() => setAsksLogDeletion(false)}
        onExited={() => setLogDeletion(null)}
        onConfirm={() => {
          setAsksLogDeletion(false);
          save();
        }}
      />
    </ClosableDialog>
  );
};

// Remount the draft, receipt and in-flight callbacks together on a scope
// change, while retaining them across explicit close/reopen in the same scope.
export default function OrgConfigEditor(props) {
  const {
    gatewayId,
    isLoading: gatewaysLoading,
    managedOffered,
    refreshGateways,
  } = useGatewayContext();
  const { currentOrganizationId } = useOrganization();
  const receipt = props.savedReceipt;
  const savedReceipt =
    receipt?.organizationId === currentOrganizationId &&
    receipt?.gatewayId === gatewayId
      ? receipt
      : null;
  return (
    <ScopedOrgConfigEditor
      key={JSON.stringify([currentOrganizationId, gatewayId])}
      {...props}
      savedReceipt={savedReceipt}
      gatewayId={gatewayId}
      onFindGateway={gatewayId || gatewaysLoading ? undefined : refreshGateways}
      managedOffered={managedOffered}
      currentOrganizationId={currentOrganizationId}
    />
  );
}
