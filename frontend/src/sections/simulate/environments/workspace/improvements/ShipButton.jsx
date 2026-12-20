import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  fetchCandidatePatch,
  fixErrorOf,
  patchFileName,
  useShipCandidate,
} from "src/api/simulate-environments/fixRuns";
import { isVerifyChange } from "src/api/simulate-environments/verifyChange";

import { downloadText } from "./downloadText";
import ShipCandidateDrawer from "./ShipCandidateDrawer";
import {
  candidateNumber,
  gradingNote,
  isReadyToShip,
  isShipped,
  isStaleForShip,
  shipLabel,
  winnerOf,
} from "./fixRunView";

const shipHint = (fix, winner) => {
  const num = candidateNumber(winner, fix.candidates);
  return !isVerifyChange(fix) && fix.agent?.kind === "github"
    ? `Opens a pull request with Candidate ${num}'s change on the agent's repository`
    : `Makes Candidate ${num}'s version the environment's default`;
};

// Ship: only the fix's winner, only once the fix is ready, and only after the
// user confirms what it will do. An uploaded agent's winner becomes the
// environment's default; a GitHub agent's opens a pull request, with the patch
// as the way out when the repository cannot take one.
export default function ShipButton({ fix }) {
  const winner = winnerOf(fix);
  const ship = useShipCandidate(fix);
  const [offerPatch, setOfferPatch] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  if (!isReadyToShip(fix) || !winner) return null;

  if (winner.pull_request_url) {
    return (
      <Button
        size="small"
        variant="contained"
        color="primary"
        href={winner.pull_request_url}
        target="_blank"
        rel="noopener noreferrer"
        endIcon={<Iconify icon="solar:arrow-right-up-linear" width={14} />}
      >
        View pull request
      </Button>
    );
  }
  if (isShipped(fix, winner)) {
    return (
      <Button size="small" variant="contained" disabled>
        Default
      </Button>
    );
  }
  if (offerPatch) {
    return (
      <Button
        size="small"
        variant="outlined"
        startIcon={<Iconify icon="solar:download-linear" width={16} />}
        onClick={async () =>
          downloadText(
            patchFileName(fix.id, winner.attempt),
            await fetchCandidatePatch(fix.id, winner.id),
          )
        }
      >
        Download patch
      </Button>
    );
  }
  const shipWinner = async (overrideReason) => {
    setBusy(true);
    try {
      const shipped = await ship.mutateAsync(
        overrideReason ? { candidateId: winner.id, overrideReason } : winner.id,
      );
      setConfirming(false);
      if (shipped?.kind === "validating") {
        enqueueSnackbar(
          "It becomes the default once it passes a check with this environment",
          { variant: "info" },
        );
      }
    } catch (error) {
      const parsed = fixErrorOf(error);
      if (parsed.offerPatch) setOfferPatch(true);
      setConfirming(false);
      enqueueSnackbar(parsed.message || "Could not ship this change", {
        variant: "error",
      });
    } finally {
      setBusy(false);
    }
  };
  const note = gradingNote(fix);
  const stale = isStaleForShip(fix);
  const closed = Boolean(fix.closed_as);
  const shipDisabled =
    busy || fix.eval_grading === "pending" || stale || closed;
  const tooltipText = closed
    ? "Reopen this epoch before shipping"
    : stale
      ? "Agent moved on. Re-check the change on the current version before shipping."
      : shipHint(fix, winner);
  return (
    <>
      <Stack direction="row" alignItems="center" spacing={1}>
        {note && (
          <Typography
            data-testid="ship-grading-note"
            sx={{ typography: "s3", color: "text.secondary", maxWidth: 280 }}
          >
            {note}
          </Typography>
        )}
        <CustomTooltip show title={tooltipText} size="small" arrow>
          <Box component="span">
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={shipDisabled}
              startIcon={<Iconify icon="solar:upload-linear" width={16} />}
              onClick={() => setConfirming(true)}
            >
              {shipLabel(fix)}
            </Button>
          </Box>
        </CustomTooltip>
      </Stack>
      <ShipCandidateDrawer
        fix={fix}
        winner={winner}
        open={confirming}
        busy={busy}
        onClose={() => setConfirming(false)}
        onConfirm={shipWinner}
      />
    </>
  );
}

ShipButton.propTypes = { fix: PropTypes.object.isRequired };
