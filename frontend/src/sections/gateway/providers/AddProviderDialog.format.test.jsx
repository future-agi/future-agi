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
import { DEEPGRAM_API_FORMAT } from "./utils";

const { updateMutate, fetchMutate } = vi.hoisted(() => ({
  updateMutate: vi.fn(),
  fetchMutate: vi.fn(),
}));

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: updateMutate, isPending: false }),
  useFetchProviderModels: () => ({ mutate: fetchMutate, isPending: false }),
}));

const renderDialog = (provider) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        provider={provider}
      />
    </QueryClientProvider>,
  );

const formatField = () => screen.getByRole("combobox", { name: /^API Format/ });
const pickProvider = async (label) => {
  await userEvent.click(screen.getByRole("combobox", { name: /^Provider/ }));
  await userEvent.click(
    screen.getByRole("option", { name: label, exact: true }),
  );
};

// Types a key, waits for its listing to open Save, then saves.
const enterKeyAndSave = async (key) => {
  fireEvent.change(screen.getByLabelText(/^API Key/), {
    target: { value: key },
  });
  await waitFor(
    () =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }),
      ).toBeEnabled(),
    { timeout: 3000 },
  );
  await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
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
    ["Deepgram", "deepgram", DEEPGRAM_API_FORMAT],
  ])(
    "selects, discovers and saves the native adapter for %s",
    async (label, name, format) => {
      renderDialog();
      if (name === "openai") await pickProvider("Anthropic");
      await pickProvider(label);
      expect(formatField()).toHaveTextContent(format);
      expect(formatField()).toHaveAttribute("aria-disabled", "true");

      fireEvent.change(screen.getByLabelText(/^Base URL/), {
        target: { value: "https://provider.example.test" },
      });
      fireEvent.change(screen.getByLabelText(/^API Key/), {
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
          await screen.findByRole("button", { name: "Select All" }),
        );
      }
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Add Provider" }),
        ).toBeEnabled(),
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Add Provider" }),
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

  it("prefills Deepgram's host-root base URL and omits the OpenAI path prefix", async () => {
    renderDialog();
    await pickProvider("Deepgram");

    expect(screen.getByLabelText(/^Base URL/)).toHaveValue(
      "https://api.deepgram.com",
    );
    expect(screen.queryByLabelText("API Path Prefix")).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "synthetic-provider-key" },
    });
    await waitFor(() =>
      expect(fetchMutate).toHaveBeenCalledWith(
        expect.objectContaining({
          baseUrl: "https://api.deepgram.com",
          apiFormat: DEEPGRAM_API_FORMAT,
        }),
        expect.any(Object),
      ),
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Select All" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }),
      ).toBeEnabled(),
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "deepgram",
        config: {
          base_url: "https://api.deepgram.com",
          api_format: DEEPGRAM_API_FORMAT,
          api_key: "synthetic-provider-key",
          models: ["synthetic-model"],
          // Adding never replaces a saved provider.
          create_only: true,
        },
      }),
      expect.any(Object),
    );
  });

  it("retains a supported format on Custom and permits explicit selection", async () => {
    renderDialog();
    await pickProvider("Anthropic");
    await pickProvider("Custom / Self-hosted");
    expect(formatField()).toHaveTextContent("anthropic");
    expect(formatField()).not.toHaveAttribute("aria-disabled", "true");
    await userEvent.click(formatField());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["openai", "anthropic", "google"]);
    await userEvent.click(
      screen.getByRole("option", { name: "google", exact: true }),
    );
    expect(formatField()).toHaveTextContent("google");
    await pickProvider("Anthropic");
    expect(formatField()).toHaveTextContent("anthropic");
  });

  it("falls back to Custom's default when the previous format is unsupported", async () => {
    renderDialog();
    await pickProvider("Azure OpenAI");
    expect(formatField()).toHaveTextContent("azure");
    await pickProvider("Custom / Self-hosted");
    expect(formatField()).toHaveTextContent("openai");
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
    expect(formatField()).toHaveTextContent("openai");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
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
    expect(formatField()).toHaveTextContent("openai");
    await userEvent.click(formatField());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["openai", "anthropic"]);
    await userEvent.click(
      screen.getByRole("option", { name: "anthropic", exact: true }),
    );
    // A new format takes the key typed again; the stored one is not reused.
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Re-enter the API key/).length,
    ).toBeGreaterThan(0);

    await enterKeyAndSave("synthetic-provider-key");
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_format: "anthropic",
      api_key: "synthetic-provider-key",
    });
  });

  it("keeps every format for a saved provider whose ID is now a preset", async () => {
    // A custom provider could be saved as "openrouter" before the preset
    // existed, so its ID alone does not fix its adapter.
    renderDialog({
      name: "openrouter",
      config: {
        base_url: "https://router.example.test/v1",
        api_format: "openai",
        models: ["synthetic-model"],
      },
    });
    expect(formatField()).toHaveTextContent("openai");
    expect(formatField()).not.toHaveAttribute("aria-disabled", "true");
    await userEvent.click(formatField());
    await userEvent.click(
      screen.getByRole("option", {
        name: "System One (decision models)",
        exact: true,
      }),
    );
    expect(formatField()).toHaveTextContent("System One (decision models)");

    // A new format takes the key typed again.
    await enterKeyAndSave("synthetic-provider-key");
    expect(updateMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "openrouter",
        config: expect.objectContaining({
          api_format: "systemone",
          api_key: "synthetic-provider-key",
        }),
      }),
      expect.any(Object),
    );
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
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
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
      expect(formatField()).toHaveTextContent("anthropic");
      expect(formatField()).not.toHaveAttribute("aria-disabled", "true");
      await userEvent.click(formatField());
      expect(
        screen.getAllByRole("option").map((option) => option.textContent),
      ).toEqual([
        "openai",
        "anthropic",
        "cohere",
        "google",
        "gemini",
        "azure",
        "bedrock",
        "System One (decision models)",
      ]);
      await userEvent.click(
        screen.getByRole("option", { name: "google", exact: true }),
      );
      expect(formatField()).toHaveTextContent("google");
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
