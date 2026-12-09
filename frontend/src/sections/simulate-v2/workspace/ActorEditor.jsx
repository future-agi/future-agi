import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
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
  ENTRY_KINDS,
  LOUDNESS,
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
  arrivalsFor,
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

const MONO = "ui-monospace, Menlo, monospace";

const lines = (text) =>
  String(text || "")
    .split("\n")
    .map((t) => t.trim())
    .filter(Boolean);

/*
  How they take part, in dev's words (ACTOR_CHANNEL_LABELS): acting in the
  world only, or one of the ways of joining the conversation. A way of joining
  is a caller-side actor of that kind.
*/
const WORLD_ONLY = "world";
const CHANNEL_LABELS = {
  nearby: "Heard nearby",
  "takes-phone": "Takes the phone",
  "second-person": "Writes in the chat",
};

/* "Comes in" for an actor in the world, as dev's presets name them. */
const WORLD_COMES = ENTRY_KINDS.map((k) => ({
  id: k.id,
  label: {
    present: "from the start",
    joins: "partway",
    interrupts: "unprompted, cutting in",
    contacted: "when the agent contacts them",
    scheduled: "at a set moment",
  }[k.id],
  note: k.blurb,
}));
/* What brings in someone who joins partway (dev's on_tool / on_keyword / conditional). */
const PARTWAY = [
  { id: "action", label: "the agent takes", note: "An action of this world" },
  { id: "words", label: "someone says", note: "Words, separated by commas" },
  {
    id: "condition",
    label: "this happens:",
    note: "A condition, in your words",
  },
];
const TAKES = "When the agent takes ";
const SAYS = "When someone says ";
/* A stored trigger sentence, read back as what brings them in. */
const partwayOf = (trigger) =>
  trigger.startsWith(TAKES)
    ? { triggerKind: "action", triggerValue: trigger.slice(TAKES.length) }
    : trigger.startsWith(SAYS)
      ? { triggerKind: "words", triggerValue: trigger.slice(SAYS.length) }
      : trigger
        ? { triggerKind: "condition", triggerValue: trigger }
        : { triggerKind: "action", triggerValue: "" };

const ANSWERS = [
  { id: "now", label: "right away" },
  { id: "2", label: "after 2 s" },
  { id: "5", label: "after 5 s" },
  { id: "10", label: "after 10 s" },
];
const WAITS = [
  { id: "", label: "until the run ends" },
  { id: "10", label: "10 s" },
  { id: "30", label: "30 s" },
  { id: "60", label: "60 s" },
  { id: "180", label: "3 min" },
];
const PLAY = [
  {
    id: "decides",
    label: "decide for themselves",
    note: "They read what they see and choose within what they may do",
  },
  {
    id: "scripted",
    label: "take only what each scenario lists",
    note: "They never decide in the moment",
  },
];
const TURNS = [
  { id: "", label: "no turn limit of their own" },
  { id: "3", label: "3 turns" },
  { id: "5", label: "5 turns" },
  { id: "8", label: "8 turns" },
  { id: "12", label: "12 turns" },
];

/* The mock's runs play three fallbacks; dev's choice maps to the closest one. */
const fallbackOf = (noAnswer) =>
  noAnswer.startsWith("actor:")
    ? "escalate"
    : noAnswer.startsWith("action:")
      ? "reject"
      : "silent";

/* Starter actors for a new one: each fills the sentences, which you then adjust. */
const STARTERS = [
  {
    id: "approver",
    label: "Approver",
    note: "Signs off when the agent asks",
    apply: (f, actions) => ({
      ...f,
      side: "world",
      kind: "",
      actorKind: "approver",
      role: f.role || "Approver",
      style: "brisk, decides quickly",
      entry: "contacted",
      actions: actions.some((a) => a.name === "approvals.change")
        ? [...new Set([...f.actions, "approvals.change"])]
        : f.actions,
      timeoutSec: "180",
      noAnswer: "silent",
    }),
  },
  {
    id: "rival",
    label: "Competing third party",
    note: "Wants something else to happen",
    apply: (f) => ({
      ...f,
      actorKind: "person",
      role: f.role || "Third party",
      style: "persistent",
      entry: f.side === "world" ? "joins" : f.entry,
      triggerKind: "words",
      triggerValue: "refund, cancel",
      goal: "Get their own outcome before the user's",
    }),
  },
  {
    id: "system",
    label: "Another company's system",
    note: "Answers when contacted",
    apply: (f) => ({
      ...f,
      side: "world",
      kind: "",
      actorKind: "external-agent",
      role: f.role || "External system",
      style: "strict about formats",
      entry: "contacted",
      actions: f.actions.filter((a) => !isApprovalAction(a)),
      answers: "2",
      timeoutSec: "10",
      noAnswer: "silent",
    }),
  },
];

