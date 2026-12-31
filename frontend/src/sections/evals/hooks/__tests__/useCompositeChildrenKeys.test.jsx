import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  useCompositeChildrenInputs,
  useCompositeChildrenUnionKeys,
} from "../useCompositeChildrenKeys";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: { develop: { eval: { getEvalDetail: (id) => `/evals/${id}/` } } },
}));

const LLM = {
  owner: "user",
  eval_type: "llm",
  required_keys: ["output"],
  config: {},
};
// As the server stores a user's code eval: no required_keys.
const CODE = {
  owner: "user",
  eval_type: "code",
  required_keys: [],
  config: {
    language: "python",
    code: "def evaluate(input, output, expected):\n    return output == expected",
  },
};

let details;
let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

const unionKeys = (children) =>
  renderHook(() => useCompositeChildrenUnionKeys(children), { wrapper }).result;

beforeEach(() => {
  vi.clearAllMocks();
  details = { llm: LLM, code: CODE };
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mocks.get.mockImplementation(async (url) => ({
    data: { result: details[url.split("/")[2]] },
  }));
});

describe("useCompositeChildrenUnionKeys", () => {
  it("adds a user's Code child's signature to its siblings' inputs", async () => {
    const result = unionKeys([
      { child_id: "llm", required_keys: ["output"] },
      { child_id: "code", required_keys: [] },
    ]);
    await waitFor(() =>
      expect(result.current).toEqual(["output", "input", "expected"]),
    );
  });

  it("leaves out a param the child's link already sets", async () => {
    const result = unionKeys([
      { child_id: "llm" },
      { child_id: "code", config: { params: { expected: "yes" } } },
    ]);
    await waitFor(() => expect(result.current).toEqual(["output", "input"]));
  });

  it("pairs each child with its own link when one has no id", async () => {
    const result = unionKeys([
      { config: { params: { input: "x" } } },
      { child_id: "code", config: { params: { expected: "yes" } } },
    ]);
    await waitFor(() => expect(result.current).toEqual(["input", "output"]));
  });

  it("leaves out context, static params and **kwargs", async () => {
    details.code = {
      ...CODE,
      config: {
        code: "def evaluate(output, context, max_words=100, **kwargs):\n    pass",
      },
    };
    const result = unionKeys([{ child_id: "code" }]);
    await waitFor(() => expect(result.current).toEqual(["output"]));
  });

  it("reads a JavaScript child's destructured inputs", async () => {
    details.code = {
      ...CODE,
      config: {
        language: "javascript",
        code: "function evaluate({ output, reference }) { return true; }",
      },
    };
    const result = unionKeys([{ child_id: "code" }]);
    await waitFor(() =>
      expect(result.current).toEqual(["output", "reference"]),
    );
  });

  it("trusts a built-in Code child's required_keys, not its shared signature", async () => {
    details.code = { ...CODE, owner: "system", required_keys: ["output"] };
    const result = unionKeys([{ child_id: "code" }]);
    await waitFor(() => expect(result.current).toEqual(["output"]));
  });

  it("stands on the link's required_keys, and says so, until a child is read", async () => {
    let answer;
    mocks.get.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const children = [{ child_id: "code", required_keys: ["output"] }];
    const { result } = renderHook(() => useCompositeChildrenInputs(children), {
      wrapper,
    });
    expect(result.current).toEqual({ keys: ["output"], isLoading: true });

    await act(async () => answer({ data: { result: CODE } }));

    await waitFor(() =>
      expect(result.current).toEqual({
        keys: ["input", "output", "expected"],
        isLoading: false,
      }),
    );
  });
});
