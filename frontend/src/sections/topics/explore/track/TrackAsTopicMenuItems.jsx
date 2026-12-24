// The plans and hooks Ask's run view reads sit beside the menu items they
// describe.
/* eslint-disable react-refresh/only-export-components */
import React, { forwardRef, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  CircularProgress,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { answeredSplit } from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  isFailure,
  quoted,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_ADD_TOPICS,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import { invalidateTopics } from "src/sections/topics/explore/api/topicsKeys";
import {
  useCreateLens,
  useTopicsConfig,
  useTopicsMode,
} from "src/sections/topics/explore/api/configApi";
import { useTrackTopic } from "src/sections/topics/explore/api/trackApi";

// "Track as topic" for an Ask run (Insights hub only, Topics live). A Yes/No
// question adds its problem answer as a topic: a small menu says what
// becomes a topic, and when Topics already counts the same thing it
// recommends that topic before adding a second one. A Categories question
// adds a Topics grouping of its labels, in one click. Once added, the item
// opens what it made.
//
// `run`: AskRunView's run ({taskId, total, summary.counts}). `task`: the
// question in focus ({configId, question, answerType, labels}), with the
// optional `problem` ({answer, count}, the answer in focus) and `topic`
// ({id, name, lens}, when the run was asked about one).

const MAX_LENSES = 8;
const MAX_LENS_LABELS = 20;
const MAX_LABEL_LENGTH = 60;
const MAX_QUESTION_LENGTH = 500;
const MAX_TOPIC_NAME = 255;
const MAX_DESCRIPTION = 2000;
const LENS_QUESTION_CHARS = 28;

const TRACK_LABEL = "Track as topic";
const OPEN_TOPIC = "Open topic";
const OPEN_GROUPING = "Open in Topics";
const ICON_TRACK = "solar:widget-4-linear";
const ICON_ADD = "solar:add-linear";
const ICON_DONE = "solar:check-circle-linear";
const MENU_WIDTH = 440;
const BUILTIN_LENS_NAMES = {
  want: "What users want",
  short: "Where AI falls short",
  feel: "How users feel",
};
const COMPACT = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumFractionDigits: 1,
});

// What this page has added, so its item opens it from then on. Keyed by
// project, run, question and answer (or "lens" for a grouping).
const trackedTopics = new Map();

/** Forgets what was added here (a new session, or between tests). */
export function forgetTrackedTopics() {
  trackedTopics.clear();
}

const resultOf = (res) => res?.data?.result ?? res?.result ?? res ?? null;
const configOf = (query) => query?.data?.result ?? query?.data ?? null;
const modeOf = (value) => {
  if (typeof value === "string") return value;
  if (typeof value?.mode === "string") return value.mode;
  if (typeof value?.data === "string") return value.data;
  return null;
};

const lensIdOf = (lens) => (typeof lens === "string" ? lens : lens?.id);
const lensesOf = (config) =>
  Array.isArray(config?.lenses) ? config.lenses : [];

function lensNameOf(config, id) {
  const entry = lensesOf(config).find((lens) => lensIdOf(lens) === id);
  return (
    (typeof entry === "object" && entry?.name) || BUILTIN_LENS_NAMES[id] || id
  );
}

function lensEnabled(config, id) {
  const entry = lensesOf(config).find((lens) => lensIdOf(lens) === id);
  if (!entry) return false;
  return typeof entry === "string" || entry.enabled !== false;
}

function unitWordsOf(config) {
  const label = config?.unit_label;
  return {
    one: (typeof label?.one === "string" && label.one) || "session",
    many: (typeof label?.many === "string" && label.many) || "sessions",
  };
}

const countWords = (n, units) =>
  `${formatCount(n)} ${n === 1 ? units.one : units.many}`;
const capitalised = (text) => text.charAt(0).toUpperCase() + text.slice(1);
// A tracked topic is a live one: without `source=live` the topic page looks
// the id up in a report's sample instead.
const topicPath = (projectId, lens, topicId) =>
  `${paths.dashboard.insightsHub.topic(projectId, lens, topicId)}?source=live`;
const lensPath = (projectId, lensId) => {
  const topics = hubPath(projectId, HUB_TABS.TOPICS);
  return lensId ? `${topics}?${new URLSearchParams({ lens: lensId })}` : topics;
};
const answerKey = (projectId, run, task, answer) =>
  `${projectId}:${run.taskId}:${task.configId}:${answer}`;
