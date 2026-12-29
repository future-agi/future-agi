import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Link,
  MenuItem,
  Skeleton,
  TextField,
  Typography,
} from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useScoreWhere } from "src/api/project/score-analytics";
import { groupLinks } from "./scoreLinks";
import {
  AllLabel,
  OpensItems,
  ResultLine,
  TEXT_LINK_SX,
  hasLine,
} from "./scoreParts";
import {
  COUNT_SX,
  LIST_SX,
  NUM,
  Notes,
  Part,
  ROW_SX,
  text12,
} from "./ScorePart";
import {
  beforeName,
  beforeText,
  groupBefore,
  measureName,
  measureValue,
  plural,
  whereCounted,
  whereMissing,
  whereNote,
  whereSentence,
  whereShown,
} from "./scoreText";

// Where a score differs: the scored traces sorted by what they carry (a
// topic, a model), each group's result against all others and against its own
// past. An average can stand still while one group falls and the rest rise.

// The server compares groups of twenty answers and more: there have to be two.
const MIN_ANSWERS = 40;

/** What the score is by the attributes of its traces, read beside the page:
 * { where, isLoading }. `where` is null where it is not asked. */
export function useWhere(projectId, report, given) {
  const { distribution, details, window } = report;
  const { items, headline } = details;
  const isAsked =
    distribution.kind !== "text" &&
    distribution.n >= MIN_ANSWERS &&
    items.traces + items.spans > 0;
  const query =
    useScoreWhere(
      projectId,
      {
        label_id: distribution.label.id,
        start_date: window.start,
        end_date: window.end,
        ...(given.source && { score_source: given.source }),
        ...(given.person && { annotator_id: given.person.id }),
        ...(distribution.label.type === "categorical" && {
          category: headline.category,
        }),
      },
      { enabled: isAsked },
    ) ?? {};
  if (!isAsked) return { where: null, isLoading: false, isAsked };
  // Another score's or another giver's groups are not this one's.
  const where = query.isPlaceholderData ? null : query.data ?? null;
  return {
    isAsked,
    where: query.isError
      ? { status: "unavailable", keys: [], top: null }
      : where,
    isLoading: !where && !query.isError,
    // Room for as many as there were, so that the page stays where it is.
    rows: query.data?.keys?.[0]?.values.length || 3,
  };
}

/** The group that stands out most, for the first lines of the page. */
export function WhereLead({ found, report, linksOfGroup }) {
  const { where, isLoading } = found;
  if (isLoading) return <Box sx={{ minHeight: 20 }} aria-hidden />;
  if (!where) return null;
  const sentence = whereSentence(where, report);
  if (!sentence) return null;
  const { key, value } = where.top;
  const [link] = linksOfGroup(
    key,
    where.keys
      .find((entry) => entry.key === key)
      .values.find((entry) => entry.value === value),
  );
  return (
    <Box data-testid="score-stands-out" sx={{ color: "text.primary" }}>
      {sentence.before}
      {link ? (
        <Link component={RouterLink} to={link.href} sx={TEXT_LINK_SX}>
          {sentence.name}
        </Link>
      ) : (
        sentence.name
      )}
      {sentence.after}
    </Box>
  );
}
WhereLead.propTypes = {
  found: PropTypes.object.isRequired,
  report: PropTypes.object.isRequired,
  linksOfGroup: PropTypes.func.isRequired,
};

const COLUMNS = {
  xs: "minmax(0, 1fr) 72px 56px",
  md: "minmax(120px, 1.1fr) 72px 88px minmax(120px, 1.4fr) 56px minmax(0, 1.4fr)",
};
const WIDE = { display: { xs: "none", md: "block" } };
const LEFT_OUT =
  "What is said beside a group is more than chance explains. Groups of fewer than 20 answers are left out.";

