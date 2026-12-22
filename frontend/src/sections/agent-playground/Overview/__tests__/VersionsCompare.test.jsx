import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  render,
  screen,
  fireEvent,
  within,
  waitFor,
} from "src/utils/test-utils";
import Versions from "../Versions";
import { useAgentPlaygroundStore } from "../../store";

const mockDetails = {
  "v1-id": {
    id: "v1-id",
    status: "inactive",
    base_version: null,
    nodes: [
      {
        id: "a1",
        name: "Router",
        type: "atomic",
        config: { timeout_ms: 1000 },
      },
    ],
    node_connections: [],
  },
  "v3-id": {
    id: "v3-id",
    status: "active",
    base_version: { id: "v1-id", version_number: 1 },
    nodes: [
      {
        id: "a3",
        name: "Router",
        type: "atomic",
        config: { timeout_ms: 5000 },
      },
    ],
    node_connections: [],
  },
};
const mockDetailCalls = [];

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetGraphVersions: () => ({
    data: {
      pages: [
        {
          data: {
            result: {
              versions: [
                {
                  id: "v3-id",
                  version_number: 3,
                  created_at: "2026-12-18T00:00:00Z",
                  commit_message: "Raise the timeout",
                  status: "active",
                  base_version: { id: "v1-id", version_number: 1 },
                },
                {
                  id: "v1-id",
                  version_number: 1,
                  created_at: "2026-12-17T00:00:00Z",
                  commit_message: "First",
                  status: "inactive",
                  base_version: null,
                },
              ],
            },
          },
        },
      ],
    },
    isLoading: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
    hasNextPage: false,
  }),
  useGetVersionDetail: (graphId, versionId, { enabled = true } = {}) => {
    mockDetailCalls.push({ versionId, enabled });
    return {
      data: enabled && versionId ? mockDetails[versionId] : undefined,
      isFetching: false,
      isError: false,
      refetch: vi.fn(),
    };
  },
}));

vi.mock("src/hooks/use-scroll-end", () => ({
  useScrollEnd: vi.fn(() => ({ current: null })),
}));

describe("Versions changelog: base version and compare", () => {
  beforeEach(() => {
    mockDetailCalls.length = 0;
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "graph-1", name: "Support bot", version_id: "v3-id" },
    });
  });

  it("renders the version number and commit message in each row", () => {
    render(<Versions selectedVersion="v3-id" onVersionChange={vi.fn()} />);
    expect(screen.getByText("Version 3")).toBeInTheDocument();
    expect(screen.getByText("Raise the timeout")).toBeInTheDocument();
  });

  it("shows 'from vN' and Compare only for versions with a base", () => {
    render(<Versions selectedVersion="v3-id" onVersionChange={vi.fn()} />);
    expect(screen.getByTestId("version-base-v3-id")).toHaveTextContent(
      "from v1",
    );
    expect(screen.queryByTestId("version-base-v1-id")).not.toBeInTheDocument();
  });

  it("opens the diff against the base without selecting the version", () => {
    const onVersionChange = vi.fn();
    render(
      <Versions selectedVersion="v1-id" onVersionChange={onVersionChange} />,
    );
    fireEvent.click(screen.getByTestId("version-compare-v3-id"));

    expect(onVersionChange).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Compare Version 3 with Version 1"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByTestId("save-changelog-badge-Router"),
    ).toHaveTextContent("Updated");
    expect(within(dialog).getByText(/Config changed: timeout_ms/)).toBeTruthy();

    const fetched = mockDetailCalls
      .filter((call) => call.enabled)
      .map((call) => call.versionId);
    expect(fetched).toEqual(expect.arrayContaining(["v3-id", "v1-id"]));
  });

  it("closes the compare dialog", async () => {
    render(<Versions selectedVersion="v3-id" onVersionChange={vi.fn()} />);
    fireEvent.click(screen.getByTestId("version-compare-v3-id"));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(screen.queryByText("Compare Version 3 with Version 1")).toBeNull(),
    );
  });
});
