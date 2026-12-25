import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { sandboxCreateRequest } from "../../code/sandboxRequests";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import OverviewTab from "../detail/OverviewTab";
import SnapshotsTab from "../detail/SnapshotsTab";
import {
  buildCreatePayload,
  initialForm,
  validateForm,
} from "../lib/createForm";
import {
  keptNetwork,
  networkChoices,
  networkSummary,
  parseRanges,
  policyText,
} from "../lib/networkPolicy";
import {
  CAPS,
  CAPS_V2,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

/** The limits of a server that keeps network policies, as it words them. */
const capsWith = (modes, base = CAPS) => ({
  ...base,
  egressAllowList: {
    supported: false,
    reason: `Domain-based allow-lists are not supported. CIDR and port policies are available at each sandbox's network-policy endpoint; new sandboxes default to denied egress. This deployment admits these network policy modes: ${modes.join(", ")}.`,
  },
});
const EVERY_MODE = capsWith(["off", "allow-list", "allow-all-public"]);
const policy = (mode, allow = [], deny = []) => ({
  desired: { version: 1, revision: 4, mode, allow, deny },
  desiredRevision: 4,
  appliedRevision: 4,
  applyStatus: "applied",
});
/** The server's answer for a sandbox that sleeps and has no policy stored, word for word. */
const NOT_STARTED = {
  desired: { version: 1, revision: 0, mode: "off", allow: [], deny: [] },
  desiredRevision: 0,
  appliedRevision: null,
  applyStatus: "pending",
  reason: "sandbox_not_running",
};
const refused = (reason, detail = {}, status = 400) =>
  new OmegaError({
    state: "refused",
    status,
    code: "validation",
    message: "Server words.",
    detail: { reason, ...detail },
  });

function openForm(caps = EVERY_MODE, api = fakeApi()) {
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={vi.fn()}
      onCreated={vi.fn()}
    />,
    { api },
  );
  fireEvent.click(screen.getByTestId("create-network-toggle"));
  return api;
}
const choose = (mode) =>
  fireEvent.click(screen.getByTestId(`create-network-mode-${mode}`));
const list = (text) =>
  fireEvent.change(screen.getByTestId("create-network-cidrs"), {
    target: { value: text },
  });
const launch = () => fireEvent.click(screen.getByTestId("create-submit"));
const sentNetwork = async (api) => {
  await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
  const { network, networkPolicy } = api.create.mock.calls[0][0];
  return { network, networkPolicy };
};

