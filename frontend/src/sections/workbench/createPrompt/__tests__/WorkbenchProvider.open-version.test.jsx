import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";

// A link with ?version=v1 opens v1, also when the prompt has more versions
// than one page of its history holds.

const { endpointPath, enqueueSnackbar } = vi.hoisted(() => {
  const endpointPath = (path) =>
    new Proxy(() => path, {
      get: (_, key) =>
        typeof key === "symbol" ? undefined : endpointPath(`${path}/${key}`),
    });
  return { endpointPath, enqueueSnackbar: vi.fn() };
});

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: endpointPath(""),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: {} }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar }),
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => null,
}));

const PAGE_SIZE = 10;
const CONFIGURATION = {
  model: "gpt-4o",
  output_format: "string",
  model_detail: { model_name: "gpt-4o", providers: "openai" },
};
const messagesOf = (version) => [
  { role: "user", content: [{ type: "text", text: `Text of ${version}` }] },
];

// v12 first, as the server lists them.
const history = Array.from({ length: 12 }, (_, i) => `v${12 - i}`).map(
  (version) => ({
    template_version: version,
    is_draft: false,
    is_default: version === "v12",
    created_at: "2026-12-30T10:00:00Z",
    variable_names: {},
    prompt_config_snapshot: {
      messages: messagesOf(version),
      configuration: CONFIGURATION,
    },
  }),
);

// The server's list: its template_version filter ignores case, then it pages.
function versionsPage({ template_version: wanted, page = 1 }) {
  const rows = history.filter(
    (row) =>
      !wanted || row.template_version.toLowerCase() === wanted.toLowerCase(),
  );
  const end = page * PAGE_SIZE;
  return {
    results: rows.slice(end - PAGE_SIZE, end),
    count: rows.length,
    current_page: page,
    next: rows.length > end ? "next" : null,
  };
}

let ctx;
function Probe() {
  ctx = usePromptWorkbenchContext();
  return null;
}

const openPrompt = (search) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={[`/dashboard/workbench/create/prompt-1${search}`]}
      >
        <Routes>
          <Route
            path="/dashboard/workbench/create/:id"
            element={
              <WorkbenchProvider>
                <Probe />
              </WorkbenchProvider>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

const openText = () => ctx.prompts[0]?.prompts?.[0]?.content?.[0]?.text;

describe("WorkbenchProvider: ?version= of a prompt with 12 versions", () => {
  beforeEach(() => {
    ctx = null;
    enqueueSnackbar.mockReset();
    axios.get.mockReset();
    axios.post.mockReset();
    axios.post.mockImplementation(() => new Promise(() => {}));
    axios.get.mockImplementation((url, config) => {
      if (String(url).endsWith("/getPromptVersions"))
        return Promise.resolve({ data: versionsPage(config.params) });
      if (String(url).endsWith("/getPrompt"))
        return Promise.resolve({
          data: {
            name: "Weather",
            version: "v12",
            is_draft: false,
            is_default: true,
            last_saved: "2026-12-30T10:00:00Z",
            variable_names: {},
            prompt_config: [
              { messages: messagesOf("v12"), configuration: CONFIGURATION },
            ],
          },
        });
      return new Promise(() => {});
    });
  });

  it.each(["v1", "V1", "1"])(
    "opens the oldest version for %s",
    async (name) => {
      openPrompt(`?version=${name}`);
      await waitFor(() => {
        expect(ctx.selectedVersions[0]?.version).toBe("v1");
        expect(openText()).toBe("Text of v1");
      });
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("says so when the version does not exist and the latest one opens", async () => {
    openPrompt("?version=v99");
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Version v99 was not found. Showing the latest version.",
        { variant: "warning" },
      ),
    );
    expect(ctx.selectedVersions[0].version).toBe("v12");
    expect(openText()).toBe("Text of v12");
  });
});