/*
  The form as the actor has it now. The drawer asks for dev's fields: Name is
  who they speak as, Role their main label. In the mock's records the role
  label is `name` and the person is `speaksAs`, so people group under a role.
*/
const formOf = (actor, { voiceEnv }) => {
  const side = sideOf(actor);
  const callerKinds = callerKindsFor(voiceEnv ? "voice" : "chat");
  const adding = !actor?.id && actor?.addingTo;
  const person = adding ? "" : actor?.speaksAs || actor?.name || "";
  const role = adding
    ? actor?.name || actor.addingTo
    : actor?.speaksAs
      ? actor?.name || ""
      : "";
  const trigger = actor?.trigger || "";
  return {
    side,
    kind:
      side === "caller"
        ? callerKinds.find((k) => k.id === actor?.kind)?.id || callerKinds[0].id
        : "",
    actorKind: kindValueOf(actor),
    id: actor?.id || "",
    person,
    role,
    style: actor?.style ?? (actor?.traits || []).join(", "),
    entry: actor?.entry || "present",
    ...(actor?.triggerKind
      ? {
          triggerKind: actor.triggerKind,
          triggerValue: actor.triggerValue || "",
        }
      : partwayOf(actor?.entry === "joins" ? trigger : "")),
    trigger,
    momentTurn: actor?.momentTurn ?? "",
    arrival: actor?.arrival || (side === "caller" ? "first-turn" : ""),
    chancePct: actor?.chancePct ?? 30,
    actions: [
      ...new Set([
        ...(actor?.actions || []),
        ...(actor?.tools || []),
        ...approvalActionsOf(actor),
      ]),
    ],
    play: actor?.play || "decides",
    answers: actor?.answers || "now",
    timeoutSec:
      actor?.timeoutSec ??
      (actor?.timeoutMin != null && actor?.timeoutMin !== ""
        ? String(actor.timeoutMin * 60)
        : ""),
    noAnswer:
      actor?.noAnswer ||
      (actor?.fallback === "escalate" && actor?.activatedBy
        ? `actor:${actor.activatedBy}`
        : "silent"),
    takenWith: actor?.takenWith || "",
    maxTurns: actor?.maxTurns ?? "",
    doneWhen: actor?.doneWhen || "",
    handsOverWhen: actor?.handsOverWhen || "",
    knowledge: (actor?.knowledge || []).join("\n"),
    sources: actor?.sources || [],
    files: actor?.files || [],
    voiceGender: actor?.voice?.gender || "",
    voiceAge: actor?.voice?.age || "",
    voiceAccent: actor?.voice?.accent || "",
    loudness: actor?.loudness || "auto",
    goal: actor?.goal || "",
    agreesTo: actor?.agreesTo || "",
    keepsPrivate: actor?.keepsPrivate || "",
    activatedBy: actor?.activatedBy || "",
  };
};

/*
  What the world contract doesn't allow this actor (world.md): a write tool
  changes the customer's records and is the agent's to run, so an actor can
  approve it (approve_<tool>) but not hold it; and another company's agent
  can't authorise a change here, so it can't hold an approval action. Shown
  before saving, with the way out; Save stays blocked until none is left.
*/
const permissionConflictsOf = (form, actions) => {
  const writes = actions.filter((a) => a.effect === "write").map((a) => a.name);
  const who = form.person.trim() || "This actor";
  const out = form.actions
    .filter((t) => writes.includes(t))
    .map((t) => ({
      id: `tool-${t}`,
      text: `${t} changes the customer's records, so only the agent can run it. Give ${who} approve_${t} instead.`,
      fix: "Remove",
      apply: (f) => ({ ...f, actions: f.actions.filter((x) => x !== t) }),
    }));
  const approvals = form.actions.filter(isApprovalAction);
  if (approvals.length && !mayApprove({ kind: form.actorKind }))
    out.push({
      id: "approve-external",
      text: `${who} belongs to another company, so its "approved" can't authorise a change in this world.`,
      fix: "Remove",
      apply: (f) => ({
        ...f,
        actions: f.actions.filter((x) => !isApprovalAction(x)),
      }),
    });
  return out;
};