describe("The addresses a new sandbox may reach", () => {
  it("sends the listed addresses, and says how many in the line above the button", async () => {
    const api = openForm();
    choose("allowlist");
    list("1.1.1.1, 203.0.113.0/24\n1.1.1.1/32");
    expect(screen.getByTestId("create-network-explain").textContent).toBe(
      "Programs in the sandbox can reach only the addresses you list. Everything else is blocked.",
    );
    expect(screen.getByTestId("create-summary").textContent).toContain(
      "only 2 listed addresses or ranges",
    );
    launch();
    expect(await sentNetwork(api)).toEqual({
      network: "full",
      networkPolicy: {
        mode: "allow-list",
        allow: [{ cidr: "1.1.1.1/32" }, { cidr: "203.0.113.0/24" }],
      },
    });
  });

  it.each([
    ["an empty list", " , ", /^List at least one address\./],
    ["a text", "not an address", /^"not" is not an IPv4 address or range\./],
    ["a name", "1.1.1.1/32, example.com", /^"example\.com" is not/],
    ["a range that is too long", "1.1.1.1/33", /^"1\.1\.1\.1\/33" is not/],
    ["an address that does not exist", "256.1.1.1", /^"256\.1\.1\.1" is not/],
    ["IPv6", "2606:4700::/32", /IPv6 addresses can't be listed\.$/],
  ])("refuses %s in the form and sends nothing", (_what, typed, words) => {
    const api = openForm();
    choose("allowlist");
    list(typed);
    launch();
    expect(screen.getByText(words)).toBeInTheDocument();
    expect(screen.getByTestId("create-summary").textContent).toBe(
      "Fix the highlighted fields to create this sandbox.",
    );
    expect(api.create).not.toHaveBeenCalled();
  });

  it("sends the choice of every public address too, where the server keeps policies", async () => {
    const api = openForm();
    launch();
    expect(await sentNetwork(api)).toEqual({
      network: "full",
      networkPolicy: { mode: "allow-all-public" },
    });
  });

  it("sends no policy with the network off, whatever was typed before", async () => {
    const api = openForm();
    choose("allowlist");
    list("not an address");
    fireEvent.click(screen.getByTestId("create-network-toggle"));
    launch();
    expect(await sentNetwork(api)).toEqual({
      network: "none",
      networkPolicy: undefined,
    });
  });

  it("greys out what the server does not allow, says why, and starts with the other", async () => {
    const api = openForm(capsWith(["off", "allow-list"]));
    expect(screen.getByTestId("create-network-mode-full")).toBeDisabled();
    expect(screen.getByTestId("create-network-reason-full").textContent).toBe(
      "This deployment doesn't let a sandbox reach every public address. List the ones it needs.",
    );
    expect(screen.getByTestId("create-network-mode-allowlist")).toBeEnabled();
    list("1.1.1.1");
    launch();
    expect((await sentNetwork(api)).networkPolicy.mode).toBe("allow-list");
  });

  it("offers no network at all where nothing may be reached", () => {
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={capsWith(["off"])}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: fakeApi() },
    );
    expect(screen.getByTestId("create-network-toggle")).toBeDisabled();
  });

  it("greys out the list on a server that keeps no policies, and asks it for none", async () => {
    const api = openForm(CAPS);
    expect(screen.getByTestId("create-network-mode-allowlist")).toBeDisabled();
    expect(
      screen.getByTestId("create-network-reason-allowlist").textContent,
    ).toBe("This deployment can't limit a sandbox to listed addresses.");
    launch();
    expect(await sentNetwork(api)).toEqual({
      network: "full",
      networkPolicy: undefined,
    });
  });

  it("offers both where the server does not say, and still sends a list", async () => {
    const api = openForm({ ...CAPS, egressAllowList: undefined });
    choose("allowlist");
    list("1.1.1.1");
    launch();
    expect((await sentNetwork(api)).networkPolicy).toEqual({
      mode: "allow-list",
      allow: [{ cidr: "1.1.1.1/32" }],
    });
  });

  it("holds the button when a refresh of the limits takes the choice away", () => {
    const form = {
      ...initialForm(EVERY_MODE),
      network: "full",
      networkPolicyMode: "allowlist",
      networkAllowlistCidrs: "1.1.1.1",
    };
    expect(validateForm(form, EVERY_MODE)).toEqual({});
    expect(validateForm(form, CAPS)).toEqual({
      networkPolicyMode:
        "This deployment can't limit a sandbox to listed addresses.",
    });
    // The code shown beside the form is the request that Create sends.
    expect(sandboxCreateRequest(form, EVERY_MODE).json).toEqual(
      buildCreatePayload(form, EVERY_MODE),
    );
    expect(sandboxCreateRequest(form, CAPS)).toBeNull();
  });

  it("sends the list for a template as well", () => {
    const caps = capsWith(["off", "allow-list", "allow-all-public"], CAPS_V2);
    const form = {
      ...initialForm(caps),
      network: "full",
      networkPolicyMode: "allowlist",
      networkAllowlistCidrs: "1.1.1.1",
    };
    expect(buildCreatePayload(form, caps)).toMatchObject({
      template: "base",
      networkPolicy: { mode: "allow-list", allow: [{ cidr: "1.1.1.1/32" }] },
    });
  });

  it.each([
    [
      refused("network_policy_exceeds_ceiling", { mode: "allow-all-public" }),
      "This deployment doesn't let a sandbox reach every public address, so nothing was made. List the addresses it needs.",
    ],
    [
      refused("network_policy_unenforceable"),
      "This deployment can't limit a sandbox to listed addresses, so nothing was made.",
    ],
    [refused("something_else"), "Server words."],
  ])("says in plain words what the server refused", async (error, words) => {
    openForm(EVERY_MODE, fakeApi({ create: vi.fn().mockRejectedValue(error) }));
    launch();
    expect((await screen.findByTestId("create-error")).textContent).toBe(words);
  });
});

