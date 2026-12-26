import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, MenuItem, TextField, Typography } from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { dsRadius } from "src/theme/ds-tokens";
import Agreement from "./Agreement";
import CompareScores from "./CompareScores";
import OpenedItem from "./OpenedItem";
import ScoreTrend from "./ScoreTrend";
import Written from "./Written";
import { itemKey } from "./ownAnswer";
import { MIN_TREND_SLOTS, scoreBars, trendSlots } from "./scoreBars";
import { markColor, quietMarkColor } from "./scoreColors";
import { barAnswer, openLinks } from "./scoreLinks";
import {
  ItemsInText,
  OpenItemContext,
  OpensItems,
  ShareLine,
} from "./scoreParts";
import { NUM, Part, ROW_SX, ShowMore, text12, useShown } from "./ScorePart";
import {
  SOURCE_LABELS,
  answerBasis,
  answerNote,
  answerTitle,
  changeSentence,
  measureName,
  measureValue,
  percent,
  plural,
  worstAnswer,
} from "./scoreText";

// One score in full: what it says, how the answers spread and who gave them,
// day by day, whether those who scored the same agree and where they differ,
// what they wrote. Every number opens the traces, spans or sessions it counts;
// a listed one opens beside the page.

const SHOWN_PEOPLE = 8;
// A longer text would make an address no browser takes.
const MAX_LINKED_TEXT = 500;

const LIST_SX = { m: 0, p: 0, listStyle: "none" };
const COUNT_SX = { ...text12, ...NUM, textAlign: "right" };

/** Bars with a name, a count and a share, in columns that line up: a name
 * takes what it needs, up to half of the row. */
function Bars({ bars, linksOfBar, isStrong }) {
  const top = Math.max(...bars.map((bar) => bar.count), 1);
  const columns = { gridColumn: "1 / -1", gridTemplateColumns: "subgrid" };
  return (
    <Box
      component="ul"
      sx={{
        ...LIST_SX,
        display: "grid",
        gridTemplateColumns:
          "fit-content(50%) minmax(40px, 1fr) minmax(24px, auto) minmax(36px, auto)",
        columnGap: 1.25,
      }}
    >
      {bars.map((bar) => (
        <Box component="li" key={bar.key} sx={{ display: "grid", ...columns }}>
          <OpensItems
            links={linksOfBar(bar)}
            label={`${bar.name}: ${plural(bar.count, "answer")}`}
            data-testid="score-bar"
            sx={{ ...ROW_SX, ...columns }}
          >
            <OverflowTooltip title={bar.name}>
              <Typography noWrap sx={{ ...text12, ...NUM, minWidth: 64 }}>
                {bar.name}
              </Typography>
            </OverflowTooltip>
            <Box
              sx={{
                height: 12,
                width: `${(bar.count / top) * 100}%`,
                minWidth: bar.count ? 2 : 0,
                borderRadius: `${dsRadius.xs}px ${dsRadius.sm}px ${dsRadius.sm}px ${dsRadius.xs}px`,
                bgcolor:
                  isStrong || bar.isHeadline ? markColor : quietMarkColor,
              }}
            />
            <Typography sx={COUNT_SX}>{bar.count.toLocaleString()}</Typography>
            <Typography
              sx={{
                ...COUNT_SX,
                color: "text.tertiary",
                whiteSpace: "nowrap",
              }}
            >
              {bar.count ? percent(bar.share) : ""}
            </Typography>
          </OpensItems>
        </Box>
      ))}
    </Box>
  );
}
Bars.propTypes = {
  bars: PropTypes.array.isRequired,
  linksOfBar: PropTypes.func.isRequired,
  isStrong: PropTypes.bool,
};

function Answers({ report, linksOf }) {
  const { distribution, details } = report;
  const { label } = distribution;
  const bars = scoreBars({ ...report, scale: details.scale });
  const given = bars.reduce((sum, bar) => sum + bar.count, 0);
  const notes = [
    // Several choices in one answer: the shares are of the answers.
    given > distribution.n &&
      "One answer can name several, so these add up to more than 100%.",
    distribution.categories_truncated &&
      `Only the ${distribution.categories.length} most frequent values are shown; rarer values are left out.`,
  ].filter(Boolean);
  return (
    <>
      <Bars
        bars={bars}
        isStrong={distribution.kind === "numeric"}
        linksOfBar={(bar) =>
          linksOf(bar.items, { answer: barAnswer(label.type, bar.bar) })
        }
      />
      {notes.map((note) => (
        <Typography
          key={note}
          variant="caption"
          component="p"
          sx={{ color: "text.tertiary", mt: 0.5 }}
        >
          {note}
        </Typography>
      ))}
    </>
  );
}
Answers.propTypes = {
  report: PropTypes.object.isRequired,
  linksOf: PropTypes.func.isRequired,
};

