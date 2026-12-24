// A refused save shows the server's words in the form or on the board. The
// app-wide toast says nothing on top: for a 403 it read "Something went wrong".
import React from "react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import {
  boardErrorOf,
  useCreateLeaderboard,
  useDeleteLeaderboard,
  useUpdateLeaderboard,
} from "../useLeaderboards";

const enqueueSnackbar = vi.hoisted(() => vi.fn());
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

// What the axios layer rejects with for a Viewer's write: the server's error
// envelope (tfc.utils.api_errors.build_error_envelope) and the status.
const DENIED = "Write access denied to this workspace";
const refused = {
  status: false,
  type: "permission_error",
  code: "permission_denied",
  detail: DENIED,
  message: DENIED,
  error: DENIED,
  result: DENIED,
  statusCode: 403,
};

// The app's own client (app.jsx): one handler for every failed mutation.
const wrapper = ({ children }) => (
  <QueryClientProvider
    client={
      new QueryClient({
        mutationCache: new MutationCache({ onError: handleError }),
      })
    }
  >
    {children}
  </QueryClientProvider>
);

beforeEach(() => {
  enqueueSnackbar.mockReset();
  ["post", "patch", "delete"].forEach((verb) =>
    vi.spyOn(axios, verb).mockRejectedValue(refused),
  );
});

const failed = async (useWrite, body) => {
  const { result } = renderHook(() => useWrite(), { wrapper });
  result.current.mutate(body);
  await waitFor(() => expect(result.current.isError).toBe(true));
  return boardErrorOf(result.current.error).message;
};

describe("a refused leaderboard write", () => {
  it.each([
    ["creating", useCreateLeaderboard, { name: "Board" }],
    ["saving", useUpdateLeaderboard, { id: "b1", name: "Board" }],
  ])("%s says why once, without a toast", async (_, useWrite, body) => {
    expect(await failed(useWrite, body)).toBe(DENIED);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("deleting still raises the toast: no form shows the reason", async () => {
    await failed(useDeleteLeaderboard, "b1");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });
});
