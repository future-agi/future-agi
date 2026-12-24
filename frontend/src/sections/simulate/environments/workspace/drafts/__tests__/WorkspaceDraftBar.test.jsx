import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import axios from "src/utils/axios";
import { render, screen, waitFor } from "src/utils/test-utils";
import WorkspaceDraftBar from "../WorkspaceDraftBar";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));
// Source imports and scenario validation are not what this checks.
vi.mock(
  "src/api/simulate-environments/sourceImports",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useEnvironmentSources: () => ({ data: { sources: [] } }),
    useActiveEnvironmentSourceReview: () => ({
      reviewId: null,
      setReviewId: vi.fn(),
    }),
    useEnvironmentSourceReview: () => ({ data: undefined }),
    useEnvironmentSourceGeneration: () => ({ data: undefined }),
  }),
);
vi.mock(
  "src/api/simulate-environments/scenariosHooks",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRunningScenarioValidation: () => ({ data: undefined }),
  }),
);

const EDIT_ID = "0123456789abcdef0123456789abcdef";
const BASE = "/simulate/api/harness-environments/env-1";
const OPEN_DRAFTS = {
  environment: {
    id: "d1",
    label: "v4",
    status: "draft",
    revision: 4,
    hand_edits: [
      {
        id: EDIT_ID,
        kind: "tool",
        op: "remove",
        summary: "Removed tool issue_refund",
        at: "2026-12-22T09:00:00Z",
        by: { id: "u1", name: "Asha" },
      },
    ],
  },
  suite: null,
};
const NO_DRAFTS = { environment: null, suite: null };
const REVIEW = {
  drafts: { environment: { id: "d1", revision: 4 } },
  changes: [
    {
      id: "tool:issue_refund",
      piece: "environment",
      kind: "tool",
      key: "issue_refund",
      action: "removed",
      summary: "Remove tool issue_refund",
      decision: null,
      sources: [],
      depends_on: [],
      graded: true,
      revalidate: [],
    },
  ],
};

let drafts;

beforeEach(() => {
  drafts = OPEN_DRAFTS;
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.get).mockImplementation(async (url) => {
    if (url === `${BASE}/drafts/`) return { data: drafts };
    if (url === `${BASE}/drafts/review/`) return { data: REVIEW };
    if (url === `${BASE}/versions/`)
      return { data: { agent: [], environment: [], suite: [] } };
    return { data: {} };
  });
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockImplementation(async () => {
    drafts = NO_DRAFTS;
    return { data: NO_DRAFTS };
  });
});

describe("WorkspaceDraftBar", () => {
  it("closes the review and goes away when the last undo empties the draft", async () => {
    window.history.pushState({}, "", "/?reviewChanges=1");
    const user = userEvent.setup();
    render(
      <WorkspaceDraftBar
        env={{ id: "env-1", versioning: { enabled: true } }}
        canEdit
      />,
    );

    await user.click(
      await screen.findByRole("button", {
        name: "Undo Removed tool issue_refund",
      }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      `${BASE}/drafts/hand-edits/${EDIT_ID}/undo/`,
      { expected_revision: 4 },
    );
    await waitFor(() =>
      expect(window.location.search).not.toContain("reviewChanges"),
    );
    expect(screen.queryByText("Removed tool issue_refund")).toBeNull();
    expect(screen.queryByText("Review changes")).toBeNull();
  });
});
