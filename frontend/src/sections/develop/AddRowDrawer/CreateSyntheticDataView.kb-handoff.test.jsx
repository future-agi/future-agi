// A knowledge base handed off from its own page (Create Synthetic data) is set
// on the wizard only when the list of indexed knowledge bases contains it. A
// knowledge base whose files all failed must never be locked in.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import CreateSyntheticDataView from "./CreateSyntheticDataView";
import { resetEditSyntheticStates } from "./EditSyntheticData/state";

const READY_KB = { id: "kb-ready", name: "Shipping policies" };
const FAILED_KB_ID = "kb-failed";
const h = vi.hoisted(() => ({ listArgs: [], list: [] }));

vi.mock("src/utils/axios", () => ({
  default: { put: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      updateSyntheticDataset: (id) =>
        `/model-hub/develops/${id}/update-synthetic-config/`,
      createSyntheticDataset: "/model-hub/develops/create-synthetic-dataset/",
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: (...args) => {
    h.listArgs.push(args);
    return { data: h.list };
  },
}));
vi.mock("src/hooks/useBeforeUnload", () => ({ useBeforeUnload: vi.fn() }));
vi.mock("src/sections/develop-detail/states", () => ({
  useDatasetOriginStore: () => ({ setProcessingComplete: vi.fn() }),
}));

/* eslint-disable react/prop-types */
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Common/PageHeadings", () => ({
  default: () => null,
}));
vi.mock("./CreateSyntheticData/FormTabs", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/SummarySection", () => ({
  default: () => null,
}));
vi.mock("./CreateSyntheticData/AddColumnForm", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/AddDescriptionForm", () => ({
  default: () => null,
}));
vi.mock("./CreateSyntheticData/HelpCreateSyntheticData", () => ({
  default: () => null,
}));
vi.mock("./CreateSyntheticData/DetailForm", async () => {
  const { useFormContext, useWatch } = await import("react-hook-form");
  return {
    default: function TestDetails() {
      const { control } = useFormContext();
      const kbId = useWatch({ control, name: "kb_id" });
      return (
        <output aria-label="Selected knowledge base">{kbId || "none"}</output>
      );
    },
  };
});
/* eslint-enable react/prop-types */

const clients = [];

function mount(knowledgeId) {
  const client = new QueryClient();
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter
          initialEntries={[
            {
              pathname: "/dashboard/develop/create-synthetic-dataset",
              state: { knowledgeId },
            },
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/create-synthetic-dataset"
              element={<CreateSyntheticDataView />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

const selected = () =>
  screen.getByRole("status", { name: "Selected knowledge base" }).textContent;

beforeEach(() => {
  h.listArgs = [];
  h.list = [READY_KB];
  resetEditSyntheticStates();
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  resetEditSyntheticStates();
});

describe("knowledge base handed off to the synthetic data wizard", () => {
  it("asks for indexed knowledge bases only", () => {
    mount(READY_KB.id);
    expect(h.listArgs[0][2]).toEqual({ status: "indexed" });
  });

  it("sets a handed-off knowledge base that is indexed", async () => {
    mount(READY_KB.id);
    await waitFor(() => expect(selected()).toBe(READY_KB.id));
  });

  it("does not set a handed-off knowledge base that has no indexed files", async () => {
    mount(FAILED_KB_ID);
    await screen.findByRole("status", { name: "Selected knowledge base" });
    expect(selected()).toBe("none");
  });
});
