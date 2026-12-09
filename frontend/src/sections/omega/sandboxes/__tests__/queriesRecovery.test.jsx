import React from "react";
import {
  QueryClient,
  QueryClientProvider,
  onlineManager,
} from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import {
  createRecoveryQuerySource,
  recoveryCandidatesFor,
  recoveryCapFor,
  recoveryCapsFor,
  recoveryLegFor,
  recoveryOfferFor,
  sandboxKeys,
  useSandboxList,
  useSandboxSettings,
} from "../api/queries";
import { chooseSize, initialForm, validateForm } from "../lib/createForm";
import { createRecoveryRead } from "../lib/recoveryRead";
import { CAPS_V2, sandboxView, settingsView } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "example" }),
}));

const scope = { workspaceId: "example", kind: "list", recordId: null };
const epoch = Date.UTC(2026, 10, 27, 14, 32, 15);
const absent = { kind: "absent", family: null };
const wire = (operation, overrides = {}) => ({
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
  ...overrides,
});
const marker = (field) => ({ field, code: "sandboxes_unavailable" });
const listData = (caps = CAPS_V2) => ({
  sandboxes: [],
  caps,
  facts: wire("list", {
    marker: caps.createRefusal ? "other-create-refusal" : null,
  }),
});
const settingsData = (
  caps = CAPS_V2,
  settings = { sizes: ["small"], templates: ["base"] },
) => ({
  ...settingsView({ caps, settings }),
  facts: wire("settings", {
    marker: caps.createRefusal ? "other-create-refusal" : null,
  }),
});
const [small, , large] = CAPS_V2.sizes;
const [base, , browser, agent] = CAPS_V2.templates;
const unavailable = (row, refusedBy, reason) => ({
  ...row,
  available: false,
  refusedBy,
  reason,
});
const confirmed = (leg, data) =>
  recoveryLegFor(leg, { kind: "success", data, settledAt: epoch });
const failed = (leg, sandboxesFacts) =>
  recoveryLegFor(leg, {
    kind: "error",
    error: Object.assign(new Error("Opaque example text"), { sandboxesFacts }),
    settledAt: epoch,
  });
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const clients = [];
function setup(api) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0, gcTime: Infinity } },
  });
  clients.push(client);
  const getSource = () =>
    createRecoveryQuerySource({
      api,
      queryClient: client,
      now: () => epoch,
      monotonicNow: () => 7,
    });
  const source = getSource();
  const generation = source.newGeneration();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>
      <SandboxesApiProvider api={api}>{children}</SandboxesApiProvider>
    </QueryClientProvider>
  );
  const start = (leg, target = scope, generationId = generation) =>
    source.start(target, generationId, leg, source.stamp());
  return { client, source, getSource, generation, start, wrapper };
}

afterEach(() => {
  clients.splice(0).forEach((client) => client.clear());
  onlineManager.setOnline(true);
});

it("L111 reads checked IDs separately from saved counts and withholds denied membership", () => {
  const view = settingsData();
  expect(recoveryOfferFor(view, { requiresEdit: true })).toEqual({
    offeredIds: { size: ["small"], template: ["base"] },
    storedCount: { size: 1, template: 1 },
    requiresEdit: true,
  });
  expect(
    recoveryOfferFor({ ...view, canEdit: false }, { requiresEdit: true }),
  ).toBeNull();
  expect(recoveryOfferFor(view, { requiresEdit: false }).requiresEdit).toBe(
    false,
  );
  const inherited = recoveryOfferFor({ ...view, settings: {} });
  expect(inherited.offeredIds.template).toContain("base");
  expect(inherited.offeredIds.template).not.toContain(agent.id);
  expect(inherited.storedCount).toEqual({ size: null, template: null });
  const empty = recoveryOfferFor({
    ...view,
    settings: { sizes: [], templates: ["unlisted"] },
  });
  expect(empty.offeredIds).toEqual({ size: [], template: [] });
  expect(empty.storedCount).toEqual({ size: 0, template: 1 });
  expect(
    recoveryOfferFor({ ...view, caps: { sizes: [small] } }).offeredIds.template,
  ).toBeNull();
});