/** What was written more than once, most often first. The words are what there
 * is to read: they get the row, and a thin line below it is their share. */
function SaidMost({ report, linksOf }) {
  const { distribution, details } = report;
  return (
    <Box component="ul" sx={LIST_SX}>
      {details.said_most.map(({ text, n, items }) => (
        <li key={text}>
          <OpensItems
            links={
              text.length > MAX_LINKED_TEXT
                ? []
                : linksOf(items, {
                    answer: barAnswer("text", { value: text }),
                  })
            }
            label={`${text}: ${plural(n, "answer")}`}
            data-testid="score-bar"
            sx={{
              ...ROW_SX,
              py: 0.75,
              rowGap: 0.5,
              alignItems: "baseline",
              gridTemplateColumns:
                "minmax(0, 1fr) minmax(24px, auto) minmax(36px, auto)",
            }}
          >
            <Typography
              sx={{
                ...text12,
                overflowWrap: "anywhere",
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
                overflow: "hidden",
              }}
            >
              {text}
            </Typography>
            <Typography sx={COUNT_SX}>{n.toLocaleString()}</Typography>
            <Typography sx={{ ...COUNT_SX, color: "text.tertiary" }}>
              {percent(n / distribution.n)}
            </Typography>
            <Box
              aria-hidden
              sx={{
                gridColumn: "1 / -1",
                height: 4,
                borderRadius: `${dsRadius.xs}px`,
                bgcolor: "border.subtle",
              }}
            >
              <Box
                sx={{
                  height: 1,
                  width: `${(n / distribution.n) * 100}%`,
                  borderRadius: "inherit",
                  bgcolor: markColor,
                }}
              />
            </Box>
          </OpensItems>
        </li>
      ))}
    </Box>
  );
}
SaidMost.propTypes = Answers.propTypes;

const giverName = (entry) =>
  entry.score_source === "human"
    ? entry.name || "Someone no longer here"
    : SOURCE_LABELS[entry.score_source] ?? entry.score_source;

