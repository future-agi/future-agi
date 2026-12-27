import React, { useContext, useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { format } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import { useAuthContext } from "src/auth/hooks";
import { paths } from "src/routes/paths";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { STANDINGS, allDifferences, inOrder, isOpenFor } from "./ownAnswer";
import { itemHref } from "./scoreLinks";
import {
  AnswerChip,
  Hint,
  ItemLink,
  OPENS_SX,
  OpenItemContext,
  TEXT_LINK_SX,
} from "./scoreParts";
import {
  LIST_SX,
  Part,
  ROW_SX,
  ShowMore,
  text12,
  useShown,
} from "./ScorePart";
import {
  agreementText,
  differText,
  endUsersText,
  standingText,
} from "./scoreText";

// Whether those who scored the same things say the same: the reviewers among
// each other, and the reviewers and the end users, each with what is counted
// and what it means. Below them one list of the things on which anybody
// differs, to go through one by one. The ones that wait for the reader come
// first.

const SHOWN_DIFFERENCES = 5;
/** Where the list of scores leads from a number of differences. */
export const AGREEMENT_ID = "agreement";

/** One listed trace, span or session: what it was about. */
export function ItemTitle({ item }) {
  const id = item.trace_id || item.session_id || item.span_id || "";
  const kind =
    item.source_type === "trace_session"
      ? "Session"
      : item.source_type === "observation_span"
        ? "Span"
        : "Trace";
  return (
    <OverflowTooltip title={item.title || id}>
      <Typography noWrap sx={text12}>
        {item.title || `${kind} ${id.slice(0, 8)}`}
      </Typography>
    </OverflowTooltip>
  );
}
ItemTitle.propTypes = { item: PropTypes.object.isRequired };

/** Answers stand below their trace where the list is narrow. */
const WIDE = "@container (min-width: 560px)";

/** One thing on which they differ, with what each said. */
function Difference({ projectId, entries, index, label, scale, itemsFrom }) {
  const entry = entries[index];
  return (
    <Box
      component="li"
      sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
    >
      <ItemLink
        entries={entries}
        index={index}
        href={itemHref(projectId, entry.item, itemsFrom)}
        data-testid="score-difference"
        sx={{
          ...OPENS_SX,
          ...ROW_SX,
          minHeight: 34,
          py: 0.5,
          rowGap: 0.5,
          gridTemplateColumns: "minmax(0, 1fr) 44px",
          [WIDE]: {
            gridTemplateColumns:
              "minmax(200px, 1fr) minmax(0, max-content) 44px",
          },
        }}
      >
        <Box sx={{ minWidth: 0, gridColumn: 1, gridRow: 1 }}>
          <ItemTitle item={entry.item} />
        </Box>
        <Typography
          variant="caption"
          sx={{
            color: "text.tertiary",
            whiteSpace: "nowrap",
            textAlign: "right",
            gridColumn: 2,
            gridRow: 1,
            [WIDE]: { gridColumn: 3 },
          }}
        >
          {format(new Date(entry.at), "d MMM")}
        </Typography>
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            gap: 0.5,
            gridColumn: "1 / 3",
            gridRow: 2,
            [WIDE]: {
              gridColumn: 2,
              gridRow: 1,
              justifyContent: "flex-end",
            },
          }}
        >
          {entry.answers.map((answer) => (
            <AnswerChip
              key={`${answer.score_source}-${answer.annotator_id ?? ""}`}
              answer={answer}
              type={label.type}
              scale={scale}
              marksComment
            />
          ))}
        </Box>
      </ItemLink>
    </Box>
  );
}
Difference.propTypes = {
  projectId: PropTypes.string,
  entries: PropTypes.array.isRequired,
  index: PropTypes.number.isRequired,
  label: PropTypes.object.isRequired,
  scale: PropTypes.object,
  itemsFrom: PropTypes.string,
};

/** The differences by how they stand; `counts` says how many there are of
 * each, where that is known. */
function Differences({ entries, order, counts, isCut, ...list }) {
  const [all, toggle] = useShown("reviewers");
  const shown = all ? entries.length : SHOWN_DIFFERENCES;
  const standings = STANDINGS.filter((standing) =>
    entries.some((entry) => entry.standing === standing),
  );
  return (
    <Box sx={{ containerType: "inline-size", mt: 1 }}>
      {order && (
        <Typography
          variant="caption"
          component="p"
          data-testid="score-differ"
          sx={{ color: "text.tertiary", mb: 0.5 }}
        >
          {order}
        </Typography>
      )}
      {standings.map((standing) => {
        const rows = [...entries.keys()].filter(
          (index) => index < shown && entries[index].standing === standing,
        );
        if (!rows.length) return null;
        const heading =
          standing !== "open" && standings.length > 1
            ? standingText(standing, counts[standing])
            : "";
        return (
          <React.Fragment key={standing}>
            {heading && (
              <Typography
                component="h3"
                variant="caption"
                sx={{ color: "text.tertiary", mt: 1, mb: 0.5 }}
              >
                {heading}
              </Typography>
            )}
            <Box component="ul" sx={LIST_SX} aria-label={heading || undefined}>
              {rows.map((index) => (
                <Difference
                  key={index}
                  entries={entries}
                  index={index}
                  {...list}
                />
              ))}
            </Box>
          </React.Fragment>
        );
      })}
      {entries.length > SHOWN_DIFFERENCES && (
        <ShowMore open={all} onClick={toggle}>
          {all
            ? "Show fewer"
            : `Show ${isCut ? "the first" : "all"} ${entries.length}`}
        </ShowMore>
      )}
    </Box>
  );
}
Differences.propTypes = {
  entries: PropTypes.array.isRequired,
  order: PropTypes.string,
  counts: PropTypes.object.isRequired,
  isCut: PropTypes.bool,
};