describe("The list of addresses (unit)", () => {
  it("takes at most as many ranges as the server", () => {
    const many = (count) =>
      Array.from({ length: count }, (_, i) => `1.1.${i}.0/24`).join(" ");
    expect(parseRanges(many(64)).ranges).toHaveLength(64);
    expect(parseRanges(many(65)).error).toBe(
      "At most 64 addresses or ranges; this is 65.",
    );
  });

  it.each([
    ["1.1.1.1", "only 1.1.1.1"],
    ["0.0.0.0/0", "only 0.0.0.0/0"],
    ["1.1.1.1 203.0.113.0/24", "only 2 listed addresses or ranges"],
    ["", "only listed addresses"],
  ])("names the choice above the button: %s", (typed, words) => {
    expect(
      networkSummary({
        network: "full",
        networkPolicyMode: "allowlist",
        networkAllowlistCidrs: typed,
      }),
    ).toBe(words);
  });

  it("reads the modes from the server's sentence only", () => {
    const offered = (caps) =>
      networkChoices(caps).map(({ mode, offered: is }) => [mode, is]);
    expect(offered(EVERY_MODE)).toEqual([
      ["allowlist", true],
      ["full", true],
    ]);
    expect(offered(capsWith(["off", "allow-list"]))).toEqual([
      ["allowlist", true],
      ["full", false],
    ]);
    expect(
      offered({ egressAllowList: { supported: true, reason: "Hosts." } }),
    ).toEqual([
      ["allowlist", true],
      ["full", true],
    ]);
  });
});

