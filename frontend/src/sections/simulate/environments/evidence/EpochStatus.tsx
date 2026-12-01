import { Alert, Link, Stack, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import type { EvidenceReview } from "src/api/simulate-environments/evidenceReview";
import { REVIEW_COPY } from "./reviewCopy";

// The baseline run's page, once the run has one: null until both ids arrive.
export const baselineHref = (envId: string, review: EvidenceReview) => {
  const epoch = review.epoch;
  return epoch?.baseline_run_test_id && epoch.baseline_run_id
    ? paths.dashboard.simulate.environments.execution(
        envId,
        epoch.baseline_run_test_id,
        epoch.baseline_run_id,
      )
    : null;
};

function NewTab({ href, label }: { href: string; label: string }) {
  return (
    <Link
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      underline="hover"
    >
      {label}
    </Link>
  );
}

// Run Epoch from this import: where it is, with its runs in a new tab, and
// what the backend says when Run Epoch can't start. Every sentence about an
// ending or a refusal is the backend's own.
export default function EpochStatus({
  envId,
  review,
}: {
  envId: string;
  review: EvidenceReview;
}) {
  const { epoch, epoch_blocker: blocker } = review;
  const active = epoch && epoch.state !== "ended";
  const baseline = baselineHref(envId, review);
  const epochHref =
    epoch?.state === "launched" && epoch.fix_run_id
      ? paths.dashboard.simulate.environments.improvement(
          envId,
          epoch.fix_run_id,
        )
      : null;
  if (!epoch && !blocker) return null;
  return (
    <Stack spacing={1} sx={{ mx: 2.5, mt: 1.5 }} data-testid="epoch-status">
      {epoch ? (
        <Alert
          severity={epoch.state === "ended" ? "warning" : "info"}
          data-testid={`epoch-${epoch.state}`}
        >
          <Typography sx={{ typography: "s1" }}>
            {epoch.state === "ended"
              ? epoch.ending?.message || REVIEW_COPY.epochEnded
              : epoch.state === "launched"
                ? REVIEW_COPY.epochLaunched
                : REVIEW_COPY.epochMeasuring}
          </Typography>
          {baseline || epochHref ? (
            <Stack direction="row" spacing={2} sx={{ mt: 0.5 }}>
              {epochHref ? (
                <NewTab href={epochHref} label={REVIEW_COPY.viewEpoch} />
              ) : null}
              {baseline ? (
                <NewTab href={baseline} label={REVIEW_COPY.viewBaseline} />
              ) : null}
            </Stack>
          ) : null}
        </Alert>
      ) : null}
      {/* While an Epoch is under way, the block above says why Run Epoch waits. */}
      {blocker && !active ? (
        <Alert severity="info" data-testid="epoch-blocker">
          {blocker.message}
        </Alert>
      ) : null}
    </Stack>
  );
}
