import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import MetricStrip from "src/components/metric-strip";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayDetailDrawer } from "../../components/frame";
import CopyReferenceButton from "../../components/CopyReferenceButton";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import ConfirmDialog from "../../components/ConfirmDialog";
import { KIND_LABELS, STAGE_LABELS } from "../catalog";
import {
  formIsComplete,
  formValuesFor,
  storedActionOf,
} from "../catalog/rule-model";
import { incompleteReason } from "../catalog/form-model";
import CheckForm from "./CheckForm";
import { isSavedButNotApplied } from "../../providers/hooks/useGatewayConfig";
import { saveErrorMessage } from "../../hooks/useConfigPatch";
import { exampleForCheck } from "../test/examples";
import { EMPTY } from "../../utils/formatters";

// Where the gateway runs the check. It never receives a stage saved with a
// rule: an organization's check runs where its type runs.
const STAGE_SENTENCE = {
  request: "Reads the request, before the model is called.",
  // Blocking answer checks hold the stream until their checks complete.
  response:
    "Reads the model's answer. A block refuses it with a 403; streamed answers are held until blocking checks pass.",
};
// While the gateway runs no check, where it would run, and no refusal.
const STAGE_SENTENCE_WHEN_OFF = {
  request: STAGE_SENTENCE.request,
  response: "Reads the model's answer.",
};

const loadingValue = <Skeleton width={40} aria-label="Loading" />;

/**
 * One check's settings, opened from its row (`row`) or from the catalog
 * (`meta` with no row: a new rule). `onSave(form, intent?)` and `onRemove()`
 * return promises; the drawer closes when they resolve. Only the Rules host
 * opts into `allowTry` and handles the optional { tryAfterSave: true } intent.
 * `activity`, when given, is the same rule's current row: the 7-day stats
 * are read from it, so they follow a read that settles after the drawer
 * opened, while `row` (and the form and save bound to it) stays as opened.
 */
