import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createRecoveryRead } from "../lib/recoveryRead";

const epoch = Date.UTC(2026, 10, 27, 14, 32, 15);
const list = { workspaceId: "ws_example", kind: "list", recordId: null };
const settings = { ...list, kind: "settings" };
const record = { ...list, kind: "record", recordId: "sbx_example" };

const emptyCaps = {
  createRefusal: null,
  sizes: [],
  templates: [],
  defaultSizeId: null,
  defaultTemplateId: null,
};
const noCandidates = { ordinaryFormUsable: false, pairs: [], repairs: [] };
const item = (id, label, patch = {}) => ({
  id,
  label,
  available: true,
  refusedBy: null,
  minimumSizeId: null,
  findings: [],
  ...patch,
});
const small = item("small", "Small");
const large = item("large", "Large", { available: false, refusedBy: "host" });
const base = item("base", "Base", { minimumSizeId: small.id });
const ordinaryCaps = {
  ...emptyCaps,
  sizes: [small],
  templates: [base],
  defaultSizeId: small.id,
  defaultTemplateId: base.id,
};
const ordinaryCandidates = {
  ...noCandidates,
  ordinaryFormUsable: true,
  pairs: [
    { sizeId: small.id, templateId: base.id, fit: "verified", formValid: true },
  ],
};
const cap = { visibleActiveCount: 0, maxActiveSandboxes: 3 };
const offer = {
  offeredIds: { size: ["large"], template: ["base"] },
  storedCount: { size: 1, template: 1 },
  requiresEdit: true,
};
const absent = { kind: "absent", family: null };
const wire = (operation, patch = {}) => ({
  operation,
  origin: "http",
  status: 200,
  marker: null,
  reason: absent,
  message: absent,
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: null,
  settingsDenial: null,
  create: null,
  failure: null,
  ...patch,
});
const confirmed = (operation, patch = {}) => ({
  kind: "confirmed",
  wire: wire(operation, { record: operation === "record" ? "opened" : null }),
  caps: operation === "record" ? null : ordinaryCaps,
  offer: null,
  candidates: operation === "list" ? ordinaryCandidates : noCandidates,
  cap,
  ...patch,
});
const refusal = (field) => ({
  field,
  code: field === "deployment" ? "sandboxes_unavailable" : "other",
  full: true,
  templateBlock: null,
  findings: [],
});
const hostOff = (operation = "list") =>
  confirmed(operation, {
    wire: wire(operation, {
      status: operation === "record" ? 409 : 200,
      marker: "deployment-off",
      reasonAuthority: "stock-or-absent",
    }),
    caps:
      operation === "record"
        ? null
        : { ...emptyCaps, createRefusal: refusal("deployment") },
  });
const sizeBlock = confirmed("list", {
  wire: wire("list", { marker: "other-create-refusal" }),
  caps: {
    ...emptyCaps,
    sizes: [{ ...small, available: false, refusedBy: "workspace" }, large],
    templates: [base],
    defaultTemplateId: base.id,
    createRefusal: refusal("size"),
  },
  candidates: noCandidates,
});
const settingsOffer = confirmed("settings", { offer });
const service = confirmed("list", {
  wire: wire("list", {
    status: 503,
    marker: "deployment-off",
    reasonAuthority: "unresolved",
    message: { kind: "masked", family: null },
    diagnostic: { status: 503, version: "1.2.3", redactedMessage: true },
  }),
  caps: null,
});
const upgrade = (operation) =>
  wire(operation, {
    status: 409,
    marker: "deployment-off",
    reason: { kind: "canonical", family: "upgrade" },
    reasonAuthority: "reason",
    reasonFamily: "upgrade",
    create: operation === "create" ? "full-scope" : null,
  });