it("L099 preserves typed catalog findings without raw clauses or saved names", () => {
  const caps = {
    ...CAPS_V2,
    sizes: [
      unavailable(
        large,
        "host",
        "The container host has 3.8 GB of memory; this size needs 4 GB. Internal example text.",
      ),
    ],
    createRefusal: marker("size"),
  };
  const outcome = confirmed("list", listData(caps));
  expect(outcome).toMatchObject({
    kind: "confirmed",
    offer: null,
    caps: { createRefusal: { field: "size", full: true } },
  });
  expect(outcome.caps.sizes[0].findings).toEqual([
    {
      kind: "host",
      itemId: "large",
      required: [{ value: 4, unit: "GB" }],
      observed: [{ value: 3.8, unit: "GB" }],
    },
  ]);
  expect(JSON.stringify(outcome)).not.toContain("Internal example text");
  expect(
    recoveryCapsFor({
      ...CAPS_V2,
      createRefusal: { field: { unexpected: true } },
    }).createRefusal,
  ).toMatchObject({ field: "unknown", full: false });
});

it("L128 requires verified compatibility and validates the combined Settings save", () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("size"),
    sizes: [unavailable(small, "workspace"), unavailable(large, "host")],
    templates: [
      unavailable(base, "workspace"),
      unavailable(browser, "operator"),
    ],
  };
  const view = settingsData(caps, { sizes: ["large"], templates: ["browser"] });
  const project = (settingsView) =>
    recoveryCandidatesFor({
      caps,
      settingsView,
      offer: recoveryOfferFor(settingsView),
    });
  const expected = {
    kind: "offer-both",
    pair: {
      sizeId: "small",
      templateId: "base",
      formValid: true,
      fit: "verified",
    },
    excludedIds: { size: ["small"], template: ["base"] },
    removeIds: [],
    netChange: true,
    save: "verified",
    badDefault: false,
    requiresEditEvidence: true,
  };
  expect(project(view)).toEqual({
    ordinaryFormUsable: false,
    pairs: [],
    repairs: [expected],
  });
  expect(
    project({
      ...view,
      settings: {
        ...view.settings,
        maxActive: view.operator.maxActivePerWorkspace + 1,
      },
    }).repairs,
  ).toEqual([{ ...expected, save: "rejected" }]);
  const incompatible = {
    ...caps,
    templates: [{ ...caps.templates[0], minSize: "medium" }, caps.templates[1]],
  };
  expect(
    recoveryCandidatesFor({
      caps: incompatible,
      settingsView: view,
      offer: recoveryOfferFor(view),
    }).repairs,
  ).toEqual([]);
});

it("L129 excludes an explicitly unoffered template from a scoped image finding", () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("template"),
    templates: [agent, unavailable(browser, "workspace")],
  };
  expect(recoveryCapsFor(caps).createRefusal).toMatchObject({
    full: true,
    templateBlock: "image-missing",
    findings: [{ itemId: agent.id }],
  });
  expect(
    recoveryCapsFor({
      ...caps,
      templates: [agent, unavailable(browser, "host")],
    }).createRefusal.templateBlock,
  ).toBeNull();
});

it("L129 scopes a full-block subtype to the verified checked templates", async () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("template"),
    templates: [
      unavailable(base, "host", "This template's image isn't installed."),
      unavailable(browser, "operator"),
    ],
  };
  const api = {
    list: vi.fn(async () => listData(caps)),
    settings: vi.fn(async () => settingsData(caps)),
  };
  const { source, start } = setup(api);
  const list = await start("list").outcome;
  const settings = await start("settings").outcome;
  expect(list.caps.createRefusal.templateBlock).toBeNull();
  expect(settings.offer.offeredIds.template).toEqual([base.id]);
  expect(settings.caps.createRefusal.templateBlock).toBe("image-missing");
  const joined = source.combineList(list, settings);
  expect(joined.caps.createRefusal).toMatchObject({
    full: true,
    templateBlock: "image-missing",
    findings: [
      { itemId: base.id, kind: "image-missing" },
      { itemId: browser.id, kind: "restricted" },
    ],
  });
  expect(
    source.combineList(list, null).caps.createRefusal.templateBlock,
  ).toBeNull();
});

