import React from "react";
import PropTypes from "prop-types";
import { afterEach, describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { useIsCodeEvalColumn } from "../useIsCodeEvalColumn";

const EVAL_LIST_KEY = ["develop", "user-eval-list", "ds1", { eval_type: "user" }];
// The cache holds the raw axios response for the saved-evals list.
const evalList = (evals) => ({ data: { result: { evals } } });

function createQueryWrapper(queryClient) {
  function QueryWrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

describe("useIsCodeEvalColumn", () => {
  let queryClient;

  afterEach(() => {
    queryClient?.clear();
  });

  const render = (sourceId) => {
    queryClient = new QueryClient();
    let renders = 0;
    const hook = renderHook(
      () => {
        renders += 1;
        return useIsCodeEvalColumn(sourceId);
      },
      { wrapper: createQueryWrapper(queryClient) },
    );
    return { ...hook, renders: () => renders };
  };

  it("updates when the saved-evals list arrives after the cell rendered", () => {
    const { result } = render("eval-code");
    expect(result.current).toBe(false);

    act(() => {
      queryClient.setQueryData(
        EVAL_LIST_KEY,
        evalList([{ id: "eval-code", eval_type: "code" }]),
      );
    });

    expect(result.current).toBe(true);
  });

  it("stays false for a column whose eval is not a code eval", () => {
    const { result } = render("eval-llm");

    act(() => {
      queryClient.setQueryData(
        EVAL_LIST_KEY,
        evalList([{ user_eval_id: "eval-llm", eval_type: "llm" }]),
      );
    });

    expect(result.current).toBe(false);
  });

  it("is false without a source and ignores other queries", () => {
    const { result, renders } = render(undefined);
    const before = renders();

    act(() => {
      queryClient.setQueryData(["develop", "dataset-detail", "ds1"], {
        rows: [],
      });
      queryClient.setQueryData(
        EVAL_LIST_KEY,
        evalList([{ id: "eval-code", eval_type: "code" }]),
      );
    });

    expect(result.current).toBe(false);
    // The answer did not change, so the cell did not re-render.
    expect(renders()).toBe(before);
  });
});