const lensKey = (projectId, run, task) =>
  `${projectId}:${run.taskId}:${task.configId}:lens`;

/** A toast's button; notistack calls it with the toast's key. */
const toastAction = (label, onClick) =>
  function ToastAction() {
    return (
      <Button color="inherit" size="small" onClick={onClick}>
        {label}
      </Button>
    );
  };

/** Whether the item shows: Topics on and live, a saved run and question. */
export function useTrackAsTopicShown({ projectId, run, task }) {
  const topicsTab = useTopicsTabEnabled();
  // No project while the flag is off, so nothing is read for it.
  const mode = modeOf(useTopicsMode(topicsTab ? projectId : null));
  return Boolean(
    topicsTab && projectId && mode === "live" && run?.taskId && task?.configId,
  );
}

/** What a Yes/No question's problem answer becomes as a topic. */
export function yesNoPlan({ run, task, config }) {
  const units = unitWordsOf(config);
  const problem = task?.problem;
  const fromProblem = Boolean(problem?.answer) && !isFailure(problem.answer);
  const answer = fromProblem ? String(problem.answer) : "No";
  const split = answeredSplit(task, run?.summary?.counts?.[task?.configId]);
  const counted =
    split.labels.find((entry) => entry.label === answer)?.count ?? 0;
  const count =
    fromProblem && Number.isFinite(problem.count) ? problem.count : counted;
  const lens =
    task?.topic?.lens === "feel"
      ? "feel"
      : lensEnabled(config, "short")
        ? "short"
        : "want";
  const question = String(task?.question ?? "").trim();
  // A topic's question names its Yes and No conversations ("Refund
  // status: said done while pending"), else they are named by the answer.
  const named = task?.trackNames?.[answer === "Yes" ? 0 : 1];
  const side = answer === "Yes" || answer === "No" ? named : null;
  const name = (
    task?.topic?.name
      ? `${task.topic.name}: ${side || `answered ${answer}`}`
      : `${answer}: ${question.replace(/\?\s*$/, "")}`
  )
    .trim()
    .slice(0, MAX_TOPIC_NAME);
  const asked = `${capitalised(units.many)} answered ${quoted(answer)}`;
  const description = `${asked} to: ${question}`.slice(0, MAX_DESCRIPTION);
  return {
    answer,
    count,
    lens,
    lensName: lensNameOf(config, lens),
    name,
    description,
    units,
  };
}

/** "From Ask: <question>", cut at a word when the question is long. */
export function groupingName(question) {
  const text = String(question ?? "")
    .trim()
    .replace(/\?$/, "");
  if (text.length <= LENS_QUESTION_CHARS) return `From Ask: ${text}`.trim();
  const cut = text.slice(0, LENS_QUESTION_CHARS);
  const space = cut.lastIndexOf(" ");
  const kept = space > 12 ? cut.slice(0, space) : cut;
  return `From Ask: ${kept.replace(/[\s,;:]+$/, "")}…`;
}

/** What a Categories question becomes as a grouping, and why it can't. */
export function categoryPlan({ task, config, canAdd = true }) {
  const question = String(task?.question ?? "").trim();
  const given = Array.isArray(task?.labels) ? task.labels : [];
  const labels = given.map((label) => String(label ?? "").trim());
  const lenses = lensesOf(config).filter(
    (lens) => typeof lens === "string" || !lens?.map_only,
  );
  let blocked = null;
  if (!canAdd) blocked = VIEWER_CANT_ADD_TOPICS;
  else if (labels.length < 2) blocked = "Needs at least 2 labels.";
  else if (labels.length > MAX_LENS_LABELS)
    blocked = `A grouping holds up to ${MAX_LENS_LABELS} labels.`;
  else if (labels.some((label) => !label)) blocked = "Each label needs a name.";
  else if (labels.some((label) => label.length > MAX_LABEL_LENGTH))
    blocked = `Labels must be ${MAX_LABEL_LENGTH} characters or fewer.`;
  else if (new Set(labels).size !== labels.length)
    blocked = "Each label can appear once.";
  else if (question.length > MAX_QUESTION_LENGTH)
    blocked = `Questions over ${MAX_QUESTION_LENGTH} characters can't become a grouping.`;
  else if (lenses.length >= MAX_LENSES)
    blocked = `This project already has ${MAX_LENSES} groupings.`;
  // A grouping of this question that is already there (a reload, another
  // run of the same question) is opened, never made twice.
  const existing =
    lenses.find(
      (lens) =>
        typeof lens === "object" &&
        lens?.mode === "list" &&
        String(lens?.question ?? "").trim() === question,
    ) || null;
  return {
    question,
    labels,
    lensName: groupingName(question),
    units: unitWordsOf(config),
    total: config?.coverage?.sessions_total,
    blocked,
    existing,
  };
}

