import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { format, isSameYear } from "date-fns";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { useDebounce } from "src/hooks/use-debounce";
import {
  fetchScoreWritten,
  useScoreWritten,
} from "src/api/project/score-analytics";
import { ItemTitle } from "./Agreement";
import { itemHref } from "./scoreLinks";
import { ItemLink, OPENS_SX } from "./scoreParts";
import { NUM, Part, ROW_SX, ShowMore, text12, useShown } from "./ScorePart";
import { GIVER_NAMES, answerName, plural } from "./scoreText";

// What people wrote: the answers of a text score, or the comments beside the
// answers of any other. The latest few, then all of them a page at a time, or
// those that contain a word.

const SHOWN_COMMENTS = 5;
const SHOWN_ANSWERS = 10;
const PAGE = 20;

const dayAndTime = (at) => {
  const date = new Date(at);
  return format(
    date,
    isSameYear(date, new Date()) ? "d MMM, HH:mm" : "d MMM yyyy",
  );
};

const writerOf = (entry) =>
  entry.score_source === "human"
    ? entry.name || "Someone no longer here"
    : GIVER_NAMES[entry.score_source] ?? entry.score_source;

/** The same one again, when the list moved between two pages. */
const keyOf = ({ at, item, name, text }) =>
  [at, item.trace_id, item.span_id, item.session_id, name, text].join("|");

export default function Written({ projectId, report, given }) {
  const { distribution, details, window } = report;
  const { label } = distribution;
  const { written, written_total: total, scale } = details;
  const isText = distribution.kind === "text";
  const few = isText ? SHOWN_ANSWERS : SHOWN_COMMENTS;
  const [all, toggle] = useShown("written");
  const [search, setSearch] = useState("");
  const wanted = useDebounce(search.trim(), 300);
  const asked = {
    label_id: label.id,
    start_date: window.start,
    end_date: window.end,
    ...(given.source && { score_source: given.source }),
    ...(given.person && { annotator_id: given.person.id }),
    ...(wanted && { search: wanted }),
    limit: PAGE,
  };
  const query = useScoreWritten(projectId, asked, {
    enabled: Boolean(total) && (all || Boolean(wanted)),
  });
  const pages = query.data?.pages;
  // The page before another search is no answer to this one.
  const isRead = Boolean(pages) && !query.isPlaceholderData;
  const read = useMemo(() => {
    const seen = new Set();
    return (pages ?? [])
      .flatMap((page) => page.written)
      .filter((entry) => {
        const key = keyOf(entry);
        return !seen.has(key) && seen.add(key);
      });
  }, [pages]);
  if (!total) return null;

  const isOpen = all || Boolean(wanted);
  const listed = isOpen && (isRead || wanted) ? read : written;
  const shown = isOpen ? listed : written.slice(0, few);
  const matches = isRead ? pages[0].total : null;
  const noun = isText ? "answer" : "comment";
  const status = wanted
    ? matches == null
      ? "Looking…"
      : `${plural(matches, noun)} of ${total.toLocaleString()}`
    : shown.length < total
      ? `The latest ${shown.length.toLocaleString()} of ${total.toLocaleString()}`
      : `${total.toLocaleString()}`;
  const answerOf = (entry) =>
    isText ? "" : answerName(label.type, entry, scale).toLowerCase();
  const toOpen = (list) =>
    list.map((entry) => ({
      ...entry,
      key: keyOf(entry),
      who: [writerOf(entry), answerOf(entry)].filter(Boolean).join(", "),
    }));
  const entries = toOpen(shown);
  // An opened one steps on through all there are, not only the listed.
  const more = {
    total: wanted ? matches ?? entries.length : total,
    read: (offset) =>
      fetchScoreWritten(projectId, asked, offset).then((page) =>
        toOpen(page.written),
      ),
  };
  return (
    <Part
      title={isText ? "Answers" : "Comments"}
      aside={
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 1.5,
          }}
        >
          <Typography
            role="status"
            sx={{ ...text12, ...NUM, color: "text.tertiary" }}
          >
            {status}
          </Typography>
          {total > few && (
            <FormSearchField
              searchQuery={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder={`Search ${noun}s`}
              inputProps={{ "aria-label": `Search ${noun}s`, maxLength: 200 }}
              sx={{ width: 220 }}
            />
          )}
        </Box>
      }
    >
      <Box
        component="ul"
        aria-busy={isOpen && !isRead ? "true" : undefined}
        sx={{
          m: 0,
          p: 0,
          listStyle: "none",
          transition: "opacity 150ms",
          opacity: wanted && !isRead ? 0.6 : 1,
        }}
      >
        {entries.map((entry, index) => (
          <Box
            component="li"
            key={entry.key}
            sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
          >
            <ItemLink
              entries={entries}
              index={index}
              more={more}
              href={itemHref(projectId, entry.item, details.items_from)}
              data-testid="score-written"
              sx={{
                ...OPENS_SX,
                ...ROW_SX,
                py: 0.75,
                alignItems: "baseline",
                rowGap: 0.25,
                gridTemplateColumns: {
                  xs: "minmax(0, 1fr) auto",
                  md: "minmax(0, 1.4fr) minmax(0, 1fr) 180px 92px",
                },
              }}
            >
              <Typography
                sx={{
                  ...text12,
                  gridColumn: { xs: "1 / 3", md: "auto" },
                  overflowWrap: "anywhere",
                  display: "-webkit-box",
                  WebkitLineClamp: 4,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                }}
              >
                {entry.text}
              </Typography>
              <Box
                sx={{
                  minWidth: 0,
                  color: "text.tertiary",
                  gridColumn: { xs: "1 / 3", md: "auto" },
                }}
              >
                <ItemTitle item={entry.item} />
              </Box>
              <Typography noWrap sx={{ ...text12, color: "text.secondary" }}>
                {writerOf(entry)}
                {answerOf(entry) && (
                  <>
                    ,{" "}
                    <Box
                      component="span"
                      sx={{ color: "text.primary", fontWeight: 500 }}
                    >
                      {answerOf(entry)}
                    </Box>
                  </>
                )}
              </Typography>
              <Typography
                noWrap
                sx={{
                  ...text12,
                  ...NUM,
                  color: "text.tertiary",
                  textAlign: "right",
                }}
              >
                {dayAndTime(entry.at)}
              </Typography>
            </ItemLink>
          </Box>
        ))}
      </Box>
      {wanted && matches === 0 && (
        <Typography sx={{ ...text12, color: "text.secondary" }}>
          No {noun} contains “{wanted}”.
        </Typography>
      )}
      {query.isError && (
        <Typography role="alert" sx={{ ...text12, color: "text.secondary" }}>
          The {noun}s could not be read.{" "}
          <ShowMore onClick={() => query.refetch()}>Try again</ShowMore>
        </Typography>
      )}
      <Box sx={{ display: "flex", gap: 2 }}>
        {isOpen && query.hasNextPage && isRead && (
          <ShowMore
            onClick={() => query.fetchNextPage()}
            disabled={query.isFetchingNextPage}
          >
            {query.isFetchingNextPage
              ? "Loading…"
              : `Show ${Math.min(PAGE, matches - read.length)} more`}
          </ShowMore>
        )}
        {!wanted && total > few && (
          <ShowMore open={all} onClick={toggle}>
            {all ? "Show fewer" : `Show more of the ${total.toLocaleString()}`}
          </ShowMore>
        )}
      </Box>
    </Part>
  );
}
Written.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
  given: PropTypes.shape({ source: PropTypes.string, person: PropTypes.object })
    .isRequired,
};