const failure = (kind) => ({ kind, retryAfter: null });
const failed = (kind) => ({ kind: "failed", failure: failure(kind) });
const cancelled = { kind: "cancelled" };
const denied = {
  kind: "possible-role-denial",
  wire: wire("settings", {
    status: 403,
    settingsDenial: "possible-role-denial",
  }),
  failure: failure("other"),
};
const terminal = (kind) =>
  confirmed("record", {
    wire: wire("record", {
      status: kind === "private" ? 403 : 404,
      record: kind,
    }),
  });

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};
// Let promise chains (including a staged leg or a transport drain) run to idle.
// All outcomes and timestamps are supplied explicitly by the test.
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const scopeKey = ({ workspaceId, kind, recordId }) =>
  JSON.stringify([workspaceId, kind, recordId]);
const queryKey = ({ workspaceId, recordId }, leg) => [
  "omega-sandboxes",
  workspaceId,
  ...(leg === "record" ? ["sandbox", recordId] : [leg]),
];

let directFetch;
let owners;

beforeEach(() => {
  owners = new Set();
  directFetch = vi.fn(() => {
    throw new Error("Reads must use the controlled source");
  });
  vi.stubGlobal("fetch", directFetch);
});

afterEach(() => {
  owners.forEach((owner) => owner.dispose());
  vi.unstubAllGlobals();
  expect(directFetch).not.toHaveBeenCalled();
});

function fixture(scope = list, { member = false } = {}) {
  let time = epoch - 5000;
  let sequence = 0;
  let generation = 0;
  let id = 0;
  let isMember = member;
  const flights = new Map();
  const listeners = new Set();
  const requests = [];
  const starts = [];

  function issueTicket(target, gen, leg, issue, fetchStatus, origin) {
    const key = queryKey(target, leg);
    const token = JSON.stringify(key);
    // Assert against overlapping transport, even after observer cancellation.
    expect(flights.has(token)).toBe(false);
    const outcome = deferred();
    const done = deferred();
    const send = () => requests.push({ method: "GET", key });
    const ticket = {
      id: ++id,
      key,
      leg,
      generation: gen,
      issue,
      fetchStatus,
      outcome: outcome.promise,
      transportDone: done.promise,
      // Request cancellation, but let tests decide when the observer and wire end.
      cancel: vi.fn(),
      send,
      deliver(result, settledAt = time) {
        outcome.resolve({ ...result, settledAt });
      },
      endTransport() {
        if (flights.get(token) === ticket) flights.delete(token);
        done.resolve();
      },
      finish(result) {
        ticket.endTransport();
        ticket.deliver(result);
      },
    };
    starts.push({ leg, origin });
    flights.set(token, ticket);
    if (fetchStatus === "fetching") send();
    return ticket;
  }

  const source = {
    key: queryKey,
    newGeneration: () => ++generation,
    // Deliberately tie monotonic instants: ordering must use the sequence too.
    stamp: vi.fn(() => ({ issuedAt: 100, sequence: ++sequence })),
    combineList: vi.fn((primary, secondary) => ({
      caps: primary.caps,
      offer: secondary?.offer ?? null,
      candidates: primary.candidates,
      cap: primary.cap,
    })),
    listen(target, gen, onPassive) {
      const subscription = { target, gen, onPassive };
      listeners.add(subscription);
      return () => listeners.delete(subscription);
    },
    pending: (key) => flights.get(JSON.stringify(key)) ?? null,
    start(target, gen, leg, issue) {
      return issueTicket(target, gen, leg, issue, "fetching", "owner");
    },
  };

  function mount(target) {
    const owner = createRecoveryRead({
      source,
      now: () => time,
      isMember: () => isMember,
    });
    owners.add(owner);
    const snapshots = [];
    owner.subscribe((snapshot) => snapshots.push(snapshot));
    owner.enter(target);
    return { owner, snapshots, snapshot: () => owner.getSnapshot() };
  }

  const initial = mount(scope);
  function poll(leg = scope.kind, fetchStatus = "fetching", view = initial) {
    const { scope: target, generation: gen } = view.snapshot();
    const pending = source.pending(queryKey(target, leg));
    if (pending) return pending;
    const ticket = issueTicket(
      target,
      gen,
      leg,
      source.stamp(),
      fetchStatus,
      "observer",
    );
    for (const subscription of listeners) {
      if (
        subscription.gen === gen &&
        scopeKey(subscription.target) === scopeKey(target)
      ) {
        subscription.onPassive(ticket);
      }
    }
    return ticket;
  }

  return {
    ...initial,
    source,
    mount,
    poll,
    pending: (leg = scope.kind, view = initial) =>
      source.pending(queryKey(view.snapshot().scope, leg)),
    at: (next) => {
      time = next;
    },
    setMember: (value) => {
      isMember = value;
    },
    expectReads(wireLegs, ownedLegs) {
      expect(requests).toEqual(
        wireLegs.map((leg) => ({ method: "GET", key: queryKey(scope, leg) })),
      );
      expect(
        starts.filter(({ origin }) => origin === "owner").map(({ leg }) => leg),
      ).toEqual(ownedLegs);
    },
  };
}

