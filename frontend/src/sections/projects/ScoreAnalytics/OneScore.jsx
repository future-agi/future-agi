import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import { dsRadius } from "src/theme/ds-tokens";
import Agreement from "./Agreement";
import { Answers, BeforeKey, SaidMost } from "./AnswerBars";
import CompareScores, { CompareWith } from "./CompareScores";
import Givers from "./Givers";
import OpenedItem from "./OpenedItem";
import ScoreTrend from "./ScoreTrend";
import Where, { WhereLead, groupLinksOf, useWhere } from "./Where";
import Written from "./Written";
import { itemKey } from "./ownAnswer";
import { MIN_TREND_SLOTS, trendSlots } from "./scoreBars";
import { barAnswer, openLinks } from "./scoreLinks";
import { ItemsInText, OpenItemContext, TEXT_LINK_SX } from "./scoreParts";
import { Part, text12 } from "./ScorePart";
import {
  answerBasis,
  answerNote,
  answerTitle,
  changeSentence,
  itemNoun,
  measureName,
  worstAnswer,
} from "./scoreText";

// One score in full: what it says, how the answers spread and who gave them,
// day by day, where it is high and low, whether those who scored the same agree
// and where they differ, what they wrote. Every number opens the traces, spans
// or sessions it counts; a listed one opens beside the page.

/** The scores this one can be set against, and the one the address names if
 * it is none of them. */
const comparable = ({ distribution, details }, labels, compareId) => {
  const offered = details.compare_with;
  if (
    !compareId ||
    compareId === distribution.label.id ||
    offered.some((item) => item.id === compareId)
  )
    return offered;
  const named = labels.find((item) => item.id === compareId);
  return named ? [...offered, { ...named, n: null }] : offered;
};

/** What the score says, in the title, and in a line what that is made of.
 * `givenBy` is whose answers alone it is made of, if one is picked. */
function Lead({ report, givenBy, linksOf, children }) {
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
        // Takes the focus when the score is opened.
        tabIndex={-1}
        sx={{ textWrap: "balance", outline: "none" }}
      >
        {answerTitle(full)}
      </Typography>
      <Typography
        component="div"
        sx={{
          fontSize: 13,
          lineHeight: "20px",
          mt: 0.5,
          color: "text.secondary",
          textWrap: "pretty",
        }}
      >
        <Box component="p" sx={{ m: 0 }}>
          {basis ? `${basis} on ` : "On "}
          <ItemsInText links={linksOf(details.items, {})} />. {answerNote(full)}{" "}
          {changeSentence(full, givenBy)}{" "}
          {worst && worstLinks.length > 0 && (
            <>
              {worst.text} <ItemsInText links={worstLinks} />.
            </>
          )}
          {most &&
            `Written most often, ${most.n.toLocaleString()} times: “${most.text}”`}
        </Box>
        {children}
      </Typography>
    </Box>
  );
}
Lead.propTypes = {
  report: PropTypes.object.isRequired,
  givenBy: PropTypes.object,
  linksOf: PropTypes.func.isRequired,
  children: PropTypes.node,
};

/** The list one goes through beside the page, as it was when one of it was
 * opened: an answer given on the way reorders the page, not the way. */
