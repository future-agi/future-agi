import { readable } from "src/pages/dashboard/harness/harnessShared";

// Project a hosted-conversation document (messages[] + events[]) into the
// BuilderConsole turn/step model. Pure and side-effect free: the hook that owns
// the react-query poll calls this, memoises the result, and attaches the
// onSubmit/onSkip callbacks to `ask` steps afterwards.
//
// Two streams arrive together: `messages` are the chat bubbles (role/kind/state)
// and `events` are the lower-level activity (tool calls, stage moves, turn
// lifecycle). A tool_started is paired with its tool_result by function_call_id;
// consecutive activity events fold into one "Run activity · N updates" group.

// Conversation-level states that mean the agent is actively working.
export const ACTIVE_CONVERSATION_STATES = new Set([
  "starting",
  "hydrating",
  "responding",
]);
// A message still in flight (drives the composer's brief busy state upstream).
export const IN_FLIGHT_MESSAGE_STATES = new Set([
  "queued",
  "delivered",
  "streaming",
]);

export const POST_BUILD_CHECK_LINE =
  "Checking the environment against your agent…";

const nudgeLine = (payload = {}) => {
  const label = payload.trigger_label || "an unnumbered version";
  return payload.stage === "suite"
    ? `Updating the scenarios for environment ${label}…`
    : `Updating the environment for agent ${label}…`;
};

const ALLOWED_BUILD_QUESTION_TYPES = new Set([
  "supply_missing_env_var",
  "choose_entrypoint",
  "choose_build_override",
]);
const BUILD_QUESTION_ID_RE = /^q_[0-9a-f]{16}$/;
// Mirrors PLAT-3 SECRET_NAME pattern so secret-named env vars always route via SecretField / secret endpoint.
export const SECRET_VAR_NAME_RE =
  /(KEY|TOKEN|SECRET|PASSWORD|PRIVATE|CREDENTIAL)/i;

export function isTrustedBuildQuestionPayload(candidate) {
  return (
    candidate?.source === "build" &&
    candidate?.kind === "build_question" &&
    candidate?.schema_version === 2 &&
    ALLOWED_BUILD_QUESTION_TYPES.has(candidate?.type) &&
    BUILD_QUESTION_ID_RE.test(String(candidate?.question_id || ""))
  );
}

function isTrustedBuildQuestion(message, blocking) {
  if (message?.kind !== "question" && message?.kind !== "build_question") {
    return false;
  }
  const p = message?.payload || {};
  const isOpen = Boolean(
    blocking && blocking.message_id === message.message_id,
  );
  // On PLAT-3, HostedHarnessConversationMessage.kind is the DB enum "question",
  // while blocking_input and payload carry kind="build_question", source="build",
  // schema_version=2. For chat questions, _project_question forces source="chat"
  // and kind="question_requested" on blocking_input AFTER spreading guest payload,
  // so requiring an open matching blocking_input for kind="question" prevents any
  // guest payload from posing as a build question.
  if (message.kind === "question" && !isOpen) {
    return false;
  }
  const effective = isOpen ? { ...p, ...blocking } : p;
  return isTrustedBuildQuestionPayload(effective);
}

