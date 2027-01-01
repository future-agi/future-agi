import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import CreatePrompt from "../CreatePrompt";

vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock(
  "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl",
  () => ({
    usePromptStreamUrl: () => () => Promise.resolve("ws://test/ws/prompt/"),
  }),
);
vi.mock("../PromptContainer", () => ({
  default: () => <div data-testid="prompt-editor-container">Editor</div>,
}));
vi.mock("../Compare/CompareContainer", () => ({
  default: () => <div data-testid="compare-container">Compare</div>,
}));
vi.mock("../VersionHistory/VersionHistoryDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "../../../components/custom-audio/context-provider/AudioPlaybackContext",
  () => {
    const AudioPlaybackProvider = (props) => props.children;
    AudioPlaybackProvider.propTypes = { children: () => null };
    return { AudioPlaybackProvider };
  },
);
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: {
        createPromptDraft: "/prompts/create-draft/",
        getPrompt: (id) => `/prompts/${id}/`,
        addDraftInPrompt: (id) => `/prompts/${id}/add-new-draft/`,
        runTemplatePrompt: (id) => `/prompts/${id}/run_template/`,
        getStatus: (id) => `/prompts/${id}/get-run-status/`,
        compareVersions: (id) => `/prompts/${id}/compare/`,
      },
    },
  },
}));

function renderCreatePrompt(promptId = "tmpl-versionless") {
  const client = new QueryClient({
    // The app's own toast for a failed read.
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return render(
    <MemoryRouter initialEntries={[`/dashboard/workbench/create/${promptId}`]}>
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/workbench/create/:id"
            element={<CreatePrompt />}
          />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("CreatePrompt viewer access empty states", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("renders a no-saved-version empty state when a viewer opens a versionless prompt", async () => {
    axios.get.mockRejectedValueOnce({
      statusCode: 403,
      code: "no_saved_version",
      detail: "Workspace editors can create a draft version.",
      result: "Workspace editors can create a draft version.",
    });

    renderCreatePrompt("tmpl-empty");

    expect(
      await screen.findByText("This prompt has no saved version yet"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "A workspace editor needs to save a version before viewers can open this prompt.",
      ),
    ).toBeTruthy();
    expect(screen.queryByTestId("prompt-editor-container")).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
    // The page says it; no "Something went wrong" beside it.
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("still toasts a failure the page does not explain", async () => {
    axios.get.mockRejectedValue({ statusCode: 500, result: "Try again." });

    renderCreatePrompt("tmpl-broken");

    // The read is tried three times, about 3 s in all, before it has failed.
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1), {
      timeout: 10000,
    });
    expect(screen.queryByText("Prompt not found")).toBeNull();
  });

  it("says a deleted or unknown prompt is not found, in place of an empty editor", async () => {
    axios.get.mockRejectedValueOnce({ statusCode: 404, result: "Not found." });

    renderCreatePrompt("tmpl-gone");

    expect(await screen.findByText("Prompt not found")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Back to Prompts" })
        .getAttribute("href"),
    ).toBe("/dashboard/workbench");
    expect(screen.queryByTestId("prompt-editor-container")).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("opens the editor for a new prompt, which has nothing to find", async () => {
    renderCreatePrompt("new");

    expect(await screen.findByTestId("prompt-editor-container")).toBeTruthy();
    expect(screen.queryByText("Prompt not found")).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("renders a generic access-denied empty state for other 403 responses", async () => {
    axios.get.mockRejectedValueOnce({
      statusCode: 403,
      code: "permission_denied",
      detail: "You do not have permission to perform this action.",
    });

    renderCreatePrompt("tmpl-forbidden");

    expect(
      await screen.findByText("You don't have access to this prompt"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Ask a workspace admin if you think you should be able to view it.",
      ),
    ).toBeTruthy();
    expect(screen.queryByTestId("prompt-editor-container")).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("renders the workbench editor normally when the prompt loads", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        name: "Greeting Prompt",
        version: "v1",
        is_draft: false,
        prompt_config: [
          {
            messages: [
              { role: "system", content: [{ type: "text", text: "Hi" }] },
              { role: "user", content: [{ type: "text", text: "Hello" }] },
            ],
            configuration: { model: "gpt-4o", tools: [] },
          },
        ],
      },
    });

    renderCreatePrompt("tmpl-ready");

    await waitFor(() => {
      expect(screen.getByTestId("prompt-editor-container")).toBeTruthy();
    });
    expect(
      screen.queryByText("This prompt has no saved version yet"),
    ).toBeNull();
    expect(
      screen.queryByText("You don't have access to this prompt"),
    ).toBeNull();
  });
});