it("L130 keeps ordinary image entry when the curated choices cannot run", () => {
  const extra = "example-image:1";
  const caps = {
    ...CAPS_V2,
    customLimits: false,
    sizes: [small],
    templates: [unavailable(base, "host")],
    images: [base.image, extra],
  };
  const form = {
    ...initialForm(caps),
    ...chooseSize(caps, small.id),
    source: "image",
    image: extra,
  };
  expect(validateForm(form, caps)).toEqual({});
  expect(confirmed("list", listData(caps)).candidates).toEqual({
    ordinaryFormUsable: true,
    pairs: [],
    repairs: [],
  });
  expect(
    confirmed("list", listData({ ...caps, images: [base.image] })).candidates
      .ordinaryFormUsable,
  ).toBe(false);
  expect(
    confirmed("list", listData({ ...caps, createRefusal: marker("template") }))
      .candidates.ordinaryFormUsable,
  ).toBe(false);
});

it("L130 does not mistake a checked template or hard marker for a new offer or admission", () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("template"),
    templates: [base, agent],
  };
  const view = settingsData(caps, {
    sizes: ["small"],
    templates: ["base", agent.id],
  });
  const offer = recoveryOfferFor(view);
  const blocked = recoveryCandidatesFor({ caps, offer, settingsView: view });
  expect(blocked.ordinaryFormUsable).toBe(false);
  expect(blocked.pairs).toEqual([]);
  expect(
    blocked.repairs.every(
      ({ excludedIds }) => !excludedIds.template.includes("base"),
    ),
  ).toBe(true);
  const admitted = recoveryCandidatesFor({
    caps: { ...caps, createRefusal: null },
    offer,
    settingsView: view,
  });
  expect(admitted.ordinaryFormUsable).toBe(true);
  expect(admitted.pairs[0]).toEqual({
    sizeId: "small",
    templateId: "base",
    fit: "verified",
    formValid: true,
  });
  expect(admitted.repairs).toContainEqual(
    expect.objectContaining({
      kind: "cleanup-template",
      removeIds: [agent.id],
      netChange: true,
      save: "verified",
    }),
  );
});

it("L093 accepts a proven explicit exclusion but not a prose-only or incompatible candidate", () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("size"),
    sizes: [unavailable(small, "workspace"), unavailable(large, "host")],
    templates: [base],
  };
  const project = (patch) =>
    recoveryCandidatesFor({
      caps: { ...caps, ...patch },
      offer: null,
      settingsView: null,
    });
  expect(project({}).repairs).toEqual([
    expect.objectContaining({
      kind: "offer-size",
      excludedIds: { size: ["small"], template: [] },
      save: "verified",
      requiresEditEvidence: false,
    }),
  ]);
  expect(
    project({
      sizes: [
        unavailable(small, null, "Not offered in this workspace."),
        caps.sizes[1],
      ],
    }).repairs,
  ).toEqual([]);
  expect(project({ templates: [browser] }).repairs).toEqual([]);
  expect(
    project({ templates: [{ ...base, minSize: undefined }] }).repairs,
  ).toEqual([]);
});

it("L130 counts visible running rows and keeps absent or invalid counts distinct from zero", () => {
  expect(
    recoveryCapFor({
      ...listData(),
      sandboxes: [
        sandboxView(),
        sandboxView({ origin: "agent_run" }),
        sandboxView({ pausedAt: "2026-11-27T14:00:00Z" }),
        sandboxView({ state: "destroyed" }),
        sandboxView({ state: "hibernated" }),
      ],
    }),
  ).toEqual({
    visibleActiveCount: 1,
    maxActiveSandboxes: CAPS_V2.maxActiveSandboxes,
  });
  expect(recoveryCapFor(listData()).visibleActiveCount).toBe(0);
  expect(recoveryCapFor({ caps: { maxActiveSandboxes: "10" } })).toEqual({
    visibleActiveCount: null,
    maxActiveSandboxes: null,
  });
});

