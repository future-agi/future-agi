import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { answerText } from "../instantEvalAnswers";
import { answerColor, problemAnswerColor } from "../results/answerColors";
import { answeredSplit } from "./askFilter";
import { withUnwanted } from "./viz/askAnswers";

// A rail card's answers bar: the History cards' and the Always on cards'.
// The figure beside it is askFilter's topAnswer.

/**
 * The first question's answers as a thin bar, with the rows Jev couldn't
 * answer hatched in red at its end. While a run is answering, `rows` is how
 * many it reads: the rows not answered yet are the bar's neutral remainder,
 * so it never reads full before it is, and is the whole bar before the
 * first answer lands.
 */
export function SplitBar({ item: asked, counts, hub = false, rows = null }) {
  const theme = useTheme();
  // In the hub the answer you want less of reads red and the other grey, as
  // the run page marks it; a neutral question keeps its own two colours.
  const colorOf = hub ? problemAnswerColor : answerColor;
  const item = hub ? withUnwanted(asked) : asked;
  const { labels, answered, failed } = answeredSplit(item, counts);
  const total = answered + failed;
  // Before its first answer a run's bar is all remainder; without the rows
  // it reads there is nothing to draw.
  if (!total && !(rows > 0)) return null;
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
