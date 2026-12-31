import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Typography } from "@mui/material";
import ConfirmPairDialog from "./confirm-pair-dialog";
import { isSamePairSource, pairSourceLabel } from "./pair-sources";

function selectionHint({ ticked, kept, selectedAll }) {
  if (selectedAll) return "Tick the rows of a pair one by one.";
  if (kept) {
    const label = `A is ${pairSourceLabel(kept)}.`;
    if (ticked.length === 1) return `${label} B is ready.`;
    return ticked.length
      ? `${label} Leave only one other row ticked for B.`
      : `${label} Tick one row for B, here or in another source.`;
  }
  if (ticked.length === 2) return "2 selected";
  if (ticked.length === 1) {
    return "Tick a second row, or keep this one as A and pick B elsewhere.";
  }
  return ticked.length
    ? `A pair has two sources. Untick ${ticked.length - 2}.`
    : "No rows selected";
}

/**
 * The footer of the item picker for a pairwise queue: two ticked rows are a
 * pair, or one ticked row is kept as A while B is picked somewhere else.
 */
export default function PairSelectionFooter({
  queueId,
  sources,
  problem,
  selectedAll,
  keptSource,
  onKeepSource,
  onAdded,
  onCancel,
}) {
  const [pair, setPair] = useState(null);
  const ticked = selectedAll
    ? []
    : sources.filter(
        (source) => !keptSource || !isSamePairSource(source, keptSource),
      );
  const nextPair = keptSource ? [keptSource, ...ticked] : ticked;

  return (
    <>
      <Typography
        variant="caption"
        color="text.secondary"
        role="status"
        sx={{ flex: "1 1 220px", minWidth: 0 }}
      >
        {problem || selectionHint({ ticked, kept: keptSource, selectedAll })}
      </Typography>
      {keptSource ? (
        <Button onClick={() => onKeepSource(null)} sx={{ flexShrink: 0 }}>
          Clear A
        </Button>
      ) : (
        ticked.length === 1 && (
          <Button
            onClick={() => onKeepSource(ticked[0])}
            sx={{ flexShrink: 0 }}
          >
            Keep as A
          </Button>
        )
      )}
      <Button
        variant="outlined"
        color="primary"
        onClick={onCancel}
        sx={{ minWidth: 140, flexShrink: 0 }}
      >
        Cancel
      </Button>
      <Button
        variant="contained"
        color="primary"
        disabled={nextPair.length !== 2}
        onClick={() => setPair(nextPair)}
        sx={{ minWidth: 140, flexShrink: 0 }}
      >
        Add pair
      </Button>
      {pair && (
        <ConfirmPairDialog
          queueId={queueId}
          sources={pair}
          onAdded={onAdded}
          onClose={() => setPair(null)}
        />
      )}
    </>
  );
}

PairSelectionFooter.propTypes = {
  queueId: PropTypes.string.isRequired,
  sources: PropTypes.arrayOf(PropTypes.object).isRequired,
  problem: PropTypes.string,
  selectedAll: PropTypes.bool,
  keptSource: PropTypes.object,
  onKeepSource: PropTypes.func.isRequired,
  onAdded: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};
