import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  InputBase,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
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
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";

import { downloadText } from "./downloadText";
import ShipCandidateDrawer from "./ShipCandidateDrawer";
import {
  candidateNumber,
  gradingNote,
  isReadyToShip,
  isShipped,
  isStaleForShip,
  overridableOf,
  shipLabel,
  winnerOf,
} from "./fixRunView";

const REASON_MAX = 2000;

// Ship refusals in the product's words; the server's are written for logs.
const SHIP_ERROR_COPY = {
  fix_override_reason_required: "Give a reason to ship this candidate anyway.",
  fix_override_not_needed:
    "This candidate passed every check. Ship it without a reason.",
  fix_candidate_not_proven:
    "This candidate can't ship: it failed more than a must-pass check.",
  fix_run_active: "Wait for the epoch to finish, then ship.",
};

const shipHint = (fix, candidate, anyway) => {
  const num = candidateNumber(candidate, fix.candidates);
  if (anyway) {
    return `Ships Candidate ${num} although it broke must-pass checks, with your reason`;
  }
  return !isVerifyChange(fix) && fix.agent?.kind === "github"
    ? `Opens a pull request with Candidate ${num}'s change on the agent's repository`
    : `Makes Candidate ${num}'s version the environment's default`;
};

const trialLabel = (c, all) =>
  `Candidate ${candidateNumber(c, all)} · ${c.outcome === "winner" ? "Winner" : "Broke must-pass checks"}`;

// A labelled line in the ship drawer, as its destination rows.
function Row({ label, children }) {
  return (
    <Stack direction="row" spacing={1.5} alignItems="flex-start">
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          width: 64,
          flexShrink: 0,
          pt: 0.5,
        }}
      >
        {label}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
    </Stack>
  );
}
Row.propTypes = { label: PropTypes.string.isRequired, children: PropTypes.node };

// Which trial ships, when more than one can: the winner first, then each trial
// only its must-pass check refused.
function TrialPicker({ trials, all, picked, onPick }) {
  return (
    <Row label="Candidate">
      {/* The house picker, as RunDialog's version fields. */}
      <TextField
        select
        size="small"
        fullWidth
        value={picked.id}
        onChange={(e) => onPick(e.target.value)}
        inputProps={{ "aria-label": "Candidate to ship" }}
      >
        {trials.map((c) => (
          <MenuItem key={c.id} value={c.id}>
            {trialLabel(c, all)}
          </MenuItem>
        ))}
      </TextField>
    </Row>
  );
}
TrialPicker.propTypes = {
  trials: PropTypes.array.isRequired,
  all: PropTypes.array,
  picked: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
};

// A trial shipped anyway: the must-pass checks it broke, and the reason, which
// is required.
function AnywayFields({ picked, reason, onReason }) {
  return (
    <Stack spacing={1.25}>
      <Row label="Broke">
        {picked.override.regressions.map((r) => (
          <Typography key={r} sx={{ typography: "s2", pt: 0.5 }}>
            {`Must-pass ${r}`}
          </Typography>
        ))}
      </Row>
      <Row label="Reason">
        <InputBase
          multiline
          minRows={3}
          fullWidth
          value={reason}
          onChange={(e) => onReason(e.target.value)}
          placeholder="Why ship it anyway? Required, and kept with your name."
          inputProps={{
            maxLength: REASON_MAX,
            "aria-label": "Why ship it anyway?",
          }}
          sx={{
            typography: "s2",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "6px",
            px: 1.25,
            py: 1,
          }}
        />
        <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 0.5 }}>
          {`${reason.length}/${REASON_MAX}`}
        </Typography>
      </Row>
    </Stack>
  );
}
AnywayFields.propTypes = {
  picked: PropTypes.object.isRequired,
  reason: PropTypes.string.isRequired,
  onReason: PropTypes.func.isRequired,
};

