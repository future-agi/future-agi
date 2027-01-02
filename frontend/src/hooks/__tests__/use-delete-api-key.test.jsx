import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ delete: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { delete: mocks.delete },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));

import { DELETE_MODAL_TYPE, useDeleteApiKey } from "../use-delete-api-key";

// The model pickers cache their list as ["model-list", <search>, ...].
it.each([DELETE_MODAL_TYPE.CUSTOM, DELETE_MODAL_TYPE.NORMAL])(
  "has the model pickers read again after a %s delete",
  async (type) => {
    mocks.delete.mockResolvedValue({ data: { status: true } });
    const client = new QueryClient();
    client.setQueryData(["model-list", ""], { pages: [], pageParams: [] });
    client.setQueryData(["get-started", "first-checks", "org-1", "ws-1"], {
      data: { result: { keys: true } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useDeleteApiKey(), { wrapper });

    act(() => result.current.setOpenDeleteModal({ id: "cm-1", type }));
    act(() => result.current.handleDeleteApiKey());

    await waitFor(() => expect(result.current.openDeleteModal).toBeNull());
    expect(client.getQueryState(["model-list", ""]).isInvalidated).toBe(true);
    expect(
      client.getQueryState(["get-started", "first-checks", "org-1", "ws-1"])
        .isInvalidated,
    ).toBe(true);
  },
);