function Givers({ report, linksOf }) {
  const [all, toggle] = useShown("people");
  const { distribution, details } = report;
  const { people, people_total: total, scale } = details;
  const measured = distribution.kind !== "text";
  const isShare = distribution.kind === "categorical";
  const shown = all ? people : people.slice(0, SHOWN_PEOPLE);
  const columns = !measured
    ? "minmax(0, 1fr) 56px"
    : isShare
      ? {
          xs: "minmax(0, 1fr) 72px 56px",
          sm: "minmax(0, 1.2fr) 72px minmax(60px, 0.8fr) 56px",
        }
      : "minmax(0, 1fr) 72px 56px";
  return (
    <>
      <Box
        aria-hidden
        sx={{ ...ROW_SX, minHeight: 20, gridTemplateColumns: columns }}
      >
        <span />
        {measured && (
          <Typography noWrap variant="caption" sx={{ color: "text.tertiary" }}>
            {measureName(distribution, details.headline.category)}
          </Typography>
        )}
        {isShare && (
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
          const value = measured
            ? measureValue(distribution, entry.value, scale)
            : "";
          const isHuman = entry.score_source === "human";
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
                label={`${name}: ${plural(entry.n, "answer")}${
                  measured
                    ? `, ${measureName(
                        distribution,
                        details.headline.category,
                      ).toLowerCase()} ${value}`
                    : ""
                }`}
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
                {isShare && (
                  <Box sx={{ display: { xs: "none", sm: "block" } }}>
                    <ShareLine share={entry.value} height={6} />
                  </Box>
                )}
                <Typography sx={{ ...COUNT_SX, color: "text.tertiary" }}>
                  {entry.n.toLocaleString()}
                </Typography>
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
    </>
  );
}
Givers.propTypes = Answers.propTypes;

/** The scores this one can be set against, and the one the address names if
 * it is none of them. */
const comparable = (details, labels, compareId) => {
  const offered = details.compare_with;
  if (!compareId || offered.some((item) => item.id === compareId))
    return offered;
  const named = labels.find((item) => item.id === compareId);
  return named ? [...offered, { ...named, n: null }] : offered;
};

/** What the score says, in the title, and in a line what that is made of. */
function Lead({ report, linksOf }) {
  const { distribution, details } = report;
  const { label } = distribution;
  const full = { ...report, scale: details.scale };
  const isNamed = distribution.kind === "categorical";
  const worst = worstAnswer(full);
  const worstLinks =
    worst &&
    linksOf(
      (isNamed ? distribution.category_items : distribution.bucket_items)?.[
        worst.index
      ],
      {
        answer: barAnswer(
          label.type,
          isNamed
            ? { value: distribution.categories[worst.index].value }
            : { lower: distribution.buckets[worst.index].lower },
        ),
      },
    );
  const basis = answerBasis(full);
  const most = details.said_most[0];
  return (
    <Box sx={{ mb: 2, maxWidth: "84ch" }}>
      <Typography
        component="h1"
        variant="title_md"
        sx={{ textWrap: "balance" }}
      >
        {answerTitle(full)}
      </Typography>
      <Typography
        component="p"
        sx={{
          fontSize: 13,
          lineHeight: "20px",
          mt: 0.5,
          color: "text.secondary",
          textWrap: "pretty",
        }}
      >
        {basis ? `${basis} on ` : "On "}
        <ItemsInText links={linksOf(details.items, {})} />. {answerNote(full)}{" "}
        {changeSentence(full)}{" "}
        {worst && worstLinks.length > 0 && (
          <>
            {worst.text} <ItemsInText links={worstLinks} />.
          </>
        )}
        {most &&
          `Written most often, ${most.n.toLocaleString()} times: “${most.text}”`}
      </Typography>
    </Box>
  );
}
Lead.propTypes = Answers.propTypes;

export default function OneScore({
  projectId,
  report,
  source = "",
  person = null,
  labels,
  compareId,
  onCompare,
  onSaved,
  now,
}) {
  const { distribution, details, window } = report;
  const { label } = distribution;
  const { scale, items_from: itemsFrom } = details;
  const given = useMemo(
    () => ({ source: source || undefined, person: person || undefined }),
    [source, person],
  );
  const linksOf = useCallback(
    (items, narrowed) =>
      openLinks(
        projectId,
        label,
        items,
        {
          from: window.start,
          to: window.end,
          itemsFrom,
          ...(given.source && { source: given.source }),
          ...(given.person && { person: given.person }),
          ...narrowed,
        },
        now,
      ),
    [projectId, label, window.start, window.end, itemsFrom, given, now],
  );
  // The list as it is now stays the list to go through: an answer given on
  // the way reorders the page, not the way.
  const [opened, setOpened] = useState(null);
  const open = useCallback((entries, index, more) => {
    const opener = document.activeElement;
    setOpened({ entries, index, opener, total: more?.total, read: more?.read });
  }, []);
  const readOn = async () => {
    const { entries, read } = opened;
    const page = await read(entries.length).catch(() => []);
    // One written meanwhile moved the rest down: none is listed twice.
    const listed = new Set(entries.map((entry) => entry.key));
    const found = page.filter((entry) => !listed.has(entry.key));
    setOpened((last) =>
      last?.entries === entries && found.length
        ? { ...last, entries: [...entries, ...found], index: entries.length }
        : last,
    );
  };
  // The keys go on in the list, at what was open last; where that one is not
  // listed, at what had opened it.
  const close = () => {
    const { entries, index, opener } = opened;
    setOpened(null);
    const key = itemKey(entries[index].item);
    requestAnimationFrame(() => {
      const list = opener?.closest?.("section");
      const rows = [...(list?.querySelectorAll("[data-item]") ?? [])];
      const row = rows.find((one) => one.dataset.item === key);
      const back = row ?? opener;
      if (back?.isConnected) back.focus({ preventScroll: !row });
    });
  };
  const trend = trendSlots(report.trend, {
    step: report.trend_step,
    window,
    now,
  });
  // One day or two are no trend: the answers get the width.
  const hasTrend = trend.length >= MIN_TREND_SLOTS;
  const measure = measureName(distribution, details.headline.category);
  const isText = distribution.kind === "text";
  const others = comparable(details, labels, compareId);
  // The part is left out where it cannot be asked: with one person, end users
  // or the API picked, and for a score no person gave. Where one person gave it
  // all it stays, and says how a second answer is had.
  const canDiffer =
    !person &&
    (!source || source === "human") &&
    details.people.some((entry) => entry.score_source === "human");
  const line = {
    display: "grid",
    gap: "1px",
    gridTemplateColumns: "minmax(0, 1fr)",
  };
  const written = (
    <Written projectId={projectId} report={report} given={given} />
  );

  return (
    <OpenItemContext.Provider value={open}>
      <Lead report={report} linksOf={linksOf} />
      {/* The lines between the parts are the gaps. */}
      <Box
        sx={{
          ...line,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: `${dsRadius.lg}px`,
          bgcolor: "divider",
          overflow: "hidden",
          "& section": { bgcolor: "background.paper" },
        }}
      >
        <Box
          sx={{
            ...line,
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              md: hasTrend
                ? "minmax(0, 5fr) minmax(0, 7fr)"
                : "minmax(0, 1fr)",
            },
          }}
        >
          <Box
            sx={
              hasTrend
                ? {
                    display: "flex",
                    flexDirection: "column",
                    gap: "1px",
                    // The last one takes the height the chart leaves.
                    "& > section:last-of-type": { flex: 1 },
                  }
                : {
                    ...line,
                    gridTemplateColumns:
                      "repeat(auto-fit, minmax(min(100%, 340px), 1fr))",
                  }
            }
          >
            {!isText && (
              <Part
                title={distribution.kind === "numeric" ? "Spread" : "Answers"}
              >
                <Answers report={report} linksOf={linksOf} />
              </Part>
            )}
            {isText && details.said_most.length > 0 && (
              <Part title="Written more than once">
                <SaidMost report={report} linksOf={linksOf} />
              </Part>
            )}
            <Part title="Who scored">
              <Givers report={report} linksOf={linksOf} />
            </Part>
          </Box>
          {hasTrend && (
            <Part
              title={`${measure}, ${report.trend_step} by ${report.trend_step}`}
              sx={{ display: "flex", flexDirection: "column" }}
            >
              <ScoreTrend report={{ ...report, trend }} linksOf={linksOf} />
            </Part>
          )}
        </Box>
        {details.reviewers && canDiffer && (
          <Agreement projectId={projectId} report={report} />
        )}
        {written}
        {others.length > 0 && (
          <Part title="Against another score">
            <TextField
              select
              size="small"
              label="Compare with"
              value={
                others.some((item) => item.id === compareId) ? compareId : ""
              }
              onChange={(event) => onCompare(event.target.value)}
              sx={{ minWidth: 220, mb: 1.5 }}
              SelectProps={{ displayEmpty: true }}
              InputLabelProps={{ shrink: true }}
            >
              <MenuItem value="">No comparison</MenuItem>
              {others.map((item) => (
                <MenuItem key={item.id} value={item.id}>
                  {item.name}
                  {item.n != null && (
                    <Box
                      component="span"
                      sx={{ color: "text.tertiary", ml: 0.75 }}
                    >
                      {item.n.toLocaleString()} in common
                    </Box>
                  )}
                </MenuItem>
              ))}
            </TextField>
            <CompareScores
              projectId={projectId}
              label={label}
              scale={scale}
              agreement={report.agreement}
              itemsFrom={itemsFrom}
            />
          </Part>
        )}
      </Box>
      {opened && (
        <OpenedItem
          projectId={projectId}
          label={label}
          form={details.form}
          scale={scale}
          opened={opened}
          onMove={(index) => setOpened((last) => last && { ...last, index })}
          onMore={readOn}
          onClose={close}
          onSaved={onSaved}
        />
      )}
    </OpenItemContext.Provider>
  );
}
OneScore.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
  source: PropTypes.string,
  person: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  labels: PropTypes.array.isRequired,
  compareId: PropTypes.string,
  onCompare: PropTypes.func.isRequired,
  onSaved: PropTypes.func,
  now: PropTypes.number,
};