/** "Go through the 14 open", "the other 9" once the reader has answered some,
 * or all of them where none waits for the reader. The list of very many
 * differences ends before they do. */
const goThrough = (waiting, answered, listed, isCut) => {
  if (waiting && isCut) return `Go through the first ${waiting}`;
  if (waiting === listed)
    return listed === 1 ? "Open it" : `Go through the ${listed}`;
  if (waiting === 1) return "Look at the open one";
  if (waiting)
    return answered
      ? `Go through the other ${waiting}`
      : `Go through the ${waiting} open`;
  if (isCut) return `Look through the first ${listed}`;
  return listed === 1 ? "Look at it" : `Look through the ${listed}`;
};

/** What is counted, and what it means. */
function Group({ title, fact, detail, hint, children }) {
  return (
    <Box role="group" aria-label={title || undefined} sx={{ minWidth: 0 }}>
      {title && (
        <Typography
          component="h3"
          sx={{ ...text12, fontWeight: 600, color: "text.secondary" }}
        >
          {title}
        </Typography>
      )}
      <Typography
        component="div"
        sx={{
          ...text12,
          maxWidth: "68ch",
          color: "text.secondary",
          textWrap: "pretty",
        }}
      >
        <Box component="span" sx={{ color: "text.primary", fontWeight: 500 }}>
          {fact}
        </Box>{" "}
        {detail && (hint ? <Hint title={hint}>{detail}</Hint> : detail)}
        {children}
      </Typography>
    </Box>
  );
}
Group.propTypes = {
  title: PropTypes.string,
  fact: PropTypes.string.isRequired,
  detail: PropTypes.string,
  hint: PropTypes.string,
  children: PropTypes.node,
};

export default function Agreement({ projectId, report }) {
  const open = useContext(OpenItemContext);
  const { user } = useAuthContext();
  const { distribution, details } = report;
  const { reviewers, end_users: endUsers, scale } = details;
  const entries = useMemo(
    () => inOrder(allDifferences(reviewers, endUsers), user?.id),
    [reviewers, endUsers, user?.id],
  );
  const among = agreementText(reviewers, distribution, scale);
  const against = endUsers && endUsersText(endUsers, distribution, scale);
  const of = (standing) =>
    entries.filter((entry) => entry.standing === standing);
  const waiting = of("open").filter((entry) =>
    isOpenFor(entry, user?.id),
  ).length;
  const answered = of("open").length - waiting;
  const isOpposedCut = endUsers?.differ > endUsers?.differences.length;
  const isCut = isOpposedCut || reviewers.differ > reviewers.differences.length;
  return (
    <Part id={AGREEMENT_ID} title="Do they agree?">
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "flex-start",
          columnGap: 4,
          rowGap: 1,
        }}
      >
        <Box
          sx={{
            display: "grid",
            flex: "1 1 260px",
            columnGap: 4,
            rowGap: 1.5,
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              ...(against && { md: "minmax(0, 1fr) minmax(0, 1fr)" }),
            },
          }}
        >
          <Group
            title={against ? "The reviewers" : ""}
            fact={among.fact}
            detail={among.means}
            hint={among.hint}
          >
            {!reviewers.n && (
              <>
                An{" "}
                <Box
                  component={RouterLink}
                  to={paths.dashboard.annotations.queues}
                  sx={TEXT_LINK_SX}
                >
                  annotation queue
                </Box>{" "}
                can hand the same traces to several people.
              </>
            )}
          </Group>
          {against && (
            <Group
              title="Reviewers and end users"
              fact={against.fact}
              detail={against.detail}
            />
          )}
        </Box>
        {open && entries.length > 0 && (
          <Button
            size="small"
            variant="outlined"
            onClick={(event) =>
              open(entries, 0, { opener: event.currentTarget })
            }
          >
            {goThrough(waiting, answered, entries.length, isCut)}
          </Button>
        )}
      </Box>
      {entries.length > 0 && (
        <Differences
          entries={entries}
          order={differText(reviewers, answered)}
          counts={{
            opposed: isOpposedCut ? null : of("opposed").length,
            settled: reviewers.differ - reviewers.tied,
          }}
          isCut={isCut}
          projectId={projectId}
          label={distribution.label}
          scale={scale}
          itemsFrom={details.items_from}
        />
      )}
    </Part>
  );
}
Agreement.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
};
