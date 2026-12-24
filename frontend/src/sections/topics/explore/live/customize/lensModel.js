import { createElement, useEffect, useRef } from "react";
import { Button } from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";

// New groupings: the Group by entry that adds one, a grouping's progress
// while its first sort runs, and the message once it is ready.

export const ADD_GROUPING = "__add";
// Where a new grouping starts. Picks name a way to group and the question
// Topics asks of each unit; the groups come from the project's own units,
// shown in the preview before anything is created.
export const GROUPING_PICKS = [
  {
    id: "area",
    name: "Product area",
    question: "Which product area is it about?",
  },
  {
    id: "language",
    name: "Language",
    question: "Which language does the user write in?",
  },
  {
    id: "urgency",
    name: "Urgency",
    question: "How urgent is what the user needs?",
  },
];
/** A grouping's question as the server matches it: no "?", any case. */
export const questionKey = (question) =>
  String(question ?? "")
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .replace(/\?+$/, "")
    .trim()
    .toLowerCase();

/**
 * The starting picks, each with how many groups it makes when the
 * project's own data says so (the suggestions read's `groupings`): the
 * languages users wrote in, or what a preview of the same question found.
 * A pick the data shows makes a single group is left out: one group
 * cannot split anything. The pick you chose (`keep`) stays, so it never
 * leaves the screen while it is selected.
 */
export function groupingPicks(result, keep = null) {
  const found = result?.groupings ?? [];
  return GROUPING_PICKS.flatMap((pick) => {
    const match = found.find(
      (item) =>
        (item?.key && item.key === pick.id) ||
        (item?.question && item.question === questionKey(pick.question)),
    );
    const n = match?.groups;
    if (n === 1 && pick.id !== keep) return [];
    if (!Number.isFinite(n) || n < 1) return [pick];
    const groups = `${n} ${n === 1 ? "group" : "groups"}`;
    return [
      {
        ...pick,
        meta: groups,
        tip: `Found in what users asked · ${groups}`,
      },
    ];
  });
}

/**
 * Picks suggested by the project's own attributes: the ones Split by
 * suggests (they set the project's units apart most). Such a grouping is
 * split by the attribute's values, as the design's split plan is: one group
 * per value, read from what each unit stores, with no model. Its question
 * names it; `attribute` is the key the preview and Create send.
 */
export function attributePicks(result) {
  // A suggestion named like a fixed pick ("Language") would list twice.
  const fixed = new Set(GROUPING_PICKS.map((pick) => pick.name.toLowerCase()));
  return (result?.suggested ?? [])
    .filter(
      (s) =>
        s.type === "attribute" &&
        s.label &&
        s.distinct !== 1 &&
        !fixed.has(String(s.label).toLowerCase()),
    )
    .slice(0, 2)
    .map((s) => {
      const values = Number.isFinite(s.distinct)
        ? `${s.distinct} ${s.distinct === 1 ? "value" : "values"}`
        : null;
      return {
        id: `attr:${s.key}`,
        name: s.label,
        attribute: s.key,
        question: `Which ${s.label} is it?`,
        icon: "solar:tag-linear",
        meta: values,
        tip: `From your attribute “${s.label}”${values ? ` · ${values}` : ""}`,
      };
    });
}
// The sample a grouping preview reads (the server's SETUP_SAMPLE_SIZE).
export const PREVIEW_SAMPLE = 500;
// The examples Show examples reads at a time.
export const EXAMPLES = 5;

/**
 * The attribute a grouping is split by: a pick's, while Topics finds the
 * groups. "Use my list" groups by your list instead, as the design's plan
 * does, so it carries none.
 */
export function splitAttribute(pick, mode) {
  return mode === "auto" && pick?.attribute ? pick.attribute : null;
}

/** A grouping request's body: the attribute only when it splits by one. */
export function groupingBody({ projectId, question, mode, chips, attribute }) {
  return {
    project_id: projectId,
    question,
    mode,
    labels: mode === "list" ? chips : [],
    ...(attribute ? { attribute } : {}),
  };
}

/**
 * A grouping's first-sort progress, 0 to 99, or null when it is done. Every
 * readout of it (the line over the topics, Explore's wait, Group by) shows
 * this one number: rounded down, as the project's own sort is, and never
 * 100 while it still sorts. From `done` of `total`, else the server's `pct`
 * share (0.41).
 */