async function seed(h, result) {
  h.poll().finish(result);
  await flush();
  if (result === sizeBlock) {
    const ticket = h.pending("settings");
    expect(ticket).not.toBeNull();
    ticket.finish(settingsOffer);
    await flush();
  }
  expect(h.snapshot()).toMatchObject({
    answer: { source: "read" },
    check: null,
  });
  return h.snapshot().answer;
}

function expectResult(h, previous, ticket, component, completedAt) {
  const { answer, check } = h.snapshot();
  expect(h.snapshot().checking).toBe(false);
  expect(answer).toMatchObject({ issue: ticket.issue, checkedAt: completedAt });
  expect(check).toEqual({
    component,
    issue: ticket.issue,
    kind: "answer",
    completedAt,
    previousIdentity: previous?.identity ?? null,
    answerIdentity: answer.identity,
    sameSecondOrdinal: 1,
    failure: null,
  });
}

function expectFailure(h, held, ticket, component, completedAt, kind) {
  expect(h.snapshot().answer).toBe(held);
  expect(h.snapshot().checking).toBe(false);
  expect(h.snapshot().check).toMatchObject({
    kind: "failure",
    component,
    issue: ticket.issue,
    completedAt,
    answerIdentity: held.identity,
    failure: failure(kind),
  });
}

it.each(["manual first", "poll first", "paused poll first"])(
  "BS-READ-PRECEDENCE s2a shares list and staged offer work with %s",
  async (order) => {
    const h = fixture();
    const held = await seed(h, hostOff());
    const passive = order !== "manual first";
    const paused = order === "paused poll first";
    const poll = passive
      ? h.poll("list", paused ? "paused" : "fetching")
      : null;
    const start = h.snapshots.length;
    expect(h.owner.checkAgain("list")).toBeUndefined();
    h.owner.checkAgain("list");
    await flush();
    const primary = h.pending("list");
    expect(primary).not.toBeNull();
    expect(poll ?? h.poll("list")).toBe(primary);
    const stamps = h.source.stamp.mock.calls.length;
    h.owner.checkAgain("list");
    expect(h.source.stamp).toHaveBeenCalledTimes(stamps);
    expect(h.snapshots.slice(start)).toEqual([
      expect.objectContaining({
        answer: held,
        check: null,
        checking: true,
        hasStartedManualCheck: true,
      }),
    ]);
    h.expectReads(
      paused ? ["list"] : ["list", "list"],
      passive ? [] : ["list"],
    );
    expect(h.pending("settings")).toBeNull();
    if (paused) primary.send();

    h.at(epoch - 1000);
    primary.finish(sizeBlock);
    // An enabling observer can start the Settings key before the owner handles
    // the newly delivered list outcome. Other runs leave the start to the owner.
    const observerOffer = order === "poll first" ? h.poll("settings") : null;
    await flush();
    const secondary = h.pending("settings");
    expect(secondary).not.toBeNull();
    expect(observerOffer ?? h.poll("settings")).toBe(secondary);
    expect(h.snapshots).toHaveLength(start + 1);
    expect(h.snapshot()).toMatchObject({
      answer: held,
      check: null,
      checking: true,
    });
    const beforeJoin = h.snapshots.length;
    h.at(epoch);
    secondary.finish(settingsOffer);
    await flush();

    expect(h.snapshots.slice(beforeJoin)).toEqual([h.snapshot()]);
    expect(h.snapshot().answer).toMatchObject({ caps: sizeBlock.caps, offer });
    expectResult(h, held, primary, "creation", epoch);
    const owned = passive ? [] : ["list"];
    if (!observerOffer) owned.push("settings");
    h.expectReads(["list", "list", "settings"], owned);
  },
);