function Groups({ entry, report, counted, linksOfGroup }) {
  const { distribution, details } = report;
  const { scale, headline } = details;
  const say = (value) => measureValue(distribution, value, scale);
  const measure = measureName(distribution, headline.category);
  const drawn = hasLine(distribution, scale);
  const isShare = distribution.kind === "categorical";
  const isNamed = entry.values.some(
    (one) => whereNote(one, distribution, scale).text,
  );
  const past = entry.values.some(groupBefore)
    ? beforeName(details.before_window)
    : "";
  return (
    <>
      <Box
        aria-hidden
        sx={{ ...ROW_SX, minHeight: 20, gridTemplateColumns: COLUMNS }}
      >
        {[[entry.key], [measure], [past, WIDE]].map(([text, sx]) => (
          <Typography
            key={text}
            noWrap
            variant="caption"
            sx={{ color: "text.tertiary", ...sx }}
          >
            {text}
          </Typography>
        ))}
        <Box sx={WIDE}>
          {drawn && (
            <AllLabel value={headline.value} isShare={isShare} scale={scale}>
              All {say(headline.value)}
            </AllLabel>
          )}
        </Box>
        <Typography
          variant="caption"
          sx={{ color: "text.tertiary", textAlign: "right" }}
        >
          Answers
        </Typography>
      </Box>
      <Box component="ul" sx={LIST_SX}>
        {entry.values.map((one) => {
          const note = whereNote(one, distribution, scale);
          const was = one.before
            ? `${say(one.before.value)} in ${beforeText(details.before_window)}`
            : "";
          const links = linksOfGroup(entry.key, one);
          const opens = `Opens ${links.map((link) => link.text).join(", ")}`;
          return (
            <li key={one.value}>
              <OpensItems
                links={links}
                label={[
                  `${one.value}: ${measure.toLowerCase()} ${say(
                    one.now.value,
                  )}, ${plural(one.now.n, "answer")}`,
                  was,
                  note.text,
                ]
                  .filter(Boolean)
                  .join(". ")}
                title={
                  was
                    ? `${was}, of ${plural(one.before.n, "answer")}. ${opens}`
                    : opens
                }
                data-testid="score-group"
                sx={{ ...ROW_SX, gridTemplateColumns: COLUMNS }}
              >
                <OverflowTooltip title={one.value}>
                  <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
                    {one.value}
                  </Typography>
                </OverflowTooltip>
                <Typography sx={{ ...text12, ...NUM }}>
                  {say(one.now.value)}
                </Typography>
                <Typography
                  sx={{ ...text12, ...NUM, ...WIDE, color: "text.tertiary" }}
                >
                  {groupBefore(one) && say(one.before.value)}
                </Typography>
                <Box sx={WIDE}>
                  {drawn && (
                    <ResultLine
                      value={one.now.value}
                      all={headline.value}
                      isShare={isShare}
                      scale={scale}
                    />
                  )}
                </Box>
                <Typography sx={{ ...COUNT_SX, color: "text.tertiary" }}>
                  {one.now.n.toLocaleString()}
                </Typography>
                {note.text && (
                  <Typography
                    sx={{
                      ...text12,
                      gridColumn: { xs: "1 / -1", md: "auto" },
                      fontWeight: 500,
                      color: note.isWorse ? "status.danger.fg" : "text.primary",
                    }}
                  >
                    {note.text}
                  </Typography>
                )}
              </OpensItems>
            </li>
          );
        })}
      </Box>
      <Notes
        notes={[
          !isNamed && "No group is further from the rest than chance explains.",
          counted,
        ]}
      />
    </>
  );
}
Groups.propTypes = {
  entry: PropTypes.object.isRequired,
  report: PropTypes.object.isRequired,
  counted: PropTypes.string.isRequired,
  linksOfGroup: PropTypes.func.isRequired,
};

/** The groups by one attribute; with several one picks which. */
export default function Where({ found, report, linksOfGroup }) {
  const [picked, setPicked] = useState("");
  const { where, isLoading, isAsked } = found;
  if (!isAsked) return null;
  const keys = whereShown(where?.keys ?? []);
  const entry = keys.find(({ key }) => key === picked) ?? keys[0];
  const missing = where && !entry ? whereMissing(where) : "";
  // Nothing sorts these traces: there is no high or low to speak of.
  if (where && !entry && !missing) return null;
  return (
    <Part
      title="Where it is high and low"
      hint={entry && LEFT_OUT}
      aside={
        keys.length > 1 && (
          <TextField
            select
            size="small"
            value={entry.key}
            onChange={(event) => setPicked(event.target.value)}
            SelectProps={{
              SelectDisplayProps: { "aria-label": `Sorted by ${entry.key}` },
              renderValue: (key) => (
                <>
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    By
                  </Box>{" "}
                  {key}
                </>
              ),
            }}
            sx={{ minWidth: 150 }}
          >
            {keys.map(({ key }) => (
              <MenuItem key={key} value={key}>
                {key}
              </MenuItem>
            ))}
          </TextField>
        )
      }
    >
      {isLoading && (
        <Box role="status" aria-label="Sorting the scored traces">
          {[...Array(found.rows).keys()].map((row) => (
            <Skeleton key={row} height={28} width="60%" />
          ))}
        </Box>
      )}
      {missing && (
        <Typography
          sx={{ ...text12, color: "text.secondary", maxWidth: "84ch" }}
        >
          {missing}
        </Typography>
      )}
      {entry && (
        <Groups
          entry={entry}
          report={report}
          counted={whereCounted(where)}
          linksOfGroup={linksOfGroup}
        />
      )}
    </Part>
  );
}
Where.propTypes = {
  found: PropTypes.object.isRequired,
  report: PropTypes.object.isRequired,
  linksOfGroup: PropTypes.func.isRequired,
};

/** The links of a group, from what the page is about. */
export const groupLinksOf = (projectId, label, given, now) => (key, one) =>
  one
    ? groupLinks(
        projectId,
        label,
        one.items,
        { ...given, attribute: { key, value: one.value } },
        now,
      )
    : [];
