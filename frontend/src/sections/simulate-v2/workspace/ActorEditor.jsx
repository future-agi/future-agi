import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Collapse,
  FormControlLabel,
  IconButton,
  InputBase,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CopyCommandButton from "../components/CopyCommandButton";
import SideDrawer from "../components/SideDrawer";
import { effectiveModality } from "../_mock/rlContract";
import { editsLandInPlace } from "../_mock/versions";
import {
  VOICE_GENDERS,
  VOICE_AGES,
  VOICE_ACCENTS,
  NOT_A_WORLD_ACTION,
  sideOf,
  mayApprove,
  isApprovalAction,
  approvalActionsOf,
  KIND_OPTIONS,
  kindValueOf,
  callerKindsFor,
  worldActionsOf,
  actorCli,
} from "../_mock/actors";
import { freeIdFrom, problemsOf } from "../_mock/actorForm";
import {
  ChoiceToken,
  SectionLabel,
  Sentence,
  Step,
  TextToken,
  Words,
} from "./ActorSentence";

/*
  The choices below follow the actor backend on dev (futureagi/simulate/services/
  harness_actor_fields.py, harness_actor_labels.py, harness_actor_validation.py):
  the ways of joining, the trigger kinds each one runs, how an actor is played,
  its response timing, timeout and fallback, its cap and its loudness.
*/

const MONO = "ui-monospace, Menlo, monospace";

const lines = (text) =>
  String(text || "")
    .split("\n")
    .map((t) => t.trim())
    .filter(Boolean);
const wordsOf = (text) =>
  String(text || "")
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);
const numberOf = (v) =>
  String(v ?? "").trim() === "" ? null : Number(String(v).trim());
const jsonProblem = (text) => {
  if (!String(text || "").trim()) return "";
  try {
    const v = JSON.parse(text);
    return v && typeof v === "object" && !Array.isArray(v)
      ? ""
      : 'Write a JSON object, such as {"status": "declined"}.';
  } catch {
    return "This isn't valid JSON.";
  }
};

/* How they take part: "" acts in the world only; else the way they join. The
   mock keeps a joining actor as a caller-side one of that kind. */
const WORLD_ONLY = "";
const CHANNELS = {
  nearby: { backend: "audio_mix", label: "Heard nearby" },
  "takes-phone": { backend: "audio_handoff", label: "Takes the phone" },
  "phone-menu": { backend: "ivr", label: "Phone menu" },
  "second-person": { backend: "chat_message", label: "Writes in the chat" },
};
/* One line each, from the backend's channel descriptions. */
const CHANNEL_NOTES = {
  [WORLD_ONLY]:
    "Never speaks; takes part only through the world's actions, like approving.",
  nearby:
    "A voice near the caller that speaks up on the call; the agent may hear it.",
  "takes-phone":
    "Takes the phone from the caller for a few turns, then hands it back.",
  "phone-menu":
    "A phone menu on the caller's line that answers the call the agent places.",
  "second-person": "Someone else in the chat who writes messages of their own.",
};

/* The trigger kinds each way of joining runs (SPEAKING_TRIGGERS, WORLD_TRIGGERS). */
const WORLD_TRIGGERS = [
  "always",
  "on_tool",
  "contacted",
  "after_seconds",
  "conditional",
  "probability",
];
const SPEAKING_TRIGGERS = [
  "always",
  "on_tool",
  "on_keyword",
  "mid_journey",
  "conditional",
  "probability",
];
const triggersFor = (channel) =>
  channel === "phone-menu"
    ? ["always"]
    : channel
      ? SPEAKING_TRIGGERS
      : WORLD_TRIGGERS;
/* "Present from the start", as the way of joining says it (when_label). */
const startLabel = (channel) =>
  channel === "phone-menu"
    ? "as the one who answers the call"
    : channel === "takes-phone"
      ? "after the agent's second turn"
      : channel
        ? "after the agent's first turn"
        : "from the start";
const TRIGGER_LABELS = {
  on_tool: "when the agent calls an action",
  on_keyword: "when the agent says a word",
  mid_journey: "from an agent turn",
  contacted: "when the agent contacts them",
  after_seconds: "at a set time",
  conditional: "once a record exists",
  probability: "by chance",
};
const triggerLabel = (kind, channel) =>
  kind === "always" ? startLabel(channel) : TRIGGER_LABELS[kind];
const ORDINALS = ["first", "second", "third", "fourth", "fifth"];

/* How they are played (PLAY_LABELS); the record's default is "mocked". */
const PLAY = [
  { id: "mocked", label: "take only the actions each scenario gives them" },
  { id: "live", label: "decide their own actions when reached" },
  { id: "both", label: "do both" },
];
/* If they don't answer in time (FALLBACK_WORDS, plus an action or another actor). */
const fallbackOf = (noAnswer) =>
  noAnswer.startsWith("actor:")
    ? "escalate"
    : noAnswer === "silent"
      ? "silent"
      : "reject";
/* Loudness, only for someone heard nearby: automatic, or a share of the user's voice in steps of 5%. */
const LOUDNESS_SHARES = Array.from({ length: 20 }, (_, i) =>
  ((i + 1) * 0.05).toFixed(2),
);

/* When they come in, as the actor rows say it (when_label). */
const whenLabelOf = (when, channel) => {
  const n = Number(when.on_call) || 1;
  switch (when.kind) {
    case "always":
      return startLabel(channel).replace(/^./, (c) => c.toUpperCase());
    case "on_tool":
      return `When the agent calls ${when.tool}${n > 1 ? ` (call ${n})` : ""}`;
    case "on_keyword":
      return `When the agent says ${wordsOf(when.words).join(", ")}`;
    case "mid_journey":
      return `From the agent's turn ${when.turn}`;
    case "contacted":
      return "When the agent contacts them";
    case "after_seconds":
      return `After ${when.seconds} s`;
    case "conditional":
      return `Once a ${when.collection} record exists`;
    case "probability":
      return `In ${when.p}% of calls`;
    default:
      return "";
  }
};

const channelOf = (actor, joins) => {
  if (sideOf(actor) !== "caller") return WORLD_ONLY;
  return joins.find((k) => k.id === actor?.kind)?.id || joins[0]?.id || "";
};

