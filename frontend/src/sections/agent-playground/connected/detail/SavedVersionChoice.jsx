import PropTypes from "prop-types";
import React from "react";
import { useSnackbar } from "notistack";
import { Stack, Typography } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAgentVersion, useSetProduction } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

// Production, and a build, take only a version whose check passed (or one from
// before checks). A build preflight refuses any other.
const READY_CHECKS = ["passed", "legacy"];
const FAILED_CHECKS = ["failed", "discarded"];

/**
 * What follows saving a version that is not production: which version builds
 * use, and "Use this version for builds" once the saved version's check passed.
 * Shown by every Add version dialog, and held by the saved version's id, so a
 * refresh of the agent's production version never loses it.
 */
export default function SavedVersionChoice({
  agentId,
  saved,
  open = true,
  onClose,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const setProduction = useSetProduction(agentId);
  // Its check, read again while it is pending.
  const savedVersion = useAgentVersion(agentId, saved.id, { pollCheck: true });
  const version = savedVersion.data;
  const check = version?.check;

  const chooseForBuilds = () => {
    setProduction.mutate(
      { versionId: saved.id },
      {
        onSuccess: () => {
          enqueueSnackbar(
            `${saved.label} is now in production; builds use it`,
            { variant: "success" },
          );
          onClose();
        },
        onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
      },
    );
  };

  // With nothing in production, a version becomes production by itself once
  // its check passes.
  if (version?.isActive) {
    return (
      <ModalWrapper
        open={open}
        onClose={onClose}
        title={`${saved.label} is saved`}
        actionBtnTitle="Done"
        hideCancelBtn
        isValid
        onSubmit={onClose}
        modalWidth="720px"
      >
        <Typography
          data-testid="add-version-in-production"
          sx={{ typography: "s2_1", color: "text.secondary" }}
        >
          {`${saved.label} passed its check and is now in production; builds use it.`}
        </Typography>
      </ModalWrapper>
    );
  }
  const ready = READY_CHECKS.includes(check);
  const failed = FAILED_CHECKS.includes(check);
  const unreadable = !version && savedVersion.isError;
  // No check to pass: a build would refuse it, so it is never offered.
  const unchecked = !!version && check == null;
  const checking =
    !unreadable && !unchecked && (!version || check === "pending");
  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      isLoading={setProduction.isPending}
      title={`${saved.label} is saved`}
      actionBtnTitle={
        checking ? `Checking ${saved.label}…` : "Use this version for builds"
      }
      cancelBtnTitle="Not now"
      isValid={ready}
      onSubmit={chooseForBuilds}
      modalWidth="720px"
    >
      <Stack spacing={1.5}>
        <Typography
          data-testid="add-version-not-production"
          sx={{ typography: "s2_1", color: "text.secondary" }}
        >
          {`${saved.label} is not in production. A build uses the production version unless you pick ${saved.label} when you build. To build from ${saved.label} by default, make it production with Use this version for builds; its check has to pass first.`}
        </Typography>
        {failed && (
          <Typography
            data-testid="add-version-check-failed"
            sx={{ typography: "s2_1", color: "status.danger.fg" }}
          >
            {version.checkFailure?.message
              ? `${saved.label}'s check failed: ${version.checkFailure.message}`
              : `${saved.label}'s check failed, so it can't be production.`}
          </Typography>
        )}
        {unchecked && (
          <Typography
            data-testid="add-version-unchecked"
            sx={{ typography: "s2_1", color: "status.danger.fg" }}
          >
            {`${saved.label} has no check, so builds can't use it.`}
          </Typography>
        )}
        {unreadable && (
          <Typography
            data-testid="add-version-check-unreadable"
            sx={{ typography: "s2_1", color: "status.danger.fg" }}
          >
            {`Couldn't read ${saved.label}'s check. Close this and try again in a moment.`}
          </Typography>
        )}
      </Stack>
    </ModalWrapper>
  );
}

SavedVersionChoice.propTypes = {
  agentId: PropTypes.string.isRequired,
  saved: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
  }).isRequired,
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
};