/**
 * What a button for the question reads once its topic or grouping is in
 * Topics: "Open topic", "Open in Topics", or null before. Read while the
 * page renders, so a host shows it after its menu closes.
 */
export function useTrackAsTopicDone({ projectId, run, task }) {
  const topicsTab = useTopicsTabEnabled();
  const config = configOf(useTopicsConfig(topicsTab ? projectId : null));
  if (!topicsTab || !projectId || !run?.taskId || !task?.configId) return null;
  if (task.answerType === ANSWER_TYPES.CATEGORY) {
    const added = trackedTopics.get(lensKey(projectId, run, task));
    return added || categoryPlan({ task, config }).existing
      ? OPEN_GROUPING
      : null;
  }
  const { answer } = yesNoPlan({ run, task, config });
  return trackedTopics.has(answerKey(projectId, run, task, answer))
    ? OPEN_TOPIC
    : null;
}

// Disabled items keep their hover so the tooltip can say why.
export const ITEM_SX = {
  "&.Mui-disabled": { pointerEvents: "auto" },
  "&.Mui-disabled:hover": { bgcolor: "transparent" },
};
// Follow-up items wrap their two lines.
const CHOICE_SX = { whiteSpace: "normal", alignItems: "flex-start", py: 1 };

/** The item in the host menu. */
const TopItem = forwardRef(function TopItem(
  { icon, label, tip, disabled = false, busy = false, onClick, menuItemProps },
  ref,
) {
  const inert = disabled || busy;
  return (
    <Tooltip title={tip} placement="left" describeChild>
      <MenuItem
        {...menuItemProps}
        ref={ref}
        disabled={inert}
        onClick={(event) => {
          if (!inert) onClick(event);
        }}
        sx={ITEM_SX}
      >
        <ListItemIcon>
          {busy ? (
            <CircularProgress size={14} />
          ) : (
            <Iconify icon={icon} width={14} />
          )}
        </ListItemIcon>
        <ListItemText>{label}</ListItemText>
      </MenuItem>
    </Tooltip>
  );
});

TopItem.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  tip: PropTypes.string.isRequired,
  disabled: PropTypes.bool,
  busy: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
  menuItemProps: PropTypes.object,
};

/** One choice in the follow-up menu: an icon, a line and its detail. */
function Choice({
  icon,
  primary,
  secondary,
  busy = false,
  disabled = false,
  onClick,
  ...rest
}) {
  return (
    <MenuItem
      {...rest}
      disabled={disabled || busy}
      onClick={onClick}
      sx={CHOICE_SX}
    >
      <ListItemIcon sx={{ mt: 0.25 }}>
        {busy ? (
          <CircularProgress size={14} />
        ) : (
          <Iconify icon={icon} width={14} />
        )}
      </ListItemIcon>
      <ListItemText
        primary={primary}
        secondary={secondary}
        primaryTypographyProps={{ variant: "s1" }}
        secondaryTypographyProps={{
          variant: "s3",
          color: "text.secondary",
        }}
        sx={{ my: 0 }}
      />
    </MenuItem>
  );
}

