import {
  buildSegments,
  reportColorOrder,
  resultTops,
  runTops,
} from "src/sections/projects/Insights/insightsDistribution";
import { MAX_REPORT_CALLS } from "src/api/simulate-environments/runReportLimits";

/*
  The run's Insights, as plain data: the four templates and the lens each
  runs, why a report can't start yet, and the share bar's segments. Colours
  come from the shared Insights rule (insightsDistribution, the same slots as
  Instant eval's answerColors: data 1, 2, 4, 6, then text.disabled, never
  cycled); nothing here picks a colour of its own.
*/

// Observe's `experience` lens asks this same question; the run page asks it
// as a custom question, so every run template reads the trials the same way.
const ENDINGS_QUESTION = "How do conversations end?";

export const RUN_TEMPLATES = [
  {
    id: "failures",
    lens: "failures",
    title: "Where is the agent failing?",
    question: "Where is the agent failing?",
    heading: "Where does the agent fall short?",
    about: "Groups what went wrong across the trials, with a fix for each",
    icon: "solar:danger-triangle-linear",
  },
  {
    id: "usage",
    lens: "usage",
    title: "What are callers asking for?",
    question: "What are callers asking for?",
    about:
      "Groups every trial by the caller's goal, with how often each passes",
    icon: "solar:chat-round-line-linear",
  },
  {
    id: "endings",
    lens: "custom",
    title: ENDINGS_QUESTION,
    question: ENDINGS_QUESTION,
    about: "Groups every trial by how the conversation ended",
    icon: "solar:flag-linear",
  },
  {
    id: "custom",
    lens: "custom",
    title: "Ask your own question",
    question: "",
    about: "Your question, answered over every trial",
    icon: "solar:question-circle-linear",
  },
];

export const templateOf = (id) =>
  RUN_TEMPLATES.find((t) => t.id === id) || RUN_TEMPLATES[0];

/**
 * The template a saved report was made from, by its lens and question: two
 * templates share the custom lens, and only the preset question tells
 * "How do conversations end?" from a question of the person's own.
 */
export function templateOfReport({ lens, question } = {}) {
  if (lens === "failures") return templateOf("failures");
  if (lens === "usage") return templateOf("usage");
  if (String(question || "").trim() === ENDINGS_QUESTION)
    return templateOf("endings");
  return templateOf("custom");
}

/** The report's settings, in the shape Observe's `buildConfig` takes. */
export function reportDraft({ templateId, question }) {
  const template = templateOf(templateId);
  const asked = (
    template.lens === "custom" && !template.question
      ? question
      : template.question
  ).trim();
  return {
    name: (template.id === "custom" ? asked : template.title).slice(0, 255),
    lens: template.lens,
    question: asked,
    agentDescription: "",
    instructions: "",
    attributes: [],
  };
}

/**
 * Why Run report can't start yet, or null. `calls` is the server's count of
 * the run's finished trials (null until it is known), `maxCalls` the most a
 * report reads. Every trial is read, so a larger run is refused, never
 * sampled.
 */
export function reportBlockReason({
  templateId,
  question,
  calls = null,
  maxCalls = MAX_REPORT_CALLS,
}) {
  if (templateOf(templateId).id === "custom" && !String(question || "").trim())
    return "Type your question first.";
  if (calls == null) return null;
  if (calls > maxCalls)
    return `A report reads up to ${maxCalls} trials; this run has ${calls}.`;
  if (!calls) return "This run has no finished trials to report on.";
  return null;
}

/** Share-bar segments of a completed report, from its colour model. */
export const reportSegments = (model) =>
  buildSegments(resultTops(model?.categories || []), {
    order: model?.order || [],
    mode: model?.mode,
  });

/** Share-bar segments of a saved report's latest run, for the rail. */
export function railSegments(config, mode) {
  const run = config?.latest_run;
  if (run?.status !== "completed") return [];
  // The report's own colour order, so a card's bar matches its open report.
  return buildSegments(runTops(run), {
    order: reportColorOrder(config),
    mode,
  });
}

/**
 * The run's own call ids behind a set of categories, from the report's
 * analysed units (each unit is one call; see runInsightsSource).
 */
export function callIdsOf(units = [], categoryIds = []) {
  const wanted = new Set(categoryIds);
  const ids = units
    .filter(
      (unit) =>
        wanted.has(unit.category_id) || wanted.has(unit.sub_category_id),
    )
    .map((unit) => String(unit.unit_id));
  return [...new Set(ids)];
}

/** The distinct scenarios of a set of calls, as a fix names them. */
export function scenarioKeysOf(callIds = [], byId) {
  const keys = callIds
    .map((id) => {
      const call = byId?.get?.(id);
      return call?.sourceScenarioKey || call?.sourceScenario || null;
    })
    .filter(Boolean);
  return [...new Set(keys)];
}

/** A finding as a fix's opening note: its headline and the fix to try. */
export const briefOf = (finding) =>
  [finding?.headline, finding?.action]
    .filter(Boolean)
    .join(" ")
    .replace(/\s*#\d+(\s*[,·]\s*#\d+)*/g, "")
    .replace(/\s+/g, " ")
    .trim();
