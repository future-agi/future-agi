import { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  Paper,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { isPendingSaveTimeout } from "../../hooks/usePendingSave";
import ConfirmDialog from "../../components/ConfirmDialog";
import AdmissionPolicyForm from "./AdmissionPolicyForm";
import AdmissionPolicySummary from "./AdmissionPolicySummary";
import useAdmissionKeys from "./useAdmissionKeys";
import { listedKeyNames, policyKeyReferences } from "./keyLabels";
import useAdmissionPolicy, { LEDGER_MESSAGE } from "./useAdmissionPolicy";
import { DEACTIVATE_MESSAGE, DEACTIVATE_TITLE } from "./capsWording";
import {
  admissionDraft,
  admissionError,
  admissionPayload,
  admissionStatus,
  bindingReport,
  policyRevision,
  readPolicy,
} from "./admissionPolicy";

function DraftNavigationNotice({ id, onDiscard, disabled }) {
  const message = useRef(null);
  useEffect(() => {
    message.current?.focus();
  }, []);

  return (
    <Stack
      direction={{ xs: "column", sm: "row" }}
      alignItems={{ xs: "flex-start", sm: "center" }}
      gap={1}
    >
      <Typography
        ref={message}
        id={id}
        tabIndex={-1}
        variant="s1"
        sx={{
          "&:focus": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 2,
          },
        }}
      >
        Activate this draft or discard it before switching tabs or closing the
        editor.
      </Typography>
      <Button
        variant="outlined"
        onClick={onDiscard}
        disabled={disabled}
        sx={{ flexShrink: 0, minBlockSize: { xs: 44, sm: 0 } }}
      >
        Discard draft
      </Button>
    </Stack>
  );
}
DraftNavigationNotice.propTypes = {
  id: PropTypes.string,
  onDiscard: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

function ScopedEditor({
  organizationId,
  canEdit,
  blocked,
  onApplied,
  onRead,
  onActivityChange,
  draftNoticeId,
}) {
  const policy = useAdmissionPolicy(organizationId, canEdit, onApplied, onRead);
  const [draft, setDraft] = useState(null);
  const draftOpen = Boolean(draft);
  const editButtonRef = useRef(null);
  const restoreEditFocus = useRef(false);
  useEffect(() => {
    if (!draftOpen && restoreEditFocus.current) {
      restoreEditFocus.current = false;
      editButtonRef.current?.focus();
    }
  }, [draftOpen]);
  const discardDraft = () => {
    restoreEditFocus.current = true;
    setDraft(null);
  };
  // The revision the draft started from. A reload must not silently rebase it
  // on someone else's changes, or activating could overwrite the new policy.
  const [basis, setBasis] = useState(0);
  const revision = policyRevision(policy.config);
  const policyChanged =
    draftOpen && !policy.loading && !policy.error && revision !== basis;
  const [confirm, setConfirm] = useState(false);
  useEffect(() => {
    onActivityChange?.({ draftOpen, saving: policy.saving });
    return () => onActivityChange?.(null);
  }, [draftOpen, policy.saving, onActivityChange]);
  const reload = () => {
    if (policy.saving || policy.loading) return;
    setConfirm(false);
    policy.reload();
  };
  const status = admissionStatus(policy.error);
  const denied = [401, 403].includes(status);
  const serverUnavailable = status >= 500 && status < 600;
  const draftReloadFailed =
    draftOpen && !policy.ledgerRefused && serverUnavailable;
  // A ledger refusal confirms that nothing was saved. Keep that local draft
  // and the refusal reason even if the follow-up read fails without a status.
  // An authorization failure still hides the draft, and no failed read can
  // enable Activate.
  const hideDraft =
    denied ||
    (policy.error &&
      !policy.ledgerRefused &&
      !serverUnavailable &&
      !isPendingSaveTimeout(policy.error));
  // Resolve saved references for all readers, using only keys the API lets
  // them list. If the key list is unavailable, keep the generic labels.
  const policyKeyIds = policy.error
    ? []
    : policyKeyReferences(readPolicy(policy.config));
  const keys = useAdmissionKeys(
    organizationId,
    !hideDraft && ((canEdit && draftOpen) || policyKeyIds.length > 0),
  );
  const report = draft ? bindingReport(draft, policy.config, keys) : null;
  const keyNames = listedKeyNames(keys.keys);
  const acknowledged = !report?.needsAck || draft.ack === report.signature;
  let validation = "";
  if (draft) {
    try {
      admissionPayload(policy.config, draft, true);
    } catch (error) {
      validation = error.message;
    }
  }
  // Backend precedence over every stored spelling: a run-only alias policy
  // is configured, and can be deactivated.
  const { configured, enabled, agentCaps, keyCaps, runCeiling } = readPolicy(
    policy.config,
  );
  // Nothing to list: the action that adds caps sits in the empty tile, and
  // the row of actions under the policy is not shown.
  const nothingListed =
    agentCaps.length + keyCaps.length === 0 && runCeiling === null;
  // Without the gateway's spend ledger only switching daily caps on is
  // blocked: its control stays shown, disabled, with the reason beside it.
  // Edits to caps already on and deactivation stay available.
  // A failed or pending read is not evidence that the ledger is unavailable.
  // A refusal from a write is evidence, even if its follow-up read failed.
  const ledgerBlocksOn =
    policy.ledger !== "ready" &&
    !enabled &&
    (policy.ledgerRefused || (!policy.loading && !policy.error));
  const canActivate =
    draftOpen &&
    !policy.loading &&
    !policy.error &&
    !policyChanged &&
    !validation &&
    !report.loading &&
    acknowledged &&
    !blocked &&
    !ledgerBlocksOn;
  const save = async (activate) => {
    if (!canEdit || blocked || policy.saving) return;
    // The button is disabled in these cases; refuse here too so no stale
    // handler can write a draft that was not validated and acknowledged.
    if (activate && !canActivate) return;
    const submitted = draft;
    const submittedBasis = policyRevision(policy.config);
    setDraft(null);
    setConfirm(false);
    const refused = await policy.save(submitted, activate);
    // Refused for the spend ledger, so nothing was saved: the draft comes
    // back, unless the read after it shows the policy changed meanwhile. A
    // failed read shows no change, so the edits stay; Activate stays off.
    if (
      submitted &&
      refused &&
      (refused.current === undefined ||
        policyRevision(refused.current) === submittedBasis)
    ) {
      setBasis(submittedBasis);
      setDraft(submitted);
    }
  };
  // Say what the read couldn't do without exposing server details. For a
  // draft reload, put Retry where the Reload control was, below the form.
  const readError = denied ? (
    <Alert severity="error" data-testid="admission-denied">
      Access denied. {admissionError(policy.error)}
    </Alert>
  ) : (
    <Alert
      severity="error"
      data-testid="admission-error"
      action={
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={reload}
          disabled={policy.saving}
          sx={{ minBlockSize: { xs: 44, sm: 32 }, whiteSpace: "nowrap" }}
        >
          {draftReloadFailed ? "Retry" : "Try again"}
        </Button>
      }
    >
      {draftReloadFailed
        ? "A server error prevented reloading the admission policy. Your draft is still here."
        : isPendingSaveTimeout(policy.error)
          ? draftOpen
            ? policy.error.message
            : "The server did not reply. Try again."
          : "Couldn't load the admission policy for this organization. Check the organization you have selected, then try again."}
    </Alert>
  );
  // One notice, beside the action blocked: Activate in an open draft, else
  // the button that opens one.
  const ledgerNoticeId = useId();
  const ledgerNotice = (
    <Alert
      severity="info"
      id={ledgerNoticeId}
      data-testid="admission-ledger-notice"
    >
      {LEDGER_MESSAGE}
    </Alert>
  );
  const noticeBesideActivate = canEdit && Boolean(draft) && ledgerBlocksOn;
  const actionInTile = canEdit && !draft && nothingListed && !configured;
  // In the empty tile the reason goes under its action, as the tile's own
  // line, not as a callout below the tile.
  const reasonInTile = actionInTile && ledgerBlocksOn;
  const editButton = (
    <Button
      ref={editButtonRef}
      data-testid="admission-edit"
      // Secondary, outlined, in the tile as under a policy: the footer's
      // Save and activate stays the one filled primary on the screen.
      variant="outlined"
      sx={actionInTile ? { minHeight: 32, borderRadius: "6px" } : undefined}
      disabled={blocked || policy.saving || ledgerBlocksOn}
      aria-describedby={ledgerBlocksOn ? ledgerNoticeId : undefined}
      onClick={() => {
        setBasis(revision);
        setDraft(admissionDraft(policy.config));
      }}
    >
      {configured ? "Edit and activate caps" : "Create activation draft"}
    </Button>
  );
  const draftNavigation = canEdit && draftOpen && (
    <DraftNavigationNotice
      id={draftNoticeId}
      onDiscard={discardDraft}
      disabled={policy.saving}
    />
  );
  const form = canEdit && draft && (
    <AdmissionPolicyForm
      draft={draft}
      onChange={setDraft}
      busy={blocked || policy.saving}
      revision={basis}
      validation={
        policyChanged
          ? "The saved policy changed. Review your edits, then discard this draft and start from the current policy."
          : validation
      }
      canActivate={canActivate}
      activationNotice={noticeBesideActivate ? ledgerNotice : null}
      report={report}
      keys={keys}
      keyNames={keyNames}
      policyKeyIds={policyKeyIds}
      onReloadKeys={keys.reload}
      onActivate={() => save(true)}
      onCancel={discardDraft}
      discardDisabled={policy.saving}
      navigationNotice={draftNavigation}
    />
  );
  return (
    <Stack spacing={2}>
      {policy.notice && (
        <Alert severity={policy.notice.severity} data-testid="admission-notice">
          {policy.notice.text}
        </Alert>
      )}
      {policy.loading && (!draftOpen || policy.config === undefined) ? (
        <Stack
          data-testid="admission-loading"
          role="status"
          aria-label="Loading admission policy"
        >
          <Skeleton height={80} />
          <Typography variant="body2">
            Loading current admission policy…
          </Typography>
        </Stack>
      ) : policy.error ? (
        draftReloadFailed ? null : (
          readError
        )
      ) : (
        <>
          <AdmissionPolicySummary
            config={policy.config}
            keyNames={keyNames}
            canEdit={canEdit}
            emptyAction={actionInTile ? editButton : null}
            emptyActionDisabledReason={
              reasonInTile ? (
                <span id={ledgerNoticeId} data-testid="admission-ledger-notice">
                  {LEDGER_MESSAGE}
                </span>
              ) : null
            }
          />
          {ledgerBlocksOn &&
            !noticeBesideActivate &&
            !reasonInTile &&
            ledgerNotice}
          {/* A plain line, not a second callout under the policy's one; the
              empty tile already says who can set caps. */}
          {!canEdit && !nothingListed && (
            <Typography variant="body2" color="text.secondary">
              Only an Owner or Admin can activate, edit or deactivate admission
              caps. This policy is read-only.
            </Typography>
          )}
          {blocked && canEdit && (
            <Alert severity="warning">
              Save or discard your changes to budgets or routing before
              activating admission caps. No unsaved settings are included in
              this activation.
            </Alert>
          )}
          {canEdit && !draft && !actionInTile && (
            <Stack direction="row" gap={1} flexWrap="wrap">
              {editButton}
              {configured && (
                <Button
                  variant="outlined"
                  data-testid="admission-deactivate"
                  color="error"
                  disabled={blocked || policy.saving}
                  onClick={() => setConfirm(true)}
                >
                  Turn off daily caps
                </Button>
              )}
            </Stack>
          )}
          {canEdit && configured && (
            <Typography variant="body2" color="text.secondary">
              Turning off daily caps also removes the base per-run ceiling for
              new runs. Existing runs keep their stored limits, and other
              limits, including routing rollout ceilings, still apply. Spend and
              first-activation records are not reset. The change uses the
              displayed revision; a stale revision is refused.
            </Typography>
          )}
        </>
      )}
      {hideDraft ? draftNavigation : form}
      {draftReloadFailed && readError}
      {/* A failed read has its own retry action in the error notice. */}
      {!(policy.error && !denied) && (
        <Button
          variant="outlined"
          size="small"
          sx={{ alignSelf: "flex-start", minBlockSize: { xs: 44, sm: 32 } }}
          onClick={reload}
          disabled={policy.saving || policy.loading}
        >
          {policy.loading && draftOpen
            ? "Reloading admission policy…"
            : "Reload admission policy"}
        </Button>
      )}
      <ConfirmDialog
        open={confirm && canEdit}
        onClose={() => setConfirm(false)}
        onConfirm={() => save(false)}
        isLoading={confirm && (policy.saving || blocked)}
        title={DEACTIVATE_TITLE}
        confirmLabel="Turn off daily caps"
        showClose
        message={DEACTIVATE_MESSAGE}
      />
    </Stack>
  );
}
ScopedEditor.propTypes = {
  organizationId: PropTypes.string.isRequired,
  canEdit: PropTypes.bool.isRequired,
  blocked: PropTypes.bool,
  onApplied: PropTypes.func,
  onRead: PropTypes.func,
  onActivityChange: PropTypes.func,
  draftNoticeId: PropTypes.string,
};

export default function AdmissionCapEditor({ panelRef, headingRef, ...props }) {
  const { currentOrganizationId } = useOrganization();
  const { canEdit } = useGatewayAdmin();
  return (
    <Paper
      ref={panelRef}
      variant="outlined"
      sx={{ p: 2, mb: 3 }}
      data-testid="admission-cap-policy"
    >
      <Typography
        ref={headingRef}
        tabIndex={-1}
        component="h3"
        variant="subtitle1"
        fontWeight="600"
        sx={{ mb: 0.5 }}
      >
        Admission cap activation
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Review admission caps for this organization. If this gateway may not
        enforce budgets, a note at the top of this tab says so.
      </Typography>
      {currentOrganizationId ? (
        <ScopedEditor
          key={`${currentOrganizationId}:${canEdit}`}
          organizationId={String(currentOrganizationId)}
          canEdit={canEdit}
          {...props}
        />
      ) : (
        <Alert severity="info">
          Select an organization to read its admission policy.
        </Alert>
      )}
    </Paper>
  );
}

AdmissionCapEditor.propTypes = {
  panelRef: PropTypes.object,
  headingRef: PropTypes.object,
};
