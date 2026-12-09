import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useInRouterContext, useLocation } from "react-router-dom";

import { useHostUpdateAccess } from "src/api/hostUpdates/host-update-status";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";

import {
  DOCS_RETURN_HINT,
  HOST_HELP,
  OFF_HOST_ADMIN_NEXT,
  OFF_LINE_ADMIN,
  OFF_OLDER_SERVER_TITLE,
  OFF_SERVICE_ANSWER,
  offCheckResult,
  offDetailsText,
  offHostRequestText,
  offMemberLine,
  offReasonForMember,
  offReasonNext,
  offRequestText,
  offServiceRequestText,
  olderServerDetailsText,
  olderServerDiagnostic,
} from "../lib/offStateCopy";
import {
  COPY_ACTIONS,
  DEPLOYMENT_ADMIN,
  DEPLOYMENT_ADMIN_WHO,
  WORKSPACE_ADMIN,
  workspaceAdminWho,
} from "../lib/recipients";
import {
  CheckAgain,
  CheckResult,
  CopyRequest,
  RecoveryActions,
  RecoveryCheckResult,
  RecoveryPreview,
  RequestPreview,
  endIconGap,
  focusRing,
  recoveryBundleType,
  recoveryHelpType,
  useRecoveryFocusReturn,
  useWorkspaceName,
} from "./OffActions";
import OffDiagnostic from "./OffDiagnostic";

// The guide opens in a new tab; the pointer can still be over the primary on
// return. Keep the resting fill under it instead of the grey hover fill.
const restingFill = (theme) =>
  theme.palette.mode === "light"
    ? theme.palette.grey[800]
    : theme.palette.common.white;
const primarySx = (theme) => ({
  ...focusRing,
  ...endIconGap,
  backgroundColor: restingFill(theme),
  "&:hover": { backgroundColor: restingFill(theme), boxShadow: "none" },
});

const arrow = <Iconify icon="solar:arrow-right-up-linear" width={14} />;
const docsProps = {
  component: "a",
  href: SELF_HOST_DOCS,
  target: "_blank",
  rel: "noopener noreferrer",
  endIcon: arrow,
  size: "small",
  disableRipple: true,
};

function OpenUpdates() {
  const inRouter = useInRouterContext();
  return (
    <Button
      component={inRouter ? RouterLink : "a"}
      href={paths.dashboard.settings.updates}
      variant="contained"
      size="small"
      disableRipple
      sx={primarySx}
    >
      Open Updates
    </Button>
  );
}

function Handoff({ title, children }) {
  return (
    <Box component="details" sx={{ width: 1, textAlign: "left" }}>
      <Typography
        component="summary"
        variant="s2"
        color="text.secondary"
        sx={{ cursor: "pointer", width: "fit-content", mx: "auto" }}
      >
        {title}
      </Typography>
      <Box sx={{ mt: 1 }}>{children}</Box>
    </Box>
  );
}

Handoff.propTypes = {
  title: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
};

const iconTile = (icon) => (
  <Box
    sx={{
      width: 1,
      height: 1,
      display: "grid",
      placeItems: "center",
      borderRadius: 1,
      border: "1px solid",
      borderColor: "divider",
      color: "text.primary",
    }}
  >
    <Iconify icon={icon} width={20} />
  </Box>
);

/** The same answer and next step on the list, Settings, and a sandbox page. */
export default function SandboxesOffState({
  recovery,
  actionHelp,
  initialChecked,
  ...legacy
}) {
  if (recovery)
    return (
      <ResolvedOffState
        recovery={recovery}
        actionHelp={actionHelp}
        initialChecked={initialChecked}
        testId={legacy.testId}
      />
    );
  return <LegacyOffState {...legacy} />;
}

SandboxesOffState.propTypes = {
  recovery: recoveryBundleType,
  actionHelp: recoveryHelpType,
  initialChecked: PropTypes.string,
  testId: PropTypes.string,
};

function LegacyOffState(props) {
  const inRouter = useInRouterContext();
  return inRouter ? (
    <RoutedOffState {...props} />
  ) : (
    <OffStateAccess {...props} />
  );
}

function RoutedOffState(props) {
  const { pathname } = useLocation();
  return <OffStateAccess {...props} page={pathname} />;
}

function OffStateAccess(props) {
  const { authenticated } = useSafeAuthContext();
  const { isReady } = useOrganization();
  // Standalone and unsigned renders cannot use Updates. Use the same gate as
  // the real Updates page once the viewer has an organization session.
  return authenticated && isReady ? (
    <OffStateWithUpdatesAccess {...props} />
  ) : (
    <OffState {...props} />
  );
}

