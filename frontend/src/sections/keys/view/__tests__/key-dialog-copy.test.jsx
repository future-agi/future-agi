// Both keys pages, Keys (ActionMenu) and Settings > API keys (its cell
// renderer), confirm Delete, Disable and Re-enable with the same words:
// the title asks, the body says what happens to the key,
// and the confirm button names the action. No "Are you sure" line repeats the
// title.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import ActionMenu from "src/sections/keys/view/ActionMenu";
import SettingsKeyCell from "src/pages/dashboard/settings/api-keys/CellRenderer";
import { PersonalKeyControl } from "../PersonalKeySnippet";
import { PersonalKeyContext } from "src/components/personal-key-snippet-context";

const state = vi.hoisted(() => ({
  post: vi.fn(),
  remove: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: state.post, delete: state.remove },
  endpoints: {
    keys: {
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
      enableKey: "/accounts/key/enable_key/",
      setKeyScope: "/accounts/key/set_key_scope/",
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: state.snack,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "fixture-user" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "fixture-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "fixture-ws",
    currentWorkspaceName: "Fixture workspace",
  }),
}));

function withClient(node) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

beforeEach(() => {
  state.post.mockReset().mockResolvedValue({ data: { status: true } });
  state.remove.mockReset().mockResolvedValue({ data: { status: true } });
  state.snack.mockReset();
});

const row = { id: "fixture-key-id", type: "user", key_name: "Fixture key" };

const CASES = [
  [
    true,
    "Delete key",
    "Code that uses its API key and secret key will stop working. This can't be undone.",
    "deleted",
  ],
  [
    true,
    "Disable key",
    "Its API key and secret key will stop working. You can re-enable the key later.",
    "disabled",
  ],
  [
    false,
    "Re-enable key",
    "Its API key and secret key will work again.",
    "re-enabled",
  ],
];

const BANNED = /\b(never|until|yet|always|now|no longer|hosted)\b|coming soon/i;

function expectNoBannedWords(dialog) {
  const text = document.createTreeWalker(dialog, NodeFilter.SHOW_TEXT);
  // Reading text nodes separately preserves word boundaries between lines.
  while (text.nextNode())
    expect(text.currentNode.textContent).not.toMatch(BANNED);
}

async function openFromMenu(menuText) {
  fireEvent.click(
    screen.getByRole("button", { name: "Actions for Fixture key" }),
  );
  const menu = await screen.findByRole("menu");
  fireEvent.click(within(menu).getByText(menuText));
  return screen.findByRole("dialog");
}

async function expectDialogCopy(dialog, action, effect, done) {
  expect(
    within(dialog).getByRole("heading", { name: `${action}?` }),
  ).toBeInTheDocument();
  expect(dialog).toHaveTextContent("Key: Fixture key");
  expect(within(dialog).getByText(effect, { exact: true })).toBeInTheDocument();
  const confirm = within(dialog).getByRole("button", { name: action });
  expect(confirm).toBeInTheDocument();
  expect(dialog).not.toHaveTextContent(/Are you sure/);
  expectNoBannedWords(dialog);
  fireEvent.click(confirm);
  await waitFor(() =>
    expect(state.snack).toHaveBeenCalledWith(done, { variant: "success" }),
  );
  expect(state.snack.mock.calls[0][0]).not.toMatch(BANNED);
}

