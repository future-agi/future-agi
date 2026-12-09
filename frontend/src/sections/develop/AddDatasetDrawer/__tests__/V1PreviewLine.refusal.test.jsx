import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import V1PreviewLine from "../V1PreviewLine";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: { post: vi.fn() } }));

const REFUSAL = {
  statusCode: 400,
  result: { source: { number_of_columns: "Unknown field." } },
};

// The app's own error handler, as app.jsx wires it.
const mount = () => {
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
  });
  render(
    <QueryClientProvider client={client}>
      <V1PreviewLine
        name="Refund review"
        spec={{ kind: "task_suite", number_of_columns: 1 }}
      />
    </QueryClientProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("a server-previewed line when the server refuses the preview", () => {
  it("says so inline and raises no toast over the form", async () => {
    axios.post.mockRejectedValue(REFUSAL);
    mount();

    expect(await screen.findByTestId("v1-preview-error")).toHaveTextContent(
      "Preview unavailable",
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