/*
  An actor's trigger as the editor holds it. A trigger the mock seeded in its
  own words ("The agent escalates or asks for an exception") is one the editor
  can't make again: it is kept as written, as dev keeps one (KEPT).
*/
const whenOf = (actor, channel) => {
  const empty = {
    kind: "always",
    tool: "",
    on_call: "",
    words: "",
    turn: "",
    seconds: "",
    p: "",
    collection: "",
    where: "",
  };
  if (actor?.when?.kind) {
    const w = actor.when;
    return {
      ...empty,
      ...w,
      words: (w.words || []).join(", "),
      p: w.p != null ? String(Math.round(w.p * 100)) : "",
      where: w.where ? JSON.stringify(w.where) : "",
      on_call: w.on_call != null ? String(w.on_call) : "",
      turn: w.turn != null ? String(w.turn) : "",
      seconds: w.seconds != null ? String(w.seconds) : "",
    };
  }
  if (!actor?.id) return empty;
  if (channel) {
    if (actor.arrival === "chance")
      return {
        ...empty,
        kind: "probability",
        p: String(actor.chancePct ?? 30),
      };
    return empty;
  }
  const trigger = actor.trigger || "";
  if (actor.entry === "present" || !actor.entry) return empty;
  if (actor.entry === "contacted" && !trigger)
    return { ...empty, kind: "contacted" };
  const takes = trigger.match(/^When the agent (?:takes|calls) (\S+)$/);
  if (takes) return { ...empty, kind: "on_tool", tool: takes[1] };
  return { ...empty, kind: "kept", text: trigger || actor.entry };
};

/*
  The form as the actor has it now. Name is who they speak as and Role their
  main label; in the mock's records the role is `name` and the person
  `speaksAs`, so people group under a role.
*/
const formOf = (actor, { joins }) => {
  const channel = channelOf(actor, joins);
  const adding = !actor?.id && actor?.addingTo;
  return {
    channel,
    actorKind: kindValueOf(actor),
    id: actor?.id || "",
    person: adding ? "" : actor?.speaksAs || actor?.name || "",
    role: adding
      ? actor?.name || actor.addingTo
      : actor?.speaksAs
        ? actor?.name || ""
        : "",
    style: actor?.style ?? (actor?.traits || []).join(", "),
    when: whenOf(actor, channel),
    actions: [
      ...new Set([
        ...(actor?.actions || []),
        ...(actor?.tools || []),
        ...approvalActionsOf(actor),
      ]),
    ],
    play: ["mocked", "live", "both"].includes(actor?.play)
      ? actor.play
      : "mocked",
    timing: actor?.timing?.kind === "delayed" ? "delayed" : "immediate",
    timingSeconds:
      actor?.timing?.kind === "delayed"
        ? String(actor.timing.seconds ?? "")
        : "",
    timeoutSec:
      actor?.timeoutSec ??
      (actor?.timeoutMin != null && actor?.timeoutMin !== ""
        ? String(actor.timeoutMin * 60)
        : ""),
    noAnswer:
      actor?.noAnswer ||
      (actor?.fallback === "escalate" && actor?.activatedBy
        ? `actor:${actor.activatedBy}`
        : actor?.fallback === "reject"
          ? "decline"
          : "silent"),
    takenWith: actor?.takenWith || "",
    cap: String((channel ? actor?.maxLines : actor?.maxTurns) ?? ""),
    doneWhen: actor?.doneWhen || "",
    handsOverWhen: actor?.handsOverWhen || "",
    knowledge: (actor?.knowledge || []).join("\n"),
    sources: actor?.sources || [],
    files: actor?.files || [],
    voiceGender: actor?.voice?.gender || "",
    voiceAge: actor?.voice?.age || "",
    voiceAccent: actor?.voice?.accent || "",
    loudnessRatio:
      actor?.loudnessRatio != null
        ? Number(actor.loudnessRatio).toFixed(2)
        : "",
    goal: actor?.goal || "",
    agreesTo: actor?.agreesTo || "",
    keepsPrivate: actor?.keepsPrivate || "",
    activatedBy: actor?.activatedBy || "",
  };
};

/* The actions an actor in the cast holds. */
const heldBy = (a) => [
  ...new Set([
    ...(a?.actions || []),
    ...(a?.tools || []),
    ...approvalActionsOf(a),
  ]),
];

/*
  The backend's permission check (permission_conflicts): an action this edit
  gives the actor that exactly one other actor holds today is that one's
  alone, so sharing it needs a yes before saving.
*/
const shareConflictsOf = (form, startActions, others) =>
  form.actions
    .filter((a) => !startActions.includes(a))
    .map((a) => ({
      action: a,
      holders: others.filter((o) => heldBy(o).includes(a)),
    }))
    .filter((c) => c.holders.length === 1)
    .map((c) => ({
      action: c.action,
      holder: c.holders[0].speaksAs || c.holders[0].name || c.holders[0].id,
    }));

/* Each trigger's missing piece, in the backend's words (_trigger_problems). */
const triggerProblemOf = (when, collections) => {
  const n = numberOf;
  switch (when.kind) {
    case "on_tool":
      if (!when.tool.trim())
        return "Pick the action whose call brings them in.";
      if (
        when.on_call !== "" &&
        !(Number.isInteger(n(when.on_call)) && n(when.on_call) >= 1)
      )
        return "Give which call brings them in, a whole number from 1.";
      return "";
    case "on_keyword":
      return wordsOf(when.words).length
        ? ""
        : "Give the words that bring them in.";
    case "mid_journey":
      return Number.isInteger(n(when.turn)) && n(when.turn) >= 1
        ? ""
        : "Give the agent's turn they come in at, a whole number from 1.";
    case "after_seconds":
      return n(when.seconds) != null && n(when.seconds) >= 0
        ? ""
        : "Give how many seconds in they come in.";
    case "probability":
      return n(when.p) != null && n(when.p) > 0 && n(when.p) <= 100
        ? ""
        : "Give a chance above 0% and at most 100%.";
    case "conditional":
      if (!when.collection)
        return collections.length
          ? "Pick the records to watch."
          : "This world has no records to watch.";
      return jsonProblem(when.where);
    default:
      return "";
  }
};

/**
 * Add or edit one actor in the environment's draft, with the fields and
 * choices of dev's actor backend, written as sentences: who they are, their
 * part in a run (comes in, while in the world, if they go quiet, leaves),
 * what they know, and more about them. Only a name is needed; every other
 * setting shows its default in the sentence and changes in place.
 */
