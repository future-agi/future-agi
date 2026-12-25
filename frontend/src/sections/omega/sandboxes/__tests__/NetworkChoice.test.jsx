import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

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
import { networkChoices, parseRanges, policyText } from "../lib/networkPolicy";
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
      "only 2 listed addresses",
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
  const show = (sandbox, api) =>
    renderSandboxes(
      <OverviewTab sandbox={sandboxView(sandbox)} caps={CAPS} />,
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
  async function openRestore(api, network = "full") {
    const client = fakeApi({
      snapshots: vi.fn(async () => [SNAPSHOT]),
      ...api,
    });
    renderSandboxes(
      <SnapshotsTab sandbox={sandboxView({ network })} caps={CAPS} />,
      {
        api: client,
      },
    );
    fireEvent.click(await screen.findByTestId("snapshot-restore"));
    return client;
  }
  const restoredWith = async (api) => {
    await waitFor(() =>
      expect(screen.getByTestId("restore-confirm")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("restore-confirm"));
    await waitFor(() => expect(api.restore).toHaveBeenCalledTimes(1));
    return api.restore.mock.calls[0][2];
  };

  it("gives the new sandbox the same list, and says so before", async () => {
    const allow = [{ cidr: "1.1.1.1/32", protocol: "all" }];
    const api = await openRestore({
      networkPolicy: vi.fn(async () => policy("allow-list", allow)),
    });
    expect((await screen.findByTestId("restore-network")).textContent).toBe(
      "Network: Only 1.1.1.1",
    );
    expect(await restoredWith(api)).toEqual({
      name: "data-cleanup (restored)",
      networkPolicy: { mode: "allow-list", allow },
    });
  });

  it("restores nothing while the list can't be read", async () => {
    const networkPolicy = vi
      .fn()
      .mockRejectedValueOnce(refused("x", {}, 503))
      .mockResolvedValue(policy("allow-all-public"));
    const api = await openRestore({ networkPolicy });
    expect(
      await screen.findByTestId("restore-network-unread"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("restore-confirm")).toBeDisabled();
    fireEvent.click(screen.getByTestId("restore-network-again"));
    expect((await restoredWith(api)).networkPolicy).toEqual({
      mode: "allow-all-public",
    });
  });

  it.each([
    [
      "on a server without policies",
      "full",
      { networkPolicy: vi.fn().mockRejectedValue(refused("x", {}, 404)) },
    ],
    ["with the network off", "none", { networkPolicy: vi.fn() }],
  ])("restores as before %s", async (_where, network, over) => {
    const api = await openRestore(over, network);
    expect(await restoredWith(api)).toEqual({
      name: "data-cleanup (restored)",
    });
  });
});
