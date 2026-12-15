import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    develop: {
      eval: {
        duplicateEvalsTemplate: "/model-hub/duplicate-eval-template/",
      },
    },
  },
}));

import { handleError } from "src/utils/queryErrorHandler";
import { useDuplicateEval } from "../useEvalDetail";

const TEMPLATE_ID = "0b3c4c2e-5d0e-4c4e-9f43-3a9f3b8f2c11";

function createQueryWrapper() {
  const queryClient = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
  function QueryWrapper({ children }) {
    return React.createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

describe("useDuplicateEval error handling", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("marks errors as handled so the global mutation handler does not emit a second toast", async () => {
    mocks.post.mockRejectedValueOnce({
      statusCode: 400,
      result: "Composite evaluator has no evaluators to duplicate.",
    });

    const { result } = renderHook(() => useDuplicateEval(TEMPLATE_ID), {
      wrapper: createQueryWrapper(),
    });

    await act(async () => {
      await expect(
        result.current.mutateAsync("my-composite"),
      ).rejects.toMatchObject({ statusCode: 400 });
    });

    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });
});
