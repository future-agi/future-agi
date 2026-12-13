/* eslint-disable react/prop-types -- stand-ins take the real components' props */
// Settings > AI Providers with its real custom-model and cloud-provider cards:
// save, edit and delete go through the page's own dialogs to the API, and the
// refetched lists show the result. AIProviders.test.tsx covers search and the
// filter states with stand-in cards.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { palette } from "src/theme/palette";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return {
    ...actual,
    default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  };
});
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("@iconify/react", () => ({ Icon: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../AddCustomModal", () => ({ default: () => null }));
// Monaco does not run in jsdom: a textarea bound to the same form field.
vi.mock("src/components/form-code-editor", async () => {
  const { useController } = await import("react-hook-form");
  return {
    FormCodeEditor: ({ control, fieldName }) => {
      const { field } = useController({ control, name: fieldName });
      return (
        <textarea
          aria-label="Config JSON"
          value={field.value ?? ""}
          onChange={(event) => field.onChange(event.target.value)}
        />
      );
    },
  };
});

import AIProviders from "../AIProviders";

// Synthetic configs; nothing here is shaped like a real credential.
const BEDROCK_CONFIG = { region: "us-east-1", profile: "qa-profile" };
const VERTEX_CONFIG = { project: "qa-project", location: "us-central1" };
const LLAMA_CONFIG = { api_base: "http://llama.example.test/v1" };

let providers;
let customModels;

const cloud = (provider, displayName, id, config) => ({
  id,
  provider,
  display_name: displayName,
  type: "json",
  has_key: Boolean(config),
  masked_key: config,
});

beforeEach(() => {
  vi.clearAllMocks();
  providers = [
    cloud("bedrock", "AWS Bedrock", "key-bedrock", BEDROCK_CONFIG),
    cloud("vertex_ai", "Vertex AI", null, null),
  ];
  customModels = [
    {
      id: "cm-llama",
      user_model_id: "team-llama",
      input_token_cost: 1,
      output_token_cost: 2,
      config_json: LLAMA_CONFIG,
    },
    {
      id: "cm-draft",
      user_model_id: "draft-model",
      input_token_cost: 3,
      output_token_cost: 4,
      config_json: null,
    },
  ];
  axios.get.mockImplementation(async (url) => {
    if (url === endpoints.develop.apiKey.status) {
      return { data: { result: { providers } } };
    }
    if (url === endpoints.settings.customModal.getCustomModal) {
      return { data: { results: customModels } };
    }
    throw new Error(`unexpected GET ${url}`);
  });
  // The key endpoint creates or replaces the provider's key.
  axios.post.mockImplementation(async (url, body) => {
    if (url !== endpoints.develop.apiKey.create) {
      throw new Error(`unexpected POST ${url}`);
    }
    providers = providers.map((p) =>
      p.provider === body.provider
        ? {
            ...p,
            id: p.id ?? `key-${p.provider}`,
            has_key: true,
            masked_key: JSON.parse(body.key),
          }
        : p,
    );
    return { data: { status: true } };
  });
  axios.patch.mockImplementation(async (url, body) => {
    if (url !== endpoints.settings.customModal.editCustomModel) {
      throw new Error(`unexpected PATCH ${url}`);
    }
    customModels = customModels.map((m) =>
      m.id === body.id ? { ...m, config_json: body.config_json } : m,
    );
    return { data: { status: true } };
  });
  axios.delete.mockImplementation(async (url, options) => {
    if (url === endpoints.settings.customModal.deleteModel) {
      const ids = options?.data?.ids ?? [];
      customModels = customModels.filter((m) => !ids.includes(m.id));
    } else {
      const removed = providers.find(
        (p) => p.id && url === endpoints.develop.apiKey.delete(p.id),
      );
      if (!removed) throw new Error(`unexpected DELETE ${url}`);
      providers = providers.map((p) =>
        p === removed
          ? { ...p, id: null, has_key: false, masked_key: null }
          : p,
      );
    }
    return { data: { status: true } };
  });
});

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={createTheme({ palette: palette("light") })}>
          <MemoryRouter initialEntries={["/dashboard/settings/ai-providers"]}>
            <AIProviders />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

// Shows one category, so each card type's Edit/Delete/Add is unambiguous.
async function showCategory(title) {
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp(`^${title} \\(`) }),
  );
}