it("L027 keeps matching passive evidence at the manual time and retires it on change", async () => {
  const h = fixture();
  const held = await seed(h, hostOff());
  h.owner.checkAgain("list");
  await flush();
  const manual = h.pending();
  h.at(epoch);
  manual.finish(hostOff());
  await flush();
  expectResult(h, held, manual, "list", epoch);
  const accepted = h.snapshot();
  expect(accepted.answer.identity).toBe(held.identity);

  // This changed poll drains first but its observer confirmation arrives late.
  const older = h.poll();
  older.endTransport();
  h.at(epoch + 1000);
  h.poll().finish(hostOff());
  await flush();
  expect(h.snapshot()).toMatchObject({
    answer: { identity: held.identity, checkedAt: epoch },
    check: accepted.check,
  });
  const count = h.snapshots.length;
  older.deliver(confirmed("list"));
  await flush();
  expect(h.snapshots).toHaveLength(count);

  h.at(epoch + 2000);
  h.poll().finish(confirmed("list"));
  await flush();
  expect(h.snapshot().check).toBeNull();
  expect(h.snapshot().answer.identity).not.toBe(held.identity);
  expect(h.snapshot().answer.checkedAt).toBe(epoch + 2000);
  h.expectReads(["list", "list", "list", "list", "list"], ["list"]);
});

it.each([
  ["success", "equal"],
  ["success", "changed"],
  ["failure", "equal"],
  ["failure", "changed"],
])(
  "L088 drops older manual %s after a newer passive confirmation with %s material identity",
  async (outcome, identity) => {
    const h = fixture();
    const held = await seed(h, hostOff());
    h.owner.checkAgain("list");
    await flush();
    const older = h.pending();
    older.endTransport();
    h.at(epoch);
    const newer = h.poll();
    expect(newer.issue.sequence).toBeGreaterThan(older.issue.sequence);
    newer.finish(identity === "equal" ? hostOff() : service);
    await flush();
    const winner = h.snapshot();
    expect(winner).toMatchObject({ checking: false, check: null });
    if (identity === "equal") {
      expect(winner.answer.identity).toBe(held.identity);
      expect(winner.answer.checkedAt).toBe(held.checkedAt);
    } else {
      expect(winner.answer.wire).toEqual(service.wire);
      expect(winner.answer.checkedAt).toBe(epoch);
    }

    const count = h.snapshots.length;
    h.at(epoch + 1000);
    older.deliver(
      outcome === "success"
        ? identity === "equal"
          ? hostOff()
          : confirmed("list")
        : failed("network"),
    );
    await flush();
    expect(h.snapshots).toHaveLength(count);
    expect(h.snapshot()).toBe(winner);
    h.expectReads(["list", "list", "list"], ["list"]);
  },
);

it.each(["paused", "failed"])(
  "BS-READ-PRECEDENCE s1s manual Settings confirmation survives a later %s passive attempt",
  async (state) => {
    const h = fixture(settings);
    const held = await seed(h, hostOff("settings"));
    h.owner.checkAgain("settings");
    await flush();
    const manual = h.pending();
    manual.endTransport();
    const poll = h.poll("settings", state === "paused" ? "paused" : "fetching");
    if (state === "failed") poll.finish(failed("http-504"));
    await flush();
    expect(h.snapshot()).toMatchObject({
      answer: held,
      check: null,
      checking: true,
    });

    h.at(epoch);
    manual.deliver(confirmed("settings"));
    await flush();
    expectResult(h, held, manual, "settings", epoch);
    expect(h.snapshot().answer.primaryComponent).toBe("settings");
    const count = h.snapshots.length;
    if (state === "paused") poll.finish(cancelled);
    await flush();
    expect(h.snapshots).toHaveLength(count);
    h.expectReads(
      state === "paused"
        ? ["settings", "settings"]
        : ["settings", "settings", "settings"],
      ["settings"],
    );
  },
);

