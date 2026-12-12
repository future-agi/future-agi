function sameScope(a, b) {
  return (
    a?.workspaceId === b.workspaceId &&
    a?.kind === b.kind &&
    a?.recordId === b.recordId
  );
}

function sameKey(a, b) {
  return a.length === b.length && a.every((part, index) => part === b[index]);
}

function compareIssue(a, b) {
  return a.issuedAt - b.issuedAt || a.sequence - b.sequence;
}

function wantsSettings({ wire, caps }) {
  const field = caps?.createRefusal?.field;
  return (
    wire.marker !== "deployment-off" &&
    (field === "size" || field === "template")
  );
}

function terminalRecord(wire) {
  return wire.record === "private" || wire.record === "not-found";
}

function canonicalReason(wire) {
  return (
    (wire.reasonAuthority === "reason" || wire.reasonAuthority === "message") &&
    Boolean(wire.reasonFamily)
  );
}

function capClass({ visibleActiveCount: count, maxActiveSandboxes: max }) {
  if (
    !Number.isSafeInteger(count) ||
    count < 0 ||
    !Number.isSafeInteger(max) ||
    max < 0
  ) {
    return ["unproved"];
  }
  return count >= max ? ["reached", max] : ["below"];
}

function canonicalize(value) {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value === null || typeof value !== "object") return value;
  const keys = Object.keys(value).sort();
  return Object.fromEntries(keys.map((key) => [key, canonicalize(value[key])]));
}

export function materialIdentity({ wire, caps, offer, candidates, cap }) {
  const off = wire.marker === "deployment-off";
  const facts = {
    // On a confirmed off answer only a noncanonical 503 changes what the
    // status proves. For example, a canonical POST 409 and GET 200 can agree.
    status:
      !off || (wire.status === 503 && !canonicalReason(wire))
        ? wire.status
        : null,
    marker: wire.marker,
    reasonAuthority: wire.reasonAuthority,
    reasonFamily: wire.reasonFamily,
    diagnostic: wire.diagnostic,
    record: wire.record,
  };
  // An off or scoped record answer does not use ordinary list/Settings evidence.
  if (off || wire.operation === "record") {
    return JSON.stringify(canonicalize(facts));
  }
  return JSON.stringify(
    canonicalize({
      ...facts,
      caps,
      offer: offer && {
        offeredIds: offer.offeredIds,
        storedCount: offer.storedCount,
      },
      candidates: {
        ...candidates,
        repairs: candidates.repairs.map(
          ({ requiresEditEvidence, ...repair }) => repair,
        ),
      },
      cap: capClass(cap),
    }),
  );
}

function emptySnapshot(scope = null, generation = 0) {
  return {
    scope,
    generation,
    checking: false,
    hasStartedManualCheck: false,
    answer: null,
    check: null,
    failedSettingsFor: null,
    slot: "page",
  };
}