function normalizeQuestion(message, blocking) {
  const p = message.payload || {};
  // The open question also carries prompt/options on blocking_input; prefer the
  // message payload and fall back to blocking for the row that is still open.
  const source =
    blocking && blocking.message_id === message.message_id
      ? { ...p, ...blocking }
      : p;
  const rawOptions = Array.isArray(source.options) ? source.options : [];
  const options = rawOptions.map((opt) =>
    typeof opt === "string"
      ? { label: opt }
      : { label: opt?.label ?? String(opt), description: opt?.description },
  );
  const trustedBuild = isTrustedBuildQuestion(message, blocking);
  const base = {
    prompt: source.prompt || source.title || message.content || "",
    options,
    multiSelect: Boolean(
      source.multiSelect ?? source.multi_select ?? source.multi,
    ),
    // Answered only with one of its options, as the server serves the question: no free-text answer.
    optionsOnly: Boolean(source.options_only),
    step: source.step || 1,
    total: source.total || 1,
  };
  if (!trustedBuild) return base;
  return {
    ...base,
    schema_version: 2,
    source: "build",
    message_id: message.message_id,
    kind: "build_question",
    question_id: source.question_id,
    type: source.type,
    subject: source.subject,
    secret: Boolean(source.secret),
    multi: Boolean(source.multi),
    options: rawOptions,
    options_only: Boolean(source.options_only),
    evidence: Array.isArray(source.evidence) ? source.evidence : [],
    warm_until: source.warm_until ?? null,
    parked: Boolean(source.parked),
    expires_at: source.expires_at ?? null,
    title: typeof source.title === "string" ? source.title : undefined,
    body: typeof source.body === "string" ? source.body : undefined,
    helper_text:
      typeof source.helper_text === "string" ? source.helper_text : undefined,
    primary_label:
      typeof source.primary_label === "string"
        ? source.primary_label
        : undefined,
  };
}

// Demote any tool step still marked "running" to a terminal "interrupted" state,
// so its dot stops pulsing. Used when a turn ends or the run is no longer
// working: a tool left "running" never received its result (the run moved on).
function finalizeRunningSteps(steps) {
  for (const step of steps || []) {
    if (step.kind === "tool" && step.state === "running") {
      step.state = "interrupted";
      if (!step.result) step.result = "Didn't finish";
    }
  }
}

function extractToolTarget(payload) {
  if (!payload || typeof payload !== "object") return undefined;
  for (const key of [
    "target",
    "path",
    "file",
    "command",
    "scenario_key",
    "scenario",
    "artifact",
  ]) {
    const val = payload[key];
    if (typeof val === "string" && val.trim()) return val.trim();
  }
  const args = payload.args ?? payload.arguments ?? payload.input;
  if (typeof args === "string" && args.trim()) return args.trim();
  if (args && typeof args === "object" && !Array.isArray(args)) {
    for (const key of ["path", "file", "command", "scenario_key", "scenario", "target", "name"]) {
      const val = args[key];
      if (typeof val === "string" && val.trim()) return val.trim();
    }
  }
  return undefined;
}

