// Why a board lists no run, from the server's empty_reason code.
export const EMPTY_BOARD_SENTENCES = {
  legacy_only:
    "This dataset's experiments were created before runs were tracked. Re-run one to rank it here.",
  no_runs:
    "These datasets have no runs yet. Run an experiment on one to rank it here.",
  filter_mismatch:
    "No finished run on these datasets matches yet. A run that matches shows up here the next time the board is read.",
};

export function emptyBoardSentence(reason) {
  return EMPTY_BOARD_SENTENCES[reason] ?? EMPTY_BOARD_SENTENCES.filter_mismatch;
}
