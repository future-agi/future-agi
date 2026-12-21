import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import useProductionImport from "../useProductionImport";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("notistack", () => ({ enqueueSnackbar: mocks.toast }));

beforeEach(() => vi.clearAllMocks());

it.each([
  [0, 2],
  [1, 1],
])(
  "completes from durable counts (%i added, %i skipped), never dataset size",
  async (added, skipped) => {
    mocks.post.mockResolvedValue({
      data: {
        result: { dataset_id: "target", status: "completed", added, skipped },
      },
    });
    mocks.get.mockRejectedValue(new Error("Dataset size must not be used"));
    const client = new QueryClient();
    const close = vi.fn();
    const { result } = renderHook(
      () =>
        useProductionImport({
          projectId: "project",
          kind: "traces",
          selected: [{ span_id: "a" }, { span_id: "b" }],
          mapping: [{ col_name: "input", span_field: "input" }],
          columns: [{ name: "input" }],
          target: "target",
          name: "",
          onClose: close,
        }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await act(() => result.current.submit());
    expect(mocks.post).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ bulk_sync: true, span_ids: ["a", "b"] }),
    );
    expect(mocks.get).not.toHaveBeenCalled();
    expect(close).toHaveBeenCalledOnce();
    expect(mocks.toast).toHaveBeenCalledWith(
      `${added} added, ${skipped} skipped (already imported).`,
      expect.any(Object),
    );
    expect(result.current.error).toBeNull();
  },
);
