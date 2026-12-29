import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useUpdateSharedLink } from "../shared-links";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  endpoints: { sharedLinks: { update: (id) => `/tracer/shared-links/${id}/` } },
}));

beforeEach(() => vi.clearAllMocks());

it.each([
  ["rotate", "post", "/tracer/shared-links/fixture/rotate/"],
  ["revoke", "delete", "/tracer/shared-links/fixture/"],
])(
  "dispatches %s through the existing authenticated link API",
  async (operation, method, url) => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(useUpdateSharedLink, { wrapper });
    await result.current.mutateAsync({ id: "fixture", operation });
    expect(axios[method]).toHaveBeenCalledWith(
      ...(method === "post" ? [url, {}] : [url]),
    );
    expect(axios.patch).not.toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["shared-links"] });
  },
);

it("keeps ordinary access patches unchanged", async () => {
  const client = new QueryClient();
  const wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  const { result } = renderHook(useUpdateSharedLink, { wrapper });
  await result.current.mutateAsync({
    id: "fixture",
    access_type: "restricted",
  });
  expect(axios.patch).toHaveBeenCalledWith("/tracer/shared-links/fixture/", {
    access_type: "restricted",
  });
  expect(axios.post).not.toHaveBeenCalled();
  expect(axios.delete).not.toHaveBeenCalled();
});
