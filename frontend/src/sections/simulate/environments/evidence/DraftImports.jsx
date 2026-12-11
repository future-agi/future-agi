import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Collapse, Link, Stack, Tooltip, Typography } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useSnackbar } from "notistack";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { fToNow } from "src/utils/format-time";
import {
  useDiscardEvidenceImport,
  useEvidenceImports,
} from "src/api/simulate-environments/evidenceImports";
import { EVIDENCE_COPY, errorText } from "./evidence.constants";
import { PROGRESS_COPY } from "./reviewCopy";

// "Drafting 40 of 120" while batches run, when the row says how far.
const draftingText = (item) =>
  item.status === "drafting" && item.drafted_count != null
    ? PROGRESS_COPY.stripDrafting(item.drafted_count, item.case_count)
    : null;

const isDraftingOnly = (item) =>
  item.status === "drafting" && !(item.drafted_count > 0);

// B6: compact waiting-drafts summary above the scenarios table.
// When drafted scenarios are ready for review, collapse into one crisp line
// ("N drafted scenarios waiting for your review · Review · Details"). While
// imports are still waiting/drafting with nothing ready yet (or when Details
// is expanded), show each import row directly for Resume and Discard.
export default function DraftImports({ envId, onResume }) {
  const { data } = useEvidenceImports(envId);
  const { enqueueSnackbar } = useSnackbar();
  const discard = useDiscardEvidenceImport(envId);
  const [asked, setAsked] = useState(null);
  const [expanded, setExpanded] = useState(false);
  const items = data ?? [];
  if (!items.length) return null;

  const primary =
    items.find(
      (item) =>
        (item.drafted_count ?? 0) > 0 ||
        item.status === "drafted" ||
        item.status === "partly_added",
    ) ?? items[0];
  const waitingDrafts = items.reduce(
    (sum, item) =>
      sum +
      (item.drafted_count != null
        ? item.drafted_count
        : item.status === "drafted" || item.status === "partly_added"
          ? Math.max((item.case_count ?? 0) - (item.added_count ?? 0), 0)
          : 0),
    0,
  );
  const compact = waitingDrafts > 0;
  const showRows = !compact || expanded;

  // A refused discard says why in a toast; the confirm stays open to retry.
  const onDiscard = () =>
    discard.mutate(asked.id, {
      onSuccess: () => setAsked(null),
      onError: (error) =>
        enqueueSnackbar(errorText(error), { variant: "error" }),
    });

  return (
    <Box
      sx={{ px: 2, py: 0.875, borderBottom: 1, borderColor: "divider" }}
      data-testid="draft-imports"
    >
      {compact ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          data-testid="draft-imports-summary"
        >
          <Iconify
            icon="solar:inbox-in-linear"
            width={15}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            noWrap
            sx={{
              typography: "s1",
              color: "text.primary",
              fontWeight: 500,
              flex: 1,
              minWidth: 0,
            }}
          >
            {`${waitingDrafts.toLocaleString("en-US")} drafted ${waitingDrafts === 1 ? "scenario" : "scenarios"} waiting for your review`}
          </Typography>
          <Link
            component="button"
            underline="always"
            sx={{ typography: "s1", fontWeight: 500 }}
            onClick={() =>
              onResume(primary.id, { drafting: isDraftingOnly(primary) })
            }
          >
            Review
          </Link>
          <Link
            component="button"
            sx={{ typography: "s3" }}
            color="text.secondary"
            aria-expanded={expanded}
            onClick={() => setExpanded((open) => !open)}
          >
            {expanded
              ? "Hide"
              : items.length > 1
                ? `Show all (${items.length})`
                : "Details"}
          </Link>
        </Stack>
      ) : (
        <Typography sx={{ typography: "s1", fontWeight: 500 }}>
          {EVIDENCE_COPY.draftImports}
        </Typography>
      )}

      <Collapse in={showRows} unmountOnExit>
        <Box
          sx={
            compact
              ? { mt: 0.75, pt: 0.75, borderTop: 1, borderColor: "divider" }
              : undefined
          }
        >
          {items.map((item) => (
            <Stack
              key={item.id}
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{ py: 0.25 }}
              data-testid={`draft-import-${item.id}`}
            >
              <Typography
                noWrap
                sx={{
                  typography: "s1",
                  color: "text.secondary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {[
                  EVIDENCE_COPY.importSource(item),
                  draftingText(item) ?? EVIDENCE_COPY.importStatus[item.status],
                  EVIDENCE_COPY.imported(fToNow(item.created_at)),
                ].join(" · ")}
              </Typography>
              <Link
                component="button"
                sx={{ typography: "s1" }}
                onClick={() =>
                  onResume(item.id, { drafting: isDraftingOnly(item) })
                }
              >
                {EVIDENCE_COPY.resume}
              </Link>
              <Tooltip
                title={item.can_discard ? "" : EVIDENCE_COPY.discardBusy}
              >
                <span>
                  {/* Plain: red appears only on the confirm's button. */}
                  <Link
                    component="button"
                    sx={{ typography: "s1" }}
                    color="text.secondary"
                    disabled={!item.can_discard}
                    onClick={() => {
                      discard.reset();
                      setAsked(item);
                    }}
                  >
                    {EVIDENCE_COPY.discard}
                  </Link>
                </span>
              </Tooltip>
            </Stack>
          ))}
        </Box>
      </Collapse>

      {asked ? (
        <ConfirmDialog
          open
          onClose={() => setAsked(null)}
          title={EVIDENCE_COPY.discardTitle(asked)}
          content={EVIDENCE_COPY.discardBody(asked)}
          action={
            <LoadingButton
              variant="contained"
              color="error"
              loading={discard.isPending}
              onClick={onDiscard}
            >
              {EVIDENCE_COPY.discard}
            </LoadingButton>
          }
        />
      ) : null}
    </Box>
  );
}

DraftImports.propTypes = {
  envId: PropTypes.string.isRequired,
  onResume: PropTypes.func.isRequired,
};
