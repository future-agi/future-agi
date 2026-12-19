import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { answerText } from "../instantEvalAnswers";
import { ANSWER_TYPES } from "../instantEvalPayloads";
import { answerColor, problemAnswerColor } from "../results/answerColors";
import { formatShare } from "./viz/askAnswers";
import { answeredSplit } from "./askFilter";

// A rail card's answers: the History cards' and the Always on cards'.

/**
 * The first question's answers as a thin bar, with the rows Jev couldn't
 * answer hatched in red at its end. While a run is answering, `rows` is how
 * many it reads: the rows not answered yet are the bar's neutral remainder,
 * so it never reads full before it is.
 */
export function SplitBar({ item, counts, hub = false, rows = null }) {
  const theme = useTheme();
  // In the hub the answer you want less of reads red and the other grey.
  const colorOf = hub ? problemAnswerColor : answerColor;
  const { labels, answered, failed } = answeredSplit(item, counts);
  const total = answered + failed;
  if (!total) return null;
  const pending = rows != null && rows > total ? rows - total : 0;
  const width = total + pending;
  const text = [
    ...labels.map((entry) => `${answerText(entry.label)} ${entry.count}`),
    ...(failed ? [`couldn't answer ${failed}`] : []),
    ...(pending ? [`not answered yet ${pending}`] : []),
  ].join(" · ");
  return (
    <Box
      role="img"
      aria-label={`Answers: ${text}`}
      title={text}
      sx={{
        display: "flex",
        height: 6,
        borderRadius: 3,
        overflow: "hidden",
        bgcolor: alpha(theme.palette.text.disabled, 0.15),
      }}
    >
      {labels.map((entry) => (
        <Box
          key={entry.label}
          sx={{
            width: `${(entry.count / width) * 100}%`,
            bgcolor: colorOf(item, entry.label, theme),
          }}
        />
      ))}
      {failed > 0 && (
        <Box
          data-testid="rail-failed"
          sx={{
            width: `${(failed / width) * 100}%`,
            backgroundImage: `repeating-linear-gradient(135deg, ${theme.palette.status.danger.solid} 0 2px, transparent 2px 4px)`,
          }}
        />
      )}
      {/* The track itself shows through: not answered yet. */}
      {pending > 0 && (
        <Box
          data-testid="rail-pending"
          sx={{ width: `${(pending / width) * 100}%` }}
        />
      )}
    </Box>
  );
}

SplitBar.propTypes = {
  item: PropTypes.object.isRequired,
  counts: PropTypes.object,
  hub: PropTypes.bool,
  // The rows a live run reads, for its not-yet-answered remainder.
  rows: PropTypes.number,
};

/**
 * The answer a card leads with: a Yes/No question's Yes count ("25 Yes");
 * a category question's top answer, as its share in the hub ("Refunds 34%")
 * and as its count on Observe.
 */
export function topAnswer(item, counts, inHub = false) {
  const split = answeredSplit(item, counts);
  if (inHub && item.answerType !== ANSWER_TYPES.CATEGORY) {
    const yes = split.labels.find((entry) => entry.label === "Yes");
    if (yes) return `${yes.count.toLocaleString()} Yes`;
  }
  const top = [...split.labels].sort((a, b) => b.count - a.count)[0];
  if (!top?.count) return "";
  if (inHub && item.answerType === ANSWER_TYPES.CATEGORY)
    return `${answerText(top.label)} ${formatShare(top.share)}`;
  return `${top.count.toLocaleString()} ${answerText(top.label)}`;
}
