import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import useSectionTranslate from "../useSectionTranslate";

const state = vi.hoisted(() => ({
  mutateAsync: vi.fn(),
  refetch: vi.fn(),
  setCollabView: vi.fn(),
  setRowIds: vi.fn(),
  notify: vi.fn(),
}));
vi.mock("react-router-dom", () => ({
  useParams: () => ({ dataset: "d1" }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: state.notify }));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({ default: () => ({ rowId: "r1" }) }),
);
vi.mock("src/sections/develop-detail/DataTab/DataGrid/useDataGridView", () => ({
  useDataGridView: () => state,
}));
vi.mock("src/api/develop/row-collab", () => ({
  collabError: (error, fallback) => error?.message ?? fallback,
  useTranslate: () => ({ mutateAsync: state.mutateAsync, isPending: false }),
  useTranslateInfo: () => ({
    refetch: state.refetch,
    data: {
      fields: [{ column_id: "c1", name: "question", available: ["en"] }],
      languages: [{ code: "en", name: "English" }],
      other_language_rows: { count: 1, row_ids: ["stale-row"] },
    },
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  state.mutateAsync.mockResolvedValue({ target: "en", translations: [] });
  state.refetch.mockResolvedValue({
    data: { other_language_rows: { count: 1, row_ids: ["fresh-row"] } },
  });
});
afterEach(cleanup);

async function translate(result) {
  await act(async () => {
    await result.current.menu.props.onPick({ code: "en", fields: ["c1"] });
  });
}

it("sends the section selection and uses refreshed metadata for the live Show them view", async () => {
  const { result } = renderHook(() => useSectionTranslate(["question"]));
  await translate(result);
  expect(state.mutateAsync).toHaveBeenCalledTimes(1);
  expect(state.mutateAsync).toHaveBeenCalledWith({
    row_id: "r1",
    column_ids: ["c1"],
    target: "en",
  });
  await act(async () => result.current.block.props.onShowOtherRows());
  expect(state.refetch).toHaveBeenCalledTimes(1);
  expect(state.setCollabView).toHaveBeenCalledTimes(1);
  expect(state.setRowIds).not.toHaveBeenCalled();
  expect(state.refetch).toHaveBeenCalledWith({ throwOnError: true });
  expect(state.setCollabView).toHaveBeenCalledWith({
    key: "system:language",
    value: "__other__",
    label: "Language differs from the dataset",
  });
});

it("does not turn an empty refreshed selection into every row", async () => {
  state.refetch.mockResolvedValue({
    data: { other_language_rows: { count: 0, row_ids: [] } },
  });
  const { result } = renderHook(() => useSectionTranslate(["question"]));
  await translate(result);
  await act(async () => result.current.block.props.onShowOtherRows());
  expect(state.setRowIds).not.toHaveBeenCalled();
  expect(state.setCollabView).not.toHaveBeenCalled();
  expect(state.notify).toHaveBeenCalledTimes(1);
  expect(state.notify).toHaveBeenCalledWith(
    "No rows are in another language now.",
    { variant: "info" },
  );
});

it("keeps the current grid view when the fresh read fails", async () => {
  state.refetch.mockRejectedValue(new Error("Read unavailable"));
  const { result } = renderHook(() => useSectionTranslate(["question"]));
  await translate(result);
  await act(async () => result.current.block.props.onShowOtherRows());
  expect(state.setRowIds).not.toHaveBeenCalled();
  expect(state.setCollabView).not.toHaveBeenCalled();
  expect(state.notify).toHaveBeenCalledTimes(1);
  expect(state.notify).toHaveBeenCalledWith("Read unavailable", {
    variant: "error",
  });
});
