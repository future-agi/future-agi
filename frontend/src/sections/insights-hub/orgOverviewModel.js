import { formatPercent } from "src/sections/projects/Insights/insightsFormat";
import {
  liveTopicHref,
  liveTopicPath,
} from "src/sections/topics/explore/live/liveModel";
import { defaultMeasureId } from "src/sections/topics/explore/measures";

// The All projects page's words and numbers, read from the org overview
// (E21): a week's change in units, a measure, a change in points, and an
// outcome mix as one bar.

/**
 * "+12%" against last week, "New" with none last week, "" with nothing.
 * Under filters a week before with no match says nothing about a project
 * being new, so it reads "" too.
 */
export function changeText(now, before, { filtered = false } = {}) {
  if (!Number.isFinite(now) || !Number.isFinite(before)) return "";
  if (before === 0) return now > 0 && !filtered ? "New this week" : "";
  const pct = Math.round(((now - before) / before) * 100);
  if (pct === 0) return "Same as last week";
  return `${pct > 0 ? "+" : ""}${pct}% vs last week`;
}

/**
 * "70% of sessions read": a project whose Topics reads a share of its
 * sessions by its setting, so its counts are of those. Null when it reads all.
 */
export function readShare(row) {
  const rate = row.coverage_rate;
  if (row.sessions == null || !Number.isFinite(rate) || rate >= 1) return null;
  return `${formatPercent(rate)} of ${row.unit_label?.many ?? "sessions"} read`;
}

/**
 * What All projects shows under its filters, from the full read (`full`)
 * and the counts read sent beside it (`counts`), each a query's state:
 * - the full read, once it is in (it always wins);
 * - else the counts, once they are in: every row's numbers, its topics
 *   still out (`partial`);
 * - else the last read's rows, while counting (`counting`), each row's
 *   numbers held as well as its topics.
 * Until the full read is in, the shared topics and movers the last read
 * showed (`held`, `heldPlaces`) keep their places. Without filters there
 * is no counts read: the full read alone.
 */
export function orgPage(filtered, full, counts) {
  const fullIn = Boolean(full?.data) && !full.isPlaceholderData;
  if (!filtered || fullIn) {
    return { data: full?.data, counting: false, partial: false, held: null };
  }
  const held = heldPlaces(full?.data);
  if (counts?.data && !counts.isPlaceholderData) {
    return { data: counts.data, counting: false, partial: true, held };
  }
  return { data: full?.data, counting: true, partial: false, held };
}

/**
 * The Filter panel's count over every project: what the filters keep of the
 * week's sessions, runs and calls, once the counts (or the full read) are in
 * (`page`, from `orgPage`). It is pending only until then: a page asked for
 * again, for a newer build of it, keeps its count, which a screen reader
 * would else hear go and come back every few seconds.
 */
export function orgMatchCount(filters, org, page) {
  if (!filters.length || org.isError) return null;
  if (page.counting) return { pending: true };
  const total = page.data?.total;
  return {
    matched: total?.matched_sessions,
    total: total?.sessions,
    many: "sessions",
  };
}

/**
 * The places a read's shared topics and movers take, held while the next
 * read is out: `shared`, each group's parts (true where a part names its
 * own topic under its project, a second line), and `movers`, how many.
 * The next filter's groups may differ: the last read is the best guess.
 */
export function heldPlaces(last) {
  return {
    shared: (last?.shared_topics ?? []).map((group) =>
      (group.per_project ?? []).map((part) => part.name !== group.name),
    ),
    movers: last?.movers?.length ?? 0,
  };
}

/**
 * Whether a row's topics (Worth a look, New topics) are still being read:
 * its numbers came with the counts, and something in it matches. A row the
 * filters match nothing in says "No match" at once.
 */
export function topicsPending(row, partial) {
  return Boolean(
    partial &&
      row?.topics_live &&
      row.matched !== false &&
      row.sessions != null &&
      row.new_topics == null,
  );
}

/** A rate between 0 and 1 as "71%"; any other number as it is. */
export function measureText(value) {
  if (!Number.isFinite(value)) return "–";
  if (value >= 0 && value <= 1) return formatPercent(value);
  return Number(value.toFixed(1)).toLocaleString("en-US");
}

/** A change in a rate as "▲ 3 pts" or "▼ 12 pts"; one that can't be told from
 * the usual ups and downs (`proven` false) with a sign for its arrow
 * ("+3 pts"). */
export function pointsText(delta, proven = true) {
  if (!Number.isFinite(delta)) return "";
  const points = Math.round(Math.abs(delta) * 100);
  const [up, down] = proven ? ["▲ ", "▼ "] : ["+", "−"];
  return `${delta > 0 ? up : down}${points} ${points === 1 ? "pt" : "pts"}`;
}

/** An outcome mix as the topic an outcome bar draws, or null with none. */
export function outcomeTopic(name, outcomes) {
  if (!outcomes) return null;
  const keys = ["resolved", "partial", "escalated", "unresolved", "unclear"];
  const sessions = keys.reduce((sum, key) => sum + (outcomes[key] ?? 0), 0);
  if (!sessions) return null;
  return { id: name, name, sessions, outcomes };
}

/**
 * A mover with the change between its two rates as the row writes them:
 * "69% → 73%" is 4 pts, not the 3 that 69.4 to 72.6 rounds to.
 */
export function moverAsShown(mover) {
  const { from, to } = mover;
  const rates = [from, to].every((rate) => rate >= 0 && rate <= 1);
  if (!rates) return mover;
  const points = Math.round(to * 100) - Math.round(from * 100);
  return { ...mover, delta: points / 100 };
}

/**
 * The live page of a topic on All projects: `part` is a shared topic's
 * project part or a mover (`{project_id, lens, topic_id}`), `range` the
 * page's window ({start, end}), read with the lens's default measure (a
 * mover's is the resolution rate, What users want's default) against the
 * week before, so the page shows the numbers its row showed.
 */
export function orgTopicPath(part, range) {
  if (!range?.start || !range?.end)
    return liveTopicHref(part.project_id, part.lens, part.topic_id);
  return liveTopicPath(
    {
      project_id: part.project_id,
      lens: part.lens,
      measure: defaultMeasureId(part.lens),
      start: range.start,
      end: range.end,
      compare: "prev7",
    },
    { lens: part.lens, topic_id: part.topic_id },
  );
}
