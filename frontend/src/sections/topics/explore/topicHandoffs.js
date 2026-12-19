import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { collectRunUnits } from "src/sections/projects/Insights/insightsApi";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useCancellable } from "src/sections/projects/Insights/insightsHooks";
import { MAX_HANDOVER } from "src/sections/projects/LLMTracing/InstantEval/page/askPopulation";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { useTopicsLiveEnabled } from "../topicsLiveFlag";

// A topic's two hand-offs, shared by its page and its overview row: Check
// every session (a yes/no question in the hub's Ask) and Explain in Reports
// (a new report in the hub's Reports). Both hand over the topic's sampled
// sessions, collected from the report run, capped by MAX_HANDOVER.

// A root cause longer than this is cut, so the question stays well inside
// the composer's limit.
const CAUSE_MAX = 1500;

const handedOver = (rows) =>
  rows.slice(0, MAX_HANDOVER).map((row) => ({
    id: row.unit_id,
    time: row.time || "",
    user_id: row.user_id || "",
  }));

/**
 * The yes/no question Check every session asks: written from the root cause
 * the report found for the topic, else whether a session is about it.
 */
export function checkQuestion(topic) {
  const cause = String(topic.insight?.root_cause ?? "").trim();
  if (!cause) return `Is this session about “${topic.name}”?`;
  const cut =
    cause.length > CAUSE_MAX
      ? `${cause.slice(0, CAUSE_MAX).trimEnd()}…`
      : cause;
  return `Does this session show the cause found for “${topic.name}”? ${cut}`;
}

/** Ask a yes/no question of each of the topic's sampled sessions. */
export function checkEverySeed(topic, rows) {
  const population = handedOver(rows);
  const n = population.length;
  const counted = `${formatCount(n)} ${n === 1 ? "session" : "sessions"}`;
  return {
    unit: "sessions",
    population,
    label: `Topic is ${topic.name} · ${counted}`,
    source: "Topics",
    questions: [{ question: checkQuestion(topic), answerType: "yes_no" }],
    // Where the question came from, for the composer's ⓘ; "Yes" (the cause
    // shows) is then the answer you want less of.
    ...(String(topic.insight?.root_cause ?? "").trim()
      ? { writtenFrom: "root_cause", problem: "Yes" }
      : {}),
  };
}

/**
 * The question a report on a live topic's sessions starts with, as the
 * design words it: what keeps a request unresolved on What users want,
 * else why the topic happens at all.
 */
export const explainQuestion = (lens, name) =>
  lens === "want"
    ? `Why is “${name}” unresolved?`
    : `Why does “${name}” happen?`;

// A report reads at most this many of a live topic's sessions: the newest.
export const REPORT_HANDOVER = 1000;

/**
 * A new report on a live topic's newest sessions (`selected`, as the topic's
 * units read returns them): what its page and its overview row's Explain
 * in Reports both hand to Reports, with the design's question unless the
 * report was started with its own.
 */
export function liveReportSeed({
  unit,
  selected,
  topic,
  lens,
  lensName,
  question,
  back,
}) {
  const population = (selected.unit_ids ?? []).map((id) => ({
    id,
    time: "",
    user_id: "",
  }));
  // When only the newest go, the label says so. Reports already leads with
  // the count handed over, so the label adds only the topic's size.
  const newest = selected.truncated && topic.sessions > population.length;
  return {
    unit,
    population,
    label: newest
      ? `${topic.name} · newest of ${formatCount(topic.sessions)}`
      : topic.name,
    source: "Topics",
    question: question || explainQuestion(lens, topic.name),
    back: { ...back, from: `From Topics: ${lensName || lens} · ${topic.name}` },
  };
}

/** A new report over the topic's sampled sessions. */
export const newReportSeed = (topic, rows) => ({
  unit: "sessions",
  population: handedOver(rows),
  question: `Why do sessions end up in “${topic.name}”?`,
  label: topic.name,
  source: `Topics: ${topic.name}`,
});

/**
 * A report topic's page. With live Topics on in this app, a plain topic
 * address opens the live topic page for a live project, so a report
 * topic's link asks for the report (source=report).
 */
export function reportTopicPath(observeId, lensId, topicId, liveOn) {
  const path = paths.dashboard.insightsHub.topic(observeId, lensId, topicId);
  return liveOn ? `${path}?source=report` : path;
}

/**
 * The seeds' way back to the topic page, `{label, href, from}`: the hub's Ask
 * composer shows `from` with a `label` link to `href` (an in-app path), so
 * it says where it came from, with a link back.
 */
export const topicBack = (observeId, lens, topic, from, liveOn = false) => ({
  label: "Back to topic",
  href: reportTopicPath(observeId, lens.id, topic.id, liveOn),
  from,
});

// A level-2 topic collects its sessions by its sub-category.
const unitParams = (topic) =>
  topic.level === 2 ? { sub_category_id: topic.id } : { category_id: topic.id };

// The topic as the report run holds it (its level and root cause), under
// the name and id shown: an overview row carries neither.
const categoryOf = (run, topic) => ({
  ...(run?.result?.categories ?? []).find((c) => c.id === topic.id),
  ...topic,
});

/**
 * `{busy, error, reset, check(topic), explain(topic)}` for one lens's report
 * run. Each action collects the topic's sessions, then opens the hub's Ask
 * or Reports with them; `topics_bridge_clicked` carries `from` when given.
 */
export function useTopicHandoffs({ observeId, lens, run, from }) {
  const navigate = useNavigate();
  const liveOn = useTopicsLiveEnabled();
  const collecting = useCancellable("The sessions could not be collected.");

  const handOff = (to, topic, link) =>
    collecting.run(async (signal) => {
      const category = categoryOf(run, topic);
      const rows = await collectRunUnits(run.id, unitParams(category), signal);
      const href = link(category, rows);
      trackEvent(Events.topicsBridgeClicked, {
        project_id: observeId,
        lens: lens.id,
        to,
        ...(from ? { from } : {}),
      });
      navigate(href);
    });

  return {
    busy: collecting.state.status === "busy",
    error: collecting.state.status === "error" ? collecting.state.error : null,
    reset: collecting.reset,
    check: (topic) =>
      handOff("ask", topic, (category, rows) => {
        if (!rows.length) throw new Error("No sessions to check.");
        const seed = {
          ...checkEverySeed(category, rows),
          back: topicBack(
            observeId,
            lens,
            category,
            `From topic: ${category.name}`,
            liveOn,
          ),
        };
        return askLink(observeId, seed, { target: "hub" });
      }),
    explain: (topic) =>
      handOff("reports", topic, (category, rows) => {
        const seed = {
          ...newReportSeed(category, rows),
          back: topicBack(
            observeId,
            lens,
            category,
            `From Topics: ${lens.name} · ${category.name}`,
            liveOn,
          ),
        };
        return insightsReportLink(observeId, seed, { target: "hub" });
      }),
  };
}