async function saveConfig(dialogTitle, config) {
  const dialog = await screen.findByRole("dialog", { name: dialogTitle });
  fireEvent.change(within(dialog).getByLabelText("Config JSON"), {
    target: { value: JSON.stringify(config) },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: dialogTitle }),
    ).not.toBeInTheDocument(),
  );
}

async function confirmDelete() {
  const dialog = await screen.findByRole("dialog", { name: /^Delete API key/ });
  fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: /^Delete API key/ }),
    ).not.toBeInTheDocument(),
  );
}

describe("Settings > AI Providers cloud provider cards", () => {
  it("saves a key for a provider without one", async () => {
    renderPage();
    await showCategory("Default cloud providers");
    expect(await screen.findByText("Vertex AI")).toBeInTheDocument();
    expect(screen.queryByText("qa-project")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    await saveConfig("Configure Vertex AI", VERTEX_CONFIG);

    expect(axios.post).toHaveBeenCalledWith(endpoints.develop.apiKey.create, {
      provider: "vertex_ai",
      key: JSON.stringify(VERTEX_CONFIG),
    });
    // The refetched status shows the saved config on the card.
    expect(await screen.findByText(/qa-project/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add" }),
    ).not.toBeInTheDocument();
  });

  it("edits a saved key and shows the new config", async () => {
    renderPage();
    await showCategory("Default cloud providers");
    expect(await screen.findByText(/qa-profile/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Configure AWS Bedrock",
    });
    // The dialog opens on the saved config.
    expect(
      JSON.parse(within(dialog).getByLabelText("Config JSON").value),
    ).toEqual(BEDROCK_CONFIG);
    const edited = { ...BEDROCK_CONFIG, profile: "qa-profile-2" };
    await saveConfig("Configure AWS Bedrock", edited);

    expect(axios.post).toHaveBeenCalledWith(endpoints.develop.apiKey.update, {
      provider: "bedrock",
      key: JSON.stringify(edited),
    });
    expect(await screen.findByText(/qa-profile-2/)).toBeInTheDocument();
  });

  it("deletes a saved key after confirming", async () => {
    renderPage();
    await showCategory("Default cloud providers");
    expect(await screen.findByText(/qa-profile/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await confirmDelete();

    expect(axios.delete).toHaveBeenCalledWith(
      endpoints.develop.apiKey.delete("key-bedrock"),
    );
    await waitFor(() =>
      expect(screen.queryByText(/qa-profile/)).not.toBeInTheDocument(),
    );
    // Both providers are keyless again, so both offer Add.
    expect(screen.getAllByRole("button", { name: "Add" })).toHaveLength(2);
  });
});

describe("Settings > AI Providers custom model cards", () => {
  it("saves a config for a custom model without one", async () => {
    renderPage();
    await showCategory("Custom model");
    expect(await screen.findByText("draft-model")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const config = { api_base: "http://draft.example.test/v1" };
    await saveConfig("Configure draft-model", config);

    expect(axios.patch).toHaveBeenCalledWith(
      endpoints.settings.customModal.editCustomModel,
      {
        model_name: "draft-model",
        input_token_cost: 3,
        output_token_cost: 4,
        id: "cm-draft",
        config_json: config,
      },
    );
    expect(await screen.findByText(/draft\.example\.test/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add" }),
    ).not.toBeInTheDocument();
  });

  it("edits a custom model's config and shows it", async () => {
    renderPage();
    await showCategory("Custom model");
    expect(await screen.findByText(/llama\.example\.test/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const edited = { api_base: "http://llama-2.example.test/v1" };
    await saveConfig("Configure team-llama", edited);

    expect(axios.patch).toHaveBeenCalledWith(
      endpoints.settings.customModal.editCustomModel,
      {
        model_name: "team-llama",
        input_token_cost: 1,
        output_token_cost: 2,
        id: "cm-llama",
        config_json: edited,
      },
    );
    expect(
      await screen.findByText(/llama-2\.example\.test/),
    ).toBeInTheDocument();
  });

  it("deletes a custom model after confirming", async () => {
    renderPage();
    await showCategory("Custom model");
    expect(await screen.findByText("team-llama")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await confirmDelete();

    expect(axios.delete).toHaveBeenCalledWith(
      endpoints.settings.customModal.deleteModel,
      { data: { ids: ["cm-llama"] } },
    );
    await waitFor(() =>
      expect(screen.queryByText("team-llama")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("draft-model")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Custom model \(1\)/ }),
    ).toBeInTheDocument();
  });
});