export function projectConversation(conversation) {
  if (!conversation) return [];
  // The older ones are only for reading: the chat's state follows the newest.
  const recent = [
    ...(conversation.older_messages ?? []),
    ...(conversation.messages ?? []),
  ];
  // Messages read around one far back, with some before the rest not held.
  const around = conversation.around?.messages ?? [];
  const apart = new Set(around.map((m) => m.message_id));
  const isApart = ({ src, data }) =>
    src === "msg" && apart.has(data.message_id);
  const messages = [...around, ...recent];
  const allEvents = Array.isArray(conversation.events)
    ? conversation.events
    : [];
  // A step from before the rest starts belongs with a message that isn't held.
  const startsAt = apart.size ? Date.parse(recent[0]?.created_at) || 0 : 0;
  const events = allEvents.filter(
    (e) => !startsAt || (Date.parse(e.emitted_at) || 0) >= startsAt,
  );
  const blocking = conversation.blocking_input || null;

  // A question is resolved once a user message replies to it; capture the answer
  // text so a refreshed conversation renders the resolved summary.
  const answerFor = {};
  for (const m of messages) {
    if (m.reply_to && m.role === "user") answerFor[m.reply_to] = m;
  }

  const timeline = [
    ...messages.map((m) => ({
      src: "msg",
      t: m.created_at,
      seq: m.sequence,
      data: m,
    })),
    ...events.map((e) => ({
      src: "evt",
      t: e.emitted_at,
      seq: e.sequence,
      data: e,
    })),
  ].sort((a, b) => {
    if (isApart(a) !== isApart(b)) return isApart(a) ? -1 : 1;
    const ta = Date.parse(a.t) || 0;
    const tb = Date.parse(b.t) || 0;
    if (ta !== tb) return ta - tb;
    // At the same wall-clock a message sorts just before its own events.
    if (a.src !== b.src) return a.src === "msg" ? -1 : 1;
    return (a.seq || 0) - (b.seq || 0);
  });

  const turns = [];
  let builder = null;
  const toolByCall = new Map();

  const startBuilder = () => {
    if (builder?.title) builder = null;
    if (!builder) {
      builder = { id: null, role: "builder", steps: [] };
      turns.push(builder);
    }
    return builder;
  };
  const endBuilder = () => {
    // A turn that ends with a tool still "running" never received its result —
    // the run moved on (a new turn, an interrupt, a stop). Demote it so its dot
    // stops pulsing, rather than leaving a permanently in-flight indicator.
    finalizeRunningSteps(builder?.steps);
    builder = null;
  };

  // Where the held messages and steps start: the ones before are read on
  // demand, and once read back, the line says so.
  const starts = { msg: "messages", evt: "events" };
  const markStart = ({ src, seq }) => {
    const kind = starts[src];
    delete starts[src];
    const start = kind && conversation.history?.[kind];
    if (!start?.has_older && !start?.read_back) return;
    if (kind === "events" && events.length < allEvents.length) return;
    builder = null;
    turns.push({
      id: `older-${kind}`,
      role: "history",
      kind,
      oldest: seq,
      hasOlder: Boolean(start.has_older),
      afterGap: apart.size > 0,
    });
  };

  if (apart.size) {
    turns.push({
      id: "older-around",
      role: "history",
      kind: "messages",
      oldest: around[0].sequence,
      hasOlder: conversation.around.has_older,
    });
  }
  // Where the messages read apart end.
  const markGap = () => {
    builder = null;
    turns.push({
      id: "gap",
      role: "history",
      kind: "gap",
      oldest: around.at(-1).sequence,
      hasOlder: true,
      // Steps are read back from the latest only, so none are held here.
      withoutSteps:
        allEvents.length > 0 ||
        Boolean(conversation.history?.events?.has_older),
    });
  };

  const pushActivity = (line, seedId) => {
    if (!builder?.title) {
      builder = {
        id: null,
        role: "builder",
        title: "Background run activity",
        steps: [],
      };
      turns.push(builder);
    }
    const b = builder;
    const last = b.steps[b.steps.length - 1];
    if (last && last.kind === "group") {
      last.lines.push(line);
      last.count = last.lines.length;
    } else {
      b.steps.push({
        id: `grp-${seedId}`,
        kind: "group",
        count: 1,
        lines: [line],
      });
    }
  };

  let gapAhead = apart.size > 0;
  for (const item of timeline) {
    if (gapAhead && !isApart(item)) {
      markGap();
      gapAhead = false;
    }
    if (!isApart(item)) markStart(item);
    if (item.src === "msg") {
      const m = item.data;
      if (m.role === "user") {
        // Control commands (Stop / cancel) are stored as user messages with a
        // command_kind — they are not chat turns, so keep them out of the transcript.
        const cmd = m.payload?.command_kind;
        if (cmd === "interrupt" || cmd === "cancel_operation") continue;
        // A Rebuild's builder message has no text on polls: the builder's
        // turn opens with a line naming what it updates.
        if (cmd === "nudge" || cmd === "post_build_check") {
          endBuilder();
          startBuilder().steps.push({
            id: m.message_id,
            kind: "nudge-line",
            text:
              cmd === "nudge" ? nudgeLine(m.payload) : POST_BUILD_CHECK_LINE,
            check: cmd === "post_build_check",
          });
          continue;
        }
        // A reply to a blocking question is already surfaced in that question's
        // resolved ask card (answerText) — don't also render it as a bubble.
        if (m.reply_to) continue;
        endBuilder();
        turns.push({
          id: m.message_id,
          role: "user",
          text: m.content,
          ...(m.payload?.source_review_id
            ? { sourceReviewId: m.payload.source_review_id }
            : {}),
        });
        continue;
      }
      // A nudge card is its own system turn: never inside a builder turn or the
      // background activity, and the next event starts a fresh builder turn.
      if (m.role === "system" && m.payload?.nudge_id) {
        builder = null;
        turns.push({
          id: m.message_id,
          role: "system",
          kind: "nudge",
          nudgeId: m.payload.nudge_id,
          target: m.payload.nudge_target,
          text: m.content,
        });
        continue;
      }
      // A roll-back's re-apply offer never reaches the builder, so it is a
      // plain note of its own, not a question in the builder's turn.
      // TODO: a re-apply card that prefills the composer with the edits.
      if (m.role === "system" && m.payload?.reapply) {
        builder = null;
        const label = m.payload.reapply.label || "an unnumbered version";
        turns.push({
          id: m.message_id,
          role: "system",
          kind: "reapply",
          text: `The edits that went live with ${label} were rolled back.`,
        });
        continue;
      }
      if (
        m.kind === "question" ||
        m.kind === "confirmation" ||
        m.kind === "build_question"
      ) {
        const b = startBuilder();
        const answered = Object.prototype.hasOwnProperty.call(
          answerFor,
          m.message_id,
        );
        // Its answer may be among the ones not held: shown, not asked again.
        if (
          !answered &&
          isApart(item) &&
          blocking?.message_id !== m.message_id
        ) {
          b.steps.push({
            id: m.message_id,
            kind: "note",
            text: normalizeQuestion(m, blocking).prompt,
            markdown: true,
          });
          continue;
        }
        const normalized = normalizeQuestion(m, blocking);
        const trustedBlocking =
          blocking &&
          blocking.message_id === m.message_id &&
          isTrustedBuildQuestion(m, blocking)
            ? blocking
            : undefined;
        b.steps.push({
          id: m.message_id,
          kind: "ask",
          question: normalized,
          blockingInput: trustedBlocking,
          replyTo: m.message_id,
          confirmation: m.kind === "confirmation",
          resolved: answered,
          answerText: answered ? answerFor[m.message_id].content : undefined,
          answerId: answered ? answerFor[m.message_id].message_id : undefined,
          // An answer the server did not take: shown failed, with the reason it serves, never as accepted.
          answerFailed:
            answered && answerFor[m.message_id].state === "failed"
              ? {
                  reason: answerFor[m.message_id].payload?.failure_reason || "",
                }
              : undefined,
          closed:
            !answered && m.payload?.closed_reason
              ? { reason: m.payload.closed_reason }
              : undefined,
        });
        continue;
      }
      const b = startBuilder();
      if (m.state === "failed") {
        b.steps.push({
          id: m.message_id,
          kind: "error",
          text: m.content || "The builder hit an error.",
        });
      } else if (m.content) {
        b.steps.push({
          id: m.message_id,
          kind: "note",
          text: m.content,
          markdown: true,
        });
      }
      continue;
    }

    const e = item.data;
    switch (e.kind) {
      case "tool_started": {
        const b = startBuilder();
        const target = extractToolTarget(e.payload);
        const step = {
          id: `tool-${e.function_call_id || e.event_id}`,
          kind: "tool",
          label: e.payload?.label || e.payload?.tool || "Tool",
          ...(e.payload?.tool ? { tool: e.payload.tool } : {}),
          ...(target ? { target } : {}),
          state: "running",
        };
        if (e.function_call_id) toolByCall.set(e.function_call_id, step);
        b.steps.push(step);
        break;
      }
      case "tool_result": {
        const existing = e.function_call_id
          ? toolByCall.get(e.function_call_id)
          : null;
        const isError = Boolean(e.payload?.is_error);
        const tool = e.payload?.tool || existing?.label;
        const target = extractToolTarget(e.payload);
        const sourceRead = tool === "read_source" || tool === "read source";
        let result =
          e.payload?.text ||
          (e.payload?.artifact ? `wrote ${e.payload.artifact}` : "");
        if (sourceRead) {
          result = isError
            ? "Couldn’t read the reviewed source."
            : "Read reviewed source material.";
        }
        if (existing) {
          existing.state = isError ? "failed" : "completed";
          existing.result = result;
          if (target && !existing.target) existing.target = target;
          if (e.payload?.tool && !existing.tool) existing.tool = e.payload.tool;
        } else {
          const b = startBuilder();
          b.steps.push({
            id: `tool-${e.function_call_id || e.event_id}`,
            kind: "tool",
            label: e.payload?.tool || "Tool",
            ...(e.payload?.tool ? { tool: e.payload.tool } : {}),
            ...(target ? { target } : {}),
            state: isError ? "failed" : "completed",
            result,
          });
        }
        break;
      }
      case "authoring_activity": {
        const p = e.payload || {};
        if (p.event_type === "design_validation_progress") break;
        const line =
          p.event?.text ||
          readable(p.event?.tool || p.event_type || "activity");
        pushActivity(line, e.event_id);
        break;
      }
      case "stage_changed": {
        pushActivity(
          `Moved to ${readable(e.payload?.to || "")}`.trim(),
          e.event_id,
        );
        break;
      }
      case "turn_interrupted": {
        const b = startBuilder();
        b.steps.push({
          id: `int-${e.event_id}`,
          kind: "cancelled",
          text: "Stopped.",
        });
        break;
      }
      case "turn_completed": {
        if (e.payload?.outcome === "failed") {
          const b = startBuilder();
          b.steps.push({
            id: `fail-${e.event_id}`,
            kind: "error",
            text: "The turn failed.",
          });
        }
        break;
      }
      default:
        // turn_started / assistant_delta / checkpoint_committed / capability_changed:
        // not user-facing on the poll-parity path.
        break;
    }
  }

  const active = ACTIVE_CONVERSATION_STATES.has(conversation.state);
  const waiting =
    conversation.state === "waiting_for_user" || Boolean(blocking);
  if (!active || waiting) {
    // Not actively working (stopped, failed, or waiting on the user): nothing is
    // in flight, so no tool dot should keep pulsing. Finalize any lingering
    // "running" step across every turn (the last one is never ended otherwise).
    turns.forEach((t) => finalizeRunningSteps(t.steps));
  }

  turns.forEach((t, ti) => {
    // By its first step, not its place: older events add turns above it.
    if (!t.id) t.id = `turn-${t.steps?.[0]?.id ?? ti}`;
    (t.steps || []).forEach((s, si) => {
      if (!s.id) s.id = `${t.id}-s${si}`;
    });
  });

  return turns;
}