it.each([
  ["a null row", [null]],
  ["a non-object row", [sandboxView(), "example"]],
  ["an invalid row object", [{ state: "active" }]],
  ["missing rows", undefined],
])("L130 rejects an ambiguous list answer with %s", (_case, sandboxes) => {
  const data = { ...listData(), sandboxes };
  expect(recoveryCapFor(data).visibleActiveCount).toBeNull();
  expect(confirmed("list", data)).toEqual({
    kind: "failed",
    settledAt: epoch,
    failure: { kind: "other", retryAfter: null },
  });
});

it("L082 emits possible role denial only from the confirmed Settings response", () => {
  const denied = wire("settings", {
    status: 403,
    settingsDenial: "possible-role-denial",
    failure: { kind: "other", retryAfter: null },
  });
  expect(failed("settings", denied)).toEqual({
    kind: "possible-role-denial",
    wire: denied,
    settledAt: epoch,
    failure: denied.failure,
  });
  expect(
    failed("settings", { ...denied, origin: "session", status: null }).kind,
  ).toBe("failed");
  expect(failed("list", denied).kind).toBe("failed");
});

it("L144 distinguishes a real off answer, an invalid success, and cancellation", () => {
  const service = wire("list", {
    status: 503,
    marker: "deployment-off",
    diagnostic: { status: 503, version: null, redactedMessage: false },
  });
  expect(failed("list", service)).toMatchObject({
    kind: "confirmed",
    wire: service,
    settledAt: epoch,
    caps: null,
  });
  expect(failed("list", { ...service, origin: "unverified" }).kind).toBe(
    "failed",
  );
  expect(confirmed("list", { facts: wire("list"), caps: {} }).kind).toBe(
    "failed",
  );
  expect(confirmed("list", { caps: CAPS_V2 }).kind).toBe("failed");
  expect(confirmed("record", { id: "example" }).kind).toBe("failed");
  expect(
    recoveryLegFor("list", {
      kind: "error",
      error: new DOMException("Aborted", "AbortError"),
      settledAt: epoch,
    }),
  ).toEqual({ kind: "cancelled", settledAt: epoch });
});

it("L088 adopts an enabled observer's exact Settings leg and never substitutes cached data", async () => {
  const settingsGet = deferred();
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("size"),
    sizes: [small, unavailable(large, "host")],
  };
  const api = {
    list: vi.fn(async () => listData(caps)),
    settings: vi.fn(() => settingsGet.promise),
  };
  const { client, source, generation, start, wrapper } = setup(api);
  client.setQueryData(
    sandboxKeys.settings(scope.workspaceId),
    settingsData(caps, { sizes: ["small"], templates: ["base"] }),
  );
  const events = [];
  const unlisten = source.listen(scope, generation, (ticket) =>
    events.push(ticket),
  );
  const list = await start("list").outcome;
  const { result: observer } = renderHook(
    () => useSandboxSettings({ recovery: true }),
    {
      wrapper,
    },
  );
  const settings = source.pending(sandboxKeys.settings(scope.workspaceId));
  expect(settings).toEqual(
    expect.objectContaining({
      leg: "settings",
      generation,
      fetchStatus: "fetching",
    }),
  );
  expect(start("settings")).toBe(settings);
  await waitFor(() => expect(api.settings).toHaveBeenCalledTimes(1));
  expect(api.settings.mock.calls[0][0].signal).toBeInstanceOf(AbortSignal);
  expect(source.combineList(list, null).offer).toBeNull();
  await act(async () => {
    settingsGet.resolve(
      settingsData(caps, { sizes: ["large"], templates: ["base"] }),
    );
  });
  const result = await settings.outcome;
  expect(events).toEqual([settings]);
  expect(result.settledAt).toBe(
    client.getQueryState(settings.key).dataUpdatedAt,
  );
  await waitFor(() =>
    expect(observer.current.data.settings.sizes).toEqual(["large"]),
  );
  const combined = source.combineList(list, result);
  expect(combined.offer.offeredIds.size).toEqual(["large"]);
  expect(combined.candidates.repairs).toContainEqual(
    expect.objectContaining({
      kind: "offer-size",
      save: "verified",
      netChange: true,
    }),
  );
  client.setQueryData(
    settings.key,
    settingsData(caps, { sizes: ["small"], templates: ["base"] }),
  );
  expect(source.combineList(list, result)).toEqual(combined);
  expect(
    source.combineList(
      await start("list", { ...scope, workspaceId: "another" }).outcome,
      result,
    ).offer,
  ).toBeNull();
  expect(
    source.combineList(
      await start("list", scope, source.newGeneration()).outcome,
      result,
    ).offer,
  ).toBeNull();
  unlisten();
});

