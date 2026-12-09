import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { SnackbarProvider } from "notistack";
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { isPrototypeMode } from "src/utils/prototype";
import HuggingFaceRoute from "../HuggingFaceView";

// The route as a person opens it: the real capability hook reads
// /api/capabilities/ and the real catalog, drawer and form render. Only the
// HTTP client and the analytics sender are replaced.
const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: http.get, post: http.post },
  };
});
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

const NOTICE =
  "This install lacks the datasets package needed for Hugging Face import.";
const sourceId = "example/synthetic-rows";
const otherId = "example/second-collection";
const detail = {
  id: sourceId,
  name: "Synthetic rows",
  description: "Local import fixture",
};
const configs = {
  data: {
    result: {
      dataset_info: {
        splits: {
          default: ["train", "test"],
          alternate: ["validation", "holdout"],
        },
      },
    },
  },
};
const clients = [];
let allowed;
let resolveConfigs;

beforeEach(() => {
  allowed = true;
  resolveConfigs = undefined;
  http.get.mockReset().mockImplementation((url) =>
    String(url).includes("/capabilities/")
      ? Promise.resolve({
          data: { features: { huggingface_import: { allowed } } },
        })
      : Promise.resolve({ data: {} }),
  );
  http.post.mockReset().mockImplementation((url) => {
    if (url === endpoints.huggingFace.list) {
      return Promise.resolve({
        data: {
          result: {
            datasets: [detail, { id: otherId, name: "Second collection" }],
            total_datasets: 2,
          },
        },
      });
    }
    if (url === endpoints.huggingFace.detail) {
      return Promise.resolve({ data: { result: { dataset: detail } } });
    }
    if (url === endpoints.develop.getHuggingFaceDataset) {
      return new Promise((resolve) => {
        resolveConfigs = resolve;
      });
    }
    return Promise.resolve({
      data: { result: { dataset_id: "created-dataset" } },
    });
  });
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

function openRoute(existing) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <SnackbarProvider>
        <QueryClientProvider client={client}>
          <MemoryRouter
            initialEntries={[
              {
                pathname: "/huggingface",
                state: existing ? { datasetId: "existing-dataset" } : null,
              },
            ]}
          >
            <Routes>
              <Route path="/huggingface" element={<HuggingFaceRoute />} />
              <Route
                path="/dashboard/develop/:id"
                element={<div>Import destination</div>}
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </SnackbarProvider>
    </ThemeProvider>,
  );
  return client;
}

async function openSource() {
  const user = userEvent.setup();
  await user.click(await screen.findByText(sourceId));
  await waitFor(() => expect(resolveConfigs).toBeTypeOf("function"));
  await act(async () => resolveConfigs(structuredClone(configs)));
  await waitFor(() =>
    expect(screen.getByLabelText(/Subset/)).toHaveValue("default"),
  );
  await waitFor(() =>
    expect(screen.getByLabelText(/Split/)).toHaveValue("train"),
  );
  return user;
}

function expectSent(existing, rows) {
  return waitFor(() =>
    expect(http.post).toHaveBeenCalledWith(
      existing
        ? endpoints.huggingFace.addHuggingFaceRow("existing-dataset")
        : endpoints.develop.createHuggingFaceDataset,
      {
        huggingface_dataset_name: sourceId,
        huggingface_dataset_config: "default",
        huggingface_dataset_split: "train",
        num_rows: rows,
        ...(existing
          ? {}
          : { name: "Synthetic rows", model_type: "GenerativeLLM" }),
      },
      expect.any(Object),
    ),
  );
}

describe("Hugging Face import route behind the server capability", () => {
  it("runs as the production build, not the prototype", () => {
    expect(isPrototypeMode()).toBe(false);
  });

  it("lists every dataset name the catalog returns once import is allowed", async () => {
    openRoute(true);

    expect(await screen.findByText(sourceId)).toBeVisible();
    expect(screen.getByText(otherId)).toBeVisible();
    expect(screen.getAllByTestId("hf-item")).toHaveLength(2);
    expect(http.get).toHaveBeenCalledWith(
      expect.stringContaining("/capabilities/"),
    );
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
  });

  it.each([
    [true, "Add rows", "Create dataset"],
    [false, "Create dataset", "Add rows"],
  ])(
    "labels the submit button for the import target (existing=%s)",
    async (existing, label, otherLabel) => {
      openRoute(existing);
      const user = await openSource();

      const button = screen.getByRole("button", { name: label });
      expect(button).toBeEnabled();
      expect(
        screen.queryByRole("button", { name: otherLabel }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Start Experimenting" }),
      ).not.toBeInTheDocument();

      await user.click(button);
      await expectSent(existing, 1);
      expect(await screen.findByText("Import destination")).toBeVisible();
    },
  );

  it.each([true, false])(
    "keeps a cleared row count through an options refresh (existing=%s)",
    async (existing) => {
      const client = openRoute(existing);
      const user = await openSource();
      const rows = screen.getByLabelText(/No. of rows/);
      expect(rows).toHaveValue(1);
      await user.clear(rows);
      expect(rows).toHaveValue(null);

      const firstResolver = resolveConfigs;
      act(() => {
        void client.invalidateQueries({
          queryKey: ["loadedDataset", sourceId],
        });
      });
      await waitFor(() => expect(resolveConfigs).not.toBe(firstResolver));
      const refreshed = structuredClone(configs);
      refreshed.data.result.dataset_info.splits.fresh = ["test"];
      await act(async () => resolveConfigs(refreshed));

      // The refreshed answer reached the form, and the edit is still empty.
      await user.click(screen.getByLabelText(/Subset/));
      expect(
        await screen.findByText("fresh", { exact: true }),
      ).toBeInTheDocument();
      await user.click(screen.getByText("default", { exact: true }));
      expect(screen.getByLabelText(/No. of rows/)).toHaveValue(null);

      await user.type(screen.getByLabelText(/No. of rows/), "4");
      await user.click(
        screen.getByRole("button", {
          name: existing ? "Add rows" : "Create dataset",
        }),
      );
      await expectSent(existing, 4);
    },
  );

  it.each([true, false])(
    "says import is unavailable when the server refuses it (existing=%s)",
    async (existing) => {
      allowed = false;
      openRoute(existing);

      expect(await screen.findByText(NOTICE)).toBeVisible();
      expect(
        screen.getByRole("heading", { name: "Hugging Face" }),
      ).toBeVisible();
      for (const name of ["Create dataset", "Add rows"]) {
        expect(screen.getByRole("button", { name })).toBeDisabled();
      }
      expect(screen.queryByText(sourceId)).not.toBeInTheDocument();
      expect(screen.queryByPlaceholderText("Search")).not.toBeInTheDocument();
      expect(http.post).not.toHaveBeenCalled();
    },
  );
});