// Whether the agent has a turn in flight — used to derive the composer's brief
// busy state and the adaptive poll cadence.
export function conversationInFlight(conversation) {
  if (!conversation) return false;
  if (ACTIVE_CONVERSATION_STATES.has(conversation.state)) return true;
  const messages = Array.isArray(conversation.messages)
    ? conversation.messages
    : [];
  // A message a later finished reply came after has been handled, whatever state it was left in:
  // the server leaves the answer to a confirmation "delivered", which kept the chat in flight for
  // good, so the unsaved-changes bar never refreshed after the turn. A question the builder still
  // waits on is not such a reply: its turn is paused, not finished.
  const open = conversation.blocking_input?.message_id;
  const answered = (m) =>
    messages.some(
      (o) =>
        o.role === "assistant" &&
        o.state === "completed" &&
        (!open || o.message_id !== open) &&
        (o.sequence ?? 0) > (m.sequence ?? 0),
    );
  return messages.some(
    (m) => IN_FLIGHT_MESSAGE_STATES.has(m.state) && !answered(m),
  );
}

// A Stop the builder has not acted on yet. The server settles it when the turn
// ends, or fails it when the runtime died.
export function conversationStopping(conversation) {
  const messages = Array.isArray(conversation?.messages)
    ? conversation.messages
    : [];
  return messages.some(
    (m) =>
      m.payload?.command_kind === "interrupt" &&
      IN_FLIGHT_MESSAGE_STATES.has(m.state),
  );
}

