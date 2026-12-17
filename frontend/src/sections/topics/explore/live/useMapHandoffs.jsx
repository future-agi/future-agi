import React, { useContext } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { Button } from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import {
  GRID_LINK_MAX,
  rowsGridLink,
} from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";
import { editErrorText, postTopicEdit } from "../api/editsApi";
import { fetchTopicUnits } from "../api/topicApi";
import { invalidateTopics } from "../api/topicsKeys";
import { runTopicEdit } from "../topic/topicEdits";
import {
  MAX_EDIT_IDS,
  MOSTLY_ONE,
  mapAskSeed,
  pct,
  mapReportSeed,
  selectionTop,
  topicAskSeed,
} from "./mapPanelModel";

// What the map's panel and selection bar can do with a group or some dots:
// ask about them, explain them in Reports, open them in Observe, and (for
// people who can change topics) rename, split and merge a group, name a
// selection as a topic or add it to one. Each change says what it did, with
// Undo where the server keeps one.

// Groups with no topic page of their own.
const NO_PAGE = new Set(["behaviour", "emerging", "other"]);

// The Traces list filtered to some units, read within the map's window.
function unitsLink(projectId, unit, ids, range) {
  const records = ids.map((id, i) => ({
    id,
    time: i === 0 ? range?.start ?? "" : range?.end ?? "",
  }));
  return rowsGridLink(projectId, unit, records);
}

/**
 * The map's hand-offs and changes for one grouping. `range` is the map's
 * window ({start, end, filters}); `onNavigate(href)` opens a page;
 * `onRenamed(id, name)`, `onMoved(move, on)` and `onSelect(points)` update
 * the map itself.
 */
