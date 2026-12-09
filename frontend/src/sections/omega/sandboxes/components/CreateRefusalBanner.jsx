import React, { useState } from "react";
import { isCancelledError } from "@tanstack/react-query";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";

import {
  capsCanOffer,
  settingsOfferFor,
  useSandboxSettings,
  useScope,
} from "../api/queries";
import { checkFailureCause, formatCheckedAt } from "../lib/offStateCopy";
import {
  createRefusalCopy,
  refusalCheckResult,
  refusalRequestText,
  workspaceRefusalRequestText,
} from "../lib/offerCopy";
import {
  COPY_ACTIONS,
  DEPLOYMENT_ADMIN,
  WORKSPACE_ADMIN,
} from "../lib/recipients";
import { sizeChoices, templateChoices } from "../lib/settingsForm";
import {
  CheckAgain,
  CheckResult,
  CopyRequest,
  RequestPreview,
  focusRing,
  useWorkspaceName,
} from "./OffActions";

const SECTION_NAMES = { sizes: "Sizes", templates: "Templates" };
const copyMeasure = { maxWidth: "70ch", overflowWrap: "anywhere" };
const actionsLayout = {
  mt: 1,
  display: "flex",
  flexDirection: { xs: "column", sm: "row" },
  flexWrap: "wrap",
  alignItems: { xs: "stretch", sm: "center" },
  gap: 1,
};

function runnableLabels(field, caps, settings, canOffer) {
  if (!canOffer) return [];
  const view = settings.isSuccess ? settings.data : null;
  const isSize = field === "size";
  // Match the cards' deployment-level choices when the Settings read is known.
  // A template waiting for a size is selectable there but can't run as-is.
  const choices = view?.operator
    ? isSize
      ? sizeChoices(view)
      : templateChoices(view)
    : (isSize ? caps?.sizes : caps?.templates)?.map((item) => ({
        ...item,
        selectable: item.available || item.refusedBy === "workspace",
      }));
  return (choices ?? [])
    .filter(
      (item) =>
        item.selectable &&
        (item.available ||
          (item.refusedBy !== "size" &&
            !item.reason?.startsWith("Needs at least"))),
    )
    .map((item) => (isSize ? item.label : item.name) || item.id);
}

function refusalIdentity({ field, code, reason }) {
  return JSON.stringify([field, code, reason]);
}

function refusalKey(
  refusal,
  { canEdit, canOffer, kept, stored, runnable, runnableNames },
) {
  return JSON.stringify([
    refusalIdentity(refusal),
    Boolean(canEdit),
    Boolean(canOffer),
    (kept ?? []).map(({ id, label, reason }) => [id, label, reason]),
    stored,
    runnable,
    runnableNames,
  ]);
}

/** Identify the refusal in the completed reads, not the currently cached one. */
function checkedRefusalKey(result, inSettings) {
  if (!result?.isSuccess || result.isFetching) return null;
  const caps = result.data?.caps;
  const refusal = caps?.createRefusal;
  if (!refusal) return null;
  const settings = inSettings ? result : result.settingsResult;
  if (!settings || settings.cancelled || settings.isFetching) return null;
  const { field } = refusal;
  const offer = settingsOfferFor(field, caps, settings);
  return refusalKey(refusal, {
    ...offer,
    canEdit: inSettings ? result.data.canEdit : caps.settings?.canEdit,
    runnable: inSettings ? undefined : capsCanOffer(caps, field),
    runnableNames: runnableLabels(field, caps, settings, offer.canOffer),
  });
}

/** A member can confirm a refusal from the list when Settings denies access. */
function isSettingsAccessDenied(error) {
  return (
    error?.status === 403 &&
    (!error.code ||
      error.code === "role_forbidden" ||
      error.code === "forbidden")
  );
}

function failedCheckResult(answer, { inSettings, canEdit, at }) {
  const settings = answer?.settingsResult;
  // Superseded reads aren't evidence, but don't discard a failure from the
  // other read in the same check.
  const listFailed = answer?.isError && !answer.cancelled;
  const settingsFailed = settings?.isError && !settings.cancelled;
  if (!listFailed && !settingsFailed) return null;
  if (!listFailed && !canEdit && isSettingsAccessDenied(settings.error))
    return null;
  const error = listFailed ? answer.error : settings.error;
  const {
    attempt = "Tried the sandbox service",
    cause,
    next,
  } = checkFailureCause(error, { inSettings: inSettings || !listFailed });
  return {
    title: "Couldn't confirm availability",
    checked: `${attempt} on ${formatCheckedAt(at)}.`,
    cause,
    next,
  };
}

