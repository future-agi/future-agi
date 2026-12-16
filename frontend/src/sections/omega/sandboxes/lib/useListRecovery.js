import { useEffect, useRef, useState } from "react";
import { isCancelledError } from "@tanstack/react-query";

import { recoveryLegFor } from "../api/queries";
import { guardRecovery } from "./recoveryGuard";
import { materialIdentity } from "./recoveryRead";

const ISSUE = { issuedAt: 0, sequence: 0 };

/**
 * The list read's settled state as a recovery answer, or null when the read
 * has not confirmed anything the resolver may diagnose: still loading, a read
 * failure, or a response that did not pass the wire adapter (no `facts`).
 * `state` is a TanStack query result, or a refetch result of the same shape.
 */
export function listRecoveryAnswer(state, workspaceId) {
  if (!state) return null;
  let settlement = null;
  if (state.error)
    settlement = {
      kind: "error",
      error: state.error,
      settledAt: state.errorUpdatedAt,
    };
  else if (state.data)
    settlement = {
      kind: "success",
      data: state.data,
      settledAt: state.dataUpdatedAt,
    };
  if (!settlement) return null;
  const leg = recoveryLegFor("list", settlement);
  if (leg.kind !== "confirmed") return null;
  const answer = {
    scope: { workspaceId: workspaceId ?? null, kind: "list", recordId: null },
    generation: 1,
    issue: ISSUE,
    source: "read",
    primaryComponent: "list",
    checkedAt: Number.isFinite(settlement.settledAt)
      ? settlement.settledAt
      : null,
    wire: leg.wire,
    caps: leg.caps,
    offer: leg.offer,
    candidates: leg.candidates,
    cap: leg.cap,
  };
  answer.identity = materialIdentity(answer);
  // The server's explicit edit permission for the viewer projection. It is
  // not diagnosis evidence, so it stays out of the answer identity.
  const reported =
    settlement.kind === "success"
      ? settlement.data?.caps?.settings?.canEdit ?? settlement.data?.canEdit
      : undefined;
  answer.viewerCanEdit = typeof reported === "boolean" ? reported : null;
  return answer;
}

/**
 * The recovery answer for an install whose own edge confirms that no Omega
 * gateway runs there (`askOmegaInstall` "absent": a 200 `{ "live": false }`,
 * as on the documented Standalone install). With no gateway there is no
 * sandbox host either, so this is the deployment's confirmed "off" answer
 * with no reason: the resolver's no-host cause.
 */
export function absentInstallAnswer(checkedAt, workspaceId) {
  const answer = {
    scope: { workspaceId: workspaceId ?? null, kind: "list", recordId: null },
    generation: 1,
    issue: ISSUE,
    source: "read",
    primaryComponent: "list",
    checkedAt: Number.isFinite(checkedAt) ? checkedAt : null,
    wire: {
      operation: "list",
      origin: "http",
      status: 200,
      marker: "deployment-off",
      reason: { kind: "absent", family: null },
      message: { kind: "absent", family: null },
      reasonAuthority: "stock-or-absent",
      reasonFamily: null,
      diagnostic: null,
      record: null,
      settingsDenial: null,
      create: null,
      failure: null,
    },
    caps: null,
    offer: null,
    candidates: { ordinaryFormUsable: false, pairs: [], repairs: [] },
    cap: { visibleActiveCount: null, maxActiveSandboxes: null },
  };
  answer.identity = materialIdentity(answer);
  answer.viewerCanEdit = null;
  return answer;
}

/** The failure a list read reports when it confirms nothing. */
function readFailure(error) {
  const leg = recoveryLegFor("list", { kind: "error", error, settledAt: 0 });
  return leg.kind === "failed"
    ? leg.failure
    : { kind: "other", retryAfter: null };
}

/** Whether a recovery answer is the deployment's own "Sandboxes are off". */
export function isDeploymentOff(answer) {
  return answer?.wire?.marker === "deployment-off";
}

/**
 * The list read's last confirmed recovery answer, held through a poll, a
 * Check again in flight or a failed read (a failure is reported in the check
 * slot, never as a cause). A response the wire adapter did not confirm drops
 * it, as does a workspace switch.
 */