describe("What the page of a sandbox says about its network", () => {
  const show = (sandbox, api, caps = CAPS) =>
    renderSandboxes(
      <OverviewTab sandbox={sandboxView(sandbox)} caps={caps} />,
      {
        api: fakeApi(api),
      },
    );
  const fact = () => screen.getByTestId("overview-network").textContent;

  it.each([
    [
      policy("allow-list", [
        { cidr: "1.1.1.0/24", protocol: "all" },
        { cidr: "8.8.8.8/32", protocol: "udp", ports: [53] },
      ]),
      "Only 1.1.1.0/24, 8.8.8.8 (UDP 53)",
    ],
    [policy("allow-all-public"), "All public addresses"],
    [
      policy("allow-all-public", [], [{ cidr: "1.1.1.1/32", protocol: "all" }]),
      "All public addresses, except 1.1.1.1",
    ],
    [policy("allow-list"), "On, but no address is allowed"],
    [policy("off"), "On, but no address is allowed"],
  ])("shows what the server keeps", async (kept, words) => {
    const networkPolicy = vi.fn(async () => kept);
    show({ network: "full" }, { networkPolicy });
    await waitFor(() => expect(fact()).toBe(words));
    expect(networkPolicy).toHaveBeenCalledWith(
      sandboxView().id,
      expect.anything(),
    );
  });

  it("claims nothing when it could not be read, and asks nothing with the network off", async () => {
    show(
      { network: "full" },
      { networkPolicy: vi.fn().mockRejectedValue(refused("x", {}, 500)) },
    );
    await waitFor(() =>
      expect(fact()).toBe(
        "On. Which addresses it may reach could not be read.",
      ),
    );
  });

  it.each([
    [
      "not known while it sleeps with nothing stored",
      NOT_STARTED,
      "Not known until it runs",
    ],
    [
      "not known when the server says that nothing is stored",
      { ...NOT_STARTED, stored: false },
      "Not known until it runs",
    ],
    [
      "the stored rule when the server says that it is one",
      { ...NOT_STARTED, stored: true },
      "On, but no address is allowed",
    ],
  ])("says %s", async (_what, answer, words) => {
    show(
      { network: "full", state: "hibernated" },
      { networkPolicy: vi.fn(async () => answer) },
      EVERY_MODE,
    );
    await waitFor(() => expect(fact()).toBe(words));
  });

  it("says that every public address is reached where the server keeps no policies, and nothing of the kind where it does", async () => {
    const networkPolicy = vi.fn().mockRejectedValue(refused("x", {}, 404));
    const { unmount } = show({ network: "full" }, { networkPolicy });
    await waitFor(() => expect(fact()).toBe("All public addresses"));
    unmount();
    show({ network: "full" }, { networkPolicy }, EVERY_MODE);
    await waitFor(() =>
      expect(fact()).toBe(
        "On. Which addresses it may reach could not be read.",
      ),
    );
  });

  it("reads the policy again as often as the sandbox, and says when that fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const networkPolicy = vi
        .fn()
        .mockResolvedValueOnce(
          policy("allow-list", [{ cidr: "1.1.1.1/32", protocol: "all" }]),
        )
        .mockResolvedValueOnce(policy("allow-all-public"))
        .mockRejectedValue(refused("x", {}, 503));
      show({ network: "full" }, { networkPolicy });
      await waitFor(() => expect(fact()).toBe("Only 1.1.1.1"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      await waitFor(() => expect(fact()).toBe("All public addresses"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      await waitFor(() =>
        expect(fact()).toBe(
          "On. Which addresses it may reach could not be read.",
        ),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks for no policy with the network off", () => {
    const networkPolicy = vi.fn();
    show({ network: "none" }, { networkPolicy });
    expect(fact()).toBe("Off");
    expect(networkPolicy).not.toHaveBeenCalled();
  });

  it("has no words for a policy it does not know", () => {
    expect(policyText(policy("something-new"))).toBeNull();
    expect(policyText(undefined)).toBeNull();
  });
});

describe("Restoring a snapshot of a sandbox with a list", () => {
  const SNAPSHOT = {
    id: "snap_0123456789abcdef01234567",
    sandboxId: "sbx_0123456789abcdef01234567",
    createdAt: "2026-10-31T12:00:00.000Z",
    kind: "files",
    statement: "Files only.",
    contentAddress: { artifactId: "art_1", sha256: "a".repeat(64) },
  };
  afterEach(() => onlineManager.setOnline(true));
  async function openRestore(
    api,
    { network = "full", caps = CAPS, online = true, queries } = {},
  ) {
    const client = fakeApi({
      snapshots: vi.fn(async () => [SNAPSHOT]),
      ...api,
    });
    renderSandboxes(
      <SnapshotsTab sandbox={sandboxView({ network })} caps={caps} />,
      { api: client, queries },
    );
    const restore = await screen.findByTestId("snapshot-restore");
    onlineManager.setOnline(online);
    fireEvent.click(restore);
    return client;
  }
  const button = () => screen.getByTestId("restore-confirm");
  const NAME = "data-cleanup (restored)";
  const restoredWith = async (api, times = 1) => {
    await waitFor(() => expect(button()).toBeEnabled());
    fireEvent.click(button());
    await waitFor(() => expect(api.restore).toHaveBeenCalledTimes(times));
    return api.restore.mock.calls[times - 1][2];
  };
  const says = (words) =>
    waitFor(() =>
      expect(screen.getByTestId("restore-network").textContent).toBe(words),
    );
  const pick = (mode) =>
    fireEvent.click(screen.getByTestId(`restore-network-${mode}`));
  const offered = () =>
    ["allowlist", "full", "none"].filter((mode) =>
      screen.queryByTestId(`restore-network-${mode}`),
    );
  const ONE = [{ cidr: "1.1.1.1/32", protocol: "all" }];

  it("gives the new sandbox the same list, and says so before", async () => {
    const api = await openRestore({
      networkPolicy: vi.fn(async () => policy("allow-list", ONE)),
    });
    await says("Network: Only 1.1.1.1");
    expect(await restoredWith(api)).toEqual({
      name: NAME,
      networkPolicy: { mode: "allow-list", allow: ONE },
    });
  });

  it("sends nothing for a sandbox that has no policy stored, and says before what the new one gets", async () => {
    const open = capsWith(["off", "allow-list", "allow-all-public"]);
    open.egressAllowList.reason = open.egressAllowList.reason.replace(
      "new sandboxes default to denied egress",
      "new network-on sandboxes default to public internet egress, with cloud metadata, private ranges and other sandboxes always blocked",
    );
    const api = await openRestore(
      { networkPolicy: vi.fn(async () => NOT_STARTED) },
      { caps: open },
    );
    await says(
      "Which addresses data-cleanup may reach is not known until it runs. The new sandbox gets the usual network of this deployment: every public address.",
    );
    expect(await restoredWith(api)).toEqual({ name: NAME });
  });

  it("lets a person choose when the kept network is not allowed any more", async () => {
    const api = await openRestore(
      { networkPolicy: vi.fn(async () => policy("allow-all-public")) },
      { caps: capsWith(["off", "allow-list"]) },
    );
    expect(
      (await screen.findByTestId("restore-network-choice")).textContent,
    ).toContain(
      "The new sandbox can't get the network of data-cleanup (All public addresses) on this deployment. Choose what it may reach.",
    );
    expect(offered()).toEqual(["allowlist", "none"]);
    expect(button()).toBeDisabled();
    pick("allowlist");
    expect(button()).toBeDisabled();
    const field = screen.getByTestId("restore-network-list");
    fireEvent.change(field, { target: { value: "example.com" } });
    expect(button()).toBeDisabled();
    expect(
      screen.getByText(/^"example\.com" is not an IPv4 address or range\./),
    ).toBeInTheDocument();
    fireEvent.change(field, { target: { value: "1.1.1.1" } });
    expect(await restoredWith(api)).toEqual({
      name: NAME,
      networkPolicy: { mode: "allow-list", allow: [{ cidr: "1.1.1.1/32" }] },
    });
  });

  it("always lets a person restore without a network, also where none is allowed", async () => {
    const api = await openRestore(
      { networkPolicy: vi.fn(async () => policy("allow-list", ONE)) },
      { caps: { ...EVERY_MODE, networkModes: ["none"] } },
    );
    await screen.findByTestId("restore-network-choice");
    expect(offered()).toEqual(["none"]);
    pick("none");
    expect(await restoredWith(api)).toEqual({ name: NAME, network: "none" });
  });

  it("lets a person choose while the list can't be read, and never loses it without a word", async () => {
    const networkPolicy = vi.fn().mockRejectedValue(refused("x", {}, 503));
    const api = await openRestore({ networkPolicy }, { caps: EVERY_MODE });
    expect(
      (await screen.findByTestId("restore-network-choice")).textContent,
    ).toContain("Which addresses data-cleanup may reach could not be read.");
    expect(offered()).toEqual(["allowlist", "full", "none"]);
    expect(button()).toBeDisabled();
    fireEvent.click(screen.getByTestId("restore-network-again"));
    await waitFor(() => expect(networkPolicy).toHaveBeenCalledTimes(2));
    expect(offered()).toEqual(["allowlist", "full", "none"]);
    expect(button()).toBeDisabled();
    pick("none");
    expect(await restoredWith(api)).toEqual({ name: NAME, network: "none" });
  });

  it("goes on with the list when it can be read again", async () => {
    const networkPolicy = vi
      .fn()
      .mockRejectedValueOnce(refused("x", {}, 503))
      .mockResolvedValue(policy("allow-list", ONE));
    const api = await openRestore({ networkPolicy });
    fireEvent.click(await screen.findByTestId("restore-network-again"));
    await says("Network: Only 1.1.1.1");
    expect((await restoredWith(api)).networkPolicy.allow).toEqual(ONE);
  });

  it("offers the choice after the server refused the network, and the next press sends it", async () => {
    const api = await openRestore(
      {
        networkPolicy: vi.fn(async () => policy("allow-all-public")),
        restore: vi
          .fn()
          .mockRejectedValueOnce(
            refused("network_policy_exceeds_ceiling", {
              mode: "allow-all-public",
              field: "networkPolicy",
            }),
          )
          .mockResolvedValue(
            sandboxView({ id: "sbx_restored0000000000000000" }),
          ),
      },
      { caps: EVERY_MODE },
    );
    expect((await restoredWith(api)).networkPolicy).toEqual({
      mode: "allow-all-public",
    });
    await screen.findByTestId("restore-network-choice");
    expect(button()).toBeDisabled();
    pick("none");
    expect(await restoredWith(api, 2)).toEqual({ name: NAME, network: "none" });
  });

  it("waits for the list when there is no connection as it opens", async () => {
    const networkPolicy = vi.fn(async () => policy("allow-list", ONE));
    const api = await openRestore({ networkPolicy }, { online: false });
    await says(
      "Waiting for the connection, to read which addresses data-cleanup may reach.",
    );
    expect(button()).toBeDisabled();
    act(() => onlineManager.setOnline(true));
    expect((await restoredWith(api)).networkPolicy.allow).toEqual(ONE);
  });

  it("asks for the list each time it opens, however lately it was read", async () => {
    const networkPolicy = vi
      .fn()
      .mockResolvedValueOnce(policy("allow-all-public"))
      .mockResolvedValue(policy("allow-list", ONE));
    // As in the app: an answer counts as fresh for some seconds.
    const api = await openRestore(
      { networkPolicy },
      { queries: { staleTime: 60_000 } },
    );
    await says("Network: All public addresses");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByTestId("restore-confirm")).toBeNull(),
    );
    fireEvent.click(screen.getByTestId("snapshot-restore"));
    await says("Network: Only 1.1.1.1");
    expect((await restoredWith(api)).networkPolicy.allow).toEqual(ONE);
  });

  it("says that a server without policies gives every public address", async () => {
    const api = await openRestore({
      networkPolicy: vi.fn().mockRejectedValue(refused("x", {}, 404)),
    });
    await says("Network: All public addresses");
    expect(await restoredWith(api)).toEqual({ name: NAME });
  });

  it("restores as before with the network off", async () => {
    const networkPolicy = vi.fn();
    const api = await openRestore({ networkPolicy }, { network: "none" });
    expect(screen.queryByTestId("restore-network")).toBeNull();
    expect(await restoredWith(api)).toEqual({ name: NAME });
    expect(networkPolicy).not.toHaveBeenCalled();
  });

  it("takes only a whole answer for what the server keeps", () => {
    const state = (query) =>
      keptNetwork({ isError: false, errorUpdateCount: 0, ...query }, EVERY_MODE)
        .state;
    expect(state({ data: undefined })).toBe("reading");
    expect(state({ data: null })).toBe("unread");
    expect(state({ data: {} })).toBe("unread");
    expect(state({ data: undefined, errorUpdateCount: 1 })).toBe("unread");
    expect(state({ data: policy("allow-all-public"), isError: true })).toBe(
      "unread",
    );
  });
});
