import { Alert, Stack, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import {
  evidenceReviewKey,
  useRunImportEpoch,
  type EvidenceReview,
} from "src/api/simulate-environments/evidenceReview";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import EpochLaunchFields from "../workspace/improvements/EpochLaunchFields";
import {
  useLaunchForm,
  type LaunchDefaults,
} from "../workspace/improvements/useLaunchForm";
import { REVIEW_COPY } from "./reviewCopy";

interface RunEpochConfirmProps {
  envId: string;
  importId: string;
  caseIds: string[];
  defaults: LaunchDefaults;
  onClose: () => void;
  onStarted: (review: EvidenceReview) => void;
}

// "Add N and run Epoch": add the ticked drafts, run them on the current version
// first, then the Epoch. What it may change and its limits are set here; the
// review stays open behind it.
export default function RunEpochConfirm({
  envId,
  importId,
  caseIds,
  defaults,
  onClose,
  onStarted,
}: RunEpochConfirmProps) {
  const queryClient = useQueryClient();
  const launch = useLaunchForm(defaults);
  const run = useRunImportEpoch(envId, importId);
  // A refusal (a tab left open past an Epoch) shows the backend's message
  // here, and the review reads again to show what changed.
  const onSubmit = () =>
    run.mutate(
      { case_ids: caseIds, ...launch.body },
      {
        onSuccess: (review) => onStarted(review),
        onError: () =>
          queryClient.invalidateQueries({
            queryKey: evidenceReviewKey(envId, importId),
          }),
      },
    );
  return (
    <ModalWrapper
      open
      onClose={onClose}
      title={REVIEW_COPY.epochTitle(caseIds.length)}
      actionBtnTitle={REVIEW_COPY.runEpoch}
      isValid={!launch.error && caseIds.length > 0}
      isLoading={run.isPending}
      onSubmit={onSubmit}
      modalWidth="640px"
    >
      <Stack spacing={1.5} data-testid="run-epoch-confirm">
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {REVIEW_COPY.epochBody}
        </Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {REVIEW_COPY.epochDiscard}
        </Typography>
        <EpochLaunchFields defaults={defaults} form={launch} />
        {launch.error ? (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {launch.error}
          </Typography>
        ) : null}
        {run.error ? (
          <Alert severity="error">
            {fixErrorOf(run.error).message || REVIEW_COPY.epochError}
          </Alert>
        ) : null}
      </Stack>
    </ModalWrapper>
  );
}