export function sortingPct(lens) {
  const sorting = lens?.sorting;
  if (!sorting) return null;
  let pct = 0;
  if (sorting.total > 0)
    pct = (100 * Math.min(sorting.done ?? 0, sorting.total)) / sorting.total;
  else if (Number.isFinite(sorting.pct))
    // A share times 100 can land just under a whole number (0.29 * 100).
    pct = Math.round(sorting.pct * 10000) / 100;
  return Math.max(0, Math.min(99, Math.floor(pct)));
}

// The window the starting picks read the project's attributes over: the
// last 7 days to the latest 10-minute mark, so opening Group by can start
// the read and the drawer, opened soon after, finds it (one key for both),
// and the server keeps its answer for those 10 minutes.
const PICKS_STEP_MS = 10 * 60 * 1000;
const PICKS_DAYS = 7;

/** The suggestions read New grouping takes its attribute picks from. */
export function picksRead(projectId, now = Date.now()) {
  const end = Math.floor(now / PICKS_STEP_MS) * PICKS_STEP_MS;
  return {
    project_id: projectId,
    start: new Date(end - PICKS_DAYS * 24 * 60 * 60 * 1000).toISOString(),
    end: new Date(end).toISOString(),
  };
}

/**
 * Group by's options: each grouping with its topic count, or how far its
 * first sort got ("41%"), then Add grouping for someone who may add one.
 */
export function groupByOptions(lenses, canAdd) {
  const options = lenses.map((lens) => {
    const pct = sortingPct(lens);
    return pct == null ? lens : { ...lens, count: `${pct}%` };
  });
  if (!canAdd) return options;
  return [
    ...options,
    {
      id: ADD_GROUPING,
      label: "Add grouping",
      detail:
        "Group by product area, language or any attribute. You see a preview first.",
    },
  ];
}

/** The groups a preview found, biggest first, with Other last. */
export function previewGroups(preview) {
  const topics = (preview?.topics ?? []).filter(
    (t) => !t.lens || t.lens === "preview",
  );
  const other = topics.filter((t) => /^other$/i.test(t.name?.trim() ?? ""));
  const named = topics
    .filter((t) => !other.includes(t))
    .sort((a, b) => (b.sessions ?? 0) - (a.sessions ?? 0));
  return [...named, ...other];
}

/**
 * The list "Use my list" starts from: the groups a preview found, biggest
 * first, without Other (anything matching none goes there anyway), five at
 * most, as the design seeds it.
 */
export function seedLabels(found) {
  return (found ?? [])
    .map((group) => String(group?.name ?? "").trim())
    .filter((name) => name && !/^other$/i.test(name))
    .slice(0, 5);
}

/** What a new grouping is called when nobody names it. */
export function groupingName(question) {
  const text = String(question ?? "");
  const words = text.replace(/[?.!]+$/, "").trim();
  return words.length > 40 ? `${words.slice(0, 39).trim()}…` : words;
}

export const createdText = (name) =>
  `Grouping “${name}” added to Group by. Sorting this week first, then the rest of the last 30 days.`;

export const readyText = (name, topics) =>
  Number.isFinite(topics)
    ? `“${name}” is ready: ${formatCount(topics)} topics. Pick it in Group by.`
    : `“${name}” is ready. Pick it in Group by.`;

export const failedText = (name) =>
  `Sorting “${name}” couldn't finish. Your other groupings are as they were; turn this one off in Settings.`;

/**
 * Says once when a grouping's first sort finishes: that it is ready, with
 * Show it (which calls `onShow(lensId)`), or that it failed.
 */
export function useLensReady(config, onShow) {
  const sorting = useRef(null);
  const show = useRef(onShow);
  show.current = onShow;
  const lenses = config?.lenses ?? [];
  const now = lenses.filter((l) => l?.sorting).map((l) => l.id);
  const key = now.join(",");
  useEffect(() => {
    const before = sorting.current;
    sorting.current = key ? key.split(",") : [];
    if (!before) return;
    const done = before.filter((id) => !sorting.current.includes(id));
    done.forEach((id) => {
      const lens = lenses.find((l) => l.id === id);
      if (!lens || lens.enabled === false) return;
      const name = lens.name || id;
      if (lens.failed) {
        enqueueSnackbar(failedText(name), { variant: "error" });
        return;
      }
      enqueueSnackbar(readyText(name, config?.topics_per_lens?.[id]), {
        variant: "success",
        action: (snack) =>
          createElement(
            Button,
            {
              color: "inherit",
              size: "small",
              onClick: () => {
                closeSnackbar(snack);
                show.current?.(id);
              },
            },
            "Show it",
          ),
      });
    });
    // Only a change in which groupings sort says anything.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
}
