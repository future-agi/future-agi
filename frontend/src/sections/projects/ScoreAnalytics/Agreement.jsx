import React, { useContext, useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import { format } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import { useAuthContext } from "src/auth/hooks";
import { paths } from "src/routes/paths";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { inOrder, isOpenFor } from "./ownAnswer";
import { itemHref } from "./scoreLinks";
import {
  AnswerChip,
  Hint,
  ItemLink,
  OPENS_SX,
  OpenItemContext,
  TEXT_LINK_SX,
} from "./scoreParts";
import { Part, ROW_SX, ShowMore, text12, useShown } from "./ScorePart";
import { agreementText, differText, endUsersText } from "./scoreText";

// Whether those who scored the same things say the same: the reviewers among
// each other, and the reviewers and the end users. Each with what is counted,
// what it means, and the things on which they differ, to go through one by one.
// Those are open on which no answer has more than half: another one can give it
// to them. The ones that wait for the reader come first.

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

function Differences({ projectId, part, found, label, scale, itemsFrom }) {
  const [all, toggle] = useShown(part);
  const { differences, differ, order } = found;
  if (!differences.length) return null;
  const shown = all ? differences : differences.slice(0, SHOWN_DIFFERENCES);
  return (
    <Box sx={{ containerType: "inline-size", mt: 1 }}>
      <Typography
        variant="caption"
        component="p"
        data-testid="score-differ"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        {order}
      </Typography>
      <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {shown.map((entry, index) => (
          <Box
            component="li"
            // eslint-disable-next-line react/no-array-index-key
            key={index}
            sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
          >
            <ItemLink
              entries={differences}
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
        ))}
      </Box>
      {differences.length > SHOWN_DIFFERENCES && (
        <ShowMore open={all} onClick={toggle}>
          {all
            ? "Show fewer"
            : differ > differences.length
              ? `Show ${differences.length} of the ${differ.toLocaleString()} they differ on`
              : `Show all ${differ} they differ on`}
        </ShowMore>
      )}
    </Box>
  );
}
Differences.propTypes = {
  projectId: PropTypes.string,
  part: PropTypes.string.isRequired,
  found: PropTypes.object.isRequired,
  label: PropTypes.object.isRequired,
  scale: PropTypes.object,
  itemsFrom: PropTypes.string,
};

/** "Go through the 14 open", "the other 9" once the reader has answered some,
 * or all of them where none waits for the reader. The list of very many
 * differences ends before they do. */
const goThrough = (waiting, answered, { differ, differences }) => {
  const isCut = differ > differences.length;
  if (waiting && isCut) return `Go through the first ${waiting}`;
  if (waiting === differ)
    return differ === 1 ? "Open it" : `Go through the ${differ}`;
  if (waiting === 1) return "Look at the open one";
  if (waiting)
    return answered
      ? `Go through the other ${waiting}`
      : `Go through the ${waiting} open`;
  if (isCut) return `Look through the first ${differences.length}`;
  return differ === 1 ? "Look at it" : `Look through the ${differ}`;
};

function Group({ title, fact, detail, hint, found, children, ...list }) {
  const open = useContext(OpenItemContext);
  const { user } = useAuthContext();
  const differences = useMemo(
    () => inOrder(found.differences, user?.id),
    [found.differences, user?.id],
  );
  const tied = differences.filter((entry) => !entry.majority);
  const waiting = tied.filter((entry) => isOpenFor(entry, user?.id)).length;
  const answered = tied.length - waiting;
  const ordered = {
    ...found,
    differences,
    order: differText(found, { answered, type: list.label.type }),
  };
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
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "flex-start",
          justifyContent: "space-between",
          columnGap: 2,
          rowGap: 0.75,
        }}
      >
        <Typography
          component="div"
          sx={{
            ...text12,
            flex: "1 1 260px",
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
        {open && differences.length > 0 && (
          <Button
            size="small"
            variant="outlined"
            onClick={(event) =>
              open(differences, 0, { opener: event.currentTarget })
            }
          >
            {goThrough(waiting, answered, ordered)}
          </Button>
        )}
      </Box>
      <Differences found={ordered} {...list} />
    </Box>
  );
}
Group.propTypes = {
  title: PropTypes.string,
  fact: PropTypes.string.isRequired,
  detail: PropTypes.string,
  hint: PropTypes.string,
  found: PropTypes.object.isRequired,
  children: PropTypes.node,
};

export default function Agreement({ projectId, report }) {
  const { distribution, details } = report;
  const { reviewers, end_users: endUsers, scale } = details;
  const list = {
    projectId,
    label: distribution.label,
    scale,
    itemsFrom: details.items_from,
  };
  const among = agreementText(reviewers, distribution, scale);
  const against = endUsers && endUsersText(endUsers, distribution, scale);
  return (
    <Part id={AGREEMENT_ID} title="Do they agree?">
      <Box
        sx={{
          display: "grid",
          columnGap: 4,
          rowGap: 3,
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
          found={reviewers}
          part="reviewers"
          {...list}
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
            found={endUsers}
            part="end_users"
            {...list}
          />
        )}
      </Box>
    </Part>
  );
}
Agreement.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
};