function OffStateWithUpdatesAccess(props) {
  const { allowed } = useHostUpdateAccess();
  return <OffState {...props} updatesAllowed={allowed} />;
}

function OffState({
  title,
  description,
  canEdit = false,
  hasReason = false,
  details = null,
  olderServer = null,
  onCheckAgain,
  getCheckOutcome,
  answerKey,
  testId,
  page,
  updatesAllowed = false,
}) {
  const name = useWorkspaceName();
  const [checked, setChecked] = useState(null);
  const [openedSetup, setOpenedSetup] = useState(false);
  const noHost = !hasReason && !olderServer;
  const canCheck = Boolean(canEdit && onCheckAgain);
  const canOpenUpdates = Boolean(canEdit && updatesAllowed);
  const matchesAnswer = checked?.answerKey === answerKey;
  // Refetch can finish before React renders its answer. Wait for the
  // matching answer once, then discard the finding if a later read changes it.
  if (checked) {
    if (matchesAnswer && !checked.shown)
      setChecked({ ...checked, shown: true });
    else if (
      !matchesAnswer &&
      (checked.shown || checked.startedFrom !== answerKey)
    )
      setChecked(null);
  }
  const deploymentAdmin = `${DEPLOYMENT_ADMIN} (${DEPLOYMENT_ADMIN_WHO})`;
  const body = olderServer
    ? OFF_SERVICE_ANSWER
    : noHost
      ? canEdit
        ? OFF_LINE_ADMIN
        : offMemberLine(name)
      : canEdit
        ? description
        : offReasonForMember(description);
  let next;
  if (olderServer && canEdit) {
    next = canOpenUpdates
      ? `Open Updates to compare versions, or share the diagnostic with ${deploymentAdmin}.`
      : `Share the diagnostic with ${deploymentAdmin} so they can check what went wrong.`;
  } else if (noHost && canEdit) {
    next = OFF_HOST_ADMIN_NEXT;
  } else if (!noHost) {
    next = offReasonNext({ canEdit, canCheck, workspaceName: name });
  }

  const diagnostic = canEdit &&
    olderServer && {
      ...olderServer,
      workspaceName: name,
    };
  const serviceDetails =
    diagnostic && olderServerDetailsText({ ...diagnostic, page });
  const reasonHandoff = canEdit && details;
  const copyDetails = Boolean(reasonHandoff || (diagnostic && !canOpenUpdates));
  const copyText = copyDetails
    ? serviceDetails || offDetailsText(name, details)
    : olderServer
      ? offServiceRequestText(name)
      : offRequestText(name, { hasReason, reason: details });
  const showPreview = copyDetails || !canEdit;
  const preview = showPreview && (
    <RequestPreview
      label={copyDetails ? "Details preview" : "Request preview"}
      recipient={
        copyDetails
          ? DEPLOYMENT_ADMIN
          : `${WORKSPACE_ADMIN} (${workspaceAdminWho(name)})`
      }
      text={copyText}
    />
  );

  const docs = (
    <Button
      key="docs"
      {...docsProps}
      variant="text"
      sx={{
        ...focusRing,
        ...endIconGap,
        whiteSpace: "nowrap",
        color: "text.secondary",
      }}
    >
      Learn more
    </Button>
  );
  const recordCheck = (response) => {
    const outcome = getCheckOutcome?.(response);
    if (outcome)
      setChecked({
        ...outcome,
        answerKey: outcome.answerKey ?? answerKey,
        startedFrom: answerKey,
      });
  };
  const checkAgain = canCheck && (
    <CheckAgain
      key="check"
      onCheckAgain={onCheckAgain}
      onChecking={() => setChecked(null)}
      onChecked={recordCheck}
      onCheckFailed={recordCheck}
    />
  );
  let primary;
  let secondary = [checkAgain, docs];
  if (showPreview) {
    primary = (
      <CopyRequest
        {...(copyDetails
          ? COPY_ACTIONS.deploymentDetails
          : COPY_ACTIONS.workspaceRequest)}
        request={() => copyText}
        contained={copyDetails}
        sx={copyDetails ? primarySx : undefined}
      />
    );
  } else if (olderServer) {
    primary = <OpenUpdates />;
  } else {
    primary = (
      <Button
        {...docsProps}
        onClick={() => setOpenedSetup(true)}
        variant="contained"
        sx={primarySx}
      >
        Set up a sandbox host
      </Button>
    );
    secondary = [checkAgain];
  }
  secondary = secondary.filter(Boolean);

  return (
    <Box
      role="status"
      data-testid={testId}
      sx={{ flex: 1, minWidth: 0, display: "flex" }}
    >
      <EmptyState
        icon={iconTile(
          noHost ? "solar:box-linear" : "solar:info-circle-linear",
        )}
        sx={{
          px: { xs: 0, sm: 3 },
          pt: { xs: 4, sm: 7 },
          pb: { xs: 4, sm: 6 },
          "& > .MuiStack-root, & > .MuiStack-root > .MuiStack-root:last-child":
            {
              width: 1,
              minWidth: 0,
            },
          "& > .MuiStack-root": { maxWidth: "60ch" },
        }}
        title={
          <Typography
            component="span"
            variant="m1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
            sx={{ display: "block", textWrap: "balance" }}
          >
            {olderServer ? OFF_OLDER_SERVER_TITLE : title}
          </Typography>
        }
        description={
          <>
            <Typography
              component="span"
              variant="s1"
              color="text.secondary"
              sx={{ display: "block", textWrap: "pretty" }}
            >
              {body}
            </Typography>
            {next && (
              <Typography
                component="span"
                variant="s1"
                color="text.secondary"
                sx={{ display: "block", textWrap: "pretty", mt: 0.5 }}
              >
                {next}
              </Typography>
            )}
            {canEdit && noHost && (
              <Typography
                component="span"
                variant="s3"
                color="text.secondary"
                sx={{ display: "block", mt: 1 }}
              >
                {HOST_HELP}
              </Typography>
            )}
          </>
        }
        action={
          <Box
            sx={{
              width: 1,
              minWidth: 0,
              display: "grid",
              gap: 1.5,
              justifyItems: "center",
            }}
          >
            {diagnostic && (
              <OffDiagnostic facts={olderServerDiagnostic(diagnostic)} />
            )}
            {preview}
            <Box
              data-testid="sandbox-off-actions"
              sx={{
                display: { xs: "grid", sm: "flex" },
                width: { xs: 1, sm: "auto" },
                gridTemplateColumns: "minmax(0, 1fr)",
                flexWrap: "wrap",
                justifyContent: "center",
                gap: 1,
              }}
            >
              {primary}
              {secondary.length > 0 && (
                <Box
                  sx={{
                    display: { xs: "grid", sm: "flex" },
                    gridTemplateColumns: `repeat(${secondary.length}, minmax(0, 1fr))`,
                    flexWrap: "nowrap",
                    gap: 1,
                  }}
                >
                  {secondary}
                </Box>
              )}
            </Box>
            {openedSetup && canCheck && noHost && (
              <Typography role="status" variant="s2" color="text.secondary">
                {DOCS_RETURN_HINT}
              </Typography>
            )}
            {canCheck && checked && matchesAnswer && (
              <CheckResult
                testId="sandbox-check-result"
                result={offCheckResult({
                  ...checked,
                  canEdit,
                  canOpenUpdates,
                  page,
                  timeZone: "UTC",
                })}
              />
            )}
            {diagnostic && canOpenUpdates && (
              <Handoff title="Preview details for your deployment admin">
                <CopyRequest
                  {...COPY_ACTIONS.deploymentDetails}
                  recipient={DEPLOYMENT_ADMIN}
                  request={() => serviceDetails}
                  preview
                />
              </Handoff>
            )}
            {canEdit && noHost && (
              <Handoff title="Preview a request for your deployment admin">
                <CopyRequest
                  {...COPY_ACTIONS.deploymentRequest}
                  recipient={DEPLOYMENT_ADMIN}
                  request={offHostRequestText}
                  preview
                />
              </Handoff>
            )}
          </Box>
        }
      />
    </Box>
  );
}

