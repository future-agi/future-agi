import { Alert, Box, Tooltip } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";

import type { ManagementAPIErrorResponseApi } from "src/generated/api-contracts/api.schemas";
import { useDraftAllPending } from "src/api/simulate-environments/evidenceImports";
import {
  draftingLeft,
  type EvidenceReview,
} from "src/api/simulate-environments/evidenceReview";
import { errorText } from "./evidence.constants";
import { PROGRESS_COPY, REVIEW_COPY } from "./reviewCopy";

interface WaitingToDraftProps {
  envId: string;
  importId: string;
  review: EvidenceReview;
  // Why this person may not draft, or null.
  refused?: string | null;
}

// The cases of an import nothing was drafted for yet: the page was left
// before drafting was asked for, or drafting was stopped. It says how many
// and what drafting them costs, and starts it.
export default function WaitingToDraft({
  envId,
  importId,
  review,
  refused = null,
}: WaitingToDraftProps) {
  const draft = useDraftAllPending(envId);
  const { pending, batch_size: size } = review.progress;
  if (!pending || draftingLeft(review) > 0) return null;
  return (
    <Alert
      severity="info"
      sx={{ mx: 2.5, mt: 1.5 }}
      data-testid="waiting-to-draft"
      action={
        <Tooltip title={refused ?? ""} arrow describeChild>
          <span>
            <LoadingButton
              size="small"
              color="inherit"
              disabled={Boolean(refused)}
              loading={draft.isPending}
              onClick={() => draft.mutate(importId)}
            >
              {REVIEW_COPY.draftWaiting}
            </LoadingButton>
          </span>
        </Tooltip>
      }
    >
      <Box>{REVIEW_COPY.notDraftedYet(pending)}</Box>
      <Box>
        {PROGRESS_COPY.retryWarning(pending, Math.ceil(pending / size), size)}
      </Box>
      {draft.isError ? (
        <Box role="alert" sx={{ color: "error.main" }}>
          {errorText(draft.error as ManagementAPIErrorResponseApi)}
        </Box>
      ) : null}
    </Alert>
  );
}