it("L088 preserves a same-key transport barrier after observer cancellation", async () => {
  const response = deferred();
  const api = {
    list: vi
      .fn()
      .mockImplementationOnce(() => response.promise)
      .mockResolvedValue(listData()),
  };
  const { client, source, getSource, generation, wrapper } = setup(api);
  const events = [];
  const stop = source.listen(scope, generation, (ticket) =>
    events.push(ticket),
  );
  const { result: observer } = renderHook(
    () => useSandboxList({ recovery: true }),
    { wrapper },
  );
  const key = sandboxKeys.list(scope.workspaceId);
  const ticket = source.pending(key);
  expect(ticket).toBeTruthy();
  await waitFor(() => expect(api.list).toHaveBeenCalledTimes(1));
  const { signal } = api.list.mock.calls[0][0];
  let transportSettled = false;
  void ticket.transportDone.then(() => {
    transportSettled = true;
  });
  // Use a cached success so a queued observer refetch can try to replace the GET.
  act(() => client.setQueryData(key, listData()));
  await act(async () => ticket.cancel());
  expect(signal.aborted).toBe(true);
  expect(await ticket.outcome).toEqual({ kind: "cancelled", settledAt: epoch });
  expect(transportSettled).toBe(false);
  stop();
  const replacement = getSource();
  const entered = replacement.newGeneration();
  const next = [];
  const unlisten = replacement.listen(scope, entered, (passive) =>
    next.push(passive),
  );
  expect(entered).toBeGreaterThan(generation);
  let refetch;
  await act(async () => {
    refetch = observer.current.refetch();
  });
  expect(api.list).toHaveBeenCalledTimes(1);
  expect(replacement.pending(key)).toBe(ticket);
  expect(next).toEqual([]);
  await act(async () => {
    response.resolve(listData());
    await refetch;
  });
  expect(transportSettled).toBe(true);
  expect(replacement.pending(key)).toBeNull();
  expect(next).toHaveLength(1);
  const [fresh] = next;
  expect(await fresh.outcome).toMatchObject({ kind: "confirmed" });
  expect(fresh.issue.sequence).toBeGreaterThan(ticket.issue.sequence);
  expect(api.list).toHaveBeenCalledTimes(2);
  expect(events).toEqual([ticket]);
  unlisten();
});

it("L088 sends exactly one fresh Settings read after a same-key remount drains", async () => {
  const retired = deferred();
  const fresh = settingsData(CAPS_V2, {
    sizes: ["medium"],
    templates: [base.id],
  });
  const api = {
    settings: vi
      .fn()
      .mockReturnValueOnce(retired.promise)
      .mockResolvedValue(fresh),
  };
  const target = { ...scope, kind: "settings" };
  const { source, getSource, generation, wrapper } = setup(api);
  const stop = source.listen(target, generation, vi.fn());
  const old = renderHook(() => useSandboxSettings({ recovery: true }), {
    wrapper,
  });
  await waitFor(() => expect(api.settings).toHaveBeenCalledTimes(1));
  const key = source.key(target, "settings");
  const oldTicket = source.pending(key);
  old.unmount();
  stop();
  expect(api.settings.mock.calls[0][0].signal.aborted).toBe(true);
  expect((await oldTicket.outcome).kind).toBe("cancelled");

  const replacement = getSource();
  const entered = replacement.newGeneration();
  const onPassive = vi.fn();
  const unlisten = replacement.listen(target, entered, onPassive);
  const { result } = renderHook(() => useSandboxSettings({ recovery: true }), {
    wrapper,
  });
  await act(async () => {});
  expect(result.current.data).toBeUndefined();
  expect(result.current.fetchStatus).toBe("fetching");
  expect(replacement.pending(key)).toBe(oldTicket);
  expect(api.settings).toHaveBeenCalledTimes(1);
  expect(onPassive).not.toHaveBeenCalled();

  await act(async () => {
    retired.resolve(settingsData());
    await oldTicket.transportDone;
  });
  await waitFor(() => expect(result.current.data).toEqual(fresh));
  expect(api.settings).toHaveBeenCalledTimes(2);
  expect(onPassive).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ generation: entered }),
  );
  expect(await onPassive.mock.calls[0][0].outcome).toMatchObject({
    kind: "confirmed",
    offer: { offeredIds: { size: ["medium"] } },
  });
  unlisten();
});

