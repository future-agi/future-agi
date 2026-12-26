import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";
import SetBudgetDialog from "../budgets/SetBudgetDialog";

const { post, get, stub } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  stub: () => ({ default: () => null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post, get },
  endpoints: {
    gateway: {
      setBudget: (id) => `/agentcc/gateways/${id}/set-budget/`,
      config: (id) => `/agentcc/gateways/${id}/config/`,
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", orgLevel: 8 }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("../budgets/admission/AdmissionCapEditor", stub);
vi.mock("./ProviderConfigTab", stub);
vi.mock("./GuardrailConfigTab", stub);
vi.mock("./RoutingConfigTab", stub);
vi.mock("./CacheConfigTab", stub);
vi.mock("./RateLimitingConfigTab", stub);
vi.mock("./SecurityConfigTab", stub);
vi.mock("./AlertingConfigTab", stub);
vi.mock("./ModelDatabaseConfigTab", stub);
vi.mock("./ModelMapConfigTab", stub);

const CONFIG = {
  organization: "org-a",
  budgets: { enabled: true, org_limit: 500, warn_threshold: 0.8 },
};
const alertInput = () =>
  screen.getByRole("spinbutton", { name: "Alert threshold (%)" });
const save = () => screen.getByRole("button", { name: "Save and activate" });
const change = (input, value) => fireEvent.change(input, { target: { value } });

function createClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function renderEditor() {
  const client = createClient();
  const onClose = vi.fn();
  const editor = (open) => (
    <QueryClientProvider client={client}>
      <OrgConfigEditor
        open={open}
        onClose={onClose}
        initialConfig={CONFIG}
        defaultTab="budgets"
      />
    </QueryClientProvider>
  );
  const { rerender } = render(editor(true));
  return { setOpen: (open) => rerender(editor(open)), onClose };
}

beforeEach(() => {
  vi.resetAllMocks();
  get.mockResolvedValue({ data: { result: {} } });
  post.mockResolvedValue({
    data: { result: { version: 2, gateway_synced: true } },
  });
});

// jsdom sanitizes the number to "" without exposing the browser's badInput
// transitions. Emulate those transitions without changing the tracked value.
function nativeNumberEdit(input) {
  let badInput = false;
  Object.defineProperty(input, "validity", { get: () => ({ badInput }) });
  return (nextBadInput, inputType) => {
    badInput = nextBadInput;
    fireEvent.input(input, { inputType, target: { value: "" } });
    expect(input.value).toBe("");
  };
}

describe("Saving the org alert threshold", () => {
  it.each(["101", "150"])(
    "neither editor sends an update for %s percent",
    async (value) => {
      const dialog = render(
        <QueryClientProvider client={createClient()}>
          <SetBudgetDialog
            open
            onClose={vi.fn()}
            gatewayId="gw-1"
            budget={{ level: "org_limit", limit: 500, alert_threshold: 80 }}
          />
        </QueryClientProvider>,
      );
      const dialogSave = screen.getByRole("button", { name: "Save" });
      change(alertInput(), value);
      expect(alertInput()).toBeInvalid();
      await act(async () => fireEvent.click(dialogSave));
      expect(post).not.toHaveBeenCalled();
      expect(dialogSave).toBeDisabled();

      change(alertInput(), "1.5");
      expect(alertInput()).toBeValid();
      expect(dialogSave).toBeEnabled();
      fireEvent.click(dialogSave);
      await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
      expect(post).toHaveBeenCalledWith(
        "/agentcc/gateways/gw-1/set-budget/",
        {
          level: "org_limit",
          config: expect.objectContaining({ alert_threshold: 1.5 }),
        },
        expect.any(Object),
      );
      dialog.unmount();
      post.mockClear();

      renderEditor();
      change(
        screen.getByRole("spinbutton", { name: "Spend limit (USD)" }),
        "600",
      );
      change(alertInput(), value);
      expect(alertInput()).toHaveValue(Number(value));
      expect(alertInput()).toBeInvalid();

      await act(async () => fireEvent.click(save()));
      expect(post).not.toHaveBeenCalled();
      expect(save()).toBeDisabled();

      change(alertInput(), "1.5");
      expect(alertInput()).toBeValid();
      expect(save()).toBeEnabled();
      fireEvent.click(save());
      await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
      expect(post.mock.calls[0].slice(0, 2)).toEqual([
        "/agentcc/gateways/gw-1/update-config/",
        {
          budgets: { org_limit: 600, warn_threshold: 0.015, hard_limit: true },
        },
      ]);
    },
  );

  it("blocks Save when native input goes from blank to malformed", async () => {
    renderEditor();
    change(
      screen.getByRole("spinbutton", { name: "Spend limit (USD)" }),
      "600",
    );
    const input = alertInput();
    const nativeEdit = nativeNumberEdit(input);
    nativeEdit(false, "deleteContentBackward");
    expect(save()).toBeEnabled();

    nativeEdit(true, "insertText");
    await act(async () => fireEvent.click(save()));
    expect(post).not.toHaveBeenCalled();
    expect(input).toBeInvalid();
    expect(save()).toBeDisabled();
  });

  it("unblocks Save when native input goes from malformed to blank", async () => {
    renderEditor();
    const input = alertInput();
    const nativeEdit = nativeNumberEdit(input);
    nativeEdit(true, "insertReplacementText");
    expect(save()).toBeDisabled();

    nativeEdit(false, "deleteContentBackward");
    expect(save()).toBeEnabled();
    expect(input).toBeValid();
    expect(input).toHaveAccessibleDescription(/empty = 80%/i);
    fireEvent.click(save());
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0].slice(0, 2)).toEqual([
      "/agentcc/gateways/gw-1/update-config/",
      { budgets: { warn_threshold: 0, hard_limit: true } },
    ]);
  });

  it("keeps the invalid entry across tabs and clears it on reopening", async () => {
    const { setOpen, onClose } = renderEditor();
    change(alertInput(), "150");
    fireEvent.click(screen.getByRole("tab", { name: "Routing" }));
    expect(alertInput).toThrow();
    expect(save()).toBeDisabled();
    expect(save()).toHaveAccessibleDescription(
      /fix the alert threshold.*budgets/i,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Budgets" }));
    expect(alertInput()).toHaveValue(150);
    expect(alertInput()).toBeInvalid();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    // The entry is an edit: it is thrown away only after a yes.
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(onClose).toHaveBeenCalledOnce();
    setOpen(false);
    setOpen(true);
    await waitFor(() => expect(alertInput()).toHaveValue(80));
    expect(save()).toBeEnabled();
  });
});
