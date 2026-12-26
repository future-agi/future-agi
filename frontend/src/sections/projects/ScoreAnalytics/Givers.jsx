import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { OpensItems, ResultLine, hasLine } from "./scoreParts";
import {
  COUNT_SX,
  LIST_SX,
  NUM,
  Notes,
  ROW_SX,
  ShowMore,
  text12,
  useShown,
} from "./ScorePart";
import {
  SOURCE_LABELS,
  apartText,
  measureName,
  measureValue,
  plural,
} from "./scoreText";

// Who gave the answers of a score, each with their own result on one line, so
// that one sees who stands where. Somebody who is further from the others on
// the same traces than chance explains is named with it: the result of
// everybody depends on how much of it is theirs.

const SHOWN_PEOPLE = 8;

const giverName = (entry) =>
  entry.score_source === "human"
    ? entry.name || "Someone no longer here"
    : SOURCE_LABELS[entry.score_source] ?? entry.score_source;

export default function Givers({ report, linksOf }) {
  const [all, toggle] = useShown("people");
  const { distribution, details } = report;
  const { people, people_total: total, scale, headline } = details;
  const measured = distribution.kind !== "text";
  const isShare = distribution.kind === "categorical";
  const drawn = measured && hasLine(distribution, scale);
  const shown = all ? people : people.slice(0, SHOWN_PEOPLE);
  const columns = !measured
    ? "minmax(0, 1fr) 56px"
    : drawn
      ? {
          xs: "minmax(0, 1fr) 72px 56px",
          sm: "minmax(0, 1.2fr) 72px minmax(60px, 0.8fr) 56px",
        }
      : "minmax(0, 1fr) 72px 56px";
  const measure = measureName(distribution, headline.category);
  const say = (value) => measureValue(distribution, value, scale);
  return (
    <>
      <Box
        aria-hidden
        sx={{ ...ROW_SX, minHeight: 20, gridTemplateColumns: columns }}
      >
        <span />
        {measured && (
          <Typography noWrap variant="caption" sx={{ color: "text.tertiary" }}>
            {measure}
          </Typography>
        )}
        {drawn && (
          <Box component="span" sx={{ display: { xs: "none", sm: "block" } }} />
        )}
        <Typography
          variant="caption"
          sx={{ color: "text.tertiary", textAlign: "right" }}
        >
          Answers
        </Typography>
      </Box>
      <Box component="ul" sx={LIST_SX}>
        {shown.map((entry) => {
          const name = giverName(entry);
          const value = measured ? say(entry.value) : "";
          const isHuman = entry.score_source === "human";
          const apart = apartText(entry.apart, distribution, scale);
          return (
            <Box
              component="li"
              key={`${entry.score_source}-${entry.annotator_id ?? ""}`}
            >
              <OpensItems
                links={linksOf(entry.items, {
                  source: entry.score_source,
                  ...(isHuman && {
                    person: { id: entry.annotator_id, name: entry.name },
                  }),
                })}
                label={[
                  `${name}: ${plural(entry.n, "answer")}${
                    measured ? `, ${measure.toLowerCase()} ${value}` : ""
                  }`,
                  apart,
                ]
                  .filter(Boolean)
                  .join(". ")}
                data-testid="score-giver"
                sx={{ ...ROW_SX, gridTemplateColumns: columns }}
              >
                <OverflowTooltip title={name}>
                  <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
                    {name}
                  </Typography>
                </OverflowTooltip>
                {measured && (
                  <Typography sx={{ ...text12, ...NUM }}>{value}</Typography>
                )}
                {drawn && (
                  <Box sx={{ display: { xs: "none", sm: "block" } }}>
                    <ResultLine
                      value={entry.value}
                      all={people.length > 1 ? headline.value : null}
                      isShare={isShare}
                      scale={scale}
                    />
                  </Box>
                )}
                <Typography sx={{ ...COUNT_SX, color: "text.tertiary" }}>
                  {entry.n.toLocaleString()}
                </Typography>
                {apart && (
                  <Typography
                    data-testid="score-apart"
                    sx={{
                      ...text12,
                      gridColumn: "1 / -1",
                      mt: -0.5,
                      pb: 0.5,
                      color: "text.secondary",
                    }}
                  >
                    {apart}
                  </Typography>
                )}
              </OpensItems>
            </Box>
          );
        })}
      </Box>
      {people.length > SHOWN_PEOPLE && (
        <ShowMore open={all} onClick={toggle}>
          {all
            ? "Show fewer"
            : `Show ${total > people.length ? `the first ${people.length} of ${total}` : `all ${total}`}`}
        </ShowMore>
      )}
      {drawn && people.length > 1 && (
        <Notes
          notes={[
            {
              text: `The line down: all together, ${say(headline.value)}.`,
              display: { xs: "none", sm: "block" },
            },
          ]}
        />
      )}
    </>
  );
}
Givers.propTypes = {
  report: PropTypes.object.isRequired,
  linksOf: PropTypes.func.isRequired,
};
