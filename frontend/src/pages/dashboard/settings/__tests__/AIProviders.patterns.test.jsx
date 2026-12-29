import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  PERMISSIONS,
  RolePermission,
  ROLES,
} from "src/utils/rolePermissionMapping";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  patch: vi.fn(),
  role: "Owner",
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, patch: mocks.patch, delete: vi.fn() },
  endpoints: {
    develop: { apiKey: { status: "/provider-status/" } },
    settings: {
      customModal: {
        getCustomModal: "/custom_models/",
        editCustomModel: "/custom_models/edit/",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", () => ({ Events: {}, trackEvent: vi.fn() }));
vi.mock("src/pages/dashboard/settings/AddCustomModal", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-model-dropdown/APIKeyReadOnlyView", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-model-dropdown/CustomModalAvatar", () => ({
  default: () => null,
}));
// Price history is covered by CustomModelPriceHistory.test.jsx.
vi.mock("src/components/custom-model-dropdown/CustomModelPriceHistory", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("@iconify/react", () => ({ Icon: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

import AIProviders from "../AIProviders";
import CustomModalKeyCard from "src/components/custom-model-dropdown/CustomModalKeyCard";

const model = {
  id: "d0ae91fc-33a9-4f0d-af45-7d3f6d9ed772",
  user_model_id: "my-custom-model",
  model_name: "provider-model-name",
  model_provider: "openai",
  input_token_cost: 0,
  output_token_cost: 2.75,
  match_pattern: "acme-*",
  match_priority: 3,
  config_json: {
    key: "masked-test-placeholder",
    api_base: "https://example.invalid",
  },
};

function renderPage(rows = [model]) {
  mocks.get.mockImplementation(async (url) => ({
    data:
      url === "/provider-status/"
        ? { result: { providers: [] } }
        : { results: rows },
  }));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <AIProviders />
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return { invalidate };
}

async function openPrices() {
  fireEvent.click(await screen.findByRole("button", { name: "Edit prices" }));
  return screen.findByRole("dialog", { name: "Edit prices" });
}

beforeEach(() => {
  mocks.role = "Owner";
  mocks.get.mockReset();
  mocks.patch.mockReset().mockResolvedValue({
    data: { status: true, result: "Model updated Successfully" },
  });
});

it.each([
  ["snake_case", model],
  [
    "camelCase",
    {
      id: model.id,
      userModelId: model.user_model_id,
      inputTokenCost: 0,
      outputTokenCost: 2.75,
      matchPattern: "acme-*",
      matchPriority: 3,
      configJson: model.config_json,
    },
  ],
])(
  "prefills only the two per-million prices from a %s card",
  async (_, row) => {
    renderPage([row]);
    const dialog = await openPrices();
    expect(
      within(dialog).getByLabelText(/Input token cost per million tokens/i),
    ).toHaveValue(0);
    expect(
      within(dialog).getByLabelText(/Output token cost per million tokens/i),
    ).toHaveValue(2.75);
    expect(within(dialog).getAllByRole("spinbutton")).toHaveLength(3);
    expect(
      within(dialog).getByLabelText("Also price models matching"),
    ).toHaveValue("acme-*");
    expect(within(dialog).getByLabelText("Match priority")).toHaveValue(3);
    expect(
      within(dialog).queryByLabelText(/key|provider|configuration|model name/i),
    ).not.toBeInTheDocument();
    expect(mocks.get.mock.calls.map(([url]) => url)).not.toContain(
      "/custom_models/edit/",
    );
  },
);

it("sends only UUID id and prices, refreshes model queries, and closes after saving", async () => {
  const { invalidate } = renderPage();
  const dialog = await openPrices();
  fireEvent.change(
    within(dialog).getByLabelText(/Output token cost per million tokens/i),
    { target: { value: "4.125" } },
  );
  fireEvent.click(within(dialog).getByRole("button", { name: "Save prices" }));
  await waitFor(() =>
    expect(mocks.patch).toHaveBeenCalledExactlyOnceWith(
      "/custom_models/edit/",
      {
        id: model.id,
        input_token_cost: 0,
        output_token_cost: 4.125,
        match_pattern: "acme-*",
        match_priority: 3,
      },
    ),
  );
  for (const key of ["customModals", "custom-models", "model-list"]) {
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] }),
    );
  }
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: "Edit prices" }),
    ).not.toBeInTheDocument(),
  );
});

it("does not submit an ancestor form when saving prices through the dialog portal", async () => {
  const ancestorSubmit = vi.fn((event) => event.preventDefault());
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <form onSubmit={ancestorSubmit}>
        <CustomModalKeyCard data={model} onDeleteClick={vi.fn()} />
      </form>
    </QueryClientProvider>,
  );
  const dialog = await openPrices();
  fireEvent.click(within(dialog).getByRole("button", { name: "Save prices" }));
  await waitFor(() => expect(mocks.patch).toHaveBeenCalledTimes(1));
  expect(ancestorSubmit).not.toHaveBeenCalled();
});

it.each([
  {
    statusCode: 400,
    message: "Input token cost must be finite and non-negative.",
  },
  {
    response: {
      status: 400,
      data: { message: "Input token cost must be finite and non-negative." },
    },
  },
])(
  "shows a server 400 and keeps the edited prices available for correction (%j)",
  async (error) => {
    mocks.patch.mockRejectedValue(error);
    renderPage();
    const dialog = await openPrices();
    fireEvent.change(
      within(dialog).getByLabelText(/Input token cost per million tokens/i),
      { target: { value: "1.25" } },
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Save prices" }),
    );
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Input token cost must be finite and non-negative.",
    );
    expect(
      within(dialog).getByLabelText(/Input token cost per million tokens/i),
    ).toHaveValue(1.25);
    expect(
      within(dialog).getByRole("button", { name: "Save prices" }),
    ).toBeEnabled();
  },
);