// One Ship for every trial that can ship: the winner once the fix is ready to
// ship, and any trial only its must-pass check refused, on the user's reason.
// With no winner it reads Ship anyway. It acts only after the user confirms. An
// uploaded agent's trial becomes the environment's default; a GitHub agent's
// opens a pull request, with the patch as the way out when the repository
// cannot take one.
export default function ShipButton({ fix }) {
  const { canRun } = useSimulationAccess();
  const winner = isReadyToShip(fix) ? winnerOf(fix) : null;
  const trials = [winner, ...overridableOf(fix)].filter(Boolean);
  const ship = useShipCandidate(fix);
  const [offerPatch, setOfferPatch] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [pickedId, setPickedId] = useState(null);
  const [reason, setReason] = useState("");
  const shipped = trials.find((c) => c.pull_request_url || isShipped(fix, c));
  const candidate = trials.find((c) => c.id === pickedId) || trials[0];
  if (!candidate) return null;
  const anyway = candidate.outcome !== "winner";

  if (shipped?.pull_request_url) {
    return (
      <Button
        size="small"
        variant="contained"
        color="primary"
        href={shipped.pull_request_url}
        target="_blank"
        rel="noopener noreferrer"
        endIcon={<Iconify icon="solar:arrow-right-up-linear" width={13} />}
      >
        View pull request
      </Button>
    );
  }
  if (shipped) {
    // Named, since the page leads with the winner and a trial shipped anyway may be another.
    return (
      <Button size="small" variant="contained" disabled>
        {`Candidate ${candidateNumber(shipped, fix.candidates)} is the default`}
      </Button>
    );
  }
  if (offerPatch) {
    return (
      <Button
        size="small"
        variant="outlined"
        startIcon={<Iconify icon="solar:download-linear" width={14} />}
        onClick={async () =>
          downloadText(
            patchFileName(fix.id, candidate.attempt),
            await fetchCandidatePatch(fix.id, candidate.id),
          )
        }
      >
        Download patch
      </Button>
    );
  }
  // The drawer's own reason, for a winner it asks one of; a trial shipped
  // anyway carries this page's.
  const shipIt = async (drawerReason) => {
    setBusy(true);
    try {
      const result = await ship.mutateAsync({
        candidateId: candidate.id,
        overrideReason: anyway ? reason.trim() : drawerReason,
      });
      setConfirming(false);
      if (result?.kind === "validating") {
        enqueueSnackbar(
          "It becomes the default once it passes a check with this environment",
          { variant: "info" },
        );
      }
    } catch (error) {
      const parsed = fixErrorOf(error);
      if (parsed.offerPatch) setOfferPatch(true);
      setConfirming(false);
      const message = SHIP_ERROR_COPY[parsed.code] || parsed.message;
      enqueueSnackbar(message || "Could not ship this change", {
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
    busy || fix.eval_grading === "pending" || stale || closed || !canRun;
  const tooltipText = !canRun
    ? WORKSPACE_COPY.viewer.run
    : closed
      ? "Reopen this epoch before shipping"
      : stale
        ? "Agent moved on. Re-check the change on the current version before shipping."
        : shipHint(fix, trials[0], !winner);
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
              startIcon={<Iconify icon="solar:upload-linear" width={14} />}
              onClick={() => setConfirming(true)}
            >
              {winner ? shipLabel(fix) : "Ship anyway"}
            </Button>
          </Box>
        </CustomTooltip>
      </Stack>
      <ShipCandidateDrawer
        fix={fix}
        winner={candidate}
        open={confirming}
        busy={busy}
        confirmDisabled={anyway && !reason.trim()}
        onClose={() => setConfirming(false)}
        onConfirm={shipIt}
        picker={
          trials.length > 1 ? (
            <TrialPicker
              trials={trials}
              all={fix.candidates}
              picked={candidate}
              onPick={setPickedId}
            />
          ) : null
        }
        overrideFields={
          anyway ? (
            <AnywayFields
              picked={candidate}
              reason={reason}
              onReason={setReason}
            />
          ) : null
        }
      />
    </>
  );
}

ShipButton.propTypes = { fix: PropTypes.object.isRequired };