it("L088 keeps legacy replacement reads independent of the recovery registry", async () => {
  const previous = deferred();
  const fresh = listData({ ...CAPS_V2, maxActiveSandboxes: 5 });
  const api = {
    list: vi
      .fn()
      .mockReturnValueOnce(previous.promise)
      .mockResolvedValue(fresh),
  };
  const { client, source, generation, wrapper } = setup(api);
  const key = source.key(scope, "list");
  client.setQueryData(key, listData());
  const onPassive = vi.fn();
  const stop = source.listen(scope, generation, onPassive);
  const { result } = renderHook(() => useSandboxList(), { wrapper });
  expect(result.current.data).toEqual(listData());
  await waitFor(() => expect(api.list).toHaveBeenCalledTimes(1));
  await act(async () => {
    await result.current.refetch();
  });
  await waitFor(() => expect(result.current.data).toEqual(fresh));
  expect(api.list).toHaveBeenCalledTimes(2);
  expect(source.pending(key)).toBeNull();
  expect(onPassive).not.toHaveBeenCalled();
  await act(async () => previous.resolve(listData()));
  expect(result.current.data).toEqual(fresh);
  stop();
});

it("L088 gives the first post-refusal check the fresh fetch after a queued refetch drains", async () => {
  const retired = deferred();
  const api = {
    list: vi
      .fn()
      .mockReturnValueOnce(retired.promise)
      .mockResolvedValue(listData()),
  };
  const { source, wrapper } = setup(api);
  const owner = createRecoveryRead({
    source,
    now: () => epoch,
    isMember: () => false,
  });
  const generation = owner.enter(scope);
  const { result } = renderHook(() => useSandboxList({ recovery: true }), {
    wrapper,
  });
  await waitFor(() => expect(api.list).toHaveBeenCalledTimes(1));
  const first = source.pending(source.key(scope, "list"));
  owner.setDrawerOpen(true);
  expect(
    owner.promoteCreateBlock({
      scope,
      generation,
      wire: wire("create", {
        status: 409,
        create: "full-scope",
        marker: "deployment-off",
        reason: { kind: "canonical", family: "upgrade" },
        reasonAuthority: "reason",
        reasonFamily: "upgrade",
      }),
    }),
  ).toBe(true);
  await act(async () => first.cancel());
  let refetch;
  await act(async () => {
    refetch = result.current.refetch();
  });
  owner.checkAgain("creation");
  expect(owner.getSnapshot().checking).toBe(true);
  expect(api.list).toHaveBeenCalledTimes(1);

  await act(async () => {
    retired.resolve(listData());
    await refetch;
  });
  expect(api.list).toHaveBeenCalledTimes(2);
  expect(owner.getSnapshot()).toMatchObject({
    checking: false,
    answer: { source: "read" },
    check: { component: "list", kind: "answer" },
  });
  owner.dispose();
});

it("L088 exposes a paused logical ticket and adopts it without a second send", async () => {
  onlineManager.setOnline(false);
  const api = { list: vi.fn(async () => listData()) };
  const { source, generation, start, wrapper } = setup(api);
  const events = [];
  const unlisten = source.listen(scope, generation, (ticket) =>
    events.push(ticket),
  );
  renderHook(() => useSandboxList({ recovery: true }), { wrapper });
  const ticket = source.pending(sandboxKeys.list(scope.workspaceId));
  expect(ticket.fetchStatus).toBe("paused");
  expect(start("list")).toBe(ticket);
  expect(api.list).not.toHaveBeenCalled();
  await act(async () => onlineManager.setOnline(true));
  expect(await ticket.outcome).toMatchObject({ kind: "confirmed" });
  expect(api.list).toHaveBeenCalledTimes(1);
  expect(events).toEqual([ticket]);
  unlisten();
});