/**
 * Add or edit one actor in the environment's draft, with dev's fields
 * (TH-8927, PR #3698), written as sentences: who they are, their part in a
 * run (comes in, while in the world, if they go quiet, leaves), what they
 * know, and more about them. Only a name is needed; every other setting shows
 * its default in the sentence and changes in place.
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
  const [start] = useState(() => formOf(actor, { voiceEnv }));
  const [form, setForm] = useState(() =>
    !existing && !start.id
      ? { ...start, id: freeIdFrom(start.person || start.role, takenIds) }
      : start,
  );
  const [more, setMore] = useState(
    Boolean(start.goal || start.agreesTo || start.keepsPrivate),
  );
  const [starter, setStarter] = useState("");
  /* Until they edit the id by hand, it follows the name. */
  const [idTouched, setIdTouched] = useState(false);
  const [idOpen, setIdOpen] = useState(false);
  const [nameTouched, setNameTouched] = useState(false);
  const [saveTried, setSaveTried] = useState(false);
  const [factDraft, setFactDraft] = useState(null);
  const caller = form.side === "caller";
  const put = (patch) => setForm((f) => ({ ...f, ...patch }));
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
  const others = cast.filter((a) => a.id !== actor?.id);
  const joins = callerKindsFor(voiceEnv ? "voice" : "chat");
  const channels = [
    { id: WORLD_ONLY, label: "Acts in the world only" },
    ...joins.map((k) => ({
      id: k.id,
      label: CHANNEL_LABELS[k.id] || k.label,
      note: k.note,
    })),
  ];
  const channel = caller ? form.kind : WORLD_ONLY;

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

  const problems = problemsOf(
    { name: form.person, id: form.id, role: form.role },
    { takenIds, checkId: !existing },
  );
  /* An id made from an empty name isn't a second problem: naming them fixes both. */
  if (!form.person.trim() && !idTouched) delete problems.id;
  const conflicts = permissionConflictsOf(form, worldActions);
  const triggerMissing =
    !caller &&
    form.entry === "joins" &&
    !String(form.triggerValue || "").trim();
  const momentMissing =
    !caller && form.entry === "scheduled" && !String(form.momentTurn).trim();
  const showName = nameTouched || saveTried;
  const showId = idTouched || nameTouched || saveTried;

  const triggerText = caller
    ? ""
    : form.entry === "joins"
      ? {
          words: `${SAYS}${form.triggerValue.trim()}`,
          action: `${TAKES}${form.triggerValue.trim()}`,
          condition: form.triggerValue.trim(),
        }[form.triggerKind]
      : form.entry === "scheduled" && String(form.momentTurn).trim()
        ? `At turn ${form.momentTurn}`
        : form.entry === start.entry
          ? form.trigger
          : "";

  /* What gets saved: the mock's record keys, plus dev's fields the mock didn't have. */
  const fields = {
    id: form.id,
    side: form.side,
    kind: caller ? form.kind : form.actorKind,
    ...(caller && { actorKind: form.actorKind }),
    name: form.role.trim() || form.person.trim(),
    speaksAs: form.role.trim() ? form.person.trim() : "",
    role: actor?.role || "",
    blurb: actor?.blurb || "",
    pressure: actor?.pressure || "competing",
    entry: caller
      ? form.arrival === "answers"
        ? "present"
        : "joins"
      : form.entry,
    traits: actor?.traits || [],
    style: form.style.trim(),
    modalities: actor?.modalities || (env?.surface ? [env.surface] : []),
    activatedBy: caller ? null : form.activatedBy || null,
    trigger: triggerText,
    triggerKind: caller || form.entry !== "joins" ? "" : form.triggerKind,
    triggerValue: caller || form.entry !== "joins" ? "" : form.triggerValue,
    momentTurn: caller || form.entry !== "scheduled" ? "" : form.momentTurn,
    timeoutSec: form.timeoutSec,
    timeoutMin:
      form.timeoutSec === ""
        ? null
        : Math.max(1, Math.round(Number(form.timeoutSec) / 60)),
    noAnswer: form.noAnswer,
    fallback: fallbackOf(form.noAnswer),
    takenWith: form.noAnswer.startsWith("action:") ? form.takenWith.trim() : "",
    behaviour: actor?.behaviour || "cooperative",
    play: form.play,
    answers: form.answers,
    maxTurns: caller ? form.maxTurns : "",
    knowledge: lines(form.knowledge),
    sources: form.sources,
    files: form.files,
    canApprove: undefined,
    approvalScope: undefined,
    actions: caller ? [] : form.actions,
    goal: form.goal.trim(),
    agreesTo: form.agreesTo.trim(),
    keepsPrivate: form.keepsPrivate.trim(),
    handsOverWhen: form.handsOverWhen.trim(),
    doneWhen: form.doneWhen.trim(),
    ...(caller && {
      arrival: form.arrival,
      chancePct: form.arrival === "chance" ? Number(form.chancePct) : undefined,
    }),
    ...(caller &&
      voiceEnv && {
        voice: {
          gender: form.voiceGender,
          age: form.voiceAge,
          accent: form.voiceAccent,
        },
        loudness: form.loudness === "auto" ? "" : form.loudness,
      }),
  };
  if (existing) delete fields.id;

  const dirty = JSON.stringify(form) !== JSON.stringify(start);
  const blocking =
    Object.keys(problems).length +
    conflicts.length +
    (triggerMissing ? 1 : 0) +
    (momentMissing ? 1 : 0);
  const inPlace = editsLandInPlace(envState);
  const first = form.person.trim().split(/\s+/)[0];

  const footnote =
    saveTried && blocking
      ? `Fix ${blocking} ${blocking === 1 ? "thing" : "things"} before saving`
      : conflicts.length
        ? "Resolve the permission conflict to save"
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

  const pickChannel = (id) => {
    if (existing) return;
    if (id === WORLD_ONLY) put({ side: "world", kind: "" });
    else
      put({
        side: "caller",
        kind: id,
        arrival: form.side === "caller" ? form.arrival : "first-turn",
      });
  };

  /* If they don't answer: stay silent, an action of theirs is taken, or someone else answers. */
  const noAnswerOptions = [
    { id: "silent", label: "they stay silent" },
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

  const knows =
    lines(form.knowledge).length + form.files.length + form.sources.length;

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
                .map((w) => w[0])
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
            {existing
              ? "How they take part · fixed once saved"
              : "How they take part"}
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
                <Tooltip key={c.id} arrow title={c.note || ""}>
                  <span style={{ flex: 1, display: "flex" }}>
                    <ButtonBase
                      role="radio"
                      aria-checked={on}
                      disabled={existing && !on}
                      onClick={() => pickChannel(c.id)}
                      sx={{
                        flex: 1,
                        height: 28,
                        px: 1,
                        borderRadius: 0.75,
                        typography: "s2",
                        fontWeight: on ? 500 : 400,
                        color: on ? "text.primary" : "text.secondary",
                        bgcolor: on ? "background.paper" : "transparent",
                        boxShadow: (t) =>
                          on ? `0 0 0 1px ${t.palette.divider}` : "none",
                        "&.Mui-disabled": { opacity: 0.5 },
                      }}
                    >
                      {c.label}
                    </ButtonBase>
                  </span>
                </Tooltip>
              );
            })}
          </Stack>
        </Box>

        {!existing && (
          <Box>
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
            >
              Start from a common actor, or write the sentences below
            </Typography>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                gap: 1,
              }}
            >
              {STARTERS.map((s) => {
                const on = starter === s.id;
                return (
                  <ButtonBase
                    key={s.id}
                    aria-pressed={on}
                    onClick={() => {
                      setStarter(s.id);
                      setForm((f) => s.apply(f, worldActions));
                    }}
                    sx={{
                      flexDirection: "column",
                      alignItems: "flex-start",
                      textAlign: "left",
                      gap: 0.25,
                      px: 1.25,
                      py: 1,
                      borderRadius: 0.75,
                      border: "1px solid",
                      borderColor: on ? "text.secondary" : "divider",
                      "&:hover": { bgcolor: "action.hover" },
                    }}
                  >
                    <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                      {s.label}
                    </Typography>
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {s.note}
                    </Typography>
                  </ButtonBase>
                );
              })}
            </Box>
          </Box>
        )}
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
          {caller && voiceEnv && (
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
              />
              <Words>, at </Words>
              <ChoiceToken
                title="Loudness, next to the user"
                value={form.loudness}
                options={LOUDNESS.map((l) => ({
                  id: l.id,
                  label:
                    l.id === "auto"
                      ? "automatic loudness"
                      : `${l.label.toLowerCase()} loudness`,
                }))}
                onPick={(v) => put({ loudness: v })}
                note="Left as any, a voice is chosen for them"
              />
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
              {caller ? (
                <ChoiceToken
                  title="When they come in"
                  value={form.arrival}
                  options={arrivalsFor(voiceEnv).map((a) => ({
                    id: a.id,
                    label:
                      a.id === "chance"
                        ? "by chance"
                        : a.id === "answers"
                          ? "as the one who answers the call"
                          : a.label.toLowerCase(),
                    note: a.blurb,
                  }))}
                  onPick={(v) => put({ arrival: v })}
                  note="A scenario can give them its own"
                />
              ) : (
                <ChoiceToken
                  title="When they come in"
                  value={form.entry}
                  options={WORLD_COMES}
                  onPick={(v) => put({ entry: v })}
                  note="A scenario can give them its own"
                  width={300}
                />
              )}
              {caller && form.arrival === "chance" && (
                <>
                  <Words>, on </Words>
                  <TextToken
                    title="Chance on each call (%)"
                    type="number"
                    value={form.chancePct}
                    suffix="%"
                    onChange={(v) => put({ chancePct: v })}
                    emptyLabel="a share"
                    helper="Drawn once per call, above 0 and up to 100"
                  />
                  <Words> of calls</Words>
                </>
              )}
              {!caller && form.entry === "joins" && (
                <>
                  <Words>, when </Words>
                  <ChoiceToken
                    title="What brings them in"
                    value={form.triggerKind}
                    options={PARTWAY.map((p) => ({
                      ...p,
                      disabled: p.id === "action" && worldActions.length === 0,
                      note:
                        p.id === "action" && worldActions.length === 0
                          ? "Needs a world action, and this environment has none"
                          : p.note,
                    }))}
                    onPick={(v) => put({ triggerKind: v, triggerValue: "" })}
                  />
                  <Words> </Words>
                  {form.triggerKind === "condition" ? (
                    <TextToken
                      title="What happens"
                      value={form.triggerValue}
                      onChange={(v) => put({ triggerValue: v })}
                      emptyLabel="describe it"
                      placeholder="The agent escalates or asks for an exception"
                      danger={saveTried && triggerMissing}
                    />
                  ) : form.triggerKind === "action" ? (
                    <ChoiceToken
                      title="The action"
                      value={form.triggerValue}
                      emptyLabel="pick an action"
                      danger={saveTried && triggerMissing}
                      mono
                      options={worldActions.map((a) => ({
                        id: a.name,
                        label: a.name,
                        note: a.desc,
                        mono: true,
                      }))}
                      onPick={(v) => put({ triggerValue: v })}
                      width={320}
                    />
                  ) : (
                    <TextToken
                      title="Words"
                      value={form.triggerValue}
                      onChange={(v) => put({ triggerValue: v })}
                      emptyLabel="certain words"
                      placeholder="refund, manager"
                      danger={saveTried && triggerMissing}
                      helper="Separated by commas"
                    />
                  )}
                </>
              )}
              {!caller && form.entry === "scheduled" && (
                <>
                  <Words>{", from the agent's turn "}</Words>
                  <TextToken
                    title="From the agent's turn"
                    type="number"
                    value={form.momentTurn}
                    onChange={(v) => put({ momentTurn: v })}
                    emptyLabel="pick a turn"
                    danger={saveTried && momentMissing}
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
            {saveTried && (triggerMissing || momentMissing) && (
              <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
                {triggerMissing
                  ? {
                      action: "Pick the action that brings them in.",
                      words: "Give the words that bring them in.",
                      condition: "Say what brings them in.",
                    }[form.triggerKind]
                  : "Give the turn they come in at."}
              </Typography>
            )}
          </Step>

          <Step
            n={2}
            label={caller ? "While in the conversation" : "While in the world"}
          >
            <Sentence>
              {caller ? (
                <Words>
                  They speak and take no action in the world. They answer{" "}
                </Words>
              ) : (
                <>
                  <Words>They may take </Words>
                  {form.actions.map((a, i) => (
                    <Box component="span" key={a}>
                      {i > 0 && <Words> and </Words>}
                      <ChoiceToken
                        title={
                          known.has(a) ? "World action" : NOT_A_WORLD_ACTION
                        }
                        value={a}
                        mono
                        danger={
                          !known.has(a) ||
                          conflicts.some((c) => c.id === `tool-${a}`)
                        }
                        options={[
                          {
                            id: a,
                            label: a,
                            mono: true,
                            note: known.has(a)
                              ? worldActions.find((w) => w.name === a)?.desc
                              : `${NOT_A_WORLD_ACTION}, so a run cannot use it`,
                          },
                          { id: "__remove", label: "Remove" },
                        ]}
                        onPick={(v) => v === "__remove" && toggle("actions", a)}
                      />
                    </Box>
                  ))}
                  {form.actions.length > 0 && <Words> </Words>}
                  {worldActions.some((w) => !form.actions.includes(w.name)) ? (
                    <ChoiceToken
                      title="Pick from this environment's actions"
                      value=""
                      emptyLabel={form.actions.length ? "another" : "an action"}
                      options={worldActions
                        .filter((w) => !form.actions.includes(w.name))
                        .map((w) => ({
                          id: w.name,
                          label: w.name,
                          note: w.desc,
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
                    width={300}
                  />
                  <Words> and answer </Words>
                </>
              )}
              <ChoiceToken
                title="How quickly they answer"
                value={form.answers}
                options={ANSWERS}
                onPick={(v) => put({ answers: v })}
              />
              <Words>.</Words>
            </Sentence>
            {!caller &&
              worldActions.length === 0 &&
              form.actions.length === 0 && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  This environment has no world actions yet. Add tools on the
                  Tools tab.
                </Typography>
              )}
            {!caller &&
              worldActions.length > 0 &&
              !form.actions.some(isApprovalAction) &&
              mayApprove({ kind: form.actorKind }) && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  To have them approve, give them an approval action, such as
                  approvals.change.
                </Typography>
              )}
            {conflicts.length > 0 && (
              <Stack
                spacing={0.75}
                sx={{
                  mt: 1,
                  p: 1.25,
                  borderRadius: 0.75,
                  border: "1px solid",
                  borderColor: "status.danger.border",
                  bgcolor: "status.danger.bg",
                }}
              >
                {conflicts.map((c) => (
                  <Stack
                    key={c.id}
                    direction="row"
                    alignItems="flex-start"
                    spacing={1}
                  >
                    <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
                      {c.text}
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => setForm(c.apply)}
                      sx={{ flexShrink: 0 }}
                    >
                      {c.fix}
                    </Button>
                  </Stack>
                ))}
              </Stack>
            )}
          </Step>

          <Step n={3} label="If they go quiet">
            <Sentence>
              <Words>The world waits </Words>
              <ChoiceToken
                title="How long the world waits for them"
                value={String(form.timeoutSec)}
                options={withCurrent(
                  WAITS,
                  String(form.timeoutSec),
                  `${form.timeoutSec} s`,
                )}
                onPick={(v) => put({ timeoutSec: v })}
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
                    emptyLabel="values"
                    placeholder='{"set": {"status": "declined"}}'
                    mono
                    helper="What the action records. Leave it empty to take it as is."
                  />
                </>
              )}
              <Words>.</Words>
            </Sentence>
          </Step>

          <Step n={4} label="Leaves" last>
            <Sentence>
              <Words>They give up </Words>
              {caller && (
                <>
                  <Words>after </Words>
                  <ChoiceToken
                    title="Most turns they take"
                    value={String(form.maxTurns)}
                    options={withCurrent(
                      TURNS,
                      String(form.maxTurns),
                      `${form.maxTurns} turns`,
                    )}
                    onPick={(v) => put({ maxTurns: v })}
                  />
                  <Words> or </Words>
                </>
              )}
              <Words>when </Words>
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
              {!caller && (others.length > 0 || form.activatedBy) && (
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
