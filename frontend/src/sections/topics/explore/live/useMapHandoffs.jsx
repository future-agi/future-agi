import React, { useContext } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { Button } from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { rowsGridLink } from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";
import { editErrorText, postTopicEdit } from "../api/editsApi";
import { invalidateTopics } from "../api/topicsKeys";
import { runTopicEdit } from "../topic/topicEdits";
import { topicSessionsLink } from "../topicSessionsLink";
import { liveTopicHref } from "./liveModel";
import {
  MAP_ID_LINK_MAX,
  MAX_EDIT_IDS,
  MOSTLY_ONE,
  mapAskSeed,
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
// The most units one move from the map places (the server's
// MAX_MOVED_UNITS).
const MAP_MOVE_MAX = 5000;

/**
 * The map's hand-offs and changes for one grouping. `range` is the map's
 * window ({start, end, filters}) and `drawn` the days of it on screen
 * ({start, end}); `onNavigate(href)` opens a page; `onRenamed(id, name)`,
 * `onMoved(move, on)` and `onSelect(points)` update the map itself.
 */
export function useMapHandoffs({
  projectId,
  lens,
  meta,
  range = null,
  drawn = null,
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
  // A dot stands for many units. When only the dots' own units can be moved
  // (filters on, or a part seeded from its dots), the message says how many
  // the selection stands for.
  const standsFor = (points) =>
    Math.round(
      points.reduce(
        (sum, p) => sum + (Number.isFinite(p.sessions) ? p.sessions : 1),
        0,
      ),
    );
  // A selection named as a topic is seeded with its dots' own units: as a
  // split's parts, the message says so when the dots stand for more.
  const seededFromDots = (points) => {
    const n = points.length;
    const held = standsFor(points);
    if (n > MAX_EDIT_IDS || held <= n) return seeded(n);
    return ` · seeded with ${formatCount(n)} of its about ${formatCount(held)} ${many}, one for each dot`;
  };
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
    // A selection mostly in one topic asks that topic's question of the
    // units selected, as the design's Ask about these does; any other, the
    // general one.
    const top = selectionTop(points);
    const host = points.find((p) => p.source?.id === top.id)?.source;
    const leading = top.share >= MOSTLY_ONE && routed(host) ? host : null;
    const seed = mapAskSeed({
      points,
      unit,
      question: leading
        ? `Was the request for “${leading.name}” resolved?`
        : "Did the agent do what the user asked?",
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

  // A topic's list: Sessions (Trace where the project counts runs or
  // calls) filtered to the topic, as "Topic is <name>". The list's server
  // narrows the rows, so a topic of any size opens whole. It holds the days
  // drawn, which the group's count is of.
  const topicLink = (topic) =>
    topicSessionsLink({
      projectId,
      unit: unit.key,
      lens,
      topicId: topic.topic_id,
      name: topic.name,
      back: liveTopicHref(projectId, lens, topic.topic_id),
      range: drawn,
    });
  // The exact dots, by id: the Trace list takes at most MAP_ID_LINK_MAX.
  const dotsLink = (points) =>
    points.length <= MAP_ID_LINK_MAX
      ? rowsGridLink(
          projectId,
          unit.key,
          points.map((p) => ({ id: p.id, time: p.date ?? p.day ?? "" })),
        )
      : null;

  // Open in Sessions (Trace where the project counts runs or calls): a
  // group's topic (a group with no topic page, its few dots by id); a
  // selection mostly in one topic, that topic; any other selection, however
  // small, says it spans groups, as the design does (a list of ids opened
  // empty where the map's units have no rows of their own).
  const sessions = (points, topic = null, picked = false) => {
    if (!picked) {
      const link = (routed(topic) && topicLink(topic)) || dotsLink(points);
      if (link) {
        go(link);
        return;
      }
      say("This group has no topic page yet; ask about it instead", "info");
      return;
    }
    const top = selectionTop(points);
    const host = points.find((p) => p.source?.id === top.id)?.source;
    const hostLink =
      top.share >= MOSTLY_ONE && routed(host) ? topicLink(host) : null;
    if (hostLink) {
      go(hostLink);
      say(
        `Opened Topic is ${host.name} · ${formatCount(top.inTop)} of the ${formatCount(top.sessions)} selected are in it`,
        "info",
      );
      return;
    }
    say(
      `This selection spans ${top.groups} groups; open one from its panel`,
      "info",
    );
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
      // The group merged away: drawn as its target until the map catches
      // up, and its panel closes.
      group: topic.id,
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
      // Drawn on its dots at once, before the map's next read draws it.
      if (id && editLens === lens)
        onMoved?.(
          {
            key: `add:${id}`,
            ids: new Set(points.map((p) => p.id)),
            into: { id, name, added: true },
          },
          true,
        );
      say(
        `Added “${name}” to ${lensName} · sorting 30 days${seededFromDots(points)}`,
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
  // ringed in that topic's colour until the map moves them. With no
  // filters on, the server moves every unit each dot stands for, found on
  // the same map (its window's end); the message counts what it moved.
  const whole = Boolean(range?.end) && !range?.filters?.length;
  const movedText = (moved, sent, points, name) => {
    const n = Number.isFinite(moved) ? moved : sent;
    // The server moves at most MAP_MOVE_MAX units at once: a selection
    // standing for more says so.
    const all = standsFor(points);
    const capped =
      n >= MAP_MOVE_MAX && all > n
        ? ` (the first ${formatCount(n)} of about ${formatCount(all)})`
        : "";
    const note =
      firstOf(points.length) || capped || (n > sent ? "" : ofAbout(n, points));
    return `Moved ${formatCount(n)} ${many}${note} to “${name}”. Their dots move on the map in about 10 minutes.`;
  };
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
      body: {
        op: "move_session",
        unit_ids: ids,
        into: target.topic_id,
        ...(whole ? { map_end: range.end } : {}),
      },
      message: (result) =>
        movedText(result?.moved, ids.length, points, target.name),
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