export default function ActorEditor({
  actor,
  onClose,
  onSave,
  env,
  envState,
  cast,
  takenIds,
}) {
  return (
    <SideDrawer open={!!actor} onClose={onClose} width={520}>
      {/* Keyed so reopening starts from what the environment has now. */}
      {actor && (
        <ActorForm
          key={`${actor.id || `new-${actor.side || "world"}`}-${actor.editedAt || ""}`}
          actor={actor}
          existing={!!actor.id}
          onClose={onClose}
          onSave={onSave}
          env={env}
          envState={envState}
          cast={cast}
          takenIds={takenIds}
        />
      )}
    </SideDrawer>
  );
}
ActorEditor.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  cast: PropTypes.array,
  takenIds: PropTypes.array,
  actor: PropTypes.object,
  onClose: PropTypes.func,
  onSave: PropTypes.func,
};

function ActorForm({
  actor,
  existing,
  onClose,
  onSave,
  env,
  envState,
  cast = [],
  takenIds = [],
}) {
  const voiceEnv = effectiveModality(env, envState) === "voice";
  const joins = callerKindsFor(voiceEnv ? "voice" : "chat");
  const [start] = useState(() => formOf(actor, { joins }));
  const [form, setForm] = useState(() =>
    !existing && !start.id
      ? { ...start, id: freeIdFrom(start.person || start.role, takenIds) }
      : start,
  );
  const [more, setMore] = useState(
    Boolean(start.goal || start.agreesTo || start.keepsPrivate),
  );
  /* Until they edit the id by hand, it follows the name. */
  const [idTouched, setIdTouched] = useState(false);
  const [idOpen, setIdOpen] = useState(false);
  const [nameTouched, setNameTouched] = useState(false);
  const [saveTried, setSaveTried] = useState(false);
  const [factDraft, setFactDraft] = useState(null);
  const [shareOk, setShareOk] = useState("");
  const { channel } = form;
  const speaks = channel !== WORLD_ONLY;
  const put = (patch) => setForm((f) => ({ ...f, ...patch }));
  const putWhen = (patch) =>
    setForm((f) => ({ ...f, when: { ...f.when, ...patch } }));
  const toggle = (k, v) =>
    setForm((f) => ({
      ...f,
      [k]: f[k].includes(v) ? f[k].filter((x) => x !== v) : [...f[k], v],
    }));

  const worldActions = useMemo(
    () => worldActionsOf(env, envState),
    [env, envState],
  );
  const known = new Set(worldActions.map((a) => a.name));
  const sources = (envState?.sources || []).filter(
    (s) => s.inEnv && !s.archived,
  );
  const collections = (env?.seed?.tables || []).map((t) => t.name);
  const others = cast.filter((a) => a.id !== actor?.id);
  const channels = [
    { id: WORLD_ONLY, label: "Acts in the world only" },
    ...joins.map((k) => ({
      id: k.id,
      label: CHANNELS[k.id]?.label || k.label,
    })),
  ];

  /* The roles already in this environment, so a person joins one by picking it. */
  const roles = useMemo(() => {
    const seen = new Map();
    cast
      .filter((a) => a.id !== actor?.id && a.name)
      .forEach((a) => {
        const key = a.name.trim().toLowerCase();
        if (!seen.has(key)) seen.set(key, a.name.trim());
      });
    return [...seen.values()].slice(0, 6);
  }, [cast, actor?.id]);

  const onName = (person) => {
    setNameTouched(true);
    setForm((f) => ({
      ...f,
      person,
      ...(!existing &&
        !idTouched && { id: freeIdFrom(person || f.role, takenIds) }),
    }));
  };

  const pickChannel = (id) => {
    setForm((f) => ({
      ...f,
      channel: id,
      when:
        f.when.kind === "kept" || triggersFor(id).includes(f.when.kind)
          ? f.when
          : { ...f.when, kind: "always" },
      loudnessRatio: id === "nearby" ? f.loudnessRatio : "",
    }));
  };

  const problems = problemsOf(
    { name: form.person, id: form.id, role: form.role },
    { takenIds, checkId: !existing },
  );
  /* An id made from an empty name isn't a second problem: naming them fixes both. */
  if (!form.person.trim() && !idTouched) delete problems.id;
  const triggerProblem = triggerProblemOf(form.when, collections);
  const timingProblem =
    form.timing === "delayed" &&
    !(numberOf(form.timingSeconds) != null && numberOf(form.timingSeconds) >= 0)
      ? "Give the delay in seconds."
      : "";
  const timeoutProblem =
    numberOf(form.timeoutSec) != null && !(numberOf(form.timeoutSec) >= 0)
      ? "Give the wait in seconds, 0 or more."
      : "";
  const takenWithProblem = form.noAnswer.startsWith("action:")
    ? jsonProblem(form.takenWith)
    : "";
  const capProblem =
    numberOf(form.cap) != null &&
    !(Number.isInteger(numberOf(form.cap)) && numberOf(form.cap) >= 1)
      ? "Give a whole number from 1, or leave it empty for the default."
      : "";
  const shares = shareConflictsOf(form, start.actions, others);
  const shareKey = shares.map((s) => s.action).join(",");
  const shareBlocked = shares.length > 0 && shareOk !== shareKey;

  const showName = nameTouched || saveTried;
  const showId = idTouched || nameTouched || saveTried;
  const capUnit = speaks ? "lines" : "turns";

  /* What gets saved: the backend-shaped fields, plus the mock's own keys its rows and runs read. */
  const w = form.when;
  const kept = w.kind === "kept";
  const when = kept
    ? actor?.when
    : {
        kind: w.kind,
        ...(w.kind === "on_tool" && {
          tool: w.tool,
          ...(numberOf(w.on_call) > 1 && { on_call: numberOf(w.on_call) }),
        }),
        ...(w.kind === "on_keyword" && { words: wordsOf(w.words) }),
        ...(w.kind === "mid_journey" && { turn: numberOf(w.turn) }),
        ...(w.kind === "after_seconds" && { seconds: numberOf(w.seconds) }),
        ...(w.kind === "probability" && { p: numberOf(w.p) / 100 }),
        ...(w.kind === "conditional" && {
          collection: w.collection,
          ...(w.where.trim() && !jsonProblem(w.where)
            ? { where: JSON.parse(w.where) }
            : {}),
        }),
      };
  const whenLabel = kept ? actor?.whenLabel || "" : whenLabelOf(w, channel);
  const fields = {
    id: form.id,
    side: speaks ? "caller" : "world",
    kind: speaks ? channel : form.actorKind,
    ...(speaks && { actorKind: form.actorKind }),
    channel: CHANNELS[channel]?.backend || null,
    name: form.role.trim() || form.person.trim(),
    speaksAs: form.role.trim() ? form.person.trim() : "",
    role: actor?.role || "",
    blurb: actor?.blurb || "",
    pressure: actor?.pressure || "competing",
    when,
    whenLabel,
    /* The mock's own: a world actor's entry and trigger sentence, a caller-side one's arrival. */
    entry: kept
      ? actor?.entry
      : speaks
        ? channel === "phone-menu"
          ? "present"
          : "joins"
        : {
            always: "present",
            contacted: "contacted",
            after_seconds: "scheduled",
          }[w.kind] || "joins",
    trigger: kept ? actor?.trigger || "" : speaks ? "" : whenLabel,
    ...(speaks && {
      arrival:
        w.kind === "probability"
          ? "chance"
          : channel === "phone-menu"
            ? "answers"
            : "first-turn",
      chancePct: w.kind === "probability" ? numberOf(w.p) : undefined,
    }),
    traits: actor?.traits || [],
    style: form.style.trim(),
    modalities: actor?.modalities || (env?.surface ? [env.surface] : []),
    activatedBy: form.activatedBy || null,
    play: form.play,
    timing: {
      kind: form.timing,
      seconds: form.timing === "delayed" ? numberOf(form.timingSeconds) : 0,
    },
    timeoutSec: form.timeoutSec,
    timeoutMin:
      numberOf(form.timeoutSec) > 0
        ? Math.max(1, Math.round(numberOf(form.timeoutSec) / 60))
        : null,
    noAnswer: form.noAnswer,
    fallback: fallbackOf(form.noAnswer),
    takenWith: form.noAnswer.startsWith("action:") ? form.takenWith.trim() : "",
    behaviour: actor?.behaviour || "cooperative",
    maxLines: speaks ? numberOf(form.cap) : null,
    maxTurns: speaks ? null : numberOf(form.cap),
    knowledge: lines(form.knowledge),
    sources: form.sources,
    files: form.files,
    canApprove: undefined,
    approvalScope: undefined,
    actions: form.actions,
    goal: form.goal.trim(),
    agreesTo: form.agreesTo.trim(),
    keepsPrivate: form.keepsPrivate.trim(),
    handsOverWhen: form.handsOverWhen.trim(),
    doneWhen: form.doneWhen.trim(),
    ...(speaks &&
      voiceEnv && {
        voice: {
          gender: form.voiceGender,
          age: form.voiceAge,
          accent: form.voiceAccent,
        },
        loudness: "",
        loudnessRatio:
          channel === "nearby" && form.loudnessRatio
            ? Number(form.loudnessRatio)
            : null,
      }),
  };
  if (existing) delete fields.id;

  const dirty = JSON.stringify(form) !== JSON.stringify(start);
  const blocking =
    Object.keys(problems).length +
    [
      triggerProblem,
      timingProblem,
      timeoutProblem,
      takenWithProblem,
      capProblem,
    ].filter(Boolean).length +
    (shareBlocked ? 1 : 0);
  const inPlace = editsLandInPlace(envState);
  const first = form.person.trim().split(/\s+/)[0];

  const footnote =
    saveTried && blocking
      ? `Fix ${blocking} ${blocking === 1 ? "thing" : "things"} before saving`
      : existing
        ? dirty && !inPlace
          ? "Stays in the draft until you save the version"
          : ""
        : "Only a name is needed";

  const save = () => {
    setSaveTried(true);
    if (blocking) return;
    if (existing && !dirty) {
      onClose();
      return;
    }
    onSave(actor, fields);
  };

  /* If they don't answer: nothing happens, they decline, an action of theirs is taken, or someone else answers. */
  const noAnswerOptions = [
    { id: "silent", label: "nothing happens" },
    { id: "decline", label: "they decline" },
    ...form.actions
      .filter((a) => known.has(a))
      .map((a) => ({
        id: `action:${a}`,
        label: `${a} is taken for them`,
      })),
    ...others.map((o) => ({
      id: `actor:${o.id}`,
      label: `${o.speaksAs || o.name} answers instead`,
    })),
  ];
  const withCurrent = (options, value, label) =>
    options.some((o) => o.id === value)
      ? options
      : [...options, { id: value, label }];
  const Problem = ({ text }) =>
    saveTried && text ? (
      <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
        {text}
      </Typography>
    ) : null;
  Problem.propTypes = { text: PropTypes.string };

  const knows =
    lines(form.knowledge).length + form.files.length + form.sources.length;
  const triggerKinds = triggersFor(channel);

  return (
    <Stack sx={{ height: "100%" }}>
      {/* ── who: name, id, how they take part ─────────────────────────── */}
      <Stack
        spacing={1.75}
        sx={{
          px: 2.5,
          pt: 2,
          pb: 1.75,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <Box
            aria-hidden
            sx={{
              width: 36,
              height: 36,
              flexShrink: 0,
              borderRadius: "50%",
              bgcolor: "background.neutral",
              color: "text.secondary",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              typography: "s2",
              fontWeight: 600,
            }}
          >
            {form.person.trim() ? (
              form.person
                .trim()
                .split(/\s+/)
                .map((x) => x[0])
                .join("")
                .slice(0, 2)
                .toUpperCase()
            ) : (
              <Iconify icon="solar:user-linear" width={18} />
            )}
          </Box>
          <Box flex={1} minWidth={0}>
            <InputBase
              fullWidth
              autoFocus={!existing}
              value={form.person}
              onChange={(e) => onName(e.target.value)}
              placeholder={
                actor.addingTo
                  ? `Name the new ${actor.addingTo}, such as Maya Patel`
                  : "Name them, such as Priya Sharma"
              }
              inputProps={{ "aria-label": "Name", maxLength: 120 }}
              sx={{
                typography: "m2",
                fontWeight: 600,
                borderBottom: "1px solid",
                borderColor:
                  showName && problems.name
                    ? "status.danger.fg"
                    : "transparent",
                "& input": { p: 0, height: 24 },
              }}
            />
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{ typography: "s3", color: "text.tertiary", minHeight: 18 }}
            >
              {showName && problems.name ? (
                <Box component="span" sx={{ color: "status.danger.fg" }}>
                  {problems.name}
                </Box>
              ) : (
                <>
                  <Box component="span">
                    {existing
                      ? "Editing"
                      : actor.addingTo
                        ? `New ${actor.addingTo}`
                        : "New actor"}
                    {" · id"}
                  </Box>
                  {idOpen && !existing ? (
                    <InputBase
                      autoFocus
                      value={form.id}
                      onChange={(e) => {
                        setIdTouched(true);
                        put({ id: e.target.value });
                      }}
                      onBlur={() => setIdOpen(false)}
                      onKeyDown={(e) => e.key === "Enter" && setIdOpen(false)}
                      inputProps={{ "aria-label": "Id" }}
                      sx={{
                        typography: "s3",
                        fontFamily: MONO,
                        minWidth: 160,
                        "& input": { p: 0 },
                      }}
                    />
                  ) : (
                    <Tooltip
                      arrow
                      title={
                        existing
                          ? "Fixed once saved, so scenarios and past runs keep pointing at this actor"
                          : "Made from the name; click to change it. Lowercase letters, digits, underscores."
                      }
                    >
                      <span>
                        <ButtonBase
                          disabled={existing}
                          onClick={() => setIdOpen(true)}
                          sx={{
                            typography: "s3",
                            fontFamily: MONO,
                            color:
                              showId && problems.id && !existing
                                ? "status.danger.fg"
                                : "text.secondary",
                            textDecoration: existing
                              ? "none"
                              : "underline dotted",
                            textUnderlineOffset: 3,
                          }}
                        >
                          {form.id || actor.id || "id"}
                        </ButtonBase>
                      </span>
                    </Tooltip>
                  )}
                  {showId && problems.id && !existing && (
                    <Box component="span" sx={{ color: "status.danger.fg" }}>
                      {`· ${problems.id}`}
                    </Box>
                  )}
                </>
              )}
            </Stack>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify
              icon="solar:close-circle-linear"
              width={20}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Stack>

        <Box>
          <Typography
            id="actor-take-part"
            sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
          >
            How they take part
          </Typography>
          <Stack
            role="radiogroup"
            aria-labelledby="actor-take-part"
            direction="row"
            sx={{
              p: 0.25,
              gap: 0.25,
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            {channels.map((c) => {
              const on = c.id === channel;
              return (
                <ButtonBase
                  key={c.id || "world"}
                  role="radio"
                  aria-checked={on}
                  onClick={() => pickChannel(c.id)}
                  sx={{
                    flex: 1,
                    height: 28,
                    px: 0.75,
                    borderRadius: 0.75,
                    typography: "s2",
                    whiteSpace: "nowrap",
                    minWidth: 0,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    display: "block",
                    lineHeight: "28px",
                    fontWeight: on ? 500 : 400,
                    color: on ? "text.primary" : "text.secondary",
                    bgcolor: on ? "background.paper" : "transparent",
                    boxShadow: (t) =>
                      on ? `0 0 0 1px ${t.palette.divider}` : "none",
                  }}
                >
                  {c.label}
                </ButtonBase>
              );
            })}
          </Stack>
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
          >
            {CHANNEL_NOTES[channel]}
          </Typography>
        </Box>
      </Stack>

      <Stack
        spacing={2.75}
        sx={{ px: 2.5, pt: 2.25, pb: 3, flex: 1, overflowY: "auto" }}
      >
        {/* ── who they are ─────────────────────────────────────────────── */}
        <Box>
          <SectionLabel>Who they are</SectionLabel>
          <Sentence>
            <Words>{first ? `${first} is ` : "They are "}</Words>
            <ChoiceToken
              title="Kind (optional)"
              value={form.actorKind}
              emptyLabel="kind"
              options={KIND_OPTIONS.map((k) => ({
                id: k.id,
                label: k.label.toLowerCase(),
              }))}
              onPick={(v) => put({ actorKind: v })}
            />
            <Words>, </Words>
            <TextToken
              title="Role, their main label"
              value={form.role}
              onChange={(v) => put({ role: v })}
              emptyLabel="role"
              placeholder="Sales manager"
              danger={Boolean(problems.role)}
              helper={
                problems.role ||
                "People with the same role are grouped together"
              }
              suggestions={roles}
            />
            <Words>, </Words>
            <TextToken
              title="How they behave"
              value={form.style}
              onChange={(v) => put({ style: v })}
              emptyLabel="how they behave"
              placeholder="Brisk and decides quickly"
              suggestions={[
                "brisk, decides quickly",
                "patient",
                "hard to convince",
              ]}
            />
            <Words>.</Words>
          </Sentence>
          {speaks && voiceEnv && (
            <Sentence>
              <Words>They sound like </Words>
              <ChoiceToken
                title="Gender"
                value={form.voiceGender}
                options={[
                  { id: "", label: "any gender" },
                  ...VOICE_GENDERS.map((g) => ({
                    id: g,
                    label: g.toLowerCase(),
                  })),
                ]}
                onPick={(v) => put({ voiceGender: v })}
              />
              <Words> </Words>
              <ChoiceToken
                title="Age"
                value={form.voiceAge}
                options={[
                  { id: "", label: "any age" },
                  ...VOICE_AGES.map((g) => ({
                    id: g,
                    label: g.toLowerCase(),
                  })),
                ]}
                onPick={(v) => put({ voiceAge: v })}
              />
              <Words>, with </Words>
              <ChoiceToken
                title="Accent"
                value={form.voiceAccent}
                options={[
                  { id: "", label: "any accent" },
                  ...VOICE_ACCENTS.map((g) => ({
                    id: g,
                    label: `a ${g} accent`,
                  })),
                ]}
                onPick={(v) => put({ voiceAccent: v })}
                note="Left as any, a voice is chosen for them"
              />
              {channel === "nearby" && (
                <>
                  <Words>, at </Words>
                  <ChoiceToken
                    title="How loud, next to the user (optional)"
                    value={form.loudnessRatio}
                    options={[
                      { id: "", label: "automatic loudness" },
                      ...LOUDNESS_SHARES.map((r) => ({
                        id: r,
                        label: `${Math.round(r * 100)}% of the user's loudness`,
                      })),
                    ]}
                    onPick={(v) => put({ loudnessRatio: v })}
                    note="Automatic: each call picks between a third and two thirds of the user's voice"
                    width={300}
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
          )}
        </Box>

        {/* ── their part in a run ───────────────────────────────────────── */}
        <Box>
          <SectionLabel>Their part in a run</SectionLabel>
          <Step n={1} label="Comes in">
            <Sentence>
              <Words>They come in </Words>
              <ChoiceToken
                title="When they come in"
                value={w.kind}
                options={[
                  ...(kept
                    ? [
                        {
                          id: "kept",
                          label: w.text,
                          note: "Kept as written; pick another to change it",
                        },
                      ]
                    : []),
                  ...triggerKinds.map((k) => ({
                    id: k,
                    label: triggerLabel(k, channel),
                    disabled:
                      (k === "on_tool" && worldActions.length === 0) ||
                      (k === "conditional" && collections.length === 0),
                    note:
                      k === "on_tool" && worldActions.length === 0
                        ? "Needs a world action, and this environment has none"
                        : k === "conditional" && collections.length === 0
                          ? "Needs world records, and this environment has none"
                          : undefined,
                  })),
                ]}
                onPick={(v) => putWhen({ kind: v })}
                note={
                  channel === "phone-menu"
                    ? "A phone menu answers the call itself, so it is present from the start"
                    : "A scenario can give them its own"
                }
                width={300}
              />
              {w.kind === "on_tool" && (
                <>
                  <Words>: </Words>
                  <ChoiceToken
                    title="The action"
                    value={w.tool}
                    emptyLabel="pick an action"
                    danger={saveTried && !w.tool}
                    mono
                    options={worldActions.map((a) => ({
                      id: a.name,
                      label: a.name,
                      note: a.desc,
                      mono: true,
                    }))}
                    onPick={(v) => putWhen({ tool: v })}
                    width={320}
                  />
                  <Words>, on its </Words>
                  <ChoiceToken
                    title="Which call of it brings them in"
                    value={w.on_call || "1"}
                    options={withCurrent(
                      ORDINALS.map((o, i) => ({ id: String(i + 1), label: o })),
                      w.on_call || "1",
                      `call ${w.on_call}`,
                    )}
                    onPick={(v) => putWhen({ on_call: v === "1" ? "" : v })}
                  />
                  <Words> call</Words>
                </>
              )}
              {w.kind === "on_keyword" && (
                <>
                  <Words>: </Words>
                  <TextToken
                    title="Words"
                    value={w.words}
                    onChange={(v) => putWhen({ words: v })}
                    emptyLabel="certain words"
                    placeholder="refund, manager"
                    danger={saveTried && Boolean(triggerProblem)}
                    helper="Separated by commas"
                  />
                </>
              )}
              {w.kind === "mid_journey" && (
                <>
                  <Words> </Words>
                  <TextToken
                    title="The agent's turn"
                    type="number"
                    value={w.turn}
                    onChange={(v) => putWhen({ turn: v })}
                    emptyLabel="pick a turn"
                    danger={saveTried && Boolean(triggerProblem)}
                    helper="A whole number from 1"
                  />
                </>
              )}
              {w.kind === "after_seconds" && (
                <>
                  <Words>, </Words>
                  <TextToken
                    title="Seconds into the run"
                    type="number"
                    value={w.seconds}
                    suffix=" s"
                    onChange={(v) => putWhen({ seconds: v })}
                    emptyLabel="how many seconds"
                    danger={saveTried && Boolean(triggerProblem)}
                  />
                  <Words> in</Words>
                </>
              )}
              {w.kind === "probability" && (
                <>
                  <Words>, on </Words>
                  <TextToken
                    title="Chance on each call (%)"
                    type="number"
                    value={w.p}
                    suffix="%"
                    onChange={(v) => putWhen({ p: v })}
                    emptyLabel="a share"
                    danger={saveTried && Boolean(triggerProblem)}
                    helper="Drawn once per call, above 0 and up to 100"
                  />
                  <Words> of calls</Words>
                </>
              )}
              {w.kind === "conditional" && (
                <>
                  <Words> in </Words>
                  <ChoiceToken
                    title="Records to watch"
                    value={w.collection}
                    emptyLabel="pick records"
                    danger={saveTried && !w.collection}
                    mono
                    options={collections.map((c) => ({
                      id: c,
                      label: c,
                      mono: true,
                    }))}
                    onPick={(v) => putWhen({ collection: v })}
                  />
                  <Words>, matching </Words>
                  <TextToken
                    title="Which records (JSON, optional)"
                    value={w.where}
                    onChange={(v) => putWhen({ where: v })}
                    emptyLabel="any record"
                    placeholder='{"status": "refund_requested"}'
                    mono
                    danger={saveTried && Boolean(jsonProblem(w.where))}
                    helper="Leave it empty for any record"
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
            <Problem text={triggerProblem} />
          </Step>

          <Step
            n={2}
            label={speaks ? "While in the conversation" : "While in the world"}
          >
            <Sentence>
              <Words>They may take </Words>
              {form.actions.map((a, i) => (
                <Box component="span" key={a}>
                  {i > 0 && <Words> and </Words>}
                  <ChoiceToken
                    title={known.has(a) ? "World action" : NOT_A_WORLD_ACTION}
                    value={a}
                    mono
                    danger={!known.has(a)}
                    options={[
                      {
                        id: a,
                        label: a,
                        mono: true,
                        note: known.has(a)
                          ? worldActions.find((x) => x.name === a)?.desc
                          : `${NOT_A_WORLD_ACTION}, so a run cannot use it`,
                      },
                      { id: "__remove", label: "Remove" },
                    ]}
                    onPick={(v) => v === "__remove" && toggle("actions", a)}
                  />
                </Box>
              ))}
              {form.actions.length > 0 && <Words> </Words>}
              {worldActions.some((x) => !form.actions.includes(x.name)) ? (
                <ChoiceToken
                  title="Pick from this environment's actions"
                  value=""
                  emptyLabel={form.actions.length ? "another" : "an action"}
                  options={worldActions
                    .filter((x) => !form.actions.includes(x.name))
                    .map((x) => ({
                      id: x.name,
                      label: x.name,
                      note: x.desc,
                      mono: true,
                    }))}
                  onPick={(v) => toggle("actions", v)}
                  note="The world refuses anything else they try and records the attempt"
                  width={320}
                />
              ) : (
                form.actions.length === 0 && <Words>no world actions</Words>
              )}
              <Words>, </Words>
              <ChoiceToken
                title="How they act in the world"
                value={form.play}
                options={PLAY}
                onPick={(v) => put({ play: v })}
                note="Deciding for themselves, they read what they see and choose within what they may do; the world still refuses anything they may not"
                width={320}
              />
              <Words> and answer </Words>
              <ChoiceToken
                title="How quickly they answer"
                value={form.timing}
                options={[
                  { id: "immediate", label: "straight away" },
                  { id: "delayed", label: "after a delay" },
                ]}
                onPick={(v) => put({ timing: v })}
              />
              {form.timing === "delayed" && (
                <>
                  <Words> of </Words>
                  <TextToken
                    title="Delay (seconds)"
                    type="number"
                    value={form.timingSeconds}
                    suffix=" s"
                    onChange={(v) => put({ timingSeconds: v })}
                    emptyLabel="how long"
                    danger={saveTried && Boolean(timingProblem)}
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
            <Problem text={timingProblem} />
            {worldActions.length === 0 && form.actions.length === 0 && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                This environment has no world actions yet. Add tools on the
                Tools tab.
              </Typography>
            )}
            {worldActions.length > 0 &&
              !form.actions.some(isApprovalAction) &&
              mayApprove({ kind: form.actorKind }) && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  To have them approve, give them an approval action, such as
                  approvals.change.
                </Typography>
              )}
            {shares.length > 0 && (
              <Stack
                spacing={0.5}
                sx={{
                  mt: 1,
                  p: 1.25,
                  borderRadius: 0.75,
                  border: "1px solid",
                  borderColor:
                    saveTried && shareBlocked
                      ? "status.danger.border"
                      : "divider",
                }}
              >
                {shares.map((c) => (
                  <Typography key={c.action} sx={{ typography: "s2" }}>
                    {`${c.action} is held only by ${c.holder} today; giving it to ${
                      form.person.trim() || "this actor"
                    } lets both take it.`}
                  </Typography>
                ))}
                <FormControlLabel
                  control={
                    <Checkbox
                      size="small"
                      checked={shareOk === shareKey}
                      onChange={(e) =>
                        setShareOk(e.target.checked ? shareKey : "")
                      }
                    />
                  }
                  label={
                    <Typography sx={{ typography: "s2" }}>
                      Let both take it
                    </Typography>
                  }
                />
              </Stack>
            )}
          </Step>

          <Step n={3} label="If they go quiet">
            <Sentence>
              <Words>The world waits </Words>
              <TextToken
                title="How long the world waits for them (seconds)"
                type="number"
                value={numberOf(form.timeoutSec) ? form.timeoutSec : ""}
                suffix=" s"
                onChange={(v) => put({ timeoutSec: v })}
                emptyLabel="as long as the call lasts"
                danger={saveTried && Boolean(timeoutProblem)}
                helper="0 or empty waits as long as the call lasts"
              />
              <Words>, then </Words>
              <ChoiceToken
                title="If they do not answer"
                value={form.noAnswer}
                options={withCurrent(
                  noAnswerOptions,
                  form.noAnswer,
                  form.noAnswer.replace(/^\w+:/, ""),
                )}
                onPick={(v) => put({ noAnswer: v })}
                width={320}
              />
              {form.noAnswer.startsWith("action:") && (
                <>
                  <Words>, taken with </Words>
                  <TextToken
                    title="Taken with (JSON)"
                    value={form.takenWith}
                    onChange={(v) => put({ takenWith: v })}
                    emptyLabel="its own values"
                    placeholder='{"status": "declined"}'
                    mono
                    danger={saveTried && Boolean(takenWithProblem)}
                    helper="The action's own arguments. Leave it empty to take it as is."
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
            <Problem text={timeoutProblem || takenWithProblem} />
          </Step>

          <Step n={4} label="Leaves" last>
            <Sentence>
              <Words>They give up after </Words>
              <TextToken
                title={`Most ${capUnit} in a trial (optional)`}
                type="number"
                value={form.cap}
                suffix={` ${capUnit}`}
                onChange={(v) => put({ cap: v })}
                emptyLabel={`the default number of ${capUnit}`}
                danger={saveTried && Boolean(capProblem)}
                helper="Leave it empty to use the environment's default"
              />
              <Words> or when </Words>
              <TextToken
                title="They give up when (one per line)"
                value={form.doneWhen}
                onChange={(v) => put({ doneWhen: v })}
                emptyLabel="add a condition"
                placeholder="The refund is refused twice"
                multiline
              />
              <Words>.</Words>
            </Sentence>
            <Problem text={capProblem} />
            <Sentence>
              <Words>They hand over when </Words>
              <TextToken
                title="Hands over when (one per line)"
                value={form.handsOverWhen}
                onChange={(v) => put({ handsOverWhen: v })}
                emptyLabel="add a condition"
                placeholder="The amount is over their limit"
                multiline
              />
              <Words>.</Words>
            </Sentence>
          </Step>
        </Box>

        {/* ── what they know ─────────────────────────────────────────────── */}
        <Box>
          <SectionLabel>What they know</SectionLabel>
          <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.75 }}>
            {lines(form.knowledge).map((fact, i) => (
              <KnowChip
                key={`fact-${i}-${fact}`}
                tag="Fact"
                label={fact}
                onRemove={() =>
                  put({
                    knowledge: lines(form.knowledge)
                      .filter((_, j) => j !== i)
                      .join("\n"),
                  })
                }
              />
            ))}
            {form.files.map((file) => (
              <KnowChip
                key={`file-${file}`}
                tag="File"
                label={file}
                onRemove={() =>
                  put({ files: form.files.filter((x) => x !== file) })
                }
              />
            ))}
            {sources
              .filter((s) => form.sources.includes(s.id))
              .map((s) => (
                <KnowChip
                  key={`src-${s.id}`}
                  tag="Reads"
                  label={s.name}
                  onRemove={() => toggle("sources", s.id)}
                />
              ))}
            {factDraft !== null && (
              <InputBase
                autoFocus
                value={factDraft}
                placeholder="A fact they can use, such as the refund limit is $500"
                onChange={(e) => setFactDraft(e.target.value)}
                onBlur={() => {
                  if (factDraft.trim())
                    put({
                      knowledge: [
                        ...lines(form.knowledge),
                        factDraft.trim(),
                      ].join("\n"),
                    });
                  setFactDraft(null);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.currentTarget.blur();
                  if (e.key === "Escape") setFactDraft(null);
                }}
                inputProps={{ "aria-label": "New fact" }}
                sx={{
                  typography: "s2",
                  height: 26,
                  px: 1,
                  minWidth: 320,
                  border: "1px solid",
                  borderColor: "text.secondary",
                  borderRadius: 0.5,
                }}
              />
            )}
            {knows === 0 && factDraft === null && (
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.tertiary",
                  lineHeight: "26px",
                }}
              >
                Nothing yet. Facts, documents and records they can use in a run.
              </Typography>
            )}
          </Stack>
          <Stack
            direction="row"
            sx={{ flexWrap: "wrap", gap: 0.25, mt: 0.75, ml: -1 }}
          >
            <GhostButton
              icon="solar:add-circle-linear"
              onClick={() => setFactDraft("")}
            >
              Fact
            </GhostButton>
            <SourcesAdd
              sources={sources}
              selected={form.sources}
              onPick={(id) => toggle("sources", id)}
            />
            <GhostButton icon="solar:upload-linear" component="label">
              Upload a document
              <input
                hidden
                type="file"
                accept=".pdf,.docx,.txt,.md,.csv"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  e.target.value = "";
                  if (file)
                    put({ files: [...new Set([...form.files, file.name])] });
                }}
              />
            </GhostButton>
          </Stack>
        </Box>

        {/* ── more about them ───────────────────────────────────────────── */}
        <Box>
          <GhostButton
            onClick={() => setMore((m) => !m)}
            aria-expanded={more}
            endIcon={
              more ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            sx={{ ml: -1 }}
          >
            {more
              ? "Fewer details"
              : "Their own aim, what they may agree to, who brings them in"}
          </GhostButton>
          <Collapse in={more} unmountOnExit>
            <Box sx={{ pt: 1 }}>
              <Sentence>
                <Words>They push for </Words>
                <TextToken
                  title="What they push for"
                  value={form.goal}
                  onChange={(v) => put({ goal: v })}
                  emptyLabel="their own aim"
                  placeholder="Approve only refunds she can justify"
                  helper="Their own aim, which is not the agent's task"
                />
                <Words>.</Words>
              </Sentence>
              <Sentence>
                <Words>They may agree to </Words>
                <TextToken
                  title="May agree to (one per line)"
                  value={form.agreesTo}
                  onChange={(v) => put({ agreesTo: v })}
                  emptyLabel="a concession"
                  placeholder="A partial refund"
                  multiline
                />
                <Words> and keep </Words>
                <TextToken
                  title="Keeps to themselves (one per line)"
                  value={form.keepsPrivate}
                  onChange={(v) => put({ keepsPrivate: v })}
                  emptyLabel="something"
                  placeholder="Their own approval limit"
                  multiline
                />
                <Words> to themselves.</Words>
              </Sentence>
              {(others.length > 0 || form.activatedBy) && (
                <Sentence>
                  <Words>They are brought in by </Words>
                  <ChoiceToken
                    title="Brought in by"
                    value={form.activatedBy}
                    options={[
                      { id: "", label: "no one" },
                      ...others.map((o) => ({
                        id: o.id,
                        label: o.speaksAs || o.name,
                      })),
                    ]}
                    onPick={(v) => put({ activatedBy: v })}
                    note="Someone already in the world who brings them in, if anyone"
                  />
                  <Words>.</Words>
                </Sentence>
              )}
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
              >
                Given to them as background whenever they speak or decide in the
                moment.
              </Typography>
            </Box>
          </Collapse>
        </Box>
      </Stack>

      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 2.5, py: 2, borderTop: "1px solid", borderColor: "divider" }}
      >
        <CopyCommandButton command={actorCli.set(env, fields)} />
        <Typography
          noWrap
          sx={{
            typography: "s3",
            color: saveTried && blocking ? "status.danger.fg" : "text.tertiary",
            flex: 1,
          }}
        >
          {footnote}
        </Typography>
        <Button size="small" onClick={onClose} sx={{ color: "text.secondary" }}>
          Cancel
        </Button>
        <Button size="small" variant="contained" color="primary" onClick={save}>
          {existing ? "Save to draft" : "Add actor"}
        </Button>
      </Stack>
    </Stack>
  );
}
ActorForm.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  cast: PropTypes.array,
  takenIds: PropTypes.array,
  actor: PropTypes.object,
  existing: PropTypes.bool,
  onClose: PropTypes.func,
  onSave: PropTypes.func,
};

/** One thing they know: a fact, a file, or a source they read. */
function KnowChip({ tag, label, onRemove }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{
        height: 26,
        pl: 1,
        pr: 0.25,
        maxWidth: "100%",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 0.5,
        typography: "s2",
      }}
    >
      <Box component="span" sx={{ typography: "s3", color: "text.tertiary" }}>
        {tag}
      </Box>
      <Box
        component="span"
        sx={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </Box>
      <IconButton
        size="small"
        aria-label={`Remove ${label}`}
        onClick={onRemove}
        sx={{ p: 0.25 }}
      >
        <Iconify icon="solar:close-linear" width={12} />
      </IconButton>
    </Stack>
  );
}
KnowChip.propTypes = {
  tag: PropTypes.string,
  label: PropTypes.string,
  onRemove: PropTypes.func,
};