function useOpened() {
  const [opened, setOpened] = useState(null);
  const open = useCallback(
    (entries, index, { more, opener } = {}) =>
      setOpened((last) => ({
        entries,
        index,
        opener,
        ...more,
        // Another number for every press: the same one opens again.
        press: (last?.press ?? 0) + 1,
      })),
    [],
  );
  const move = (index) => setOpened((last) => last && { ...last, index });
  /** The next page of a list that is longer than what is shown of it, and a
   * step to its first one: with `stays` the drawer takes that itself. Answers
   * whether there was more. */
  const readOn = async ({ stays = false } = {}) => {
    const { entries, read } = opened;
    const page = await read(entries.length).catch(() => []);
    // One written meanwhile moved the rest down: none is listed twice.
    const listed = new Set(entries.map((entry) => entry.key));
    const found = page.filter((entry) => !listed.has(entry.key));
    setOpened((last) =>
      last?.entries === entries && found.length
        ? {
            ...last,
            entries: [...entries, ...found],
            index: stays ? last.index : entries.length,
          }
        : last,
    );
    return found.length > 0;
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
  return { opened, open, move, readOn, close };
}

export default function OneScore({
  projectId,
  report,
  source = "",
  person = null,
  labels,
  compareId,
  onCompare,
  onFollow,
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
  const range = useMemo(
    () => ({
      from: window.start,
      to: window.end,
      itemsFrom,
      ...(given.source && { source: given.source }),
      ...(given.person && { person: given.person }),
    }),
    [window.start, window.end, itemsFrom, given],
  );
  const linksOf = useCallback(
    (items, narrowed) =>
      openLinks(projectId, label, items, { ...range, ...narrowed }, now),
    [projectId, label, range, now],
  );
  const found = useWhere(projectId, report, given);
  // A group counts the scores that were sorted, which can be the newest alone.
  const linksOfGroup = groupLinksOf(
    projectId,
    label,
    { ...range, from: found.where?.counted_from ?? range.from },
    now,
  );
  const { opened, open, move, readOn, close } = useOpened();
  const trend = trendSlots(report.trend, {
    step: report.trend_step,
    window,
    now,
  });
  // One day or two are no trend: the answers get the width.
  const hasTrend = trend.length >= MIN_TREND_SLOTS;
  const measure = measureName(distribution, details.headline.category);
  const isText = distribution.kind === "text";
  const others = comparable(report, labels, compareId);
  const compared = others.find((item) => item.id === compareId) ?? null;
  const compareWith = (
    <CompareWith others={others} picked={compared} onPick={onCompare} />
  );
  // Whether they agree is left out where it cannot be asked: with one person,
  // end users or the API picked, and for a score no person gave.
  const canDiffer =
    Boolean(details.reviewers) &&
    !person &&
    (!source || source === "human") &&
    details.people.some((entry) => entry.score_source === "human");
  const isAlone = canDiffer && !details.reviewers.n && !details.end_users;
  const line = {
    display: "grid",
    gap: "1px",
    gridTemplateColumns: "minmax(0, 1fr)",
  };

  return (
    <OpenItemContext.Provider value={open}>
      <Lead report={report} givenBy={given} linksOf={linksOf}>
        <WhereLead found={found} report={report} linksOfGroup={linksOfGroup} />
      </Lead>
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
              md: hasTrend ? "minmax(0, 5fr) minmax(0, 7fr)" : "minmax(0, 1fr)",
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
                aside={<BeforeKey details={details} />}
              >
                <Answers
                  report={report}
                  linksOf={linksOf}
                  onFollow={onFollow}
                />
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
        <Where found={found} report={report} linksOfGroup={linksOfGroup} />
        {canDiffer && !isAlone && (
          <Agreement projectId={projectId} report={report} />
        )}
        <Written projectId={projectId} report={report} given={given} />
        {compared && (
          <Part title="Against another score" aside={compareWith}>
            <CompareScores
              projectId={projectId}
              label={label}
              scale={scale}
              agreement={report.agreement}
            />
          </Part>
        )}
        {/* What this score has nothing to show of yet, in one line. */}
        {(isAlone || (!compared && others.length > 0)) && (
          <Box
            component="section"
            aria-label="More to ask"
            sx={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              columnGap: 3,
              rowGap: 1,
              px: 2,
              py: 1,
            }}
          >
            {isAlone && (
              <Typography sx={{ ...text12, color: "text.secondary" }}>
                No two people scored the same {itemNoun(details.items)}. An{" "}
                <Box
                  component={RouterLink}
                  to={paths.dashboard.annotations.queues}
                  sx={TEXT_LINK_SX}
                >
                  annotation queue
                </Box>{" "}
                can hand the same ones to several.
              </Typography>
            )}
            {!compared && others.length > 0 && compareWith}
          </Box>
        )}
      </Box>
      {opened && (
        <OpenedItem
          projectId={projectId}
          label={label}
          form={details.form}
          scale={scale}
          opened={opened}
          onMove={move}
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
  onFollow: PropTypes.func,
  onSaved: PropTypes.func,
  now: PropTypes.number,
};
