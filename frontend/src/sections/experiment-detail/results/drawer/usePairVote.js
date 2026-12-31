import { useMemo } from "react";
import { pairwiseOptions } from "src/sections/develop-detail/Review/reviewModel";
import { isTextInput } from "src/utils/keyboard-guards";

// The pairwise vote of the result drawer: the same vote, saved by the same
// request, as the `Human preference` column of the experiment's results
// (ResultsGrid.jsx, usePairwise).

export const VOTE_ELSEWHERE =
  "To vote, open the experiment's Data tab with exactly two runs in view.";
export const VOTE_READ_ONLY = "Voting needs edit access to this dataset.";
export const VOTE_COUNTS =
  "Votes are saved and count in the Human preference column.";
const VOTES_LOADING = "Loading your votes…";
const VOTES_NOT_LOADED = "Could not load your votes. Reload the page to vote.";
const VOTE_NOT_SAVED = "Could not save your vote. Try again.";

/**
 * A row's vote in the drawer, by side: "A" the baseline, "B" the other run.
 * `pairwise` is usePairwise's answer plus `runIds`, the two runs in the
 * column's order. The server counts votes per ordered pair (run_a, run_b), so
 * the drawer keeps that order and names the winning run in it, whichever of
 * the two is the baseline here. Pure but for `cast`.
 *
 * `{canVote, busy, choice, choices, note, cast}`: `choices` is every row's
 * vote of the viewer (null until it is known), `note` the sentence to show.
 */
export function pairVoteState({ pairwise, A, B, exampleId, readOnly }) {
  const { enabled, summary, save, runIds = [] } = pairwise ?? {};
  const offered = Boolean(
    enabled && A && B && A !== B && runIds.includes(A) && runIds.includes(B),
  );
  const mine = offered ? summary?.data?.mine : null;
  // The side a stored winner ("a" | "b" | "tie") is on here.
  const sideOf = (winner) => {
    if (winner === "a") return runIds[0] === A ? "A" : "B";
    if (winner === "b") return runIds[1] === A ? "A" : "B";
    return winner === "tie" ? "tie" : null;
  };
  const choices = mine
    ? Object.fromEntries(
        Object.entries(mine).map(([id, winner]) => [id, sideOf(winner)]),
      )
    : null;
  const note = !offered
    ? VOTE_ELSEWHERE
    : readOnly
      ? VOTE_READ_ONLY
      : save?.isError && save.variables?.row_id === exampleId
        ? VOTE_NOT_SAVED
        : mine
          ? VOTE_COUNTS
          : summary?.isError
            ? VOTES_NOT_LOADED
            : VOTES_LOADING;
  const canVote = Boolean(mine && !readOnly && exampleId);
  return {
    canVote,
    busy: Boolean(save?.isPending),
    choice: choices?.[exampleId] ?? null,
    choices,
    note,
    cast: (choice, options) => {
      if (!canVote || save.isPending) return;
      const winner =
        choice === "tie"
          ? "tie"
          : (choice === "A" ? A : B) === runIds[0]
            ? "a"
            : "b";
      save.mutate({ row_id: exampleId, winner }, options);
    },
  };
}

// Digits never fire inside text fields or open lists (menus, listboxes,
// sliders), and never while a dialog or popover is open.
export const voteKeysBlocked = (el) =>
  isTextInput(el) ||
  Boolean(el?.closest?.('[role="listbox"], [role="menu"], [role="slider"]')) ||
  Boolean(
    typeof document !== "undefined" &&
      document.querySelector(
        ".MuiDialog-root, .MuiPopover-root, .MuiMenu-root",
      ),
  );

/**
 * The Compare tab's vote: baseline (A) vs the focused run (B), shown as
 * baseline better / tie / candidate better. Returns pairVoteState's answer
 * with `{active, options, labelA, labelB}`; `active` is false with fewer than
 * two runs.
 */
export function usePairVote({
  exampleId,
  runs,
  baselineId,
  focusedRunId,
  pairwise,
  readOnly,
}) {
  const base = (runs ?? []).find((r) => r.run_id === baselineId) ?? runs?.[0];
  const focused =
    (runs ?? []).find(
      (r) => r.run_id === focusedRunId && r.run_id !== base?.run_id,
    ) ?? (runs ?? []).find((r) => r.run_id !== base?.run_id);
  const A = base?.run_id ?? null;
  const B = focused?.run_id ?? null;
  const active = Boolean(A && B && exampleId);
  const options = useMemo(
    () =>
      pairwiseOptions({
        left: "A",
        labelA: base?.label,
        labelB: focused?.label,
      }),
    [base?.label, focused?.label],
  );
  return {
    ...pairVoteState({ pairwise, A, B, exampleId, readOnly }),
    active,
    options,
    labelA: base?.label,
    labelB: focused?.label,
  };
}
