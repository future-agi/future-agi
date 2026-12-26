// The Annotations and Activity tabs show how much is in them. get-row-data's
// `row_meta` has no `counts` (attach_row_meta in dataset_grid_rows.py), so the
// numbers come from the row's scores (GET /model-hub/scores/for-source/) and
// its comment threads (GET …/rows/{id}/comments/).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const { h, Null } = vi.hoisted(() => ({
  h: { nav: null, shell: null, threads: undefined, scores: null },
  Null: () => null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  const pending = () => new Promise(() => {});
  return {
    ...real,
    default: { ...real.default, get: pending, post: pending },
  };
});
vi.mock("src/generated/api-contracts/api", async (importOriginal) => ({
  ...(await importOriginal()),
  modelHubScoresForSource: (params) => h.scores(params),
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: Null,
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({ default: Null }),
);
vi.mock("src/sections/common/RowPanel/RowPanelShell", () => ({
  default: (props) => {
    h.shell = props;
    return null;
  },
}));
vi.mock("src/sections/common/RowPanel/ShortcutSheet", () => ({
  default: Null,
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: () => ({ data: undefined }),
}));
vi.mock("src/api/develop/row-view", () => ({
  useDatasetSplitList: () => ({ data: undefined }),
  useRowRuns: () => ({ data: undefined }),
  rowViewKeys: { all: () => ["row-view"] },
}));
vi.mock("src/api/develop/row-collab", () => ({
  useRowComments: () => ({ data: h.threads }),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => null,
  useAsOfVersion: () => ({ latest: null }),
  useDatasetVersions: () => ({ data: undefined }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows", dataset: { name: "Support" } }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { edit: true }, reason: () => "" }),
}));
vi.mock("../../Versions/RestoreRowsDialog", () => ({
  default: Null,
  useRestoreRowsDialog: { getState: () => ({ open: () => {} }) },
}));
vi.mock("../RowViewBody", () => ({ default: Null }));
vi.mock("../RowRawTab", () => ({ default: Null }));
vi.mock("../ConversationTab", () => ({ default: Null }));
vi.mock("../SourceTrajectoryTab", () => ({ default: Null }));
vi.mock("../useRowActions", () => ({ default: () => ({}) }));
vi.mock("../useRowNavigation", () => ({ default: () => h.nav }));
vi.mock("../useRowViewShortcuts", () => ({ default: () => {} }));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: () => {},
    gridApi: { current: null },
  }),
}));

import RowView from "../RowView";

// attach_row_meta (dataset_grid_rows.py) sends these keys, and no counts.
const ROW = {
  row_id: "r1",
  order: 0,
  row_meta: {
    metadata: {},
    status: "active",
    status_reason: null,
    production: null,
    split_ids: [],
    source: null,
    created_at: "2026-12-01T10:00:00Z",
    updated_at: "2026-12-01T10:00:00Z",
  },
};
// ScoreSerializer's fields, in for-source's `{status, result: []}`
// (ModelHubScoresForSourceResponse).
const score = (n) => ({
  id: `00000000-0000-4000-8000-00000000000${n}`,
  source_type: "dataset_row",
  source_id: "r1",
  label_id: "11111111-1111-4111-8111-111111111111",
  label_name: "Correct?",
  label_type: "thumbs_up_down",
  label_settings: {},
  label_allow_notes: false,
  value: { value: "up" },
  value_history: [],
  score_source: "human",
  notes: "",
  annotator: "22222222-2222-4222-8222-222222222222",
  annotator_name: "Asha",
  annotator_email: "asha@example.com",
  queue_item: null,
  queue_id: null,
  created_at: "2026-12-01T10:00:00Z",
  updated_at: "2026-12-01T10:00:00Z",
});
const nav = {
  row: ROW,
  view: null,
  loaded: true,
  isPending: false,
  pendingGone: false,
  isLoading: false,
  isError: false,
  refetch: () => {},
  position: null,
  outside: false,
  notFound: false,
  goPrev: () => {},
  goNext: () => {},
  prevDisabled: true,
  nextDisabled: true,
  nav: {},
};

const open = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=r1"]}>
          <Routes>
            <Route path="/dashboard/develop/:dataset" element={<RowView />} />
          </Routes>
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
};
const badge = (tab) => h.shell?.tabs.find((t) => t.value === tab)?.badge;

beforeEach(() => {
  setLaunchOverrideForTest({ launch: false });
  h.nav = nav;
  h.shell = null;
  h.threads = undefined;
  h.scores = vi.fn(async () => ({ status: true, result: [] }));
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("the row view's tab numbers", () => {
  it("count the row's annotations and comment threads", async () => {
    h.scores.mockResolvedValue({
      status: true,
      result: [score(1), score(2)],
    });
    h.threads = { threads: [{ id: "t1" }], open: 1 };
    open();
    await waitFor(() => expect(badge("annotations")).toBe(2));
    expect(badge("activity")).toBe(1);
    expect(h.scores).toHaveBeenCalledWith({
      source_type: "dataset_row",
      source_id: "r1",
    });
  });

  it("are 0, so not shown, for a row with neither", async () => {
    open();
    await waitFor(() => expect(h.scores).toHaveBeenCalled());
    expect(badge("annotations")).toBe(0);
    expect(badge("activity")).toBe(0);
  });

  it("a pending new row asks the server for no annotations", () => {
    h.nav = { ...nav, isPending: true };
    open();
    expect(h.shell?.tabs).toBeTruthy();
    expect(h.scores).not.toHaveBeenCalled();
    expect(badge("annotations")).toBe(0);
  });
});