/** A settings button or a quiet external docs link. */
export function RefusalAction({
  label,
  href,
  onClick,
  testId,
  primary = true,
}) {
  return href ? (
    <Link
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      variant="s2"
      color="text.secondary"
      underline="always"
      data-testid={testId}
      sx={{ mt: 1, display: "inline-flex", alignItems: "center", gap: 0.5 }}
    >
      {label}
      <Iconify
        icon="solar:arrow-right-up-linear"
        width={14}
        aria-hidden="true"
      />
    </Link>
  ) : (
    <Button
      variant={primary ? "contained" : "outlined"}
      size="small"
      onClick={onClick}
      disableRipple
      data-testid={testId}
      sx={focusRing}
    >
      {label}
    </Button>
  );
}

RefusalAction.propTypes = {
  label: PropTypes.string.isRequired,
  href: PropTypes.string,
  onClick: PropTypes.func,
  testId: PropTypes.string,
  primary: PropTypes.bool,
};

function RefusalCheckActions({
  request,
  copyAction,
  refusal,
  copy,
  canEdit,
  primary,
  onCheckAgain,
  checkKey,
  inSettings,
}) {
  const [checked, setChecked] = useState(null);
  // A failed Settings read can change what actions the banner offers via the
  // list fallback, but it hasn't confirmed a new finding about the refusal.
  const matches =
    checked &&
    checked.key === (checked.failure ? refusalIdentity(refusal) : checkKey);
  // The completed read can reach this component before its data reaches the
  // banner. Wait for a match, then retire that result if a later read replaces it.
  if (matches && !checked.shown) setChecked({ ...checked, shown: true });
  if (checked?.shown && !matches) setChecked(null);

  const checkAgain = async () => {
    let answer;
    try {
      answer = await onCheckAgain();
    } catch (error) {
      answer = { isError: true, cancelled: isCancelledError(error), error };
    }
    const at = Date.now();
    const failure = failedCheckResult(answer, { inSettings, canEdit, at });
    if (failure) {
      const found = answer.isSuccess
        ? answer.data?.caps?.createRefusal
        : refusal;
      if (found) setChecked({ key: refusalIdentity(found), failure });
    } else {
      // A confirmed result belongs to the completed pair, even if the
      // Settings or list update temporarily hides the button.
      const key = checkedRefusalKey(answer, inSettings);
      if (key) setChecked({ key, at });
    }
    return answer;
  };
  const result = matches
    ? checked.failure ??
      refusalCheckResult({
        field: refusal.field,
        names: copy.names,
        canEdit,
        at: checked.at,
        restricted: copy.restricted,
        cause: copy.cause,
        workspaceStep: copy.section === "docs" ? undefined : copy.next,
      })
    : null;
  return (
    <>
      {(request || onCheckAgain) && (
        <Box sx={actionsLayout}>
          {request && (
            <CopyRequest
              key={copyAction.label}
              {...copyAction}
              contained={primary}
              request={() => request}
            />
          )}
          {onCheckAgain && (
            <CheckAgain
              onCheckAgain={checkAgain}
              onChecking={() => setChecked(null)}
              onChecked={() => {}}
            />
          )}
        </Box>
      )}
      {result && (
        <Box sx={{ mt: 1 }}>
          <CheckResult result={result} testId="sandbox-refusal-check-result" />
        </Box>
      )}
    </>
  );
}

RefusalCheckActions.propTypes = {
  request: PropTypes.string,
  copyAction: PropTypes.shape({
    label: PropTypes.string.isRequired,
    toast: PropTypes.string.isRequired,
  }).isRequired,
  refusal: PropTypes.object.isRequired,
  copy: PropTypes.shape({
    section: PropTypes.string.isRequired,
    next: PropTypes.string.isRequired,
    names: PropTypes.arrayOf(PropTypes.string).isRequired,
    restricted: PropTypes.bool.isRequired,
    cause: PropTypes.string,
  }).isRequired,
  canEdit: PropTypes.bool.isRequired,
  primary: PropTypes.bool.isRequired,
  onCheckAgain: PropTypes.func,
  checkKey: PropTypes.string,
  inSettings: PropTypes.bool.isRequired,
};