// Whether the builder is waiting on the user — a question or confirmation that
// no message answers yet. Not "in flight", so callers that signal activity
// (the collapsed chat's rail dot) need this too, or they go quiet exactly when
// the user has to act.
export function conversationWaiting(conversation) {
  if (!conversation) return false;
  const blocking = conversation.blocking_input || null;
  if (!blocking) return conversation.state === "waiting_for_user";
  const messages = Array.isArray(conversation.messages)
    ? conversation.messages
    : [];
  return !messages.some((m) => m.reply_to === blocking.message_id);
}

// A turn paused on its unanswered blocking question, mirroring the server's
// `_awaiting_answer`. Its command stays "delivered" while it waits.
export function turnAwaitingAnswer(conversation) {
  if (!conversation) return false;
  const messages = Array.isArray(conversation.messages)
    ? conversation.messages
    : [];
  const asked = conversation.blocking_input?.message_id;
  return (
    conversation.state === "waiting_for_user" &&
    Boolean(asked) &&
    !messages.some((m) => m.role === "user" && m.reply_to === asked)
  );
}

/**
 * Whether this chat holds Save, mirroring the server's `_busy_conversation`:
 * - a turn paused on an unanswered blocking question (`_awaiting_answer`) is idle,
 *   though its command stays "delivered"; only a queued command still counts;
 * - once a reply to that question is queued or delivered, the turn is busy again;
 * - otherwise `_in_flight` (an open turn or an unacked command): an active state,
 *   a streaming reply, a queued user message, or a delivered one while the turn
 *   is still open; an acked message left "delivered" after the turn ends is idle;
 * - `_publish_pending` is the SAVE_GRACE_MS window after a turn completes, even
 *   with its question unanswered (`chatSaving` from useEnvironment); callers add it.
 */