export default function RuleDrawer({
  open,
  meta,
  row,
  activity,
  onClose,
  onSave,
  onRemove,
  onRetryStats,
  draft = false,
  asMap = false,
  canEdit = true,
  canRemove = true,
  enforced = true,
  allowTry = false,
}) {
  const isNew = !row;
  const label = row?.label || meta?.label || row?.id || "";
  const [values, setValues] = useState(null);
  const [busy, setBusy] = useState(false);
  const [unapplied, setUnapplied] = useState(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const saving = useRef(false);
  const sessionRef = useRef(0);
  const hasSample = Boolean(exampleForCheck(row?.id || meta?.name));

  useEffect(() => {
    sessionRef.current += 1;
    if (!open) return;
    setValues(
      formValuesFor(
        meta,
        row?.check || null,
        (check) => storedActionOf(check, { asMap }),
        asMap ? 0 : 0.8,
      ),
    );
    setConfirmRemove(false);
    setBusy(false);
    saving.current = false;
    setUnapplied(null);
  }, [open, meta, row, asMap]);

  // A save the gateway did not apply was stored: the drawer stays open and
  // says so, as every gateway config dialog does. Completion is bound to the
  // drawer session that initiated it so switching rules never closes another
  // rule's drawer or drops its draft.
  const finish = (action) => {
    if (saving.current || readOnly) return;
    const session = sessionRef.current;
    saving.current = true;
    setBusy(true);
    setUnapplied(null);
    Promise.resolve()
      .then(action)
      .then(() => {
        if (sessionRef.current !== session) return;
        saving.current = false;
        setBusy(false);
        onClose();
      })
      .catch((err) => {
        if (sessionRef.current !== session) return;
        setUnapplied(
          isSavedButNotApplied(err)
            ? err.message
            : saveErrorMessage(err, "Could not save this rule."),
        );
        saving.current = false;
        setBusy(false);
      });
  };

  const handleClose = () => {
    if (busy) return;
    onClose();
  };

  const complete = values ? formIsComplete(meta, values) : false;
  const missing = values && !complete ? incompleteReason(meta, values) : null;
  const stage = row?.stage || meta?.stage || "request";
  const kind = row?.kind || meta?.kind || "custom";
  const stats = activity || row;
  const policyOwner = row?.policyOwner || null;
  const isPolicyOwned = Boolean(policyOwner);
  const readOnly = !canEdit || isPolicyOwned;
  const policyHref = policyOwner?.id
    ? `${paths.dashboard.gateway.guardrails.policies}?policy=${encodeURIComponent(policyOwner.id)}`
    : paths.dashboard.gateway.guardrails.policies;

  // One layer at a time (D4): the drawer steps aside while the confirm shows,
  // and comes back on Cancel. The confirm is a sibling, not inside the drawer.
  return (
    <>
      <GatewayDetailDrawer
        open={open && !confirmRemove}
        onClose={handleClose}
        title={label}
        subtitle={`${KIND_LABELS[kind]} check · ${STAGE_LABELS[stage]}`}
        width={480}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
          <Box>
            <Typography typography="s1" color="text.primary">
              {row?.description || meta?.description}
            </Typography>
            <Typography typography="s2" color="text.secondary">
              {(enforced ? STAGE_SENTENCE : STAGE_SENTENCE_WHEN_OFF)[stage]}
            </Typography>
          </Box>

          {row && !draft && (
            <Box role="group" aria-label="Rule activity, last 7 days">
              <MetricStrip
                size="sm"
                items={[
                  {
                    key: "matches",
                    label: "Matches (7d)",
                    value:
                      stats.statsState === "error"
                        ? EMPTY
                        : stats.statsState === "loading"
                          ? loadingValue
                          : stats.triggers,
                  },
                  {
                    key: "blocked",
                    label: "Blocked",
                    value:
                      stats.statsState === "error"
                        ? EMPTY
                        : stats.statsState === "loading"
                          ? loadingValue
                          : stats.blocked,
                  },
                  {
                    key: "accuracy",
                    label: "Feedback accuracy",
                    value:
                      stats.feedbackState === "error"
                        ? EMPTY
                        : stats.feedbackState === "loading"
                          ? loadingValue
                          : stats.accuracy === null
                            ? "No reviews"
                            : `${Math.round(stats.accuracy)}%`,
                  },
                ]}
              />
            </Box>
          )}
          {row &&
            !draft &&
            (stats.statsState === "error" ||
              stats.feedbackState === "error") && (
              <Alert
                severity="error"
                action={
                  onRetryStats ? (
                    <Button
                      variant="outlined"
                      color="inherit"
                      size="small"
                      onClick={onRetryStats}
                    >
                      Try again
                    </Button>
                  ) : undefined
                }
              >
                Rule activity could not be loaded.
              </Alert>
            )}

          {isPolicyOwned && (
            <Alert severity="info" data-testid="policy-owned-guardrail-notice">
              {policyOwner.name
                ? `This guardrail is managed by policy "${policyOwner.name}" and is read-only here.`
                : "This guardrail is managed by a policy and is read-only here."}
              {canEdit && (
                <>{" "}
                  <Link
                    color="text.link"
                    underline="hover"
                    component={RouterLink}
                    href={policyHref}
                  >
                    {policyOwner.name
                      ? `Edit ${policyOwner.name}`
                      : "Edit owning policy"}
                  </Link>
                </>
              )}
            </Alert>
          )}

          {values && (
            <CheckForm
              meta={meta}
              checkName={row?.id || meta?.name}
              values={values}
              onChange={setValues}
              disabled={busy || readOnly}
              enforced={enforced}
              check={row?.check || null}
            />
          )}

          {row && !draft && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 2,
                flexWrap: "wrap",
              }}
            >
              <Link
                color="text.link"
                underline="hover"
                component={RouterLink}
                href={`${paths.dashboard.gateway.guardrails.logs}?rule=${encodeURIComponent(row.id)}`}
                typography="s2"
              >
                Requests it matched
              </Link>
              <Link
                color="text.link"
                underline="hover"
                component={RouterLink}
                href={paths.dashboard.gateway.guardrails.playground}
                typography="s2"
              >
                Try a prompt
              </Link>
              {row.ruleName && (
                // The stored id is copied for a log search or a support
                // request, never shown as the rule's name.
                <CopyReferenceButton
                  value={row.ruleName}
                  sx={{ ml: "auto", py: 0 }}
                />
              )}
            </Box>
          )}

          {unapplied && <Alert severity="warning">{unapplied}</Alert>}

          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              pt: 1,
              borderTop: "1px solid",
              borderColor: "divider",
              flexWrap: "wrap",
            }}
          >
            {row && onRemove && !isPolicyOwned && (
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="outlined"
                  color="inherit"
                  disabled={busy || !canEdit || !canRemove}
                  onClick={() => setConfirmRemove(true)}
                >
                  Remove
                </Button>
              </GatewayAdminOnly>
            )}
            <Box sx={{ flex: 1 }} />
            {row && onRemove && !canRemove && !isPolicyOwned && (
              <Typography typography="s3" color="text.secondary">
                Managed by a policy — remove from the Policies tab.
              </Typography>
            )}
            {missing && !isPolicyOwned && (
              <Typography typography="s2" color="text.secondary" role="status">
                {missing}
              </Typography>
            )}
            {
              <>
                <Button onClick={handleClose} disabled={busy}>
                  {isPolicyOwned ? "Close" : "Cancel"}
                </Button>
                {!isPolicyOwned && (
                  <GatewayAdminOnly allowed={canEdit}>
                    <Button
                      variant="contained"
                      color="primary"
                      disabled={busy || !complete || !canEdit}
                      onClick={() => finish(() => onSave(values))}
                    >
                      {draft ? "Apply" : isNew ? "Add check" : "Save"}
                    </Button>
                  </GatewayAdminOnly>
                )}
                {!isPolicyOwned && allowTry && !draft && hasSample && (
                  <GatewayAdminOnly allowed={canEdit}>
                    <Button
                      variant="outlined"
                      disabled={busy || !complete || !canEdit || !enforced}
                      onClick={() =>
                        finish(() => onSave(values, { tryAfterSave: true }))
                      }
                    >
                      Save &amp; try
                    </Button>
                  </GatewayAdminOnly>
                )}
              </>
            }
          </Box>
        </Box>
      </GatewayDetailDrawer>
      <ConfirmDialog
        open={confirmRemove}
        title="Remove rule?"
        message="Requests stop being checked by this rule once the gateway reloads."
        confirmLabel="Remove rule"
        confirmColor="error"
        showClose
        isLoading={busy}
        onClose={() => setConfirmRemove(false)}
        onConfirm={() => {
          setConfirmRemove(false);
          finish(onRemove);
        }}
      />
    </>
  );
}

RuleDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  meta: PropTypes.object,
  row: PropTypes.object,
  // The same rule's current row, for its 7-day stats only (see above).
  activity: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
  onRemove: PropTypes.func,
  onRetryStats: PropTypes.func,
  // In the org-config editor: edits only the draft, so no activity or links.
  draft: PropTypes.bool,
  // The section is stored as a checks map: a check stored without an action
  // or a threshold opens on what the gateway runs it at (log, 0).
  asMap: PropTypes.bool,
  // Owner or Admin (useGatewayAdmin): only they may save or remove a rule.
  canEdit: PropTypes.bool,
  // False for array-shaped policy-synced checks (removed on Policies tab).
  canRemove: PropTypes.bool,
  // False while the gateway runs no check (guardrails off in its config):
  // the drawer says so and promises no refusal.
  enforced: PropTypes.bool,
  // The host handles save-and-test navigation; draft hosts never opt in.
  allowTry: PropTypes.bool,
};