it("L026 keeps a paused check pending and clears it without a result on observer cancellation", async () => {
  const h = fixture();
  const held = await seed(h, hostOff());
  const poll = h.poll("list", "paused");
  h.owner.checkAgain("list");
  await flush();
  expect(h.snapshot()).toMatchObject({
    answer: held,
    check: null,
    checking: true,
  });
  poll.deliver(cancelled);
  await flush();
  expect(h.pending()).toBe(poll);
  expect(h.snapshot()).toMatchObject({
    answer: held,
    check: null,
    checking: false,
  });
  poll.endTransport();
  h.expectReads(["list"], []);
});

it.each(["network", "timeout", "http-504", "signed-out", "session-refused"])(
  "L026 preserves the held refusal and publishes %s as a failed read only",
  async (kind) => {
    const h = fixture();
    const held = await seed(h, hostOff());
    h.owner.checkAgain("list");
    await flush();
    const ticket = h.pending();
    const count = h.snapshots.length;
    h.at(epoch);
    ticket.finish(failed(kind));
    await flush();
    expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
    expectFailure(h, held, ticket, "list", epoch, kind);
    h.expectReads(["list", "list"], ["list"]);
  },
);

it("L144 replaces held no-host facts and publishes the answered 503 with its matching result", async () => {
  const h = fixture();
  const held = await seed(h, hostOff());
  const ticket = h.poll();
  h.owner.checkAgain("list");
  const count = h.snapshots.length;
  h.at(epoch);
  ticket.finish(service);
  await flush();
  expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
  expect(h.snapshot().answer.wire).toEqual(service.wire);
  expect(h.snapshot().answer.identity).not.toBe(held.identity);
  expectResult(h, held, ticket, "list", epoch);
  h.expectReads(["list", "list"], []);
});

it("L147 a still-current failed manual check preserves the passive diagnostic and draft time", async () => {
  const h = fixture();
  const held = await seed(h, service);
  h.owner.checkAgain("list");
  await flush();
  const ticket = h.pending();
  // The source may retry on the wire without starting a new logical check.
  ticket.send();
  ticket.send();
  const count = h.snapshots.length;
  h.at(epoch);
  ticket.finish(failed("http-504"));
  await flush();
  expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
  expectFailure(h, held, ticket, "list", epoch, "http-504");
  expect(h.snapshot().answer.wire.diagnostic).toEqual(service.wire.diagnostic);
  h.expectReads(["list", "list", "list", "list"], ["list"]);
});

it.each([true, false])(
  "L082 accepts caps-only expected Settings denial only if member at settlement: %s",
  async (memberAtSettlement) => {
    const h = fixture();
    const held = await seed(h, sizeBlock);
    expect(held.offer).toEqual(offer);
    h.owner.checkAgain("creation");
    await flush();
    const primary = h.pending();
    primary.finish(sizeBlock);
    await flush();
    const secondary = h.pending("settings");
    h.setMember(memberAtSettlement);
    h.at(epoch);
    secondary.finish(denied);
    await flush();
    if (memberAtSettlement) {
      expectResult(h, held, primary, "creation", epoch);
      expect(h.source.combineList).toHaveBeenLastCalledWith(
        expect.objectContaining({ caps: sizeBlock.caps }),
        null,
      );
      expect(h.snapshot().answer).toMatchObject({
        caps: sizeBlock.caps,
        offer: null,
        wire: sizeBlock.wire,
      });
    } else {
      expectFailure(h, held, primary, "creation", epoch, "other");
    }
    h.expectReads(
      ["list", "settings", "list", "settings"],
      ["settings", "list", "settings"],
    );
  },
);

it("L089 a successful paired list GET cannot hide the drawer Settings timeout", async () => {
  const h = fixture();
  const held = await seed(h, sizeBlock);
  h.owner.setDrawerOpen(true);
  h.owner.checkAgain("creation");
  await flush();
  const primary = h.pending();
  primary.finish(sizeBlock);
  await flush();
  expect(h.snapshot()).toMatchObject({
    slot: "drawer",
    answer: held,
    check: null,
    checking: true,
  });
  h.at(epoch);
  h.pending("settings").finish(failed("timeout"));
  await flush();
  expectFailure(h, held, primary, "creation", epoch, "timeout");
  expect(h.snapshot().slot).toBe("drawer");
  h.expectReads(
    ["list", "settings", "list", "settings"],
    ["settings", "list", "settings"],
  );
});

