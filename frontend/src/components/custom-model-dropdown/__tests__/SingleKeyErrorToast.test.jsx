import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  patch: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, patch: mocks.patch },
  endpoints: {
    develop: {
      apiKey: {
        create: "/api-keys/create/",
        update: "/api-keys/update/",
      },
    },
    gateway: {
      createApiKey: "/gateway/keys/",
      updateApiKey: (id) => `/gateway/keys/${id}/`,
      syncApiKeys: "/gateway/keys/sync/",
    },
    keys: {
      generateSecretKey: "/accounts/key/generate_secret_key/",
    },
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../APIKeyReadOnlyView", () => {
  function MockReadOnlyView({ onSubmit }) {
    return (
      <button
        type="button"
        onClick={() => onSubmit({ key: '{"region":"us-east-1"}' })}
      >
        Trigger Cloud Save
      </button>
    );
  }
  MockReadOnlyView.propTypes = { onSubmit: PropTypes.func };
  return { default: MockReadOnlyView };
});

import CloudProviderCard from "../CloudProviderCard";
import EditKeyDialog from "src/sections/gateway/keys/EditKeyDialog";
import LegacyCreateApiKey from "src/pages/dashboard/settings/api-keys/CreateApiKey";

function renderWithMutationCache(ui) {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("Single error toast on key mutations", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.post.mockReset();
    mocks.patch.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("emits only one error toast when CloudProviderCard fails to save", async () => {
    mocks.post.mockRejectedValueOnce({
      statusCode: 400,
      result: "Invalid cloud credentials",
    });

    renderWithMutationCache(
      <CloudProviderCard
        provider={{
          provider: "bedrock",
          display_name: "AWS Bedrock",
          type: "json",
          hasKey: false,
        }}
        showJsonField={false}
        onDeleteClick={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Trigger Cloud Save" }));

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to save config", {
      variant: "error",
    });
  });

  // The gateway Edit dialog reports a failed save itself, inline, and its
  // mutation opts out of the app-wide toast: one report, no toast.
  it("reports a failed EditKeyDialog update once, inline, with no toast", async () => {
    mocks.patch.mockRejectedValueOnce({
      statusCode: 400,
      result: "Key name already exists",
    });

    renderWithMutationCache(
      <EditKeyDialog
        open
        onClose={vi.fn()}
        keyData={{
          id: "gw-k1",
          name: "Existing key",
          owner: "team",
          allowedModels: [],
          allowedProviders: [],
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    const alerts = await screen.findAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(mocks.patch).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("shows inline alert without duplicate toast on legacy CreateApiKey duplicate-key error", async () => {
    mocks.post
      .mockRejectedValueOnce({
        statusCode: 400,
        code: "invalid",
        result: "Keys with this already name exists.",
      })
      .mockRejectedValueOnce({
        statusCode: 400,
        code: "invalid",
        result: "Bad request",
      });

    renderWithMutationCache(
      <LegacyCreateApiKey open onClose={vi.fn()} refreshGrid={vi.fn()} />,
    );

    const input = screen.getByRole("textbox", { name: /Key name/ });
    const next = screen.getByRole("button", { name: "Next" });

    fireEvent.change(input, { target: { value: "dup-key" } });
    fireEvent.click(next);

    expect(await screen.findByRole("alert")).toHaveTextContent(/another name/i);
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "other-key" } });
    fireEvent.click(next);

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
  });
});