describe("key confirmation copy", () => {
  it.each(CASES)(
    "Keys page, enabled=%s: %s",
    async (enabled, action, effect, pastTense) => {
      render(withClient(<ActionMenu data={{ ...row, enabled }} />));
      await expectDialogCopy(
        await openFromMenu(action),
        action,
        effect,
        `Fixture key has been ${pastTense}`,
      );
    },
  );

  it.each(CASES)(
    "Settings > API keys, enabled=%s: %s",
    async (enabled, action, effect, pastTense) => {
      render(
        withClient(
          <SettingsKeyCell
            data={{ ...row, enabled }}
            column={{ colDef: { field: "id" } }}
          />,
        ),
      );
      await expectDialogCopy(
        await openFromMenu(action),
        action,
        effect,
        `Fixture key has been ${pastTense}`,
      );
    },
  );

  it("does not promise to re-enable an expired key when disabling it", async () => {
    render(
      withClient(
        <ActionMenu data={{ ...row, enabled: true, is_expired: true }} />,
      ),
    );
    await expectDialogCopy(
      await openFromMenu("Disable key"),
      "Disable key",
      "The key has expired and can't be re-enabled.",
      "Fixture key has been disabled",
    );
  });

  it("says what each action does in plain words", async () => {
    // Confirmations describe the effect before any request is made, and
    // acknowledgement names the same action after it succeeds.
    for (const [enabled, action, effect, pastTense] of CASES) {
      state.post.mockClear();
      state.remove.mockClear();
      state.snack.mockClear();
      const { unmount } = render(
        withClient(
          <SettingsKeyCell
            data={{ ...row, enabled }}
            column={{ colDef: { field: "id" } }}
          />,
        ),
      );
      const dialog = await openFromMenu(action);
      expect(state.post).not.toHaveBeenCalled();
      expect(state.remove).not.toHaveBeenCalled();
      await expectDialogCopy(
        dialog,
        action,
        effect,
        `Fixture key has been ${pastTense}`,
      );
      unmount();
    }
  });

  it.each([
    [
      "full",
      "Make read-only",
      "observe:read",
      "Read-only (Observe)",
      "The key will only read traces, runs and threads through the query API. Sending data and every other call will be refused.",
    ],
    [
      "observe:read",
      "Allow full access",
      "full",
      "Full access",
      "The key will act with your full access again.",
    ],
  ])(
    "keeps the %s access confirmation and completion free of banned words",
    async (scope, action, nextScope, label, effect) => {
      render(
        withClient(<ActionMenu data={{ ...row, enabled: true, scope }} />),
      );
      const dialog = await openFromMenu(action);
      expect(
        within(dialog).getByRole("heading", { name: `${action}?` }),
      ).toBeInTheDocument();
      expect(dialog).toHaveTextContent("Fixture key");
      expect(dialog).toHaveTextContent(label);
      expect(
        within(dialog).getByText(effect, { exact: true }),
      ).toBeInTheDocument();
      expectNoBannedWords(dialog);
      fireEvent.click(within(dialog).getByRole("button", { name: action }));
      await waitFor(() => expect(state.snack).toHaveBeenCalledTimes(1));
      expect(state.post).toHaveBeenCalledWith("/accounts/key/set_key_scope/", {
        key_id: row.id,
        scope: nextScope,
      });
      const done = state.snack.mock.calls[0][0];
      expect(done).toContain("Fixture key");
      expect(done).toContain(label);
      expect(done).not.toMatch(BANNED);
    },
  );
});

// The personal key line beside code snippets says what fills the snippet and
// what clears it, without "until".
describe("personal key line", () => {
  const renderControl = (pair) =>
    render(
      <PersonalKeyContext.Provider
        value={{ pair, create: vi.fn(), forget: vi.fn() }}
      >
        <PersonalKeyControl />
      </PersonalKeyContext.Provider>,
    );

  it("says how to fill the snippet when there is no key", () => {
    renderControl(null);
    const line = screen.getByText(
      "Use your personal API key. The example shows placeholders. Create an API key to fill them in.",
    );
    expect(line.textContent).not.toMatch(BANNED);
  });

  it("says what clears the key once it fills the snippet", () => {
    renderControl({ apiKey: "a", secretKey: "b" });
    const line = screen.getByText(
      "Your personal key fills this snippet. Leaving the page or selecting Forget key clears it.",
    );
    expect(line.textContent).not.toMatch(BANNED);
    expect(
      screen.getByRole("button", { name: "Forget key" }),
    ).toBeInTheDocument();
  });
});