Choice.propTypes = {
  icon: PropTypes.string.isRequired,
  primary: PropTypes.string.isRequired,
  secondary: PropTypes.string,
  busy: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

function Caption({ children }) {
  return (
    <ListSubheader
      disableSticky
      sx={{
        typography: "s3",
        color: "text.secondary",
        whiteSpace: "normal",
        position: "static",
        py: 1,
      }}
    >
      {children}
    </ListSubheader>
  );
}

Caption.propTypes = { children: PropTypes.node };
// The menu list moves focus past it, as it does past a ListSubheader.
Caption.muiSkipListHighlight = true;

/**
 * The follow-up menu beside the item. It sits in a hidden list item so the
 * host menu keeps valid markup, and keeps its own clicks and keys: React
 * events from its portal would otherwise reach the host menu, which would
 * move focus a second time on an arrow key or a typed letter.
 */
function FollowUpMenu({ open, anchorEl, onClose, children }) {
  const stop = (event) => event.stopPropagation();
  return (
    <Box
      component="li"
      role="none"
      sx={{ display: "none" }}
      onKeyDown={stop}
      onClick={stop}
    >
      <Menu
        open={open}
        anchorEl={anchorEl}
        onClose={onClose}
        anchorOrigin={{ vertical: "top", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        PaperProps={{ sx: { width: MENU_WIDTH } }}
      >
        {children}
      </Menu>
    </Box>
  );
}

FollowUpMenu.propTypes = {
  open: PropTypes.bool.isRequired,
  anchorEl: PropTypes.any,
  onClose: PropTypes.func.isRequired,
  children: PropTypes.node,
};

/** Yes/No: the problem answer as a topic, through the follow-up menu. */
function YesNoTrackItem({
  projectId,
  run,
  task,
  config,
  onDone,
  menuItemProps,
}) {
  const track = useTrackTopic();
  const canAdd = useCanStartRuns();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const itemRef = useRef(null);
  // The follow-up menu, and what it shows: "track", then "dup" when Topics
  // already counts this, then "confirm" for a second topic. The view stays
  // while the menu fades out.
  const [open, setOpen] = useState(false);
  const [view, setView] = useState("track");
  const [existing, setExisting] = useState(null);
  const [busy, setBusy] = useState(false);
  const [, setVersion] = useState(0);

  const plan = yesNoPlan({ run, task, config });
  const { answer, count, lens, lensName, name, description, units } = plan;
  const key = answerKey(projectId, run, task, answer);
  const done = trackedTopics.get(key) || null;
  const quotedAnswer = quoted(answer);

  const finish = () => {
    setOpen(false);
    onDone?.();
  };
  const remember = (value) => {
    trackedTopics.set(key, value);
    setVersion((version) => version + 1);
  };
  const openTopic = (topicLens, topicId) => {
    if (topicId) navigate(topicPath(projectId, topicLens, topicId));
  };
  const openTopicAction = (topicLens, topicId) =>
    topicId
      ? toastAction(OPEN_TOPIC, () => openTopic(topicLens, topicId))
      : undefined;

  const openExisting = () => {
    if (!existing) return;
    remember({
      topicId: existing.topic_id,
      lens: existing.lens,
      name: existing.name,
      kind: "existing",
    });
    openTopic(existing.lens, existing.topic_id);
    finish();
  };

  const submit = async (force) => {
    if (busy) return;
    setBusy(true);
    try {
      const result = resultOf(
        await track.mutateAsync({
          project_id: projectId,
          lens,
          name,
          description,
          force,
          from: {
            kind: "ask",
            task_id: run.taskId,
            config_id: task.configId,
            answer,
          },
        }),
      );
      if (result?.already_exists === true && !force) {
        if (result.existing?.topic_id) {
          // Topics already counts this: recommend that topic first.
          setExisting(result.existing);
          setView("dup");
          return;
        }
        // This answer was added before.
        remember({
          topicId: result.topic_id,
          lens,
          name,
          kind: "existing",
        });
        finish();
        enqueueSnackbar("Already tracked as a topic.", {
          variant: "info",
          action: openTopicAction(lens, result.topic_id),
        });
        return;
      }
      remember({ topicId: result?.topic_id, lens, name, kind: "added" });
      invalidateTopics(queryClient, projectId);
      finish();
      enqueueSnackbar(
        `Added to Topics › ${lensName}. It sorts the last 30 days first, so the topic has a trend from day one; the page still shows Past 7D.`,
        { variant: "success", action: openTopicAction(lens, result?.topic_id) },
      );
    } catch (error) {
      finish();
      enqueueSnackbar(
        actionErrorMessage(error, {
          fallback: "The topic couldn't be added. Try again.",
          retry: "Couldn't add it right now. Try again later.",
        }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };

  const blocked = !canAdd
    ? VIEWER_CANT_ADD_TOPICS
    : !(count > 0)
      ? `No ${units.many} answered ${quotedAnswer} yet.`
      : null;
  let doneTip = null;
  if (done?.kind === "existing")
    doneTip = done.name
      ? `Matches the topic ${quoted(done.name)}`
      : "Already tracked as a topic";
  else if (done)
    doneTip = `Topics › ${lensNameOf(config, done.lens)} · ${quoted(done.name)} · sorting the last 30 days`;

  const onTop = () => {
    if (done) {
      openTopic(done.lens, done.topicId);
      onDone?.();
      return;
    }
    setExisting(null);
    setView("track");
    setOpen(true);
  };

  const trackLine = `Track the ${quotedAnswer} ${units.many} as ${quoted(name)}`;
  const hereLine = `${formatCount(count)} here answered ${quotedAnswer} · ${lensName}`;
  const total = Number(run?.total);
  const notOnly = Number.isFinite(total)
    ? `, not only these ${formatCount(total)}`
    : "";
  const existingLens = existing ? lensNameOf(config, existing.lens) : "";
  const week = Number.isFinite(existing?.sessions_week)
    ? existing.sessions_week
    : null;

  let items = [];
  if (view === "track") {
    items = [
      <Caption key="caption">
        {`Only the problem answer (${quotedAnswer}) becomes a topic. Topics then counts it on every ${units.one}${notOnly}.`}
      </Caption>,
      <Choice
        key="track"
        icon={ICON_TRACK}
        primary={trackLine}
        secondary={`${hereLine}.`}
        busy={busy}
        onClick={() => submit(false)}
      />,
    ];
  } else if (view === "dup" && existing) {
    items = [
      <Choice
        key="dup-open"
        icon={ICON_TRACK}
        primary={`Open the existing topic ${quoted(existing.name)}`}
        secondary={
          week != null
            ? `Topics already counts this: ${countWords(week, units)} this week in ${existingLens}. Recommended.`
            : `Topics already counts this in ${existingLens}. Recommended.`
        }
        onClick={openExisting}
      />,
      <Choice
        key="dup-add"
        icon={ICON_ADD}
        primary={`Add anyway: ${trackLine}`}
        secondary={`${hereLine}. Overlaps the topic above: merge them in Edit topics if they are the same.`}
        onClick={() => setView("confirm")}
      />,
    ];
  } else if (view === "confirm" && existing) {
    items = [
      <Caption key="confirm-caption">
        {week != null
          ? `This overlaps a topic Topics already counts (${countWords(week, units)}). Add it anyway?`
          : "This overlaps a topic Topics already counts. Add it anyway?"}
      </Caption>,
      <Choice
        key="confirm-add"
        icon={ICON_ADD}
        primary={`Yes, add ${quoted(name)} as a second topic`}
        secondary={`Both topics will count many of the same ${units.many}. You can merge them later in Edit topics.`}
        busy={busy}
        onClick={() => submit(true)}
      />,
      <Choice
        key="confirm-open"
        icon={ICON_TRACK}
        primary={`No, open ${quoted(existing.name)} instead`}
        disabled={busy}
        onClick={openExisting}
      />,
    ];
  }

  // An array, not a Fragment: the host menu's list sees this component as
  // one child either way, and its keys move focus through the DOM.
  return [
    <TopItem
      key="item"
      ref={itemRef}
      icon={done ? ICON_DONE : ICON_TRACK}
      label={done ? OPEN_TOPIC : TRACK_LABEL}
      tip={
        done
          ? doneTip
          : blocked ||
            `Adds the ${quotedAnswer} ${units.many} (the problem answer) as ${quoted(name)} in ${lensName}.`
      }
      disabled={!done && Boolean(blocked)}
      onClick={onTop}
      menuItemProps={{
        ...menuItemProps,
        "aria-haspopup": done ? undefined : "menu",
        "aria-expanded": done ? undefined : open,
      }}
    />,
    <FollowUpMenu
      key="follow-up"
      open={open && items.length > 0}
      anchorEl={itemRef.current}
      onClose={() => {
        if (!busy) setOpen(false);
      }}
    >
      {items}
    </FollowUpMenu>,
  ];
}

YesNoTrackItem.propTypes = {
  projectId: PropTypes.string.isRequired,
  run: PropTypes.object.isRequired,
  task: PropTypes.object.isRequired,
  config: PropTypes.object,
  onDone: PropTypes.func,
  menuItemProps: PropTypes.object,
};

/** Categories: a Topics grouping of the question's labels, in one click. */
function CategoryTrackItem({
  projectId,
  run,
  task,
  config,
  onDone,
  menuItemProps,
}) {
  const createLens = useCreateLens();
  const canAdd = useCanStartRuns();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);

  const plan = categoryPlan({ task, config, canAdd });
  const key = lensKey(projectId, run, task);
  const saved = trackedTopics.get(key) || null;
  const done =
    saved ||
    (plan.existing
      ? {
          lensId: plan.existing.id,
          name: plan.existing.name || plan.lensName,
          kind: "existing",
        }
      : null);

  const openLens = (lensId) => navigate(lensPath(projectId, lensId));

  const add = async () => {
    setBusy(true);
    try {
      const result = resultOf(
        await createLens.mutateAsync({
          project_id: projectId,
          name: plan.lensName,
          question: plan.question,
          mode: "list",
          labels: plan.labels,
          from: { kind: "ask", task_id: run.taskId, config_id: task.configId },
        }),
      );
      trackedTopics.set(key, {
        lensId: result?.lens_id,
        name: plan.lensName,
        kind: "added",
      });
      invalidateTopics(queryClient, projectId);
      onDone?.();
      enqueueSnackbar(
        `Added a Topics tab ${quoted(plan.lensName)} with ${plan.labels.length} labels. Sorting this week first, then the last 30 days.`,
        {
          variant: "success",
          action: toastAction("Open Topics", () => openLens(result?.lens_id)),
        },
      );
    } catch (error) {
      onDone?.();
      enqueueSnackbar(
        actionErrorMessage(error, {
          fallback: "The grouping couldn't be added. Try again.",
          retry: "Couldn't add it right now. Try again later.",
        }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };

  const onClick = () => {
    if (done) {
      openLens(done.lensId);
      onDone?.();
      return;
    }
    add();
  };

  const total = Number(plan.total);
  const countedOn =
    Number.isFinite(total) && total > 0
      ? `, counted on all ${COMPACT.format(total)} ${plan.units.many}`
      : "";
  const addTip = `Adds a Topics tab ${quoted(plan.lensName)} with your ${plan.labels.length} labels${countedOn}.`;
  let doneTip = null;
  if (done?.kind === "added")
    doneTip = `Topics tab ${quoted(done.name)} · sorting this week first, then the last 30 days`;
  else if (done) doneTip = `Topics tab ${quoted(done.name)}`;

  return (
    <TopItem
      icon={done ? ICON_DONE : ICON_TRACK}
      label={done ? OPEN_GROUPING : TRACK_LABEL}
      tip={done ? doneTip : plan.blocked || addTip}
      disabled={!done && Boolean(plan.blocked)}
      busy={busy}
      onClick={onClick}
      menuItemProps={menuItemProps}
    />
  );
}

CategoryTrackItem.propTypes = YesNoTrackItem.propTypes;

/**
 * Hidden unless Topics is on and live for the project and the run and its
 * question are saved. The rest of the props (autoFocus, tabIndex from the
 * host's menu list) go to the item.
 */
export function TrackAsTopicMenuItems({
  projectId,
  run,
  task,
  onDone,
  ...menuItemProps
}) {
  const shown = useTrackAsTopicShown({ projectId, run, task });
  const topicsTab = useTopicsTabEnabled();
  const config = configOf(useTopicsConfig(topicsTab ? projectId : null));
  if (!shown) return null;
  const Item =
    task.answerType === ANSWER_TYPES.CATEGORY
      ? CategoryTrackItem
      : YesNoTrackItem;
  return (
    <Item
      projectId={projectId}
      run={run}
      task={task}
      config={config}
      onDone={onDone}
      menuItemProps={menuItemProps}
    />
  );
}

TrackAsTopicMenuItems.propTypes = {
  projectId: PropTypes.string,
  run: PropTypes.shape({
    taskId: PropTypes.string,
    total: PropTypes.number,
    summary: PropTypes.object,
  }),
  task: PropTypes.shape({
    configId: PropTypes.string,
    question: PropTypes.string,
    answerType: PropTypes.string,
    labels: PropTypes.arrayOf(PropTypes.string),
    problem: PropTypes.shape({
      answer: PropTypes.string,
      count: PropTypes.number,
    }),
    topic: PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      lens: PropTypes.string,
    }),
    // The topic's names for the Yes and the No conversations.
    trackNames: PropTypes.arrayOf(PropTypes.string),
  }),
  onDone: PropTypes.func,
};

export default TrackAsTopicMenuItems;