it("L144 settles only after the existing retry and does not publish a previous cached answer", async () => {
  const retryable = Object.assign(new Error("Synthetic read interruption"), {
    state: "unavailable",
    status: 503,
  });
  const api = {
    list: vi
      .fn()
      .mockRejectedValueOnce(retryable)
      .mockResolvedValue(listData()),
  };
  const { client, source, generation, start } = setup(api);
  const key = sandboxKeys.list(scope.workspaceId);
  client.setQueryData(
    key,
    listData({ ...CAPS_V2, createRefusal: marker("template") }),
    { updatedAt: Date.now() + 86_400_000 },
  );
  const passive = [];
  const stop = source.listen(scope, generation, (ticket) =>
    passive.push(ticket),
  );
  const ticket = start("list");
  expect(await ticket.outcome).toMatchObject({
    kind: "confirmed",
    caps: { createRefusal: null },
  });
  expect(api.list).toHaveBeenCalledTimes(2);
  expect(api.list.mock.calls[0][0].signal).toBe(
    api.list.mock.calls[1][0].signal,
  );
  expect(passive).toEqual([]);
  stop();
});

it("L053 emits record-open only for a settled response for the requested record", async () => {
  const record = sandboxView({ id: "example_record" });
  const api = {
    get: vi
      .fn()
      .mockResolvedValueOnce({ ...record, id: "different_record" })
      .mockResolvedValue(record),
  };
  const { start } = setup(api);
  const target = { ...scope, kind: "record", recordId: record.id };
  expect((await start("record", target).outcome).kind).toBe("failed");
  expect(await start("record", target).outcome).toMatchObject({
    kind: "confirmed",
    wire: { operation: "record", status: 200, record: "opened" },
  });
  expect(api.get).toHaveBeenLastCalledWith(record.id, {
    signal: expect.any(AbortSignal),
  });
});

it("L082 preserves the checked list when the paired Settings leg settles as a role denial", async () => {
  const denied = Object.assign(new Error("Synthetic refusal"), {
    status: 403,
    state: "refused",
    sandboxesFacts: wire("settings", {
      status: 403,
      settingsDenial: "possible-role-denial",
    }),
  });
  const api = {
    list: vi.fn(async () =>
      listData({ ...CAPS_V2, createRefusal: marker("size") }),
    ),
    settings: vi.fn(async () => {
      throw denied;
    }),
  };
  const { client, source, start } = setup(api);
  const list = await start("list").outcome;
  const ticket = start("settings");
  const outcome = await ticket.outcome;
  expect(outcome).toMatchObject({
    kind: "possible-role-denial",
    settledAt: client.getQueryState(ticket.key).errorUpdatedAt,
  });
  expect(source.combineList(list, outcome)).toEqual(
    source.combineList(list, null),
  );
  expect(api.settings).toHaveBeenCalledTimes(1);
});

it("L088 does not create a delayed observer send when a retiring key drains offline", async () => {
  const old = deferred();
  const api = {
    list: vi
      .fn()
      .mockImplementationOnce(() => old.promise)
      .mockResolvedValue(listData()),
  };
  const { client, source, start, wrapper } = setup(api);
  const initial = start("list");
  await waitFor(() => expect(api.list).toHaveBeenCalledTimes(1));
  initial.cancel();
  expect((await initial.outcome).kind).toBe("cancelled");
  onlineManager.setOnline(false);
  const { unmount } = renderHook(() => useSandboxList({ recovery: true }), {
    wrapper,
  });
  expect(client.getQueryState(initial.key).fetchStatus).toBe("paused");
  unmount();
  expect(client.getQueryState(initial.key).fetchStatus).toBe("idle");
  old.resolve(listData());
  await initial.transportDone;
  expect(source.pending(initial.key)).toBeNull();
  await act(async () => onlineManager.setOnline(true));
  expect(api.list).toHaveBeenCalledTimes(1);
  expect(await start("list").outcome).toMatchObject({ kind: "confirmed" });
  expect(api.list).toHaveBeenCalledTimes(2);
});

