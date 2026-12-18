import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Stack,
  Tab,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  runAskKey,
  runAsksKey,
  stopAsk,
  useRunAsk,
  useRunAsks,
} from "src/api/simulate-environments/runAsks";

import { noteListed, requestOfAsk, settleListed } from "./askLaunch";
import { askTitleOf, whenOf } from "./askModel";
import AskTrialsComposer from "./AskTrialsComposer";
import { evaluationOfAsk } from "./evalModel";
import TrialAnswersView from "./TrialAnswersView";
import UseEvaluationComposer from "./UseEvaluationComposer";
import useRunCallIndex from "./useRunCallIndex";

/*
  The run's Evaluate tab: saved results on the left, newest first; on the
  right, ask a question about the run's saved trials, or read a result. The
  agent isn't run again, and a result never rewrites the run's own task
  checks. Use an evaluation scores the trials with one of the environment's
  evaluations: its result sits in the same rail and opens the same view.
*/
const MODES = { ASK: "ask", EVALUATION: "evaluation" };

export default function EvaluateTab({
  executionId,
  runLabel,
  disabledReason = null,
  canStop = !disabledReason,
  onOpenCall,
  askFor = null,
  onAskCallsUsed,
}) {
  const queryClient = useQueryClient();
  const {
    data,
    isLoading,
    error,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
  } = useRunAsks(executionId);
  const asks = data?.pages?.flatMap((page) => page.results) ?? [];
  const calls = useRunCallIndex(executionId);

  // Until the person picks, the newest result is open, or the composer when
  // there is none.
  const [picked, setPicked] = useState(null);
  const [composing, setComposing] = useState(null);
  const [seed, setSeed] = useState(null);
  const [mode, setMode] = useState(MODES.ASK);
  const [stopping, setStopping] = useState(false);
  const isComposing = composing ?? !asks.length;
  const openId = isComposing ? null : picked ?? asks[0]?.id ?? null;
  const blankFormOpen = isComposing && !seed;
  const newBlockedReason = !blankFormOpen
    ? null
    : asks.length
      ? "The form on the right is already a new one."
      : "Nothing saved yet. Fill in the form on the right to run your first question or evaluation.";
  const detail = useRunAsk(executionId, openId);
  const open = detail.data?.id === openId ? detail.data : null;

  // Calls ticked in the run's table and handed over open a fresh composer on
  // them, once: leaving that composer any way (Cancel, a saved result, Ask
  // again, a launch) lets them go, so coming back to the tab shows the results.
  const letHandOffGo = () => {
    if (askFor) onAskCallsUsed?.();
  };
  // The latest, for the settle effect below, which runs only when the list
  // changes.
  const letHandOffGoRef = useRef(letHandOffGo);
  letHandOffGoRef.current = letHandOffGo;
  // A launch from this visit got no answer. Only its settling lets the hand-off
  // go: one lost on an earlier visit leaves a newer hand-off alone.
  const lostHere = useRef(false);
  const openAsk = (id) => {
    letHandOffGo();
    setPicked(id);
    setComposing(false);
  };
  // A new composer opens on the mode asked for; asking again from a result
  // opens the mode that made it.
  const compose = (from = null, next = MODES.ASK) => {
    if (from) letHandOffGo();
    setSeed(from);
    setMode(next);
    setComposing(true);
  };
  useEffect(() => {
    if (askFor?.callIds?.length) {
      setSeed(null);
      // Ticked calls are asked about with a question, not an evaluation.
      setMode(MODES.ASK);
      setComposing(true);
      lostHere.current = false;
    }
  }, [askFor]);
  // "Ask again" (a seed) never gets the handed-over calls.
  const selectedIds = seed ? null : askFor?.callIds ?? null;
  // Cancel lets the hand-off go too, from either composer.
  const cancelCompose = asks.length
    ? () => {
        letHandOffGo();
        setComposing(false);
      }
    : undefined;
  const launched = (id) => {
    queryClient.invalidateQueries({ queryKey: runAsksKey(executionId) });
    setSeed(null);
    openAsk(id);
  };
  // A launch got no answer: it may have started, so the results are read
  // again. An ask of the same request listed ahead of those listed then is the
  // one it started, and it opens as an answered launch would: its key is
  // dropped, so the composer can't stay open saying a press sends the same one
  // again.
  const listed = JSON.stringify(asks.map((ask) => [ask.id, requestOfAsk(ask)]));
  const maybeLaunched = () => {
    lostHere.current = true;
    // A list that failed to load says nothing about what was there.
    if (!error)
      noteListed(
        executionId,
        asks.map((ask) => ask.id),
      );
    queryClient.invalidateQueries({ queryKey: runAsksKey(executionId) });
  };
  useEffect(() => {
    if (!executionId) return;
    const settled = settleListed(executionId, JSON.parse(listed));
    if (settled) {
      if (lostHere.current) {
        lostHere.current = false;
        letHandOffGoRef.current();
      }
      setSeed(null);
      setPicked(settled);
      setComposing(false);
    }
  }, [executionId, listed]);
  const stop = async () => {
    if (!openId || stopping) return;
    setStopping(true);
    try {
      const stopped = await stopAsk(executionId, openId);
      if (stopped?.id)
        queryClient.setQueryData(runAskKey(executionId, openId), stopped);
      queryClient.invalidateQueries({ queryKey: runAsksKey(executionId) });
    } catch (failure) {
      enqueueSnackbar(failure?.message || "Couldn't stop answering", {
        variant: "error",
      });
    } finally {
      setStopping(false);
    }
  };

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "minmax(0, 1fr)",
          md: "224px minmax(0, 1fr)",
        },
        columnGap: 3,
        rowGap: 2,
        alignItems: "stretch",
      }}
      data-testid="run-evaluate"
    >
      {/* ── saved results ── */}
      <Box
        sx={{
          // Width and style only: a responsive border shorthand resets the colour to the text colour.
          borderStyle: "solid",
          borderWidth: 0,
          borderRightWidth: { md: 1 },
          borderColor: "divider",
          pr: { xs: 0, md: 1.5 },
          minHeight: { md: "calc(100vh - 142px)" },
        }}
      >
        <Stack direction="row" alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ typography: "m3", fontWeight: 500, flex: 1 }}>
            Results
          </Typography>
          <Tooltip arrow placement="top" title={newBlockedReason ?? ""}>
            <span>
              <Button
                variant="outlined"
                size="small"
                disabled={Boolean(newBlockedReason)}
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
                onClick={() => compose()}
                sx={{ color: "text.primary" }}
              >
                New
              </Button>
            </span>
          </Tooltip>
        </Stack>
        {isLoading && <CircularProgress size={16} />}
        {error && (
          <Alert severity="error">
            {error?.message || "Couldn't read this run's results"}
          </Alert>
        )}
        {!isLoading && !error && !asks.length && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Questions and evaluations you run on this run&apos;s trials are kept
            here, each with its own id.
          </Typography>
        )}
        <Stack spacing={0.25} data-testid="evaluate-results">
          {asks.map((ask) => {
            const selected = !isComposing && ask.id === openId;
            return (
              <ButtonBase
                key={ask.id}
                onClick={() => openAsk(ask.id)}
                aria-current={selected ? "true" : undefined}
                sx={{
                  display: "block",
                  textAlign: "left",
                  width: "100%",
                  px: 1,
                  py: 0.75,
                  borderRadius: "6px",
                  bgcolor: selected ? "action.selected" : "transparent",
                  "&:hover": {
                    bgcolor: selected ? "action.selected" : "action.hover",
                  },
                }}
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s1",
                    fontWeight: 500,
                    color: "text.primary",
                  }}
                >
                  {askTitleOf(ask)}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {[
                    ask.questions?.length > 1
                      ? `${ask.questions.length} questions`
                      : null,
                    `${ask.requested} trials`,
                    ask.status === "running"
                      ? "answering"
                      : whenOf(ask.created_at),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              </ButtonBase>
            );
          })}
        </Stack>
        {hasNextPage && (
          <Button
            size="small"
            onClick={() => fetchNextPage()}
            disabled={isFetchingNextPage}
            sx={{ mt: 1 }}
          >
            {isFetchingNextPage ? "Loading…" : "Show older"}
          </Button>
        )}
      </Box>

      {/* ── ask, or read the answers ── */}
      <Box sx={{ minWidth: 0 }}>
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2.5 }}>
          {/* A saved result open: no tab is showing, so either opens. */}
          <SegmentedTabs
            value={isComposing ? mode : false}
            onChange={(_, value) =>
              (!isComposing || value !== mode) && compose(null, value)
            }
          >
            <Tab value={MODES.ASK} label="Ask a question" />
            <Tab value={MODES.EVALUATION} label="Use an evaluation" />
          </SegmentedTabs>
        </Stack>

        {isComposing ? (
          isLoading ? null : mode === MODES.EVALUATION ? (
            <UseEvaluationComposer
              key={`evaluation-${seed?.id || "new"}`}
              executionId={executionId}
              runLabel={runLabel}
              calls={calls}
              initial={seed}
              disabledReason={disabledReason}
              onCancel={cancelCompose}
              onLaunched={launched}
              onMaybeLaunched={maybeLaunched}
            />
          ) : (
            <AskTrialsComposer
              key={`ask-${seed?.id || "new"}-${askFor?.seq ?? 0}`}
              executionId={executionId}
              runLabel={runLabel}
              calls={calls}
              initial={seed}
              disabledReason={disabledReason}
              onCancel={cancelCompose}
              selectedIds={selectedIds}
              onSelectionUsed={onAskCallsUsed}
              onLaunched={launched}
              onMaybeLaunched={maybeLaunched}
            />
          )
        ) : detail.error ? (
          <Alert severity="error">
            {detail.error?.message || "Couldn't read this result"}
          </Alert>
        ) : !open ? (
          <CircularProgress size={20} />
        ) : (
          <TrialAnswersView
            key={open.id}
            ask={open}
            runLabel={runLabel}
            calls={calls}
            canStop={canStop}
            stopping={stopping}
            onStop={stop}
            onAskAgain={() =>
              compose(
                open,
                evaluationOfAsk(open) ? MODES.EVALUATION : MODES.ASK,
              )
            }
            onOpenCall={onOpenCall}
          />
        )}
      </Box>
    </Box>
  );
}
EvaluateTab.propTypes = {
  executionId: PropTypes.string,
  runLabel: PropTypes.string.isRequired,
  // Why the person can't ask here (a viewer, a run still going).
  disabledReason: PropTypes.string,
  // Whether the person may stop an ask. Stopping doesn't wait for the run.
  canStop: PropTypes.bool,
  onOpenCall: PropTypes.func,
  // Calls ticked in the run's table ({ callIds, seq }); a new seq opens a fresh composer.
  askFor: PropTypes.shape({
    callIds: PropTypes.arrayOf(PropTypes.string).isRequired,
    seq: PropTypes.number.isRequired,
  }),
  // Called when the person leaves the hand-off's composer: Cancel, a saved
  // result, Ask again, or any launch.
  onAskCallsUsed: PropTypes.func,
};
