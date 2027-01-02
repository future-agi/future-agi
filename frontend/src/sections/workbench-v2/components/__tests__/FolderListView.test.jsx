/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  render,
  screen,
  waitFor,
  within,
  fireEvent,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import FolderListView from "../FolderListView";
import { usePromptStore } from "../../store/usePromptStore";

// ---- Mock react-router ----
vi.mock("react-router", () => ({
  useParams: () => ({ folder: "all" }),
}));

// ---- Mock axios ----
let mockPromptsResponse = null;
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => Promise.resolve(mockPromptsResponse)),
  },
  endpoints: {
    develop: {
      runPrompt: {
        promptExecutions: () => "/model-hub/prompt-executions/",
        promptTemplate: "/model-hub/prompt-base-templates/",
      },
    },
  },
}));

// The SDK URLs come from their own shared query; keep it out of these reads.
vi.mock("src/hooks/useSdkUrls", () => ({ useSdkUrls: () => null }));

// ---- Mock auth ----
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "USER" }),
}));

vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { CREATE: "CREATE" },
  RolePermission: { PROMPTS: { CREATE: { USER: true } } },
}));

// ---- Mock child components ----
vi.mock("../PromptItem", () => ({
  default: ({ name, isLoading }) =>
    isLoading ? (
      <div data-testid="prompt-item-loading" />
    ) : (
      <div data-testid="prompt-item">{name}</div>
    ),
}));

vi.mock("../../../workbench/SelectedPromptTemplateDrawer", () => ({
  SelectedPromptTemplateDrawer: () => null,
}));

vi.mock("src/components/empty-state", () => ({
  default: ({ title, action }) => (
    <div data-testid="empty-layout">
      {title}
      {action}
    </div>
  ),
}));

// ---- Helpers ----
const buildResponse = ({ pageSize, totalCount }) => {
  const totalPages = Math.max(1, Math.ceil(totalCount / pageSize));
  return {
    data: {
      results: Array.from(
        { length: Math.min(pageSize, totalCount) },
        (_, i) => ({ id: `p-${i}`, name: `Prompt ${i}`, type: "PROMPT" }),
      ),
      count: totalCount,
      total_pages: totalPages,
    },
  };
};

function renderView() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <FolderListView sortConfig={{ field: "updated_at", direction: "desc" }} />
    </QueryClientProvider>,
  );
}

// ---- Tests ----
describe("FolderListView — pagination (TH-4245)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    usePromptStore.setState({ searchQuery: "", newPromptModal: false });
    mockPromptsResponse = buildResponse({ pageSize: 10, totalCount: 43 });
  });

  it("renders pagination count derived from API total_pages", async () => {
    renderView();

    expect(await screen.findByText("Page 1 of 5")).toBeInTheDocument();
    expect(screen.queryByText(/of 6$/)).not.toBeInTheDocument();
  });

  it("recalculates pagination count when pageLimit changes (no ghost pages)", async () => {
    const axios = (await import("src/utils/axios")).default;
    axios.get.mockImplementation((_url, { params }) =>
      Promise.resolve(
        buildResponse({ pageSize: params.page_size, totalCount: 43 }),
      ),
    );

    renderView();

    expect(await screen.findByText("Page 1 of 5")).toBeInTheDocument();

    // Change "Rows per page" from 10 -> 50
    fireEvent.change(screen.getByLabelText("Rows per page"), {
      target: { value: "50" },
    });

    expect(await screen.findByText("Page 1 of 1")).toBeInTheDocument();
    expect(screen.queryByText("Page 1 of 5")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /next page/i })).toBeDisabled();
  });
});

describe("FolderListView — search", () => {
  const requests = (axios) => axios.get.mock.calls.map(([, o]) => o.params);
  const search = (searchQuery) =>
    act(() => usePromptStore.setState({ searchQuery }));
  let axios;

  beforeEach(async () => {
    vi.clearAllMocks();
    usePromptStore.setState({ searchQuery: "", newPromptModal: false });
    axios = (await import("src/utils/axios")).default;
    axios.get.mockImplementation((_url, { params }) =>
      Promise.resolve(
        buildResponse({
          pageSize: params.page_size,
          totalCount: params.name === "zzz" ? 0 : 43,
        }),
      ),
    );
  });

  it("says a search matched nothing and clears it", async () => {
    renderView();
    await screen.findByText("Page 1 of 5");

    search("zzz");

    expect(
      await screen.findByText("No prompts match 'zzz'"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(usePromptStore.getState().searchQuery).toBe("");
    expect(await screen.findByText("Page 1 of 5")).toBeInTheDocument();
    expect(screen.queryByText("No prompts match 'zzz'")).toBeNull();
  });

  it("starts a new search at page 1 without asking for the old page", async () => {
    renderView();
    await screen.findByText("Page 1 of 5");
    fireEvent.click(screen.getByRole("button", { name: /next page/i }));
    expect(await screen.findByText("Page 2 of 5")).toBeInTheDocument();

    search("greeting");

    expect(await screen.findByText("Page 1 of 5")).toBeInTheDocument();
    const searched = requests(axios).filter((p) => p.name === "greeting");
    expect(searched.map((p) => p.page)).toEqual([1]);
  });

  it("does not call a failed search one without matches", async () => {
    renderView();
    await screen.findByText("Page 1 of 5");
    axios.get.mockRejectedValue(new Error("Network Error"));

    search("greeting");

    await waitFor(() =>
      expect(requests(axios).some((p) => p.name === "greeting")).toBe(true),
    );
    await waitFor(() =>
      expect(screen.queryAllByTestId("prompt-item-loading")).toHaveLength(0),
    );
    expect(screen.queryByText(/No prompts match/)).toBeNull();
  });
});