it("L128 does not use a caps-only candidate to bypass a known Settings rejection", () => {
  const caps = {
    ...CAPS_V2,
    createRefusal: marker("size"),
    sizes: [unavailable(small, "workspace"), unavailable(large, "host")],
    templates: [base],
  };
  const settings = { sizes: ["large"], templates: ["base"] };
  const view = settingsData(caps, settings);
  const blocked = {
    ...view,
    settings: {
      ...settings,
      maxActive: view.operator.maxActivePerWorkspace + 1,
    },
  };
  const project = (settingsView) =>
    recoveryCandidatesFor({
      caps,
      offer: recoveryOfferFor(settingsView),
      settingsView,
    });
  const rejected = project(blocked).repairs;
  expect(rejected).toContainEqual(
    expect.objectContaining({ kind: "offer-size", save: "rejected" }),
  );
  expect(rejected.every(({ save }) => save === "rejected")).toBe(true);
  expect(project(view).repairs).toContainEqual(
    expect.objectContaining({
      kind: "offer-size",
      save: "verified",
      requiresEditEvidence: false,
    }),
  );
});

it.each([
  ["a non-object row", "example", "failed"],
  ["a non-string state", sandboxView({ state: 1 }), "failed"],
  ["a non-string origin", sandboxView({ origin: 1 }), "confirmed"],
  ["a missing origin", sandboxView({ origin: undefined }), "confirmed"],
  ["an object pause timestamp", sandboxView({ pausedAt: {} }), "confirmed"],
  ["a numeric pause timestamp", sandboxView({ pausedAt: 0 }), "confirmed"],
  [
    "an undefined pause timestamp",
    sandboxView({ pausedAt: undefined }),
    "confirmed",
  ],
])(
  "R3-B1-NO-CAP-PROOF keeps the visible count unknown with %s",
  (_case, row, kind) => {
    const data = { ...listData(), sandboxes: [sandboxView(), row] };
    const cap = {
      visibleActiveCount: null,
      maxActiveSandboxes: CAPS_V2.maxActiveSandboxes,
    };
    expect(recoveryCapFor(data)).toEqual(cap);
    const outcome = confirmed("list", data);
    expect(outcome.kind).toBe(kind);
    if (kind === "confirmed") expect(outcome.cap).toEqual(cap);
  },
);

it.each([
  ["Medium absent", false],
  ["Medium present but not offered", true],
])(
  "L130 proves ordinary entry with valid custom limits and %s",
  (_case, includeMedium) => {
    const medium = CAPS_V2.sizes.find(({ id }) => id === "medium");
    const caps = {
      ...CAPS_V2,
      customLimits: true,
      sizes: [
        small,
        ...(includeMedium ? [unavailable(medium, "workspace")] : []),
      ],
      templates: [{ ...base, minSize: medium.id }],
      images: [base.image],
    };
    const form = {
      ...initialForm(caps),
      ...chooseSize(caps, "custom"),
      cpus: String(medium.cpus),
      memoryMb: String(medium.memoryMb),
      pidsLimit: String(medium.pidsLimit),
    };
    expect(validateForm(form, caps)).toEqual({});
    const project = (patch) =>
      confirmed("list", listData({ ...caps, ...patch })).candidates;
    expect(project({})).toEqual({
      ordinaryFormUsable: true,
      pairs: [
        {
          sizeId: small.id,
          templateId: base.id,
          fit: "incompatible",
          formValid: false,
        },
      ],
      repairs: [],
    });
    expect(project({ customLimits: false }).ordinaryFormUsable).toBe(false);
    expect(
      project({ createRefusal: marker("template") }).ordinaryFormUsable,
    ).toBe(false);
    if (includeMedium) {
      expect(
        project({
          limits: {
            ...caps.limits,
            max: { ...caps.limits.max, memoryMb: small.memoryMb },
          },
        }).ordinaryFormUsable,
      ).toBe(false);
    }
  },
);