it.each([
  [
    "list failure and Settings cancellation",
    failed("http-504"),
    cancelled,
    "http-504",
  ],
  [
    "Settings failure and list cancellation",
    cancelled,
    failed("timeout"),
    "timeout",
  ],
  [
    "two real failures with Settings first",
    failed("http-504"),
    failed("timeout"),
    "http-504",
  ],
  ["cancellation of both legs", cancelled, cancelled, null],
])(
  "L091 settles a paired attempt with %s",
  async (_label, listOutcome, settingsOutcome, kind) => {
    const h = fixture();
    const held = await seed(h, sizeBlock);
    // The enabled offer observer is already fetching under the existing key.
    const secondary = h.poll("settings");
    h.owner.checkAgain("creation");
    await flush();
    const primary = h.pending();
    expect(h.pending("settings")).toBe(secondary);
    secondary.finish(settingsOutcome);
    await flush();
    expect(h.snapshot()).toMatchObject({
      answer: held,
      check: null,
      checking: true,
    });
    h.at(epoch);
    primary.finish(listOutcome);
    await flush();
    if (kind) expectFailure(h, held, primary, "creation", epoch, kind);
    else
      expect(h.snapshot()).toMatchObject({
        answer: held,
        check: null,
        checking: false,
      });
    h.expectReads(
      ["list", "settings", "settings", "list"],
      ["settings", "list"],
    );
  },
);

it.each(["stays open", "closes before settlement"])(
  "L101 s7c keeps one paired result publication when the drawer %s",
  async (transition) => {
    const h = fixture();
    const held = await seed(h, sizeBlock);
    h.owner.checkAgain("creation");
    await flush();
    const primary = h.pending();
    h.owner.setDrawerOpen(true);
    h.owner.checkAgain("creation");
    primary.finish(sizeBlock);
    await flush();
    expect(h.snapshot()).toMatchObject({
      slot: "drawer",
      answer: held,
      checking: true,
      check: null,
    });
    if (transition === "closes before settlement") h.owner.setDrawerOpen(false);
    const count = h.snapshots.length;
    h.at(epoch);
    h.pending("settings").finish(settingsOffer);
    await flush();
    expectResult(h, held, primary, "creation", epoch);
    // The subscriber sees one accepted result, never a late delivery to the closed slot.
    expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
    expect(h.snapshot().slot).toBe(
      transition === "stays open" ? "drawer" : "page",
    );
    h.expectReads(
      ["list", "settings", "list", "settings"],
      ["settings", "list", "settings"],
    );
  },
);

it("L053 s6m checks only the selected record and ignores ancillary role-list answers", async () => {
  const h = fixture(record, { member: true });
  const held = await seed(h, hostOff("record"));
  h.owner.checkAgain("list");
  await flush();
  expect(h.snapshot().checking).toBe(false);
  h.owner.checkAgain("record");
  await flush();
  const ticket = h.pending();
  h.poll("list").finish(service);
  await flush();
  expect(h.snapshot()).toMatchObject({
    answer: held,
    checking: true,
    check: null,
  });
  h.at(epoch);
  ticket.finish(confirmed("record"));
  await flush();
  expectResult(h, held, ticket, "record", epoch);
  expect(h.snapshot().answer.wire.record).toBe("opened");
  h.expectReads(["record", "record", "list"], ["record"]);
});

it.each(["not-found", "private", "http-504"])(
  "S6-RECORD-OUTCOMES distinguishes %s on a manual record read",
  async (kind) => {
    const h = fixture(record, { member: true });
    const held = await seed(h, hostOff("record"));
    const ticket = h.poll();
    h.owner.checkAgain("record");
    h.at(epoch);
    ticket.finish(kind === "http-504" ? failed(kind) : terminal(kind));
    await flush();
    if (kind === "http-504")
      expectFailure(h, held, ticket, "record", epoch, kind);
    else
      expect(h.snapshot()).toMatchObject({
        answer: { wire: { record: kind } },
        checking: false,
        check: null,
      });
    h.expectReads(["record", "record"], []);
  },
);

