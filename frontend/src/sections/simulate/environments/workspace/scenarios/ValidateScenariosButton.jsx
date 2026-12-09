import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Button,
  Fade,
  Stack,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  useRunningScenarioValidation,
  useScenarioValidation,
  useValidateScenarios,
} from "src/api/simulate-environments/scenariosHooks";
import { refusalText } from "../evals/refusalText";
import { LIFECYCLE_COPY, scenarioToolbarButtonSx } from "./scenarios.constants";

const COPY = LIFECYCLE_COPY.validate;

// Proves the default pair's scenarios in a sandbox: those with no proof yet, only `keys`, or every one with
// `reproveAll`. A validation already running when the page opens (before a reload, on another page) is followed
// instead of started again, since a press would only return it.
export default function ValidateScenariosButton({
  envId,
  keys = null,
  reproveAll = false,
  label = COPY.all,
  quiet = false,
  hideIcon = false,
  confirmCount = 0,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [validationJobId, setValidationJobId] = useState(null);
  // Re-prove all redoes proved scenarios too and holds Save meanwhile, so it asks first.
  const [confirming, setConfirming] = useState(false);
  const [message, setMessage] = useState(null);
  const start = useValidateScenarios(envId);
  const liveQuery = useRunningScenarioValidation(envId);
  const live = liveQuery.data;
  const status = useScenarioValidation(envId, validationJobId);
  const state = status.data?.state;
  const scoped = Boolean(keys?.length);
  // The running validation proves this button's cases: every case, or at least these.
  const covers =
    Boolean(live?.job_id) &&
    (!scoped ||
      !live.scenario_keys ||
      keys.every((key) => live.scenario_keys.includes(key)));
  const elsewhere =
    Boolean(live?.job_id) && !covers && live.job_id !== validationJobId;

  // The end is said once, as a toast, by the button that started or followed it.
  const told = useRef(null);
  // Follows each new validation that proves its cases, not only the first; never one whose end it already said.
  useEffect(() => {
    if (
      covers &&
      live.job_id !== validationJobId &&
      live.job_id !== told.current
    ) {
      setMessage(null);
      setValidationJobId(live.job_id);
    }
  }, [covers, live?.job_id, validationJobId]);
  useEffect(() => {
    if (!validationJobId || !state || state === "validating") return;
    if (told.current === validationJobId) return;
    told.current = validationJobId;
    if (quiet) return;
    if (state === "finished" && status.data?.proofs_recorded !== false) {
      enqueueSnackbar(COPY.done(status.data?.proved, status.data?.total), {
        variant: "success",
      });
    } else if (state === "finished") {
      enqueueSnackbar(status.data?.message || COPY.noResults, {
        variant: "error",
      });
    } else {
      enqueueSnackbar(COPY.failed(status.data?.message), {
        variant: state === "unavailable" ? "warning" : "error",
      });
    }
  }, [enqueueSnackbar, quiet, state, status.data, validationJobId]);

  // The server's answer holds it too, as the tab's line and the row marks read it, so they can't disagree.
  const running =
    start.isPending ||
    covers ||
    Boolean(validationJobId && (!state || state === "validating"));
  // Nothing a plain Validate would prove, said before the press. Re-prove all always has work.
  const nothing =
    !scoped && !reproveAll && !running && !elsewhere && live?.to_prove === 0;

  const onClick = async () => {
    setMessage(null);
    try {
      const result = await start.mutateAsync(
        scoped ? { keys } : reproveAll ? { reproveAll: true } : {},
      );
      if (result.state === "unavailable" || result.state === "ready") {
        setMessage(result.message || COPY.nothing);
        return;
      }
      setValidationJobId(result.job_id ?? null);
    } catch (error) {
      setMessage(refusalText(error, COPY.startFailed));
    }
  };

  // A whole validation that didn't finish changes nothing: every scenario keeps its state.
  const didNotFinish = state === "failed" || state === "unavailable";
  const ended =
    state === "finished" && status.data?.proofs_recorded === false
      ? status.data?.message || COPY.noResults
      : didNotFinish
        ? COPY.failed(status.data?.message)
        : null;
  let said = null;
  if (!quiet) {
    said = message || ended || (elsewhere ? COPY.elsewhere : null);
    // On the tab one line above says it for every button.
    if (running && scoped && !said) said = COPY.saveWaits;
  }

  // Proofs are recorded only when the validation ends, so it says how many it is proving, never how many are done.
  const text =
    running && scoped
      ? COPY.progress(keys.length)
      : nothing
        ? COPY.nothing
        : didNotFinish && !quiet
          ? COPY.tryAgain
          : label;

  let hint = reproveAll ? COPY.reproveAllHint : "";
  if (nothing) hint = live?.message || "";
  // A scenario's own button says it beside itself.
  else if (running && !scoped) hint = COPY.heldHint;

  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Tooltip arrow describeChild title={hint}>
        <span>
          <Button
            size="small"
            variant={quiet ? "text" : "outlined"}
            color="inherit"
            disabled={running || elsewhere || nothing || liveQuery.isLoading}
            onClick={reproveAll ? () => setConfirming(true) : onClick}
            startIcon={
              quiet || hideIcon ? null : (
                <Iconify icon="solar:shield-check-linear" width={16} />
              )
            }
            sx={scenarioToolbarButtonSx}
          >
            {text}
          </Button>
        </span>
      </Tooltip>
      <Fade
        in={Boolean(said)}
        timeout={reduceMotion ? 0 : undefined}
        unmountOnExit
      >
        <Typography
          role="status"
          sx={{ typography: "s3", color: "text.secondary" }}
        >
          {said}
        </Typography>
      </Fade>
      {reproveAll && (
        <ConfirmDialog
          open={confirming}
          onClose={() => setConfirming(false)}
          title={COPY.reproveConfirmTitle(confirmCount)}
          content={COPY.reproveConfirmBody}
          action={
            <Button
              variant="contained"
              onClick={() => {
                setConfirming(false);
                onClick();
              }}
            >
              {COPY.reproveAll}
            </Button>
          }
        />
      )}
    </Stack>
  );
}

ValidateScenariosButton.propTypes = {
  envId: PropTypes.string,
  keys: PropTypes.arrayOf(PropTypes.string),
  reproveAll: PropTypes.bool,
  label: PropTypes.string,
  quiet: PropTypes.bool,
  hideIcon: PropTypes.bool,
  // How many scenarios Re-prove all would prove, for its confirm.
  confirmCount: PropTypes.number,
};