export function useHeldListAnswer(list, workspaceId) {
  const held = useRef(null);
  const fresh = listRecoveryAnswer(list, workspaceId);
  const prev = held.current;
  if (prev && prev.scope.workspaceId !== (workspaceId ?? null))
    held.current = null;
  // Only a confirmed answer replaces the held one; a same-answer poll keeps
  // the published time (and so the request text) unless the viewer's
  // permission changed. An unconfirmed response never supersedes it.
  if (
    fresh &&
    !(
      held.current &&
      held.current.identity === fresh.identity &&
      held.current.viewerCanEdit === fresh.viewerCanEdit
    )
  )
    held.current = fresh;
  return held.current;
}

/**
 * A self-owned recovery model (the Standalone install answer): the guarded
 * `resolveRecovery` model over the held answer, plus its own Check again and
 * its accepted result. The model passes through `guardRecovery`, the same
 * workspace, read and projection checks the list page's owner applies, so a
 * refused model is `{ model: null, fallback: true }` and enables nothing.
 *
 * Returns `{ model, fallback, evidence, checkAgain, checking, openedSetup,
 * setOpenedSetup }`.
 */
export function useListRecovery(list, answer, viewer, workspaceId, reread) {
  const [check, setCheck] = useState(null);
  const [checking, setChecking] = useState(false);
  const [openedSetup, setOpenedSetup] = useState(false);
  const ordinal = useRef({ second: null, count: 0 });
  const busy = useRef(false);
  const current = useRef(answer);
  current.current = answer;
  // A materially different answer retires the accepted check, so an old
  // result cannot reappear if the earlier cause comes back.
  const answerIdentity = answer?.identity ?? null;
  useEffect(() => {
    setCheck((prev) =>
      prev && !busy.current && prev.answerIdentity !== answerIdentity
        ? null
        : prev,
    );
  }, [answerIdentity]);

  const checkAgain = async () => {
    if (busy.current) return;
    busy.current = true;
    setChecking(true);
    const previousIdentity = current.current?.identity ?? null;
    // `reread` (the install check) resolves `{ answer }`, `{ failure }` or
    // `{ cancelled: true }`; by default the list is read again.
    const read =
      reread ??
      (async () => {
        let state;
        try {
          // Join a poll already in flight instead of cancelling it.
          state = await list.refetch({
            throwOnError: true,
            cancelRefetch: false,
          });
        } catch (error) {
          state = { error, errorUpdatedAt: Date.now() };
        }
        if (state?.error && isCancelledError(state.error))
          return { cancelled: true };
        const next = listRecoveryAnswer(state, workspaceId);
        return next ? { answer: next } : { failure: readFailure(state?.error) };
      });
    const result = await read();
    busy.current = false;
    setChecking(false);
    if (!result || result.cancelled) return;
    const completedAt = Date.now();
    const second = Math.floor(completedAt / 1000);
    if (ordinal.current.second === second) ordinal.current.count += 1;
    else ordinal.current = { second, count: 1 };
    const confirmed = result.answer ?? null;
    setCheck({
      component: "list",
      kind: confirmed ? "answer" : "failure",
      answerIdentity: confirmed ? confirmed.identity : previousIdentity,
      previousIdentity,
      completedAt,
      sameSecondOrdinal: ordinal.current.count,
      failure: confirmed
        ? null
        : result.failure ?? { kind: "other", retryAfter: null },
    });
  };

  const evidence = {
    scope: answer?.scope ?? {
      workspaceId: workspaceId ?? null,
      kind: "list",
      recordId: null,
    },
    generation: 1,
    component: "list",
    surface: "list",
    current: answer,
    held: null,
    check,
    interactions: {
      checking,
      hasStartedManualCheck: check !== null || checking,
      returnCheck: false,
      workspaceAdminDefined: false,
      bodyVisible: true,
      openedSetup,
    },
  };
  const { model, fallback } = guardRecovery(evidence, viewer);
  return {
    model,
    fallback,
    evidence,
    checkAgain,
    checking,
    openedSetup,
    setOpenedSetup,
  };
}