it.each(["not-found", "private", "http-504"])(
  "R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT handles %s without fabricating a timed result",
  async (kind) => {
    const h = fixture(record, { member: true });
    const held = await seed(h, hostOff("record"));
    h.owner.checkAgain("record");
    await flush();
    const manual = h.pending();
    h.at(epoch);
    manual.finish(hostOff("record"));
    await flush();
    expectResult(h, held, manual, "record", epoch);
    const beforePoll = h.snapshot();

    h.at(epoch + 1000);
    h.poll().finish(kind === "http-504" ? failed(kind) : terminal(kind));
    await flush();
    if (kind === "http-504") expect(h.snapshot()).toBe(beforePoll);
    else
      expect(h.snapshot()).toMatchObject({
        answer: { wire: { record: kind } },
        checking: false,
        check: null,
      });
    h.expectReads(["record", "record", "record"], ["record"]);
  },
);

it.each([
  ["workspace", list, { ...list, workspaceId: "ws_other" }],
  ["record", record, { ...record, recordId: "sbx_other" }],
])(
  "BS-READ-PRECEDENCE rejects old-generation completions on a %s switch",
  async (_label, original, next) => {
    const h = fixture(original);
    const leg = original.kind;
    await seed(h, hostOff(leg));
    h.owner.checkAgain(leg);
    await flush();
    const old = h.pending();
    const nextGeneration = h.owner.enter(next);
    expect(nextGeneration).toBeGreaterThan(old.generation);
    expect(h.snapshot()).toMatchObject({
      scope: next,
      generation: nextGeneration,
      checking: false,
      hasStartedManualCheck: false,
      answer: null,
      check: null,
      slot: "page",
    });
    expect(old.cancel).toHaveBeenCalled();
    const fresh = h.poll(leg);
    fresh.finish(confirmed(leg));
    await flush();
    const accepted = h.snapshot();
    expect(accepted.answer).toMatchObject({
      scope: next,
      generation: nextGeneration,
    });
    const count = h.snapshots.length;
    old.finish(hostOff(leg));
    await flush();
    expect(h.snapshots).toHaveLength(count);
    expect(h.snapshot()).toBe(accepted);
  },
);

it.each(["same owner", "replacement owner"])(
  "BS-READ-PRECEDENCE a same-key return drains observer-cancelled transport with a %s",
  async (lifetime) => {
    const h = fixture();
    const old = h.poll();
    h.owner.checkAgain("list");
    await flush();
    const initialGeneration = h.snapshot().generation;
    let current = h;
    if (lifetime === "replacement owner") {
      h.owner.dispose();
      owners.delete(h.owner);
      current = h.mount({ ...list });
    } else {
      h.owner.enter({ ...list, workspaceId: "ws_other" });
      h.owner.enter({ ...list });
    }
    expect(old.cancel).toHaveBeenCalled();
    old.deliver(cancelled);
    current.owner.checkAgain("list");
    await flush();
    expect(current.snapshot()).toMatchObject({
      answer: null,
      check: null,
      checking: true,
    });
    expect(current.snapshot().generation).toBeGreaterThan(initialGeneration);
    expect(h.pending("list", current)).toBe(old);
    h.expectReads(["list"], []);

    old.endTransport();
    await flush();
    const ticket = h.pending("list", current);
    expect(ticket).not.toBe(old);
    expect(ticket.generation).toBe(current.snapshot().generation);
    h.at(epoch);
    ticket.finish(confirmed("list"));
    await flush();
    expectResult(current, null, ticket, "list", epoch);
    h.expectReads(["list", "list"], ["list"]);
  },
);

