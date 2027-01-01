// The live builder chat for the environment workspace.
//
// Reads the hosted conversation off the SAME ["harness-job", id] react-query poll
// the workspace already runs (react-query dedupes to one network request), projects
// its messages + events into the BuilderConsole turn/step model, and posts user
// turns back through POST …/conversation/messages/. Poll parity, not streaming:
// assistant_delta is ignored; a whole assistant_message renders on the next poll,
// with a "working" cue in between (the orbit around the composer's Stop button).
//
// The return shape { turns, running, send } is unchanged so BuilderConsole and
// BuildingStage stay untouched; `frozen`, `frozenReason` and `stop` are additive.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient, useMutation } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { getApiErrorData, getApiErrorText } from "src/utils/apiError";
import { apiPath } from "src/api/contracts/api-surface";
import {
  sendHarnessConversationMessage,
  harnessIdempotencyKey,
} from "src/api/harness/harness";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { useChatRead, useOpenChatAt } from "./chatHistory";
import { useHarnessJob } from "./environment";
import {
  isVersioningDisabled,
  nudgesKey,
  refreshFollowers,
  useDrafts,
  useNudges,
} from "./versions";
import { useNudgeActions } from "./nudgeActions";
import {
  SECRET_VAR_NAME_RE,
  isTrustedBuildQuestionPayload,
  projectConversation,
  conversationInFlight,
  conversationStopping,
  conversationWaiting,
  draftsBlocked,
  turnAwaitingAnswer,
} from "./conversationProjection";

const NO_WORKSPACE =
  "This run has no saved workspace to restore, so chat isn't available.";
const NOT_A_HARNESS_ENV = "Chat connects once this environment is built.";
const DEFAULT_BUILD_IN_PROGRESS_NOTICE =
  "You can chat again once the build finishes. Answer the question above or stop the build.";

const buildQuestionSecretPath = (jobId, questionId) =>
  `${apiPath("/simulate/api/harness-jobs/{id}/", { id: jobId })}build-questions/${encodeURIComponent(String(questionId))}/secret/`;

/**
 * Submit a secret build-question answer straight to the dedicated secret endpoint.
 * Never persists the value in React state, query/mutation caches, or logs.
 */
export async function answerBuildQuestionSecret(jobId, questionId, value) {
  if (!jobId || !questionId) {
    throw new Error("Missing job or question identifier.");
  }
  const response = await axios.post(
    buildQuestionSecretPath(jobId, questionId),
    { value },
  );
  return response?.data;
}

function isSecretBuildQuestion(item) {
  return (
    isTrustedBuildQuestionPayload(item) &&
    item.type === "supply_missing_env_var" &&
    (Boolean(item.secret) ||
      SECRET_VAR_NAME_RE.test(String(item.subject || "")))
  );
}

function allowedOptionTokens(options) {
  const allowed = new Set();
  for (const opt of Array.isArray(options) ? options : []) {
    if (typeof opt === "string") {
      allowed.add(opt);
    } else if (opt && typeof opt === "object") {
      if (opt.label != null) allowed.add(String(opt.label));
      if (opt.value != null) allowed.add(String(opt.value));
    }
  }
  return allowed;
}

// Match a ", "-joined multi-select string against exact option tokens without
// splitting option labels that themselves contain commas (e.g. "Yes, keep it").
function matchesJoinedOptions(text, allowedList) {
  if (!text) return false;
  const memo = new Map();
  const canMatchFrom = (pos) => {
    if (pos === text.length) return true;
    if (memo.has(pos)) return memo.get(pos);
    for (const token of allowedList) {
      if (!token) continue;
      if (!text.startsWith(token, pos)) continue;
      const next = pos + token.length;
      if (next === text.length) {
        memo.set(pos, true);
        return true;
      }
      if (text.startsWith(", ", next) && canMatchFrom(next + 2)) {
        memo.set(pos, true);
        return true;
      }
    }
    memo.set(pos, false);
    return false;
  };
  return canMatchFrom(0);
}

