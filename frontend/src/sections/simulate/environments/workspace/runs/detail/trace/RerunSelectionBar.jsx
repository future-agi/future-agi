import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Divider,
  Popover,
  Stack,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useCapabilities } from "src/hooks/useCapabilities";

import TrialsPicker from "../../../scenarios/TrialsPicker";

// Size and type come from the button's size prop and the theme.
const rerunButtonSx = {
  minWidth: 0,
  flexShrink: 0,
  whiteSpace: "nowrap",
};
const plural = (n, one, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`;

// One choice in the Re-run menu: a title, what it does, and a disabled look
// that keeps the row readable (a disabled item can't take focus otherwise).
function RerunOption({ icon, title, description, blocked, onSelect }) {
  return (
    <Box
      role="menuitem"
      tabIndex={0}
      aria-disabled={blocked}
      onClick={onSelect}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect();
        }
      }}
      sx={{
        display: "flex",
        gap: 1,
        px: 1.5,
        py: 0.75,
        cursor: blocked ? "not-allowed" : "pointer",
        opacity: blocked ? 0.6 : 1,
        "&:hover": blocked ? undefined : { bgcolor: "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      <Iconify icon={icon} width={14} sx={{ mt: "2px", flexShrink: 0 }} />
      <Box sx={{ minWidth: 0 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {description}
        </Typography>
      </Box>
    </Box>
  );
}
RerunOption.propTypes = {
  icon: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  blocked: PropTypes.bool.isRequired,
  onSelect: PropTypes.func.isRequired,
};

/**
 * What the run table shows once calls are ticked: how many, Clear, and the
 * Re-run menu. The calls can be made again inside this run, graded again
 * inside this run (evals only, no new calls), or their scenarios run as a new
 * simulation, each repeated `trials` times. Given
 * `onAsk`, it can also ask a question about the ticked calls.
 *
 * `resolveSelection` returns `{ keys, callIds }`: the scenarios and calls
 * behind the selection. It is read when the menu opens: for "all matching
 * calls" that means reading the calls the table never loaded, so the menu
 * waits for it before offering any re-run.
 */
export default function RerunSelectionBar({
  selectedCalls,
  scenarioCount = null,
  allMatching = false,
  runTrials = 1,
  trialsInPlan = false,
  disabledReason = null,
  resolveSelection,
  onRerun,
  onRerunInRun = null,
  onRerunEvalsInRun = null,
  onAsk = null,
  askDisabledReason = null,
  selectionKey = null,
  onClear,
}) {
  const [anchor, setAnchor] = useState(null);
  const [resolved, setResolved] = useState(null);
  const [failed, setFailed] = useState(false);
  const [trials, setTrials] = useState(runTrials);
  // Each open reads the selection afresh; only the latest read may land, so a
  // slow earlier one can't replace a newer count.
  const readRef = useRef(0);
  // Asking reads the selection first; a failed read, or a selection whose
  // calls pass the ask's limit once read, is said here.
  const [asking, setAsking] = useState(false);
  const [askFailed, setAskFailed] = useState(null);
  // A new selection is a new question: the last one's message no longer holds.
  useEffect(() => setAskFailed(null), [selectionKey]);
  const ask = async () => {
    setAsking(true);
    setAskFailed(null);
    try {
      await onAsk();
    } catch (error) {
      setAskFailed(error?.askReason ?? "Couldn't read the selected calls");
    } finally {
      setAsking(false);
    }
  };

  const countLabel =
    allMatching || scenarioCount == null
      ? `${plural(selectedCalls, "call")} selected`
      : scenarioCount === selectedCalls
        ? `${selectedCalls.toLocaleString()} selected`
        : `${plural(selectedCalls, "call")} selected · ${plural(scenarioCount, "scenario")}`;

  const readSelection = async () => {
    setResolved(null);
    setFailed(false);
    readRef.current += 1;
    const read = readRef.current;
    try {
      const selection = await resolveSelection();
      if (read === readRef.current) setResolved(selection);
    } catch {
      if (read === readRef.current) setFailed(true);
    }
  };
  const openMenu = (event) => {
    setAnchor(event.currentTarget);
    setTrials(runTrials);
    readSelection();
  };
  const closeMenu = () => setAnchor(null);

  const keys = resolved?.keys ?? null;
  const callIds = resolved?.callIds ?? [];
  const scenarios = keys?.length ?? 0;
  const calls = scenarios * trials;
  const { data: capabilities } = useCapabilities();
  const maxCalls = capabilities?.run_limits?.max_executions_per_run;
  // Older servers don't advertise the ceiling; admission still enforces it.
  // Where the run plan opens, it sets trials and checks the call limit itself.
  const overLimit =
    !trialsInPlan && Number.isInteger(maxCalls) && calls > maxCalls;
  const ready = keys != null && scenarios > 0;
  const noScenario = keys != null && scenarios === 0;
  const blocked = !ready || overLimit;

  const start = () => {
    if (blocked) return;
    closeMenu();
    onRerun(keys, trialsInPlan ? runTrials : trials);
  };
  const startInRun = () => {
    if (!ready) return;
    closeMenu();
    onRerunInRun(callIds);
  };
  const regradeInRun = () => {
    if (!ready) return;
    closeMenu();
    onRerunEvalsInRun(callIds);
  };

  return (
    <Stack direction="row" alignItems="center" spacing={1} useFlexGap>
      {/* Sets the selection apart from the table controls beside it. */}
      <Divider orientation="vertical" flexItem sx={{ my: 0.5, mr: 0.5 }} />
      <Typography
        sx={{
          typography: "s2",
          fontWeight: 500,
          fontVariantNumeric: "tabular-nums",
          whiteSpace: "nowrap",
        }}
      >
        {countLabel}
      </Typography>
      <Button
        size="small"
        onClick={onClear}
        sx={{ color: "text.subtitle", minWidth: 0 }}
      >
        Clear
      </Button>
      {onAsk && (
        <CustomTooltip
          show={!!askDisabledReason}
          size="small"
          arrow
          title={askDisabledReason}
        >
          <span>
            <Button
              size="small"
              variant="outlined"
              disabled={!!askDisabledReason || asking}
              onClick={ask}
              startIcon={
                <Iconify icon="solar:question-circle-linear" width={14} />
              }
              sx={rerunButtonSx}
            >
              Ask a question
            </Button>
          </span>
        </CustomTooltip>
      )}
      {askFailed && (
        <Typography
          role="alert"
          sx={{ typography: "s3", color: "error.main", whiteSpace: "nowrap" }}
        >
          {askFailed}
        </Typography>
      )}
      <CustomTooltip
        show={!!disabledReason}
        size="small"
        arrow
        title={disabledReason}
      >
        <span>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!!disabledReason}
            onClick={openMenu}
            aria-haspopup="menu"
            aria-expanded={!!anchor}
            startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={11} />}
            sx={rerunButtonSx}
          >
            {allMatching || scenarioCount == null
              ? "Re-run"
              : `Re-run ${scenarioCount.toLocaleString()}`}
          </Button>
        </span>
      </CustomTooltip>

      <Popover
        open={!!anchor}
        anchorEl={anchor}
        onClose={closeMenu}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            sx: { mt: 0.75, width: 380, maxWidth: "calc(100vw - 32px)" },
          },
        }}
      >
        <Box role="menu" aria-label="Re-run options" sx={{ py: 0.75 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ px: 1.5, pt: 0.25, pb: 0.25 }}
          >
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "text.subtitle",
              }}
            >
              {failed
                ? "Couldn't read the selected scenarios"
                : keys == null
                  ? "Counting scenarios…"
                  : `Re-run ${plural(scenarios, "scenario")}`}
            </Typography>
            {failed && (
              <Button variant="outlined" size="small" onClick={readSelection} sx={{ minWidth: 0 }}>
                Try again
              </Button>
            )}
          </Stack>

          {onRerunInRun && (
            <>
              <RerunOption
                icon="solar:restart-bold"
                title="Re-run in this run"
                description={`Makes ${ready ? `these ${plural(callIds.length, "call")}` : "the calls"} again inside this run. Their new results replace the old ones.`}
                blocked={!ready}
                onSelect={startInRun}
              />
              {!onRerunEvalsInRun && <Divider />}
            </>
          )}

          {onRerunEvalsInRun && (
            <>
              <RerunOption
                icon="solar:checklist-minimalistic-bold"
                title="Re-run evals"
                description={`Grades ${ready ? `these ${plural(callIds.length, "call")}` : "the calls"} again inside this run. No new calls are made.`}
                blocked={!ready}
                onSelect={regradeInRun}
              />
              <Divider />
            </>
          )}

          {/* Set first, then act: Repeats sits above the new-simulation
              option, outside it, so changing it never starts the run. */}
          {(!trialsInPlan || noScenario) && (
            <>
              <Stack spacing={0.5} sx={{ px: 1.5, pt: 0.5, pb: 1 }}>
                {!trialsInPlan && (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    useFlexGap
                  >
                    {/* The same Repeats picker as the environment header. */}
                    <TrialsPicker
                      trials={trials}
                      onChange={setTrials}
                      scenarioCount={scenarios}
                    />
                    {ready && (
                      <Typography
                        component="output"
                        sx={{
                          typography: "s3",
                          fontWeight: 500,
                          fontVariantNumeric: "tabular-nums",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {`${plural(scenarios, "scenario")} × ${plural(trials, "repeat")} = ${plural(calls, "call")}`}
                      </Typography>
                    )}
                  </Stack>
                )}
                {ready && overLimit && (
                  <Typography sx={{ typography: "s3", color: "warning.main" }}>
                    {`That is ${calls.toLocaleString()} calls; a run allows up to ${maxCalls.toLocaleString()}. Lower Repeats or select fewer scenarios.`}
                  </Typography>
                )}
                {noScenario && (
                  <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                    None of the selected calls has a scenario to re-run.
                  </Typography>
                )}
              </Stack>
              <Divider />
            </>
          )}
          <RerunOption
            icon="solar:refresh-bold"
            title="Run as a new simulation"
            description={
              trialsInPlan
                ? "Opens the run plan with this run's versions and seed, and records a new run."
                : "Makes the calls again with the current agent and env, and records a new run."
            }
            blocked={blocked}
            onSelect={start}
          />
        </Box>
      </Popover>
    </Stack>
  );
}
RerunSelectionBar.propTypes = {
  selectedCalls: PropTypes.number.isRequired,
  scenarioCount: PropTypes.number,
  allMatching: PropTypes.bool,
  runTrials: PropTypes.number,
  // A new simulation opens the run plan, which sets trials: no Repeats here, and the run's own trials go along.
  trialsInPlan: PropTypes.bool,
  disabledReason: PropTypes.string,
  resolveSelection: PropTypes.func.isRequired,
  onRerun: PropTypes.func.isRequired,
  onRerunInRun: PropTypes.func,
  // Given, the ticked calls can be graded again inside this run.
  onRerunEvalsInRun: PropTypes.func,
  // Given, the bar offers "Ask a question" about the ticked calls.
  onAsk: PropTypes.func,
  askDisabledReason: PropTypes.string,
  // Changes whenever the ticked calls do.
  selectionKey: PropTypes.string,
  onClear: PropTypes.func.isRequired,
};