async function startPostCheck({ member, abort }) {
  const h = fixture(list, { member });
  await seed(h, confirmed("list"));
  h.owner.setDrawerOpen(true);
  const older = h.poll();
  const { generation } = h.snapshot();
  h.at(epoch - 1000);
  expect(
    h.owner.promoteCreateBlock({
      scope: { ...list },
      generation,
      wire: upgrade("create"),
    }),
  ).toBe(true);
  const promoted = h.snapshot().answer;
  expect(promoted).toMatchObject({
    source: "create",
    wire: upgrade("create"),
    checkedAt: epoch - 1000,
  });
  expect(h.snapshot().check).toBeNull();
  expect(promoted.issue.sequence).toBeGreaterThan(older.issue.sequence);

  h.owner.checkAgain("list");
  h.owner.checkAgain("list");
  await flush();
  const count = h.snapshots.length;
  expect(h.snapshot()).toMatchObject({
    answer: promoted,
    slot: "drawer",
    checking: true,
    check: null,
  });
  expect(h.pending()).toBe(older);
  h.expectReads(["list", "list"], []);
  if (abort) {
    older.deliver(cancelled);
    await flush();
    expect(h.snapshots).toHaveLength(count);
    h.expectReads(["list", "list"], []);
    older.endTransport();
  } else {
    older.finish(confirmed("list"));
  }
  await flush();
  expect(
    h.snapshots
      .slice(count)
      .every(
        (snapshot) =>
          snapshot.checking &&
          snapshot.answer === promoted &&
          snapshot.check === null,
      ),
  ).toBe(true);
  expect(h.snapshot()).toMatchObject({
    answer: promoted,
    slot: "drawer",
    checking: true,
    check: null,
  });
  const fresh = h.pending();
  expect(fresh).not.toBe(older);
  expect(fresh.issue.sequence).toBeGreaterThan(promoted.issue.sequence);
  h.expectReads(["list", "list", "list"], ["list"]);
  return { h, promoted, fresh };
}

it("BS-READ-PRECEDENCE navigation during a promoted block drain drops the queued read", async () => {
  const h = fixture();
  await seed(h, confirmed("list"));
  h.owner.setDrawerOpen(true);
  const old = h.poll();
  const { generation } = h.snapshot();
  expect(
    h.owner.promoteCreateBlock({
      scope: list,
      generation,
      wire: upgrade("create"),
    }),
  ).toBe(true);
  h.owner.checkAgain("list");
  await flush();
  expect(h.snapshot().checking).toBe(true);
  const next = { ...list, workspaceId: "ws_other" };
  h.owner.enter(next);
  const count = h.snapshots.length;
  old.finish(confirmed("list"));
  await flush();
  expect(h.snapshots).toHaveLength(count);
  expect(h.snapshot()).toMatchObject({
    scope: next,
    slot: "page",
    answer: null,
    check: null,
    checking: false,
  });
  h.expectReads(["list", "list"], []);
});

it.each([
  [false, false],
  [true, true],
])(
  "R3-B3-POST-CHECK issues one fresh list GET after the promoted block drain (member: %s, abort: %s)",
  async (member, abort) => {
    const { h, promoted, fresh } = await startPostCheck({ member, abort });
    const count = h.snapshots.length;
    h.at(epoch);
    fresh.finish(confirmed("list", { wire: upgrade("list"), caps: null }));
    await flush();
    expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
    expectResult(h, promoted, fresh, "list", epoch);
    expect(h.snapshot().answer).toMatchObject({
      source: "read",
      wire: upgrade("list"),
    });
    h.expectReads(["list", "list", "list"], ["list"]);
  },
);

it("R3-GAP-S8-1 rejects repeated activation during the drain and accepts only fresh readiness in the drawer", async () => {
  const { h, promoted, fresh } = await startPostCheck({
    member: true,
    abort: false,
  });
  const count = h.snapshots.length;
  h.owner.checkAgain("list");
  h.at(epoch);
  fresh.finish(confirmed("list"));
  await flush();
  expect(h.snapshots.slice(count)).toEqual([h.snapshot()]);
  expectResult(h, promoted, fresh, "list", epoch);
  expect(h.snapshot()).toMatchObject({
    slot: "drawer",
    answer: { source: "read", wire: { status: 200, marker: null } },
  });
  h.expectReads(["list", "list", "list"], ["list"]);
});