export function draftsBlocked(conversation) {
  if (!conversation) return false;
  const messages = Array.isArray(conversation.messages)
    ? conversation.messages
    : [];
  if (turnAwaitingAnswer(conversation)) {
    return messages.some((m) => m.role === "user" && m.state === "queued");
  }
  if (ACTIVE_CONVERSATION_STATES.has(conversation.state)) return true;
  const paused = conversation.state === "waiting_for_user";
  return messages.some(
    (m) =>
      m.state === "streaming" ||
      (m.role === "user" &&
        (m.state === "queued" || (paused && m.state === "delivered"))),
  );
}

// Counts come from actual scenario boundaries, never an elapsed-time estimate.
export function designValidationProgress(conversation) {
  const events = conversation?.events || [];
  const latest = events
    .filter(
      (event) =>
        event.kind === "authoring_activity" &&
        event.payload?.event_type === "design_validation_progress",
    )
    .sort((a, b) => (b.sequence || 0) - (a.sequence || 0))[0];
  const progress = latest?.payload?.event;
  if (!progress) return null;
  const later = events.filter((event) => event.sequence > latest.sequence);
  if (later.some((event) => event.kind === "turn_started")) return null;
  if (
    later.some(
      (event) =>
        event.kind === "turn_interrupted" ||
        (event.kind === "turn_completed" &&
          event.payload?.outcome === "failed"),
    )
  ) {
    return { ...progress, state: "interrupted" };
  }
  return progress;
}