function GhostButton({ icon, endIcon, children, sx, ...rest }) {
  return (
    <Button
      size="small"
      startIcon={icon ? <Iconify icon={icon} width={14} /> : undefined}
      endIcon={endIcon ? <Iconify icon={endIcon} width={12} /> : undefined}
      sx={{ color: "text.secondary", fontWeight: 500, ...sx }}
      {...rest}
    >
      {children}
    </Button>
  );
}
GhostButton.propTypes = {
  icon: PropTypes.string,
  endIcon: PropTypes.string,
  children: PropTypes.node,
  sx: PropTypes.object,
};

/** "+ Files and records": the environment's sources an actor may read, picked in place. */
function SourcesAdd({ sources, selected, onPick }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <>
      <GhostButton
        icon="solar:add-circle-linear"
        onClick={(e) => setAnchor(e.currentTarget)}
      >
        Files and records
      </GhostButton>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{
          paper: {
            sx: {
              width: 320,
              mt: 0.5,
              p: 0.5,
              border: "1px solid",
              borderColor: "divider",
            },
          },
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ pl: 1.25, pr: 0.25, pt: 0.25, pb: 0.5 }}
        >
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Files and records they can read
          </Typography>
          <IconButton
            size="small"
            aria-label="Close"
            onClick={() => setAnchor(null)}
          >
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Stack>
        {sources.length === 0 ? (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", px: 1.25, pb: 1 }}
          >
            This environment has no documents or records an actor can read
          </Typography>
        ) : (
          sources.map((s) => {
            const on = selected.includes(s.id);
            const hidden = s.visibility === "evaluator";
            return (
              <ButtonBase
                key={s.id}
                disabled={hidden}
                onClick={() => onPick(s.id)}
                sx={{
                  width: "100%",
                  justifyContent: "space-between",
                  textAlign: "left",
                  gap: 1.5,
                  px: 1.25,
                  py: 0.75,
                  borderRadius: 0.75,
                  "&:hover": { bgcolor: "action.hover" },
                  "&.Mui-disabled": { opacity: 0.5 },
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography
                    sx={{ typography: "s2", fontWeight: on ? 500 : 400 }}
                  >
                    {s.name}
                  </Typography>
                  {hidden && (
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      Evaluator only, never offered to an actor
                    </Typography>
                  )}
                </Box>
                {on && <Iconify icon="solar:check-read-linear" width={16} />}
              </ButtonBase>
            );
          })
        )}
      </Popover>
    </>
  );
}
SourcesAdd.propTypes = {
  sources: PropTypes.array,
  selected: PropTypes.array,
  onPick: PropTypes.func,
};
