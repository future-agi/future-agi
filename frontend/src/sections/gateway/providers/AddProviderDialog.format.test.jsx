import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";
import { apiFormatDisplayName } from "./utils";

// Exercise discovery-ON behavior; launch-OFF is covered by discoveryOff.
vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: true,
}));

const { updateMutate, fetchMutate, saved } = vi.hoisted(() => ({
  updateMutate: vi.fn(),
  fetchMutate: vi.fn(),
  saved: { models: [] },
}));

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: updateMutate, isPending: false }),
  useFetchProviderModels: () => ({
    // Opening an existing provider reads its saved list without a probe; only
    // a provider listing counts as discovery.
    mutate: (vars, opts) =>
      vars.savedModelsOnly
        ? opts?.onSuccess?.({ models: saved.models })
        : fetchMutate(vars, opts),
    isPending: false,
  }),
}));

const renderDialog = (provider) => {
  saved.models = provider?.config?.models ?? [];
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        provider={provider}
      />
    </QueryClientProvider>,
  );
};

const openAdvanced = async () => {
  const toggle = screen.getByRole("button", {
    name: "Advanced connection settings",
  });
  if (toggle.getAttribute("aria-expanded") !== "true") {
    await userEvent.click(toggle);
  }
};
// The format lives under Advanced connection settings, collapsed on open.
const formatField = async () => {
  await openAdvanced();
  return screen.getByRole("combobox", { name: /^API format/ });
};
const pickProvider = async (label) => {
  await userEvent.click(screen.getByRole("combobox", { name: /^Provider/ }));
  await userEvent.click(
    screen.getByRole("option", { name: label, exact: true }),
  );
};

// Types a key, waits for its listing to open Save, then saves.
const enterKeyAndSave = async (key) => {
  fireEvent.change(screen.getByLabelText(/^API key/), {
    target: { value: key },
  });
  await waitFor(
    () =>
      expect(
        screen.getByRole("button", { name: "Save changes" }),
      ).toBeEnabled(),
    { timeout: 3000 },
  );
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
};

beforeEach(() => {
  updateMutate.mockReset();
  fetchMutate.mockReset();
  fetchMutate.mockImplementation((_vars, opts) => {
    setTimeout(() => opts.onSuccess({ models: ["synthetic-model"] }), 0);
  });
});