OffState.propTypes = {
  title: PropTypes.node.isRequired,
  description: PropTypes.node,
  canEdit: PropTypes.bool,
  hasReason: PropTypes.bool,
  details: PropTypes.string,
  olderServer: PropTypes.shape({
    status: PropTypes.number.isRequired,
    code: PropTypes.string,
    message: PropTypes.string,
    hasMessage: PropTypes.bool,
    version: PropTypes.string,
    checkedAt: PropTypes.number,
  }),
  onCheckAgain: PropTypes.func,
  getCheckOutcome: PropTypes.func,
  answerKey: PropTypes.string,
  testId: PropTypes.string,
  page: PropTypes.string,
  updatesAllowed: PropTypes.bool,
};

function ResolvedOffState({ recovery, actionHelp, initialChecked, testId }) {
  const panel = useRef(null);
  const heading = useRef(null);
  const lastFocused = useRef(null);
  const guideReturn = useRef(null);
  const { fallback, model, scopeKey } = recovery;
  const help = fallback ? null : actionHelp;
  const request = fallback ? null : model?.request;
  const status = request?.visibleStatus;
  useRecoveryFocusReturn(panel, !fallback && Boolean(model?.cause));

  const rememberGuide = () => {
    guideReturn.current = { scopeKey };
  };
  useEffect(() => {
    const restoreGuide = () => {
      if (guideReturn.current?.scopeKey !== scopeKey) return;
      guideReturn.current = null;
      const root = panel.current;
      const guide = root?.querySelector(
        '[data-recovery-action="open-setup-guide"]',
      );
      const check = root?.querySelector('[data-recovery-action="check-again"]');
      (guide || check || heading.current)?.focus();
    };
    window.addEventListener("focus", restoreGuide);
    return () => window.removeEventListener("focus", restoreGuide);
  }, [scopeKey]);

  useLayoutEffect(() => {
    const focused = lastFocused.current;
    if (!focused || focused.isConnected) return;
    lastFocused.current = null;
    if (document.activeElement !== document.body) return;
    const check = panel.current?.querySelector(
      '[data-recovery-action="check-again"]',
    );
    // A guide return is special: if the guide has gone, leave focus on Check
    // again. For other removed controls the replacement heading owns focus.
    const destination =
      guideReturn.current?.scopeKey === scopeKey && check
        ? check
        : heading.current;
    destination?.focus();
  });

  return (
    <Box
      ref={panel}
      data-testid={testId}
      onFocusCapture={(event) => {
        lastFocused.current = event.target;
      }}
      onBlurCapture={(event) => {
        // A normal tab/pointer move out must not trigger restoration later.
        if (
          event.relatedTarget &&
          !event.currentTarget.contains(event.relatedTarget)
        )
          lastFocused.current = null;
      }}
      sx={{ flex: 1, minWidth: 0, display: "flex" }}
    >
      <EmptyState
        icon={iconTile(
          model?.cause === "HOST" && !fallback
            ? "solar:box-linear"
            : "solar:info-circle-linear",
        )}
        sx={{
          px: { xs: 0, sm: 3 },
          pt: { xs: 3, sm: 7 },
          pb: { xs: 4, sm: 6 },
          "& > .MuiStack-root, & > .MuiStack-root > .MuiStack-root:last-child":
            { width: 1, maxWidth: "none", minWidth: 0 },
          "& > .MuiStack-root > .MuiStack-root:nth-of-type(2)": {
            width: 1,
            maxWidth: "72ch",
            minWidth: 0,
          },
        }}
        titleProps={{
          ref: heading,
          tabIndex: -1,
          "data-recovery-heading": true,
        }}
        title={
          <Typography
            component="span"
            variant="m1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
            sx={{ display: "block", textWrap: "balance" }}
          >
            {fallback ? "Couldn't show sandbox recovery." : model?.title}
          </Typography>
        }
        description={
          fallback ? undefined : (
            <>
              {model?.body.map((line, index) => (
                <RecoveryProse
                  key={line}
                  text={line}
                  wrapLongWords={index === 1}
                />
              ))}
              {[
                help?.operator ? help.host : null,
                help?.timing,
                help?.operator,
                help?.updates,
              ]
                .filter(Boolean)
                .map((line) => (
                  <RecoveryProse key={line} text={line} />
                ))}
            </>
          )
        }
        action={
          <Box
            sx={{
              width: 1,
              minWidth: 0,
              maxWidth: "100%",
              display: "grid",
              gap: 1,
              justifyItems: "center",
            }}
          >
            {status && (
              <Typography component="p" variant="s2" color="text.primary">
                {status.label}: {status.value}
              </Typography>
            )}
            <RecoveryActions
              recovery={recovery}
              help={help}
              onGuideOpen={rememberGuide}
            />
            <RecoveryCheckResult
              recovery={recovery}
              initialChecked={initialChecked}
            />
            {request?.text && (
              <RecoveryPreview
                key={JSON.stringify([scopeKey, model.cause, request.recipient])}
                request={request}
              />
            )}
          </Box>
        }
      />
    </Box>
  );
}

ResolvedOffState.propTypes = {
  recovery: recoveryBundleType.isRequired,
  actionHelp: recoveryHelpType,
  initialChecked: PropTypes.string,
  testId: PropTypes.string,
};

function RecoveryProse({ text, wrapLongWords }) {
  return (
    <Typography
      component="span"
      variant="s1"
      color="text.secondary"
      sx={{
        display: "block",
        mt: 0.5,
        maxWidth: "72ch",
        textWrap: "pretty",
        overflowWrap: wrapLongWords ? "anywhere" : undefined,
      }}
    >
      {text}
    </Typography>
  );
}
RecoveryProse.propTypes = {
  text: PropTypes.string.isRequired,
  wrapLongWords: PropTypes.bool,
};