export function useMapHandoffs({
  projectId,
  lens,
  meta,
  range = null,
  canWrite = false,
  onNavigate,
  onOpenTopic,
  onRenamed,
  onMoved,
  onSelect,
}) {
  const client = useContext(QueryClientContext);
  const one = meta.unit_label?.one ?? "session";
  const many = meta.unit_label?.many ?? "sessions";
  const unit = {
    key: meta.unit === "traces" ? "traces" : "sessions",
    one,
    many,
  };
  const sessionsLabel =
    unit.key === "traces" ? "Open in Trace" : "Open in Sessions";
  // What the AI did is map-only: its changes stay on this map, and a new
  // topic made from it goes to What users want.
  const mapOnly = lens === "did";
  const editLens = mapOnly ? "want" : lens;
  const lensName = mapOnly
    ? "What users want"
    : meta.lens_label ?? "What users want";
  const go = (href) => onNavigate?.(href);
  const back = () => {
    const { pathname = "", search = "" } = globalThis.location ?? {};
    return {
      label: "Back to map",
      href: `${pathname}${search}`,
      from: "From the Topics map",
    };
  };
  const routed = (topic) =>
    Boolean(topic?.topic_id) && !mapOnly && !NO_PAGE.has(topic.kind);
  const say = (text, variant = "success", action) =>
    enqueueSnackbar(text, { variant, ...(action ? { action } : {}) });
  // An edit takes at most 500 units; a larger set says how many went.
  const seeded = (n) =>
    n > MAX_EDIT_IDS
      ? ` · seeded with the first ${formatCount(MAX_EDIT_IDS)} of ${formatCount(n)}`
      : "";
  // A part is seeded with its dots' own units, each dot standing for many:
  // the message says so when the part holds more.
  const seededFrom = (part) => {
    const n = part.unit_ids.length;
    const held = Number.isFinite(part.sessions) ? part.sessions : 0;
    if (n > MAX_EDIT_IDS || held <= n) return seeded(n);
    return ` · seeded with ${formatCount(n)} of its about ${formatCount(held)} ${many}, one for each dot`;
  };
  const firstOf = (n) =>
    n > MAX_EDIT_IDS
      ? ` (the first ${formatCount(MAX_EDIT_IDS)} of ${formatCount(n)} selected)`
      : "";
  // A dot stands for many units, but only the dot's own unit can be moved:
  // the message says how many of those the selection stands for moved.
  const standsFor = (points) =>
    Math.round(
      points.reduce(
        (sum, p) => sum + (Number.isFinite(p.sessions) ? p.sessions : 1),
        0,
      ),
    );
  const ofAbout = (moved, points) => {
    const all = standsFor(points);
    return all > moved
      ? ` (one for each dot; the dots stand for about ${formatCount(all)})`
      : "";
  };
  function undoAction(onUndo) {
    return function UndoAction(key) {
      return (
        <Button
          color="inherit"
          size="small"
          onClick={() => {
            closeSnackbar(key);
            onUndo();
          }}
        >
          Undo
        </Button>
      );
    };
  }

  const ask = (points, topic = null) => {
    if (routed(topic) && range) {
      const seed = topicAskSeed({
        topic,
        lens,
        unit,
        window: [range.start, range.end],
        question: `Was the request for “${topic.name}” resolved?`,
        back: back(),
      });
      go(askLink(projectId, seed, { target: "hub" }));
      return;
    }
    const seed = mapAskSeed({
      points,
      unit,
      question: "Did the agent do what the user asked?",
      back: back(),
    });
    go(askLink(projectId, seed, { target: "hub" }));
  };

  const report = (points) =>
    go(
      insightsReportLink(
        projectId,
        mapReportSeed({ points, unit, back: back() }),
        { target: "hub" },
      ),
    );

  const openTopicUnits = async (topic) => {
    const got = await fetchTopicUnits(projectId, topic.topic_id, {
      start: range?.start,
      end: range?.end,
      filters: range?.filters,
      limit: GRID_LINK_MAX,
    });
    const ids = got?.unit_ids ?? [];
    const link = ids.length ? unitsLink(projectId, unit.key, ids, range) : null;
    if (link) go(link);
    else say(`No ${many} to open.`, "info");
    return link ? { ids, truncated: Boolean(got?.truncated) } : null;
  };

  // Open in Sessions (Trace where the project counts runs or calls): a
  // group's topic, or the dots of a selection or a group with no topic.
  const sessions = async (points, topic = null, picked = false) => {
    try {
      if (!picked && routed(topic)) {
        const opened = await openTopicUnits(topic);
        if (opened?.truncated)
          say(
            `Opened the newest ${formatCount(opened.ids.length)} ${many} of “${topic.name}”`,
            "info",
          );
        return;
      }
      if (points.length <= GRID_LINK_MAX) {
        const link = rowsGridLink(
          projectId,
          unit.key,
          points.map((p) => ({ id: p.id, time: p.day ?? "" })),
        );
        if (link) go(link);
        return;
      }
      if (!picked) {
        say("This group has no topic page yet; ask about it instead", "info");
        return;
      }
      const top = selectionTop(points);
      const host = points.find((p) => p.source?.id === top.id)?.source;
      if (top.share < MOSTLY_ONE || !routed(host)) {
        say(
          `This selection spans ${top.groups} groups; open one from its panel`,
          "info",
        );
        return;
      }
      const opened = await openTopicUnits(host);
      if (opened)
        say(
          `Opened the newest ${formatCount(opened.ids.length)} of ${host.name} · about ${pct(top.share)} of the selection is in it`,
          "info",
        );
    } catch {
      say(`The ${many} could not be opened.`, "error");
    }
  };

  // A real rename shows on the map at once: the map's own read is kept for
  // a few minutes, so the new name is drawn until it catches up.
  const rename = async (topic, name) => {
    if (routed(topic) || (topic.topic_id && topic.kind === "added")) {
      const was = topic.localName ?? null;
      await runTopicEdit({
        client,
        projectId,
        lens,
        body: { op: "rename", topic_ids: [topic.topic_id], name },
        message: `Renamed to “${name}”. Past and new ${many} show the new name.`,
        onDone: () => onRenamed(topic.id, name),
        onUndone: () => onRenamed(topic.id, was),
      });
      return;
    }
    const was = topic.localName ?? null;
    onRenamed(topic.id, name);
    say(
      `Renamed to “${name}” on this map.`,
      "success",
      undoAction(() => onRenamed(topic.id, was)),
    );
  };

  // A part the map found (a failing part, or the rest of the group) made a
  // topic of its own; its dots are selected.
  const split = async (topic, part, points) => {
    const own =
      /^rest of |^everything else/i.test(part.name) ||
      part.name.startsWith(topic.name);
    const name = own
      ? part.name
      : `${topic.name}: ${part.name.charAt(0).toLowerCase()}${part.name.slice(1)}`;
    const done = await runTopicEdit({
      client,
      projectId,
      lens: editLens,
      body: {
        op: "add",
        name,
        description: `Split from ${topic.name}.`,
        unit_ids: part.unit_ids.slice(0, MAX_EDIT_IDS),
      },
      message: `Split “${topic.name}” into 2 topics in ${lensName}${seededFrom(part)}. They fill in as ${many} are re-sorted.`,
    });
    if (!done) return;
    const ids = new Set(part.unit_ids);
    onSelect(points.filter((p) => ids.has(p.id)));
  };

  const merge = async (topic, target, points) => {
    const move = {
      key: `move:${topic.id}:${target.id}`,
      ids: new Set(points.map((p) => p.id)),
      into: { id: target.topic_id ?? target.id, name: target.name },
    };
    // A real merge rings the group's dots, moving into the target, until
    // the map's own read catches up.
    if (routed(topic) && target.topic_id) {
      await runTopicEdit({
        client,
        projectId,
        lens,
        body: {
          op: "merge",
          topic_ids: [topic.topic_id],
          into: target.topic_id,
        },
        message: `Merged “${topic.name}” into “${target.name}”. ${formatCount(topic.size ?? 0)} ${many} now count there.`,
        onDone: () => onMoved(move, true),
        onUndone: () => onMoved(move, false),
      });
      return;
    }
    onMoved(move, true);
    say(
      `Merged “${topic.name}” into “${target.name}” on this map.`,
      "success",
      undoAction(() => onMoved(move, false)),
    );
  };

  // A selection named as a new topic of the grouping (What users want on
  // the map of what the AI did), seeded by the selected units.
  const nameAs = async (name, points) => {
    try {
      const result = await postTopicEdit({
        project_id: projectId,
        lens: editLens,
        op: "add",
        name,
        description: `Made from a map selection of ${formatCount(points.length)} ${many}.`,
        unit_ids: points.slice(0, MAX_EDIT_IDS).map((p) => p.id),
      });
      if (client && projectId) invalidateTopics(client, projectId);
      const id = result?.topic_ids?.[0];
      const added = { id, topic_id: id, name, lens: editLens };
      say(
        `Added “${name}” to ${lensName} · sorting 30 days${seeded(points.length)}`,
        "success",
        id && onOpenTopic
          ? (key) => (
              <Button
                color="inherit"
                size="small"
                onClick={() => {
                  closeSnackbar(key);
                  onOpenTopic(added);
                }}
              >
                Open topic
              </Button>
            )
          : undefined,
      );
      return true;
    } catch (error) {
      say(editErrorText(error), "error");
      return false;
    }
  };

  // Selected units moved into a topic: at once on the server, their dots
  // ringed in that topic's colour until the map moves them.
  const addTo = async (points, target) => {
    const ids = points.slice(0, MAX_EDIT_IDS).map((p) => p.id);
    const move = {
      key: `move:${target.id}:${ids.length}:${ids[0] ?? ""}`,
      ids: new Set(ids),
      into: { id: target.topic_id ?? target.id, name: target.name },
    };
    if (mapOnly || !target.topic_id) {
      onMoved(move, true);
      say(
        `${formatCount(ids.length)} ${many} move to “${target.name}” on this map`,
        "success",
        undoAction(() => onMoved(move, false)),
      );
      return;
    }
    const done = await runTopicEdit({
      client,
      projectId,
      lens,
      body: { op: "move_session", unit_ids: ids, into: target.topic_id },
      message: `Moved ${formatCount(ids.length)} ${many}${firstOf(points.length) || ofAbout(ids.length, points)} to “${target.name}”. Their dots move on the map in about 10 minutes.`,
      onUndone: () => onMoved(move, false),
    });
    if (done) onMoved(move, true);
  };

  return {
    unit,
    lensName,
    canNavigate: Boolean(onNavigate),
    canWrite: Boolean(canWrite && projectId),
    routed,
    sessionsLabel,
    ask,
    report,
    sessions,
    rename,
    split,
    merge,
    nameAs,
    addTo,
  };
}