/** Why creation is blocked, and what this reader can do without guessing. */
export default function CreateRefusalBanner({
  refusal,
  caps,
  canEdit = false,
  canOffer = false,
  inSettings = false,
  kept,
  stored = null,
  runnable,
  onSection,
  onCheckAgain,
  retrySettings = false,
  primary = true,
  id,
  testId,
  actionTestId,
  sx,
}) {
  const scope = useScope();
  const workspaceName = useWorkspaceName();
  // The parent already reads Settings. Subscribe to that result without
  // sending a request of our own; list caps are the fallback for members.
  const settings = useSandboxSettings({ enabled: false });
  const field = refusal?.field;
  const runnableNames = runnableLabels(field, caps, settings, canOffer);
  const copy = createRefusalCopy(refusal, {
    canEdit,
    canOffer,
    inSettings,
    kept,
    stored,
    runnable,
    workspaceName,
    runnableNames,
  });
  if (!copy) return null;

  const deploymentOnly = copy.section === "docs";
  const recipient = deploymentOnly ? DEPLOYMENT_ADMIN : WORKSPACE_ADMIN;
  const copyAction = deploymentOnly
    ? COPY_ACTIONS.deploymentRequest
    : COPY_ACTIONS.workspaceRequest;
  const request = deploymentOnly
    ? refusalRequestText(workspaceName, field, copy)
    : !canEdit
      ? workspaceRefusalRequestText(workspaceName, field, runnableNames)
      : null;
  // The Sizes card starts directly below this banner. Templates can be far
  // below the fold, so keep that shortcut (and the list's deep link).
  const settingsAction =
    !deploymentOnly &&
    canEdit &&
    onSection &&
    (!inSettings || copy.section === "templates");
  const checkKey = refusalKey(refusal, {
    canEdit,
    canOffer,
    kept,
    stored,
    runnable,
    runnableNames,
  });

  return (
    <Alert
      severity="warning"
      id={id}
      data-testid={testId}
      sx={[
        { "& .MuiAlert-message": { width: 1, minWidth: 0 } },
        ...(Array.isArray(sx) ? sx : [sx]),
      ]}
    >
      <AlertTitle component="h2" variant="m1" sx={copyMeasure}>
        {copy.title}
      </AlertTitle>
      {copy.body && (
        <Typography component="p" typography="s2" sx={copyMeasure}>
          {copy.body}
        </Typography>
      )}
      <Typography
        component="p"
        typography="s2"
        sx={{ ...copyMeasure, mt: copy.body ? 0.5 : 0 }}
      >
        {copy.line}
      </Typography>
      {request && (
        <Box sx={{ mt: 1 }}>
          <RequestPreview recipient={recipient} text={request} />
        </Box>
      )}
      {settingsAction && (
        <Box sx={actionsLayout}>
          <RefusalAction
            label={
              inSettings
                ? `Go to ${SECTION_NAMES[copy.section]}`
                : "Open sandbox settings"
            }
            onClick={() => onSection(copy.section)}
            testId={actionTestId}
            primary={primary}
          />
        </Box>
      )}
      <RefusalCheckActions
        key={scope}
        request={request}
        copyAction={copyAction}
        refusal={refusal}
        copy={copy}
        canEdit={canEdit}
        primary={primary}
        onCheckAgain={
          deploymentOnly || retrySettings ? onCheckAgain : undefined
        }
        checkKey={checkKey}
        inSettings={inSettings}
      />
      {deploymentOnly && (
        <RefusalAction
          label="Learn more"
          href={SELF_HOST_DOCS}
          testId={canEdit ? actionTestId : undefined}
        />
      )}
    </Alert>
  );
}

CreateRefusalBanner.propTypes = {
  /** caps.createRefusal: `{ field, code, reason }`. */
  refusal: PropTypes.object,
  /** List caps provide names when a member cannot read Settings. */
  caps: PropTypes.object,
  canEdit: PropTypes.bool,
  /** Whether the refused card has something a workspace admin can offer. */
  canOffer: PropTypes.bool,
  inSettings: PropTypes.bool,
  /** Stored items that can't run, as the Settings card shows them. */
  kept: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      label: PropTypes.string,
      reason: PropTypes.string,
    }),
  ),
  /** How many items the stored offer names (null when unknown). */
  stored: PropTypes.number,
  /** Caps list something runnable, for the title while Settings loads. */
  runnable: PropTypes.bool,
  onSection: PropTypes.func,
  onCheckAgain: PropTypes.func,
  /** A required Settings read failed before the list could confirm the refusal. */
  retrySettings: PropTypes.bool,
  /** The list defers the primary styling to the modal drawer while open. */
  primary: PropTypes.bool,
  id: PropTypes.string,
  testId: PropTypes.string,
  actionTestId: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array, PropTypes.func]),
};