function isAllowedOptionAnswer(content, open, selectedOptions) {
  const options = Array.isArray(open?.options) ? open.options : [];
  if (!options.length) return true;
  const allowed = allowedOptionTokens(options);
  if (Array.isArray(selectedOptions)) {
    return (
      selectedOptions.length > 0 &&
      selectedOptions.every((one) => allowed.has(String(one)))
    );
  }
  if (allowed.has(content)) return true;
  const multi = Boolean(open.multi ?? open.multi_select ?? open.multiSelect);
  if (multi) {
    return matchesJoinedOptions(content, [...allowed]);
  }
  return false;
}

function isBuildInProgressError(err) {
  const { error, code } = getApiErrorData(err);
  return (error || code) === "build_in_progress";
}

// A harness-origin env carries the job id as env.id (env.id === job.job_id). Only
// those have a live ALK conversation; template/adopted client envs have none.
const jobIdFor = (env, source) =>
  source === "harness" || env?.origin === "harness" ? env?.id : null;

// The three readers must be stable functions, or `send` changes on every render.
export function useWorkspaceChat(
  env,
  { source, getBuilderMode, getScenarioSelection, clearScenarioSelection },
) {
  const jobId = jobIdFor(env, source);
  const queryClient = useQueryClient();

  const jobQuery = useHarnessJob(jobId, { enabled: Boolean(jobId) });
  const conversation = jobQuery.data?.conversation ?? null;

  // Keep the latest conversation/jobId in refs so `send` stays referentially
  // stable — the projected turns are memoised, and an unstable `send` would defeat
  // the memo (BuilderConsole autoscrolls on a new turns reference).
  const conversationRef = useRef(conversation);
  conversationRef.current = conversation;
  const jobIdRef = useRef(jobId);
  jobIdRef.current = jobId;

  // Optimistic user turns held only while their POST is in flight — BuilderConsole
  // clears the draft before onSend, so without this the text vanishes until the
  // 202 returns the persisted message.
  const [pending, setPending] = useState([]);
  // Inline notice surfaced when the server returns 409 build_in_progress.
  const [buildInProgressNotice, setBuildInProgressNotice] = useState(null);

  useEffect(() => {
    setBuildInProgressNotice(null);
  }, [jobId]);

  const mutation = useMutation({
    mutationFn: ({ id, payload }) =>
      sendHarnessConversationMessage(id, payload),
    onSuccess: async (value, { id, requestId }) => {
      setBuildInProgressNotice(null);
      setPending((prev) => prev.filter((p) => p.id !== requestId));
      if (!value) return;
      // Key off the job that SUBMITTED this send, not the currently-mounted one:
      // if the workspace navigated to another env mid-flight, `jobIdRef.current`
      // now points at it and we'd write this conversation into the wrong cache.
      const key = harnessJobKeys.detail(id);
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueryData(key, (prev) =>
        prev ? { ...prev, conversation: value } : prev,
      );
    },
    onError: (err, { requestId }) => {
      const buildBlocked = isBuildInProgressError(err);
      const notice = buildBlocked
        ? getApiErrorText(err) || DEFAULT_BUILD_IN_PROGRESS_NOTICE
        : null;
      if (buildBlocked) {
        setBuildInProgressNotice(notice);
      }
      // Surface the backend's structured error ({message, retryable}) and keep the
      // pending message as a retryable failed bubble so the user's draft isn't lost;
      // the axios interceptor spreads the response body onto the rejected error.
      setPending((prev) =>
        prev.map((p) =>
          p.id === requestId
            ? {
                ...p,
                failed: true,
                errorMessage: notice || err?.message,
                retryable: buildBlocked ? true : err?.retryable !== false,
              }
            : p,
        ),
      );
    },
  });
  // react-query's `mutate` is stable across renders (unlike the mutation object),
  // so depending on it keeps `send`/`stop` stable and preserves the turns memo.
  const { mutate } = mutation;

  const send = useCallback(
    /**
     * @param {string} text
     * @param {object & { selectedOptions?: string[] }} [options] The composer passes its files here; this reads only the options.
     */
    (text, { selectedOptions } = {}) => {
      const content = (text || "").trim();
      const id = jobIdRef.current;
      if (!content || !id) return;

      // A blocking question turns the next message into a reply — but only while
      // it is genuinely open. If a message already answers it (the reply hasn't
      // been processed by the agent yet, so blocking_input is still set), send a
      // fresh user_message instead: the backend 409s a second reply to an
      // already-answered question ("reply_to does not identify the open question").
      const conv = conversationRef.current;
      const blocking = conv?.blocking_input || null;
      const answered =
        blocking &&
        (conv?.messages || []).some((m) => m.reply_to === blocking.message_id);
      const open = blocking && !answered ? blocking : null;
      // Secret build questions must go through answerBuildQuestionSecret so the
      // secret never enters message rows, optimistic state, or query caches.
      if (isSecretBuildQuestion(open)) return;
      // Enforce options_only client-side as well: refuse free text that isn't an offered option.
      if (
        open?.options_only &&
        !isAllowedOptionAnswer(content, open, selectedOptions)
      ) {
        return;
      }
      const kind = open
        ? open.kind === "confirmation_requested"
          ? "approval"
          : "user_response"
        : "user_message";
      const replyTo = open ? open.message_id : null;

      // A message sent with scenario rows selected is a bulk edit against exactly
      // those rows; snapshot and clear so the "Editing N scenarios" chip drops.
      const selection = getScenarioSelection();
      const scenarioIds = selection?.ids?.length ? selection.ids : undefined;
      if (scenarioIds) clearScenarioSelection();

      const requestId = harnessIdempotencyKey();
      // Snapshot the exact command so Retry replays THIS payload and id — the
      // selection has already been cleared and the blocking question may have
      // moved on, so re-deriving it on retry would change the scope and mint a
      // new client_request_id, defeating server-side deduplication.
      const isMultiReply = Boolean(
        open &&
          Array.isArray(selectedOptions) &&
          (open.multi || open.multi_select || open.multiSelect),
      );
      const variables = {
        id,
        requestId,
        payload: {
          content,
          client_request_id: requestId,
          kind,
          ...(replyTo ? { reply_to: replyTo } : {}),
          payload: {
            mode: getBuilderMode(),
            ...(scenarioIds ? { scenario_ids: scenarioIds } : {}),
            ...(isMultiReply
              ? { values: selectedOptions, selected: selectedOptions }
              : {}),
          },
        },
      };
      setPending((prev) => [
        ...prev,
        {
          id: requestId,
          text: content,
          // Session replay keeps only an empty box for an environment value.
          replayBlocked: open?.type === "supply_missing_env_var",
          variables,
        },
      ]);
      mutate(variables);
    },
    [mutate, getBuilderMode, getScenarioSelection, clearScenarioSelection],
  );

  const olderEvents = useChatRead("events", jobId, conversation);
  const olderMessages = useChatRead("messages", jobId, conversation);
  const earlierAround = useChatRead("earlier", jobId, conversation);
  const laterAround = useChatRead("later", jobId, conversation);
  const openAt = useOpenChatAt(jobId, conversation);
  const historyReads = useMemo(
    () => ({
      "older-events": olderEvents,
      "older-messages": olderMessages,
      "older-around": earlierAround,
      gap: laterAround,
    }),
    [olderEvents, olderMessages, earlierAround, laterAround],
  );

  const interrupt = useCallback(() => {
    const id = jobIdRef.current;
    if (!id) return;
    const requestId = harnessIdempotencyKey();
    // Soft interrupt of the current turn — distinct from cancelling the job.
    // `content` must be non-blank (the serializer rejects an empty string); the
    // interrupt kind is what the backend acts on, not the text.
    mutate({
      id,
      requestId,
      payload: {
        content: "Stop",
        client_request_id: requestId,
        kind: "interrupt",
        payload: {},
      },
    });
  }, [mutate]);

  // The nudges the chat's system cards show; the same answer serves both
  // the card and the Agents panel.
  const versioningEnabled = Boolean(env?.versioning?.enabled);
  const nudgesEnabled = env?.versioning?.nudges_enabled !== false;
  const nudgesQuery = useNudges(jobId, {
    enabled: Boolean(jobId) && versioningEnabled,
  });
  // A failed poll keeps the last list; only versioning switched off drops it.
  const nudges =
    versioningEnabled &&
    nudgesQuery.data &&
    !isVersioningDisabled(nudgesQuery.error)
      ? nudgesQuery.data
      : null;
  const nudgeActions = useNudgeActions(jobId);
  const {
    rebuild: rebuildNudge,
    skip: skipNudge,
    markChange: markNudgeChange,
    stop: stopNudgeById,
    reset: resetNudgeActions,
    flagsFor,
  } = nudgeActions;
  // The rebuild card notes the piece's open draft.
  const { data: drafts } = useDrafts(jobId, {
    enabled: Boolean(jobId) && versioningEnabled,
  });

  // The queued or running rebuild. Stop in the composer stops it while it
  // runs; an interrupt would only reach the builder as its next command.
  const active = nudges?.active || null;
  const activeId = active?.id;
  const activeRunning = active?.state === "running";
  const inFlight = conversationInFlight(conversation);
  // A turn paused on a question is not working, so Stop goes to the rebuild.
  const awaiting = turnAwaitingAnswer(conversation);
  // Its builder message for this attempt was sent: the turn in flight is the
  // rebuild's. An earlier attempt's message stays in the chat.
  // TODO: match on the nudge's command_message_id once the item exposes it.
  const dispatched = Boolean(
    activeId &&
      (conversation?.messages || []).some(
        (m) =>
          m.payload?.command_kind === "nudge" &&
          m.payload?.nudge_id === activeId &&
          new Date(m.created_at) >= new Date(active.answeredAt),
      ),
  );
  // Stop goes to the rebuild unless a turn of its own is working ahead of it,
  // including an answered question's turn.
  const stopsRebuild =
    Boolean(activeId) && (activeRunning || dispatched || awaiting || !inFlight);
  const answerBuildSecret = useCallback(
    async (questionId, value) => {
      const id = jobIdRef.current;
      if (!id || !questionId) return null;
      const result = await answerBuildQuestionSecret(id, questionId, value);
      await queryClient.invalidateQueries({
        queryKey: harnessJobKeys.detail(id),
      });
      return result;
    },
    [queryClient],
  );

  const stop = useCallback(() => {
    if (stopsRebuild) stopNudgeById(activeId);
    else interrupt();
  }, [stopsRebuild, activeId, stopNudgeById, interrupt]);

  // A card whose nudge isn't listed yet asks for the list again; a nudge
  // without its card, or one whose state moved, asks for the conversation
  // again, since the job poll stops at a terminal stage. Each once.
  const askedForNudge = useRef(new Set());
  const askedForCard = useRef(new Set());
  const seenStates = useRef({});
  useEffect(() => {
    if (!nudges || !conversation) return;
    const messages = Array.isArray(conversation.messages)
      ? conversation.messages
      : [];
    const cards = new Set(
      messages
        .filter((m) => m.role === "system" && m.payload?.nudge_id)
        .map((m) => m.payload.nudge_id),
    );
    const unlisted = [...cards].filter(
      (id) => !nudges.byId[id] && !askedForNudge.current.has(id),
    );
    if (unlisted.length) {
      unlisted.forEach((id) => askedForNudge.current.add(id));
      queryClient.invalidateQueries({ queryKey: nudgesKey(jobId) });
    }
    let refetchJob = false;
    let moved = false;
    nudges.list.forEach((nudge) => {
      const before = seenStates.current[nudge.id];
      if (before !== undefined && before !== nudge.state) moved = true;
      seenStates.current[nudge.id] = nudge.state;
      if (!cards.has(nudge.id) && !askedForCard.current.has(nudge.id)) {
        askedForCard.current.add(nudge.id);
        refetchJob = true;
      }
    });
    // A state change moves what follows the defaults and the drafts too.
    if (moved) refreshFollowers(queryClient, jobId);
    else if (refetchJob) {
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(jobId) });
    }
  }, [nudges, conversation, jobId, queryClient]);

  const turns = useMemo(() => {
    const projected = projectConversation(conversation);
    // Attach the reply callback to open `ask` steps (the projector stays pure).
    // A resolved question renders its summary from props, so it needs no handler.
    return projected.map((turn) => {
      if (turn.role === "history") {
        const { loading, failed, load } = historyReads[turn.id];
        return {
          ...turn,
          loading,
          failed,
          onLoad: load,
          ...(turn.id === "older-messages" && openAt),
        };
      }
      if (turn.role === "system" && turn.kind === "nudge") {
        if (!nudges) return turn;
        const nudge = nudges.byId[turn.nudgeId];
        const flags = flagsFor(turn.nudgeId);
        return {
          ...turn,
          nudge,
          nudgesEnabled,
          draft: nudge ? drafts?.[nudge.target] || null : null,
          onRebuild: () => rebuildNudge(turn.nudgeId),
          onSkipNudge: () => skipNudge(turn.nudgeId),
          onMarkChange: (changeKind) =>
            markNudgeChange(turn.nudgeId, changeKind),
          onStopNudge: () => stopNudgeById(turn.nudgeId),
          answering: flags.answering,
          rebuilding: flags.rebuilding,
          stopping: flags.stopping,
          skipped: flags.settled,
          // Focused once: a remounted card leaves focus where it is.
          onSkippedFocused: resetNudgeActions,
          error: flags.error,
        };
      }
      if (
        turn.role !== "builder" ||
        !turn.steps?.some((s) => s.kind === "ask" && !s.resolved)
      ) {
        return turn;
      }
      return {
        ...turn,
        steps: turn.steps.map((step) => {
          if (step.kind !== "ask" || step.resolved) return step;
          const isBuild =
            isTrustedBuildQuestionPayload(step.blockingInput) ||
            isTrustedBuildQuestionPayload(step.question);
          if (isBuild) {
            const q = step.blockingInput || step.question;
            return {
              ...step,
              onAnswer: async (value) => {
                const selectedOptions = Array.isArray(value)
                  ? value.map((v) => String(v))
                  : [String(value ?? "")];
                const formatted = selectedOptions.join(", ");
                if (
                  q?.options_only &&
                  !isAllowedOptionAnswer(formatted, q, selectedOptions)
                ) {
                  return;
                }
                send(formatted, { selectedOptions });
              },
              onAnswerSecret: (value) =>
                answerBuildSecret(q?.question_id, value),
              onStop: stop,
            };
          }
          return {
            ...step,
            onSubmit: (answers) => {
              const list = Array.isArray(answers) ? answers : [];
              const filtered = step.question?.optionsOnly
                ? list.filter((ans) =>
                    allowedOptionTokens(step.question?.options).has(
                      String(ans),
                    ),
                  )
                : list;
              if (!filtered.length) return;
              send(filtered.join(", "), { selectedOptions: filtered });
            },
          };
        }),
      };
    });
  }, [
    conversation,
    send,
    stop,
    answerBuildSecret,
    nudges,
    nudgesEnabled,
    drafts,
    rebuildNudge,
    skipNudge,
    markNudgeChange,
    stopNudgeById,
    flagsFor,
    resetNudgeActions,
    historyReads,
    openAt,
  ]);

  // Retry a failed send by replaying its original variables (same payload, same
  // client_request_id) rather than composing a fresh send from current state.
  const retry = useCallback(
    (marker) => {
      if (!marker?.variables) return;
      setPending((prev) =>
        prev.map((p) =>
          p.id === marker.id
            ? {
                ...p,
                failed: false,
                errorMessage: undefined,
                retryable: undefined,
              }
            : p,
        ),
      );
      mutate(marker.variables);
    },
    [mutate],
  );

  // Optimistic user turns (+ any failed-send markers) tack onto the end.
  const withPending = useMemo(() => {
    if (!pending.length) return turns;
    const extra = pending.flatMap((p) =>
      p.failed
        ? [
            {
              id: `${p.id}-u`,
              role: "user",
              text: p.text,
              replayBlocked: p.replayBlocked,
            },
            {
              id: `${p.id}-e`,
              role: "builder",
              steps: [
                {
                  id: `${p.id}-es`,
                  kind: "error",
                  text: p.errorMessage || "Couldn't send that message.",
                  onRetry: p.retryable ? () => retry(p) : undefined,
                },
              ],
            },
          ]
        : [
            {
              id: `${p.id}-u`,
              role: "user",
              text: p.text,
              replayBlocked: p.replayBlocked,
            },
          ],
    );
    return [...turns, ...extra];
  }, [turns, pending, retry]);

  // `running` blocks the composer only for the brief POST round-trip, so the user
  // can still interject while the agent works autonomously.
  const running = mutation.isPending;

  // A live job always accepts messages (they queue until its sandbox can run chat), so
  // only a finished run with no saved workspace is unavailable; its send 409s for good.
  const runtimeUnavailable = conversation
    ? conversation.runtime?.available === false
    : false;
  const frozen = !jobId || runtimeUnavailable;
  const frozenReason = !jobId
    ? NOT_A_HARNESS_ENV
    : runtimeUnavailable
      ? NO_WORKSPACE
      : undefined;

  return {
    turns: withPending,
    running,
    send,
    stop,
    frozen,
    frozenReason,
    // Permanently closed (no saved workspace to restore) — never unfreezes, so the composer stays disabled.
    unavailable: runtimeUnavailable,
    inFlight,
    // Stop interrupts the turn, or stops the queued or running rebuild. A turn paused on the person's answer, as the
    // server says (waiting_for_user), runs nothing to stop.
    canStop: (inFlight && !awaiting) || Boolean(active),
    // The working indicator: a turn in flight or a running rebuild, not one
    // that only waits.
    working: (inFlight && !awaiting) || activeRunning,
    // A Stop is on its way, for the rebuild or for the builder's turn.
    stopping: nudgeActions.stopping || conversationStopping(conversation),
    // A queued or running rebuild holds the drafts' Save and Discard.
    rebuildHold: Boolean(active),
    // A question or confirmation is open and the user can still answer it. A
    // frozen chat (job ended without a saved workspace, conversation retired)
    // can keep an open question on the backend, but there is nothing to do.
    waiting: !frozen && conversationWaiting(conversation),
    // The open question takes only one of its options, as the server serves it: free text is not an answer.
    answerWithOptions:
      !frozen &&
      conversationWaiting(conversation) &&
      Boolean(
        conversation?.blocking_input?.options_only ||
          isTrustedBuildQuestionPayload(conversation?.blocking_input),
      ),
    answerBuildSecret,
    buildInProgressNotice,
    // The chat holds Save (see draftsBlocked).
    draftsBlocked: draftsBlocked(conversation),
    // A nudge waits for an answer: the collapsed chat shows its dot.
    nudgePending: Boolean(nudges?.pendingEnvironment || nudges?.pendingSuite),
  };
}