// Extends the contributor's #2281 transitions to the discovery and save payloads.
describe("provider format transitions", () => {
  it.each([
    ["Anthropic", "anthropic", "anthropic"],
    ["Google (Gemini)", "google", "google"],
    ["Azure OpenAI", "azure", "azure"],
    ["OpenAI", "openai", "openai"],
  ])(
    "selects, discovers and saves the native adapter for %s",
    async (label, name, format) => {
      renderDialog();
      if (name === "openai") await pickProvider("Anthropic");
      await pickProvider(label);
      expect(await formatField()).toHaveTextContent(
        apiFormatDisplayName(format),
      );
      // Only a single-format preset locks the field; OpenAI, Anthropic and
      // Google offer a second compatible format.
      if (format === "azure") {
        expect(await formatField()).toHaveAttribute("aria-disabled", "true");
      } else {
        expect(await formatField()).not.toHaveAttribute(
          "aria-disabled",
          "true",
        );
      }

      fireEvent.change(screen.getByLabelText(/^Base URL/), {
        target: { value: "https://provider.example.test" },
      });
      fireEvent.change(screen.getByLabelText(/^API key/), {
        target: { value: "synthetic-provider-key" },
      });
      if (format === "azure") {
        expect(
          screen.queryByText(/This list is fetched live/),
        ).not.toBeInTheDocument();
        expect(
          screen.getByText(
            /Enter the deployment names from your Azure resource/,
          ),
        ).toBeInTheDocument();
        await userEvent.type(
          screen.getByPlaceholderText("Type or paste Azure deployment names"),
          "production-chat{enter}",
        );
        expect(fetchMutate).not.toHaveBeenCalled();
      } else {
        await waitFor(() =>
          expect(fetchMutate).toHaveBeenCalledWith(
            expect.objectContaining({ apiFormat: format }),
            expect.any(Object),
          ),
        );
        await userEvent.click(
          await screen.findByRole("button", { name: /^Select all \d+$/ }),
        );
      }
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Add provider" }),
        ).toBeEnabled(),
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Add provider" }),
      );
      expect(updateMutate).toHaveBeenCalledWith(
        expect.objectContaining({
          name,
          config: expect.objectContaining({ api_format: format }),
        }),
        expect.any(Object),
      );
    },
  );

  it("starts Custom on its default format and permits explicit selection", async () => {
    renderDialog();
    await pickProvider("Anthropic");
    await pickProvider("Custom / Self-hosted");
    // Switching provider starts the new preset from its own default format.
    expect(await formatField()).toHaveTextContent("OpenAI");
    expect(await formatField()).not.toHaveAttribute("aria-disabled", "true");
    await userEvent.click(await formatField());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["OpenAI", "Anthropic", "Google"]);
    await userEvent.click(
      screen.getByRole("option", { name: "Google", exact: true }),
    );
    expect(await formatField()).toHaveTextContent("Google");
    await pickProvider("Anthropic");
    expect(await formatField()).toHaveTextContent("Anthropic");
  });

  it("falls back to Custom's default when the previous format is unsupported", async () => {
    renderDialog();
    await pickProvider("Azure OpenAI");
    expect(await formatField()).toHaveTextContent("Azure");
    await pickProvider("Custom / Self-hosted");
    expect(await formatField()).toHaveTextContent("OpenAI");
  });

  it("does not silently rewrite an existing Google OpenAI-compatible connection", async () => {
    renderDialog({
      name: "google",
      config: {
        base_url: "https://provider.example.test/v1beta/openai",
        api_format: "openai",
        models: ["synthetic-model"],
      },
    });
    expect(await formatField()).toHaveTextContent("OpenAI");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateMutate.mock.calls[0][0].config.api_format).toBe("openai");
  });

  it("allows explicitly repairing a saved named provider's stale adapter", async () => {
    renderDialog({
      name: "anthropic",
      config: {
        base_url: "https://provider.example.test",
        api_format: "openai",
        models: ["synthetic-model"],
      },
    });
    expect(await formatField()).toHaveTextContent("OpenAI");
    await userEvent.click(await formatField());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["OpenAI", "Anthropic"]);
    await userEvent.click(
      screen.getByRole("option", { name: "Anthropic", exact: true }),
    );
    // A new format takes the key typed again; the stored one is not reused.
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateMutate).not.toHaveBeenCalled();
    expect(screen.getAllByText(/Re-enter the API key/).length).toBeGreaterThan(
      0,
    );

    await enterKeyAndSave("synthetic-provider-key");
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_format: "anthropic",
      api_key: "synthetic-provider-key",
    });
  });

  it("edits native Azure deployments without listing catalogue models", async () => {
    renderDialog({
      name: "azure",
      config: {
        base_url: "https://resource.example.test",
        api_format: "azure",
        models: ["production-chat"],
      },
    });
    expect(fetchMutate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "production-chat",
    ]);
  });

  it.each(["my-proxy", "constructor", "toString"])(
    "reopens saved custom provider %s and saves an explicitly changed format",
    async (name) => {
      renderDialog({
        name,
        config: {
          base_url: "https://provider.example.test",
          api_format: "anthropic",
          models: ["synthetic-model"],
        },
      });
      expect(await formatField()).toHaveTextContent("Anthropic");
      expect(await formatField()).not.toHaveAttribute("aria-disabled", "true");
      await userEvent.click(await formatField());
      expect(
        screen.getAllByRole("option").map((option) => option.textContent),
      ).toEqual([
        "OpenAI",
        "Anthropic",
        "Cohere",
        "Google",
        "Gemini",
        "Azure",
        "Bedrock",
        "Deepgram",
        "System One (decision models)",
      ]);
      await userEvent.click(
        screen.getByRole("option", { name: "Google", exact: true }),
      );
      expect(await formatField()).toHaveTextContent("Google");
      await enterKeyAndSave("synthetic-provider-key");
      expect(updateMutate).toHaveBeenCalledWith(
        expect.objectContaining({
          name,
          config: expect.objectContaining({
            api_format: "google",
            api_key: "synthetic-provider-key",
          }),
        }),
        expect.any(Object),
      );
    },
  );
});

// Deepgram (native speech adapter), Telnyx and API Route are offered as their
// own presets, with the base URL and path prefix the gateway's
// provider_presets.go uses for them.
describe("speech and router presets", () => {
  const addListedProvider = async () => {
    fireEvent.change(screen.getByLabelText(/^API key/), {
      target: { value: "synthetic-provider-key" },
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await userEvent.click(
      await screen.findByRole("button", { name: /^Select all \d+$/ }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add provider" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Add provider" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
    return updateMutate.mock.calls[0][0];
  };

  it("adds Deepgram on its host-root base URL with no OpenAI path prefix", async () => {
    renderDialog();
    await pickProvider("Deepgram");
    expect(screen.getByLabelText(/^Base URL/)).toHaveValue(
      "https://api.deepgram.com",
    );
    expect(await formatField()).toHaveTextContent("Deepgram");

    const saved = await addListedProvider();
    expect(saved.name).toBe("deepgram");
    expect(saved.config).toMatchObject({
      base_url: "https://api.deepgram.com",
      api_format: "deepgram",
      api_key: "synthetic-provider-key",
      models: ["synthetic-model"],
    });
    expect(saved.config).not.toHaveProperty("api_path_prefix");
  });

  it.each([
    ["Telnyx", "telnyx", "https://api.telnyx.com/v2/ai", "/openai"],
    ["API Route", "api-route", "https://global.api-route.com", "/v1"],
    ["GreenPT", "greenpt", "https://api.greenpt.ai", "/v1"],
  ])(
    "adds %s with the gateway's base URL and path prefix",
    async (label, name, baseUrl, prefix) => {
      renderDialog();
      await pickProvider(label);
      expect(screen.getByLabelText(/^Base URL/)).toHaveValue(baseUrl);

      const saved = await addListedProvider();
      expect(saved.name).toBe(name);
      expect(saved.config).toMatchObject({
        base_url: baseUrl,
        api_format: "openai",
        api_path_prefix: prefix,
        api_key: "synthetic-provider-key",
      });
    },
  );
});
