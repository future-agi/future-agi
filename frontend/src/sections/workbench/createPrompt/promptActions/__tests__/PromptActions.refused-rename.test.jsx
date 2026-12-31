import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { PromptWorkbenchContext } from "../../WorkbenchContext";
import PromptActions from "../PromptActions";

// Every save and run of the editor sends the workbench's promptName. A rename
// the server refuses must leave the name it still holds there, or each later
// save and run is refused too.

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner" },
    role: "Owner",
  }),
}));
vi.mock("../../hooks/use-prompt-versions", () => ({
  usePromptVersions: () => ({ versions: [], refetch: vi.fn() }),
}));

const base = {
  currentTab: "Playground",
  setCurrentTab: vi.fn(),
  modelConfig: [{ model: "gpt-4o" }],
  prompts: [
    { prompts: [{ role: "user", content: [{ type: "text", text: "Hi" }] }] },
  ],
  results: [{ output: [] }],
  selectedVersions: [{ version: "V1", isDraft: true, id: "a" }],
  isEmptyPrompt: [],
  variableData: {},
  promptGeneratingStatus: [false],
  getStreamingIds: () => [],
};

let nameToSave;
function Workbench() {
  const [promptName, setPromptName] = useState("Support reply");
  nameToSave = promptName;
  return (
    <PromptWorkbenchContext.Provider
      value={{ ...base, promptName, setPromptName }}
    >
      <PromptActions />
    </PromptWorkbenchContext.Provider>
  );
}

function renderHeader() {
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/dashboard/workbench/create/prompt-1"]}>
          <Routes>
            <Route
              path="/dashboard/workbench/create/:id"
              element={<Workbench />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

// Each save-name request, answered by the test.
let requests;
const typeName = async (user, name) => {
  await user.click(screen.getByRole("button", { name: "Rename prompt" }));
  const field = screen.getByRole("textbox");
  await user.clear(field);
  await user.type(field, name);
};

describe("Prompt header: a refused rename", () => {
  beforeEach(() => {
    requests = [];
    axios.post.mockReset();
    axios.post.mockImplementation(
      (url, body) =>
        new Promise((resolve, reject) => {
          requests.push({ url, body, resolve, reject });
        }),
    );
  });

  it.each(["{Enter}", "{Tab}"])(
    "goes back to the name the server holds after %s",
    async (submit) => {
      const user = userEvent.setup();
      renderHeader();
      await typeName(user, `Taken name${submit}`);

      await waitFor(() => expect(requests.length).toBeGreaterThan(0));
      expect(requests[0].body).toEqual({ name: "Taken name" });
      await waitFor(() => expect(nameToSave).toBe("Taken name"));

      await act(async () => {
        requests.forEach(({ reject }) =>
          reject({ response: { status: 400 }, statusCode: 400 }),
        );
      });
      await waitFor(() => expect(nameToSave).toBe("Support reply"));
    },
  );

  it.each(["{Enter}", "{Tab}"])(
    "leaves edit mode with the accepted name shown after %s",
    async (submit) => {
      const user = userEvent.setup();
      renderHeader();
      await typeName(user, `Taken name${submit}`);
      await waitFor(() => expect(requests.length).toBeGreaterThan(0));
      await act(async () => {
        requests.forEach(({ reject }) => reject({ statusCode: 400 }));
      });

      expect(await screen.findByText("Support reply")).toBeInTheDocument();
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(screen.queryByDisplayValue("Taken name")).toBeNull();

      // Renaming again starts from the accepted name, not the refused one.
      await user.click(screen.getByRole("button", { name: "Rename prompt" }));
      expect(screen.getByRole("textbox")).toHaveValue("Support reply");
    },
  );

  it("goes back to the last accepted name, not to the first one", async () => {
    const user = userEvent.setup();
    renderHeader();
    await typeName(user, "Accepted name{Enter}");
    await waitFor(() => expect(requests.length).toBeGreaterThan(0));
    await act(async () => {
      requests.forEach(({ resolve }) =>
        resolve({ data: { result: { name: "Accepted name" } } }),
      );
    });
    await waitFor(() => expect(nameToSave).toBe("Accepted name"));
    expect(screen.getByText("Accepted name")).toBeInTheDocument();

    requests = [];
    await typeName(user, "Taken name{Enter}");
    await waitFor(() => expect(requests.length).toBeGreaterThan(0));
    await act(async () => {
      requests.forEach(({ reject }) => reject({ statusCode: 400 }));
    });
    await waitFor(() => expect(nameToSave).toBe("Accepted name"));
    expect(screen.getByText("Accepted name")).toBeInTheDocument();
  });

  it("does not send a blank name", async () => {
    const user = userEvent.setup();
    renderHeader();
    await typeName(user, "   {Enter}");
    expect(await screen.findByText("Support reply")).toBeInTheDocument();
    expect(requests).toEqual([]);
    expect(nameToSave).toBe("Support reply");
  });
});