export function createRecoveryRead({ source, now, isMember }) {
  const listeners = new Set();
  const cancelledTickets = new WeakSet();
  let snapshot = emptySnapshot();
  let current = null;

  function publish(next) {
    snapshot = next;
    listeners.forEach((listener) => listener(next));
  }

  function cancel(ticket) {
    if (!cancelledTickets.has(ticket)) {
      cancelledTickets.add(ticket);
      ticket.cancel();
    }
  }

  function dispose() {
    const ctx = current;
    if (!ctx) return;
    current = null;
    ctx.unlisten();
    ctx.liveTickets.forEach(cancel);
  }

  function matches(ctx, ticket, leg) {
    return (
      ticket.generation === ctx.generation &&
      ticket.leg === leg &&
      sameKey(ticket.key, source.key(ctx.scope, leg))
    );
  }

  function watch(ctx, ticket) {
    let entry = ctx.tickets.get(ticket);
    if (!entry) {
      entry = { settled: false };
      ctx.tickets.set(ticket, entry);
      ctx.liveTickets.add(ticket);
      ticket.outcome.then(() => {
        entry.settled = true;
      });
      ticket.transportDone.then(() => ctx.liveTickets.delete(ticket));
    }
    return entry;
  }

  function eligible(ctx, attempt) {
    return (
      current === ctx &&
      // Do not publish from a ticket the post-promotion activation must drain.
      !(ctx.manual?.forceFresh && !ctx.manual.attempt) &&
      (!ctx.fence || compareIssue(attempt.issue, ctx.fence) > 0)
    );
  }

  function freshPending(ctx, ticket, leg) {
    return (
      ticket && matches(ctx, ticket, leg) && !ctx.tickets.get(ticket)?.settled
    );
  }

  function acceptedCheck(
    ctx,
    attempt,
    kind,
    completedAt,
    answerIdentity,
    failure = null,
  ) {
    const second = Math.floor(completedAt / 1000);
    ctx.ordinal = second === ctx.lastSecond ? ctx.ordinal + 1 : 1;
    ctx.lastSecond = second;
    return {
      component: attempt.secondary ? "creation" : ctx.scope.kind,
      issue: attempt.issue,
      kind,
      completedAt,
      previousIdentity: snapshot.answer?.identity ?? null,
      answerIdentity,
      sameSecondOrdinal: ctx.ordinal,
      failure,
    };
  }

  function accept(
    ctx,
    attempt,
    primary,
    settings,
    projection,
    retainedSettings,
  ) {
    const manual = ctx.manual?.attempt === attempt;
    if (
      manual ||
      (ctx.manual?.attempt &&
        compareIssue(ctx.manual.attempt.issue, attempt.issue) < 0)
    ) {
      ctx.manual = null;
    }
    ctx.fence = attempt.issue;
    ctx.retainedSettings = retainedSettings;
    const isTerminal = terminalRecord(primary.wire);
    const completedAt = manual ? now() : null;
    const answer = {
      scope: ctx.scope,
      generation: ctx.generation,
      issue: attempt.issue,
      source: "read",
      primaryComponent: ctx.scope.kind,
      checkedAt: manual
        ? completedAt
        : Math.max(primary.settledAt, settings?.settledAt ?? primary.settledAt),
      wire: primary.wire,
      ...projection,
    };
    answer.identity = materialIdentity(answer);
    const same = snapshot.answer?.identity === answer.identity;
    if (!manual && same) answer.checkedAt = snapshot.answer.checkedAt;
    const check = manual
      ? acceptedCheck(ctx, attempt, "answer", completedAt, answer.identity)
      : same
        ? snapshot.check
        : null;
    publish({
      ...snapshot,
      answer,
      check: isTerminal ? null : check,
      failedSettingsFor: null,
      checking: Boolean(ctx.manual),
    });
  }

  function finishWithoutAnswer(ctx, attempt, failure, requiredFor = null) {
    // A failed first join enables the legacy banner's retry, but is not a
    // confirmed answer or a manual check result. Keep it through the retry.
    const failedSettingsFor =
      requiredFor &&
      failure &&
      (!snapshot.answer || !wantsSettings(snapshot.answer))
        ? requiredFor
        : snapshot.failedSettingsFor;
    if (ctx.manual?.attempt !== attempt) {
      if (failedSettingsFor !== snapshot.failedSettingsFor)
        publish({ ...snapshot, failedSettingsFor });
      return;
    }
    ctx.manual = null;
    const check = failure
      ? acceptedCheck(
          ctx,
          attempt,
          "failure",
          now(),
          snapshot.answer?.identity ?? null,
          failure,
        )
      : null;
    publish({ ...snapshot, checking: false, check, failedSettingsFor });
  }

  async function requiredSettings(ctx, attempt) {
    const key = source.key(ctx.scope, "settings");
    while (eligible(ctx, attempt)) {
      if (attempt.secondary) return attempt.secondary.outcome;
      const pending = source.pending(key);
      if (!pending) {
        attempt.secondary = source.start(
          ctx.scope,
          ctx.generation,
          "settings",
          source.stamp(),
        );
      } else if (freshPending(ctx, pending, "settings")) {
        attempt.secondary = pending;
      } else {
        if (!matches(ctx, pending, "settings")) cancel(pending);
        await pending.transportDone;
        continue;
      }
      watch(ctx, attempt.secondary);
    }
    return null;
  }

  async function settle(ctx, attempt) {
    try {
      const primary = await attempt.primary.outcome;
      if (!eligible(ctx, attempt)) return;
      // A real primary failure wins without waiting for another leg.
      if (
        primary.kind === "failed" ||
        primary.kind === "possible-role-denial"
      ) {
        finishWithoutAnswer(ctx, attempt, primary.failure);
        return;
      }
      if (primary.kind === "cancelled") {
        const secondary = await attempt.secondary?.outcome;
        if (!eligible(ctx, attempt)) return;
        finishWithoutAnswer(
          ctx,
          attempt,
          secondary?.kind === "failed" ||
            secondary?.kind === "possible-role-denial"
            ? secondary.failure
            : null,
        );
        return;
      }

      let secondary = null;
      let retained = ctx.retainedSettings;
      let projection;
      if (ctx.scope.kind === "list") {
        if (wantsSettings(primary)) {
          attempt.awaitingSettings = true;
          secondary = await requiredSettings(ctx, attempt);
          if (!eligible(ctx, attempt)) return;
          let usableSettings = null;
          if (secondary.kind === "confirmed") {
            if (
              secondary.wire.status === 200 &&
              secondary.wire.marker !== "deployment-off"
            ) {
              usableSettings = secondary;
            }
          } else if (secondary.kind !== "possible-role-denial" || !isMember()) {
            finishWithoutAnswer(
              ctx,
              attempt,
              secondary.failure,
              primary.caps.createRefusal.field,
            );
            return;
          }
          // Expected denial (or incompatible Settings evidence) confirms only
          // the list caps. Do not carry an older offer through the fresh join.
          projection = source.combineList(primary, usableSettings);
          retained = projection.offer ? usableSettings : null;
        } else {
          // An actual list-only answer does not depend on incidental Settings work.
          attempt.secondary = null;
          const markerFree =
            primary.wire.marker === null && !primary.caps?.createRefusal;
          projection = source.combineList(
            primary,
            markerFree ? retained : null,
          );
          if (markerFree && !projection.offer) retained = null;
        }
      } else {
        const { caps, offer, candidates, cap } = primary;
        projection = { caps, offer, candidates, cap };
      }
      accept(ctx, attempt, primary, secondary, projection, retained);
    } finally {
      ctx.attempts.delete(attempt);
    }
  }

  function trackPrimary(ctx, ticket) {
    const entry = watch(ctx, ticket);
    if (entry.attempt) return entry.attempt;
    const knownRefusal =
      ctx.scope.kind === "list" &&
      snapshot.answer &&
      wantsSettings(snapshot.answer);
    const attempt = {
      issue: ticket.issue,
      primary: ticket,
      secondary: null,
      knownRefusal,
    };
    entry.attempt = attempt;
    if (knownRefusal) {
      const pending = source.pending(source.key(ctx.scope, "settings"));
      if (freshPending(ctx, pending, "settings")) {
        attempt.secondary = pending;
        watch(ctx, pending);
      }
    }
    ctx.attempts.add(attempt);
    void settle(ctx, attempt);
    return attempt;
  }

  function onPassive(ctx, ticket) {
    if (current !== ctx) return;
    if (matches(ctx, ticket, ctx.scope.kind)) {
      if (!ctx.fence || compareIssue(ticket.issue, ctx.fence) > 0)
        trackPrimary(ctx, ticket);
    } else if (ctx.scope.kind === "list" && matches(ctx, ticket, "settings")) {
      watch(ctx, ticket);
      // A known refusal may already have an enabled Settings observer. Reserve
      // its live leg so a real failure can survive a cancelled list sibling.
      ctx.attempts.forEach((attempt) => {
        if (
          attempt.knownRefusal &&
          !attempt.secondary &&
          eligible(ctx, attempt)
        ) {
          attempt.secondary = ticket;
        }
      });
    }
  }

  function enter(scope) {
    dispose();
    const ctx = {
      scope: { ...scope },
      generation: source.newGeneration(),
      liveTickets: new Set(),
      tickets: new WeakMap(),
      attempts: new Set(),
      unlisten: null,
      fence: null,
      retainedSettings: null,
      forceFresh: false,
      manual: null,
      lastSecond: null,
      ordinal: 0,
    };
    current = ctx;
    const next = emptySnapshot(ctx.scope, ctx.generation);
    snapshot = next;
    ctx.unlisten = source.listen(ctx.scope, ctx.generation, (ticket) =>
      onPassive(ctx, ticket),
    );
    publish(next);
    return ctx.generation;
  }

  function getPendingJoin(ctx) {
    // The primary transport may already be done while the list transaction is
    // still waiting for Settings. Adopt the join, not a completed ticket by itself.
    let latest = null;
    for (const attempt of ctx.attempts) {
      if (
        attempt.awaitingSettings &&
        eligible(ctx, attempt) &&
        !ctx.tickets.get(attempt.secondary)?.settled &&
        (!latest || compareIssue(attempt.issue, latest.issue) > 0)
      ) {
        latest = attempt;
      }
    }
    return latest;
  }

  function pendingListJoin() {
    const ctx = current;
    if (ctx?.scope.kind !== "list" || ctx.manual || ctx.forceFresh) return null;
    const join = getPendingJoin(ctx);
    if (
      !join?.secondary ||
      join.secondary !== source.pending(source.key(ctx.scope, "settings"))
    )
      return null;
    const pending = source.pending(source.key(ctx.scope, "list"));
    if (
      freshPending(ctx, pending, "list") &&
      compareIssue(pending.issue, join.issue) > 0
    )
      return null;
    // Observe the existing passive pair without producing an owner check
    // result. Until 2D, the banner owns the result for its own activation.
    return [join.primary, join.secondary];
  }

  async function runManual(ctx, activation) {
    const leg = ctx.scope.kind;
    const key = source.key(ctx.scope, leg);
    while (current === ctx && ctx.manual === activation) {
      const pending = source.pending(key);
      if (!activation.forceFresh) {
        const join = getPendingJoin(ctx);
        if (
          freshPending(ctx, pending, leg) &&
          (!ctx.fence || compareIssue(pending.issue, ctx.fence) > 0) &&
          (!join || compareIssue(pending.issue, join.issue) > 0)
        ) {
          activation.attempt = trackPrimary(ctx, pending);
          return;
        }
        if (join) {
          activation.attempt = join;
          return;
        }
      }
      if (!pending) {
        const ticket = source.start(
          ctx.scope,
          ctx.generation,
          leg,
          source.stamp(),
        );
        activation.attempt = trackPrimary(ctx, ticket);
        return;
      }
      if (!matches(ctx, pending, leg)) cancel(pending);
      // An ended observer does not free the key while transport is still live.
      await pending.transportDone;
    }
  }

  function checkAgain(component) {
    const ctx = current;
    if (
      !ctx ||
      ctx.manual ||
      (component !== ctx.scope.kind &&
        !(component === "creation" && ctx.scope.kind === "list"))
    )
      return;
    const activation = { attempt: null, forceFresh: ctx.forceFresh };
    ctx.manual = activation;
    ctx.forceFresh = false;
    publish({
      ...snapshot,
      checking: true,
      hasStartedManualCheck: true,
      check: null,
    });
    void runManual(ctx, activation);
  }

  function promoteCreateBlock({ scope, generation, wire }) {
    const ctx = current;
    if (
      ctx?.scope.kind !== "list" ||
      snapshot.slot !== "drawer" ||
      generation !== ctx.generation ||
      !sameScope(scope, ctx.scope) ||
      wire?.operation !== "create" ||
      wire.create !== "full-scope" ||
      wire.origin !== "http" ||
      (wire.status !== 409 && wire.status !== 503) ||
      wire.marker !== "deployment-off" ||
      !canonicalReason(wire)
    )
      return false;
    const issue = source.stamp();
    ctx.fence = issue;
    ctx.manual = null;
    ctx.forceFresh = true;
    const time = now();
    const answer = {
      scope: ctx.scope,
      generation,
      issue,
      source: "create",
      primaryComponent: "list",
      checkedAt: Number.isFinite(time) ? time : null,
      wire,
      caps: null,
      offer: null,
      candidates: { ordinaryFormUsable: false, pairs: [], repairs: [] },
      cap: { visibleActiveCount: null, maxActiveSandboxes: null },
    };
    answer.identity = materialIdentity(answer);
    publish({ ...snapshot, answer, check: null, checking: false });
    return true;
  }

  return {
    enter,
    getSnapshot: () => snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    checkAgain,
    pendingListJoin,
    setDrawerOpen(open) {
      if (current?.scope.kind !== "list") return;
      const slot = open ? "drawer" : "page";
      if (slot !== snapshot.slot) publish({ ...snapshot, slot });
    },
    promoteCreateBlock,
    dispose,
  };
}
