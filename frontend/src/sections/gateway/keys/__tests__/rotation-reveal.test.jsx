import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useQueryClient } from "@tanstack/react-query";
import { screen, userEvent, waitFor, within } from "src/utils/test-utils";
import { renderPage } from "../../guardrails/__tests__/helpers";
import KeyManagementSection from "../KeyManagementSection";
import approved from "./rotation-copy.activation.json";
import { enqueueSnackbar } from "notistack";

const fixture = vi.hoisted(() => ({
  post: vi.fn(),
  patch: vi.fn(),
  reply: null,
  failRevoke: false,
  key: {
    id: "old-row",
    name: "Rotation fixture",
    user: "actor",
    organization: "org-a",
    status: "active",
    allowedModels: [],
    allowedProviders: [],
  },
}));
const SECRET_FIXTURE = "rotation-reveal-fixture-only";
const outcomeCopy = {
  local: approved.rows["KEYS-ROTATE-11"].renderedExact,
  confirmed: approved.rows["KEYS-ROTATE-12"].renderedExact,
  pending: approved.rows["KEYS-ROTATE-13"].renderedExact,
};
const PENDING_WARNING =
  "Revoked. Any gateway replica that has not received the change yet stops accepting this key at its next key sync.";

vi.mock("src/utils/axios", () => ({
  default: { post: fixture.post, patch: fixture.patch },
  endpoints: {
    gateway: {
      createApiKey: "/fixture/keys/",
      updateApiKey: (id) => `/fixture/keys/${id}/`,
      revokeApiKey: (id) => `/fixture/keys/${id}/revoke/`,
    },
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceRole: "workspace_member",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "actor" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock(
  "ag-grid-react",
  async () => await import("../../providers/__tests__/grid-mock"),
);
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../../providers/ui/CreditBalanceChip", () => ({
  default: () => null,
}));
vi.mock("../CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../EditKeyDialog", () => ({ default: () => null }));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "fixture-gateway",
    gateway: { baseUrl: "https://gateway.example.test/v1" },
    hosted: true,
    deploymentModeConfirmed: true,
  }),
}));
vi.mock("../hooks/useApiKeys", async (importOriginal) => ({
  ...(await importOriginal()),
  // Keep the real rotation hook, composition and React Query mutation cache.
  useApiKeys: () => ({ data: [fixture.key], isLoading: false, isError: false }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: fixture.key, isLoading: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({
    data: {
      providers: [
        {
          name: "fixture",
          pushed: true,
          healthy: true,
          request_count: 10,
          models: ["chat-fixture", "excluded-fixture"],
        },
      ],
    },
  }),
}));
vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

afterEach(() => vi.restoreAllMocks());

beforeEach(() => {
  vi.clearAllMocks();
  // useMediaQuery (stacked cards below 640px) needs a working matchMedia.
  vi.stubGlobal("matchMedia", (query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  fixture.failRevoke = false;
  fixture.key = { ...fixture.key, allowedModels: [], allowedProviders: [] };
  fixture.reply = { status: "revoked", gateway_revocation_confirmed: true };
  fixture.post.mockImplementation(async (url) => {
    if (url === "/fixture/keys/") {
      return {
        data: {
          result: {
            id: "new-row",
            name: fixture.key.name,
            key: SECRET_FIXTURE,
            status: "active",
            gateway_key_id: "replacement-gateway-id",
            allowed_models: ["fixture/chat-fixture"],
            allowed_providers: ["fixture"],
            rotation: {
              expiry_copied: true,
              ...(fixture.failRevoke ? { status: "active" } : fixture.reply),
            },
          },
        },
      };
    }
    throw new Error("Unexpected fixture request");
  });
});

function renderWithCache() {
  let client;
  function Page() {
    client = useQueryClient();
    return <KeyManagementSection />;
  }
  const view = renderPage(<Page />);
  return { ...view, client };
}

async function openRotationConfirmation(user) {
  await user.click(
    screen.getByRole("button", { name: "Actions for Rotation fixture" }),
  );
  await user.click(screen.getByRole("menuitem", { name: "Rotate" }));
  return screen.findByRole("dialog", { name: "Rotate Rotation fixture?" });
}

async function rotate(user) {
  const confirm = await openRotationConfirmation(user);
  await user.click(within(confirm).getByRole("button", { name: "Rotate key" }));
  return screen.findByRole("dialog", { name: "Copy your new key" });
}

describe("rotation enforcement notes", () => {
  it("hands off the replacement's exact key, gateway id and access lists without another mutation", async () => {
    const user = userEvent.setup();
    renderWithCache();
    const reveal = await rotate(user);
    await user.click(
      within(reveal).getByRole("button", { name: "Copy cURL request" }),
    );
    const code = await navigator.clipboard.readText();
    expect(code).toContain(`export AGENTCC_API_KEY='${SECRET_FIXTURE}'`);
    expect(code).toContain('"model": "fixture/chat-fixture"');
    expect(code).not.toContain("excluded-fixture");
    expect(
      within(reveal).getByRole("link", { name: "View logs for this key" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?api_key_id=replacement-gateway-id",
    );
    expect(within(reveal).getByText(outcomeCopy.confirmed)).toBeVisible();
    expect(fixture.post).toHaveBeenCalledTimes(1);
    expect(fixture.patch).not.toHaveBeenCalled();
  });

  it("uses the key's grants for examples when the source refreshes and the reply omits grants", async () => {
    const user = userEvent.setup();
    const { rerender } = renderPage(<KeyManagementSection />);
    const confirm = await openRotationConfirmation(user);
    fixture.key = {
      ...fixture.key,
      allowedModels: ["fixture/excluded-fixture"],
      allowedProviders: ["fixture"],
    };
    rerender(<KeyManagementSection />);
    fixture.post.mockResolvedValueOnce({
      data: {
        result: {
          id: "new-row",
          key: SECRET_FIXTURE,
          status: "active",
          rotation: fixture.reply,
        },
      },
    });

    await user.click(
      within(confirm).getByRole("button", { name: "Rotate key" }),
    );
    const reveal = within(
      await screen.findByRole("dialog", { name: "Copy your new key" }),
    );
    // The server copies the grants itself: the ones on this page may be old.
    expect(fixture.post).toHaveBeenCalledExactlyOnceWith("/fixture/keys/", {
      name: fixture.key.name,
      rotates_key_id: "old-row",
      revoke_rotated_key: true,
    });
    await user.click(reveal.getByRole("button", { name: "Copy cURL request" }));
    const code = await navigator.clipboard.readText();
    expect(code).toContain('"model": "fixture/excluded-fixture"');
    expect(code).not.toContain("fixture/chat-fixture");
  });

  it("says in the dialog why a key is not replaced, and leads to a new secret", async () => {
    const why = "This key cannot be replaced: these name it: budgets.";
    fixture.post.mockRejectedValueOnce(
      Object.assign(new Error(why), { code: "key_cannot_be_replaced" }),
    );
    const user = userEvent.setup();
    renderPage(<KeyManagementSection />);
    const confirm = await openRotationConfirmation(user);
    await user.click(
      within(confirm).getByRole("button", { name: "Rotate key" }),
    );
    expect(await within(confirm).findByRole("alert")).toHaveTextContent(why);
    expect(
      within(confirm).queryByText(/Rotation creates a new key/),
    ).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    await user.click(
      within(confirm).getByRole("button", { name: "Rotate secret" }),
    );
    expect(
      await screen.findByRole("dialog", {
        name: "Rotate the secret of Rotation fixture?",
      }),
    ).toBeInTheDocument();
    expect(fixture.post).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the key changed meanwhile", "key_changed_meanwhile"],
    ["its budget did not move to the new key", "key_budget_not_moved"],
  ])("lets a person try again when %s", async (_why, code) => {
    fixture.post.mockRejectedValueOnce(
      Object.assign(new Error("This key was not replaced. Try again."), {
        code,
      }),
    );
    const user = userEvent.setup();
    renderPage(<KeyManagementSection />);
    const confirm = await openRotationConfirmation(user);
    const again = within(confirm).getByRole("button", { name: "Rotate key" });
    await user.click(again);
    expect(await within(confirm).findByRole("alert")).toHaveTextContent(
      "Try again.",
    );
    await user.click(again);
    expect(
      await screen.findByRole("dialog", { name: "Copy your new key" }),
    ).toBeInTheDocument();
  });

  it("copies SDK activation for the replacement without repeating rotation or sending inference", async () => {
    fixture.reply = { status: "revoked", gateway_revocation_confirmed: false };
    const user = userEvent.setup();
    const writes = vi.spyOn(Storage.prototype, "setItem");
    const fetch = vi.spyOn(globalThis, "fetch");
    renderWithCache();
    const reveal = await rotate(user);
    for (const language of ["Python", "TypeScript"]) {
      await user.click(within(reveal).getByRole("tab", { name: language }));
      expect(
        within(reveal).getByRole("combobox", {
          name: "Model for first request",
        }),
      ).toHaveTextContent("chat-fixture (fixture)");
      await user.click(
        within(reveal).getByRole("button", { name: "Copy setup commands" }),
      );
      expect(await navigator.clipboard.readText()).toContain(
        `export AGENTCC_API_KEY='${SECRET_FIXTURE}'`,
      );
      await user.click(
        within(reveal).getByRole("button", {
          name: `Copy ${language} request`,
        }),
      );
      const code = await navigator.clipboard.readText();
      expect(code).toContain('"fixture/chat-fixture"');
      expect(code).toContain('"https://gateway.example.test/v1"');
      expect(code).toContain(
        language === "Python"
          ? 'os.environ["AGENTCC_API_KEY"]'
          : "process.env.AGENTCC_API_KEY",
      );
      expect(code).not.toContain(SECRET_FIXTURE);
      expect(code).not.toContain("excluded-fixture");
      expect(within(reveal).getByText(outcomeCopy.local)).toBeVisible();
      expect(within(reveal).queryByText(outcomeCopy.confirmed)).toBeNull();
    }
    expect(
      within(reveal).getByRole("link", { name: "View logs for this key" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?api_key_id=replacement-gateway-id",
    );
    for (const link of within(reveal).getAllByRole("link"))
      expect(link.href).not.toContain(SECRET_FIXTURE);
    expect(writes.mock.calls.flat().join("\n")).not.toContain(SECRET_FIXTURE);
    expect(fixture.post).toHaveBeenCalledTimes(1);
    expect(fixture.post).toHaveBeenCalledWith(
      "/fixture/keys/",
      expect.objectContaining({
        rotates_key_id: "old-row",
        revoke_rotated_key: true,
      }),
    );
    expect(fixture.patch).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("separates local revocation from explicit gateway confirmation", async () => {
    const user = userEvent.setup();
    renderWithCache();
    const reveal = await rotate(user);
    const confirmation = within(reveal).getByText(outcomeCopy.confirmed);
    expect(confirmation).toBeVisible();
    expect(confirmation.textContent).toBe(outcomeCopy.confirmed);
    expect(confirmation.closest('[role="alert"]')).toBeNull();
    expect(
      within(reveal).getByText(
        /Some requests using the old key may still be accepted\./,
      ),
    ).toBeVisible();
    expect(within(reveal).queryByText(/401/)).toBeNull();
    expect(within(reveal).queryByText(outcomeCopy.local)).toBeNull();
    expect(within(reveal).queryByText(outcomeCopy.pending)).toBeNull();
  });

  it.each([
    [
      "pending gateway push",
      {
        status: "revoked",
        gateway_revocation_confirmed: false,
        warning: PENDING_WARNING,
      },
    ],
    [
      "unconfirmed without warning",
      { status: "revoked", gateway_revocation_confirmed: false },
    ],
    ["legacy response without confirmation", { status: "revoked" }],
    [
      "contradictory warning",
      {
        status: "revoked",
        gateway_revocation_confirmed: true,
        warning: PENDING_WARNING,
      },
    ],
  ])("does not claim 401s for %s", async (_, reply) => {
    fixture.reply = reply;
    const user = userEvent.setup();
    renderWithCache();
    const reveal = await rotate(user);
    // The key is masked until shown (key-masking change): show it first.
    await user.click(within(reveal).getByRole("button", { name: "Show key" }));
    expect(within(reveal).getByText(SECRET_FIXTURE)).toBeVisible();
    const note = within(reveal).getByText(outcomeCopy.local);
    expect(note).toBeVisible();
    expect(note.textContent).toBe(outcomeCopy.local);
    expect(note.closest('[role="alert"]')).toHaveClass(
      "MuiAlert-standardWarning",
    );
    expect(within(reveal).queryByText(outcomeCopy.pending)).toBeNull();
    expect(within(reveal).queryByText(/401/)).toBeNull();
    expect(within(reveal).queryByText(outcomeCopy.confirmed)).toBeNull();
    expect(within(reveal).queryByText(PENDING_WARNING)).toBeNull();
  });

  it.each([
    [
      true,
      "Gateway authentication failed. Ask your administrator to check the gateway credentials.",
    ],
    [false, "upstream credential details must not be shown"],
  ])(
    "keeps only allowlisted recovery guidance (allowed=%s)",
    async (allowed, warning) => {
      fixture.reply = {
        status: "revoked",
        gateway_revocation_confirmed: true,
        warning,
      };
      const user = userEvent.setup();
      renderWithCache();
      const reveal = within(await rotate(user));
      expect(reveal.getByText(outcomeCopy.local)).toBeVisible();
      expect(reveal.queryByText(outcomeCopy.confirmed)).toBeNull();
      if (allowed) expect(reveal.getByText(warning)).toBeVisible();
      else expect(reveal.queryByText(warning)).toBeNull();
    },
  );

  it("keeps the replacement visible without a containment claim when a reply does not confirm local revocation", async () => {
    fixture.failRevoke = true;
    const user = userEvent.setup();
    renderWithCache();
    const reveal = await rotate(user);
    // The key is masked until shown (key-masking change): show it first.
    await user.click(within(reveal).getByRole("button", { name: "Show key" }));
    expect(within(reveal).getByText(SECRET_FIXTURE)).toBeVisible();
    const note = within(reveal).getByText(outcomeCopy.pending);
    expect(note).toBeVisible();
    expect(note.closest('[role="alert"]')).toHaveClass(
      "MuiAlert-standardWarning",
    );
    expect(within(reveal).queryByText(/401/)).toBeNull();
    expect(within(reveal).queryByText(outcomeCopy.confirmed)).toBeNull();
    expect(within(reveal).queryByText(outcomeCopy.local)).toBeNull();
  });
});

describe("show-once rotation mutation cache", () => {
  it.each([false, true])(
    "Done removes both secret copies immediately; pending=%s",
    async (pending) => {
      if (pending)
        fixture.reply = {
          status: "revoked",
          gateway_revocation_confirmed: false,
          warning: PENDING_WARNING,
        };
      const user = userEvent.setup();
      const { client } = renderWithCache();
      const cache = client.getMutationCache();
      const unrelated = cache.build(client, {
        gcTime: Infinity,
        mutationFn: vi.fn(),
      });
      const reveal = await rotate(user);
      const cached = cache
        .getAll()
        .find((entry) => entry.state.data?.secret === SECRET_FIXTURE);
      expect(cached).toBeDefined();
      expect(cached.state.data.created.key).toBe(SECRET_FIXTURE);
      await user.click(within(reveal).getByRole("tab", { name: "Python" }));
      expect(within(reveal).getByText(/export AGENTCC_API_KEY=/)).toBeVisible();
      await user.click(within(reveal).getByRole("button", { name: "Done" }));
      // Do not wait for GC: dismissal itself removes this exact cache entry.
      expect(cache.getAll()).not.toContain(cached);
      expect(cache.getAll()).toContain(unrelated);
      expect(
        cache
          .getAll()
          .some(
            (entry) =>
              entry.state.data?.secret === SECRET_FIXTURE ||
              entry.state.data?.created?.key === SECRET_FIXTURE,
          ),
      ).toBe(false);
      await waitFor(() =>
        expect(screen.queryByText(SECRET_FIXTURE)).toBeNull(),
      );
      expect(screen.queryByText(/export AGENTCC_API_KEY=/)).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Copy Python request" }),
      ).toBeNull();
      expect(fixture.post).toHaveBeenCalledTimes(1);
      cache.remove(unrelated);
    },
  );

  it("collects an unobserved rotation reply when the page unmounts", async () => {
    const user = userEvent.setup();
    const { client, unmount } = renderWithCache();
    const reveal = await rotate(user);
    await user.click(within(reveal).getByRole("tab", { name: "TypeScript" }));
    expect(within(reveal).getByText(/export AGENTCC_API_KEY=/)).toBeVisible();
    expect(
      client
        .getMutationCache()
        .getAll()
        .some((entry) => entry.state.data?.secret),
    ).toBe(true);
    unmount();
    await waitFor(() =>
      expect(client.getMutationCache().getAll()).toHaveLength(0),
    );
    expect(screen.queryByText(SECRET_FIXTURE)).toBeNull();
    expect(screen.queryByText(/export AGENTCC_API_KEY=/)).toBeNull();
    expect(fixture.post).toHaveBeenCalledTimes(1);
  });
});

it("remote provisioning failure shows activated failure copy and no secret", async () => {
  fixture.post.mockRejectedValueOnce({
    response: { data: { code: "KEY_PROVISIONING_FAILED" } },
  });
  const user = userEvent.setup();
  const { client } = renderWithCache();
  await user.click(
    screen.getByRole("button", { name: "Actions for Rotation fixture" }),
  );
  await user.click(screen.getByRole("menuitem", { name: "Rotate" }));
  const confirm = await screen.findByRole("dialog", {
    name: "Rotate Rotation fixture?",
  });
  await user.click(within(confirm).getByRole("button", { name: "Rotate key" }));
  await waitFor(() =>
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Rotation could not be confirmed: the new key could not be retrieved. Check the key list before you try again.",
      expect.objectContaining({ variant: "error" }),
    ),
  );
  expect(
    screen.queryByRole("dialog", { name: "Copy your new key" }),
  ).toBeNull();
  expect(
    client
      .getMutationCache()
      .getAll()
      .some((entry) => entry.state.data?.secret),
  ).toBe(false);
});
