import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import ConfigHistoryDrawer from "./ConfigHistoryDrawer";

// The restore-with-caps-off confirm asks once, in its title, and says the
// consequence in one sentence.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const { get, activate, history } = vi.hoisted(() => ({
  get: vi.fn(),
  activate: vi.fn(),
  history: { current: { data: [], isLoading: false } },
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfigHistory: () => history.current,
  useActivateOrgConfig: () => ({ mutate: activate, isPending: false }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    gateway: {
      orgConfig: { diff: (id) => `/agentcc/org-configs/${id}/diff/` },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const EMPTY = { added: {}, removed: {}, changed: {} };

const version = (id, number, active, budgets) => ({
  id,
  version: number,
  is_active: active,
  budgets,
});
const ON = { enabled: true, admission_caps_enabled: true, policy_revision: 3 };
const OFF = {
  enabled: true,
  admission_caps_enabled: false,
  policy_revision: 3,
};

let client;
function renderDrawer(versions) {
  history.current = { data: versions, isLoading: false };
  return render(
    <QueryClientProvider client={client}>
      <ConfigHistoryDrawer open onClose={vi.fn()} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  activate.mockReset();
  get.mockReset();
  get.mockResolvedValue({
    data: { result: { from_version: 4, to_version: 2, routing: EMPTY } },
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

describe("restoring a version that has daily caps on", () => {
  it("asks in the title and says one consequence", async () => {
    const user = userEvent.setup();
    renderDrawer([
      version("cfg-4", 4, true, OFF),
      version("cfg-2", 2, false, ON),
    ]);
    await user.click(screen.getByRole("button", { name: "Activate" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Restore version 2?",
    });
    const body = within(dialog).getByText(/daily caps/);
    expect(body.textContent).not.toMatch(/\?/);
    expect(body.textContent.split(/(?<=[.!?])\s+/)).toHaveLength(1);
    expect(
      within(dialog).getByRole("button", { name: "Restore with caps off" }),
    ).toBeEnabled();
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toBeVisible();
  });
});