it.each(Object.values(ROLES))(
  "gates every card's Edit prices exactly like create for %s",
  async (role) => {
    mocks.role = role;
    renderPage([
      model,
      {
        ...model,
        id: "fd595f86-22cb-4a19-a085-a98a973b4a84",
        user_model_id: "second-model",
        config_json: null,
      },
    ]);
    const actions = await screen.findAllByRole("button", {
      name: "Edit prices",
    });
    expect(actions).toHaveLength(2);
    const allowed = !!RolePermission.API_KEYS[PERMISSIONS.CREATE][role];
    const create = screen.getByRole("button", { name: "Create custom model" });
    expect(create.disabled).toBe(!allowed);
    actions.forEach((action) => expect(action.disabled).toBe(create.disabled));
    if (!allowed) {
      fireEvent.click(actions[0]);
      expect(
        screen.queryByRole("dialog", { name: "Edit prices" }),
      ).not.toBeInTheDocument();
      expect(mocks.patch).not.toHaveBeenCalled();
    }
  },
);

it.each(["-0.1", "1e309"])(
  "does not submit invalid price %j",
  async (value) => {
    renderPage();
    const dialog = await openPrices();
    const input = within(dialog).getByLabelText(
      /Input token cost per million tokens/i,
    );
    if (value === "1e309") {
      // Browsers set badInput for overflow text; jsdom only sanitizes it to ''.
      Object.defineProperty(input, "validity", {
        configurable: true,
        value: { badInput: true },
      });
    }
    fireEvent.change(input, { target: { value } });
    const save = within(dialog).getByRole("button", { name: "Save prices" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(mocks.patch).not.toHaveBeenCalled();
  },
);

it.each([
  [null, null],
  [null, 2.75],
  [0, null],
])(
  "allows pattern-only editing with nullable prices %j / %j",
  async (input, output) => {
    renderPage([
      { ...model, input_token_cost: input, output_token_cost: output },
    ]);
    const dialog = await openPrices();
    fireEvent.change(
      within(dialog).getByLabelText("Also price models matching"),
      {
        target: { value: "new-*" },
      },
    );
    fireEvent.change(within(dialog).getByLabelText("Match priority"), {
      target: { value: "7" },
    });
    const save = within(dialog).getByRole("button", { name: "Save prices" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(mocks.patch).toHaveBeenCalledExactlyOnceWith(
        "/custom_models/edit/",
        {
          id: model.id,
          match_pattern: "new-*",
          match_priority: 7,
          ...(input !== null ? { input_token_cost: input } : {}),
          ...(output !== null ? { output_token_cost: output } : {}),
        },
      ),
    );
  },
);

it("omits a cleared price instead of silently converting it to zero", async () => {
  renderPage();
  const dialog = await openPrices();
  fireEvent.change(
    within(dialog).getByLabelText(/Output token cost per million tokens/i),
    {
      target: { value: "" },
    },
  );
  const save = within(dialog).getByRole("button", { name: "Save prices" });
  expect(save).toBeEnabled();
  fireEvent.click(save);
  await waitFor(() =>
    expect(mocks.patch).toHaveBeenCalledExactlyOnceWith(
      "/custom_models/edit/",
      {
        id: model.id,
        input_token_cost: 0,
        match_pattern: "acme-*",
        match_priority: 3,
      },
    ),
  );
});

it("discards a cancelled draft and prefills saved prices on reopen", async () => {
  renderPage();
  const dialog = await openPrices();
  fireEvent.change(
    within(dialog).getByLabelText(/Output token cost per million tokens/i),
    { target: { value: "99" } },
  );
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: "Edit prices" }),
    ).not.toBeInTheDocument(),
  );
  const reopened = await openPrices();
  expect(
    within(reopened).getByLabelText(/Output token cost per million tokens/i),
  ).toHaveValue(2.75);
  expect(mocks.patch).not.toHaveBeenCalled();
});

it.each(["acme-?", "acme-[ab]", "a".repeat(201), "*", "*-mini"])(
  "rejects invalid pattern %s",
  async (pattern) => {
    renderPage();
    const dialog = await openPrices();
    fireEvent.change(
      within(dialog).getByLabelText("Also price models matching"),
      { target: { value: pattern } },
    );
    expect(
      within(dialog).getByRole("button", { name: "Save prices" }),
    ).toBeDisabled();
  },
);

it("saves a changed pattern and priority, including clearing a pattern", async () => {
  renderPage();
  const dialog = await openPrices();
  fireEvent.change(
    within(dialog).getByLabelText("Also price models matching"),
    { target: { value: "" } },
  );
  fireEvent.change(within(dialog).getByLabelText("Match priority"), {
    target: { value: "-2" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Save prices" }));
  await waitFor(() =>
    expect(mocks.patch).toHaveBeenCalledWith("/custom_models/edit/", {
      id: model.id,
      input_token_cost: 0,
      output_token_cost: 2.75,
      match_pattern: "",
      match_priority: -2,
    }),
  );
});

it("wires optional matching fields and both values into the create form", async () => {
  // Source wiring check: the full provider create flow requires provider services.
  const { default: source } = await import("../AddCustomModal.jsx?raw");
  expect(source).toContain("<CustomModelPatternFields");
  expect(source).toContain("match_pattern: matchPattern");
  expect(source).toContain("match_priority: Number(matchPriority)");
});
