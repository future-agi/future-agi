import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

const mocks = vi.hoisted(() => ({ put: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    develop: {
      eval: {
        updateEvalTemplate: (id) => `/model-hub/eval-templates/${id}/update/`,
      },
    },
  },
}));

import {
  toEvalUpdatePayload,
  usePublishEvalById,
  useUpdateEval,
} from "../useEvalDetail";

const TEMPLATE_ID = "0b3c4c2e-5d0e-4c4e-9f43-3a9f3b8f2c11";

function createQueryWrapper(
  queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  }),
) {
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

async function sendUpdate(payload, options = { isDraft: true }) {
  const { result } = renderHook(() => useUpdateEval(TEMPLATE_ID, options), {
    wrapper: createQueryWrapper(),
  });
  await act(async () => {
    await result.current.mutateAsync(payload);
  });
  const [url, body] = mocks.put.mock.calls[0];
  return { url, body };
}

describe("useUpdateEval model handling", () => {
  beforeEach(() => {
    mocks.put.mockReset();
    mocks.put.mockResolvedValue({ data: { result: {} } });
  });

  it("preserves the Jev mapping through the contracted template update", async () => {
    const jevMapping = {
      revision: "jev-map-v1",
      question_type: "noul",
      pass: { criteria_true: "Accurate", criteria_false: "Invented" },
      choice: null,
      score: null,
      include_messages: false,
    };
    const { url, body } = await sendUpdate({
      model: "jev-latest",
      output_type: "pass_fail",
      jev_mapping: jevMapping,
    });
    expect(body.jev_mapping).toEqual(jevMapping);
    expect(
      validateContractedRequestConfig({ url, method: "put", data: body }),
    ).toMatchObject({ ok: true });
  });

  it("omits a blank model (no default model on self-hosted) so autosave does not 400", async () => {
    const { url, body } = await sendUpdate({
      eval_type: "llm",
      model: "",
      output_type: "pass_fail",
    });

    expect(body).not.toHaveProperty("model");
    expect(body).toMatchObject({ eval_type: "llm", output_type: "pass_fail" });
    // The backend contract rejects model: "" with "This field may not be blank."
    expect(
      validateContractedRequestConfig({ url, method: "put", data: body }),
    ).toMatchObject({ ok: true });
    expect(
      validateContractedRequestConfig({
        url,
        method: "put",
        data: { eval_type: "llm", model: "" },
      }).ok,
    ).toBe(false);
  });

  it("never sends a model for code evals", async () => {
    const { body } = await sendUpdate({
      eval_type: "code",
      code: "def evaluate(**kwargs):\n    return True\n",
      code_language: "python",
      model: "turing_large",
    });

    expect(body).not.toHaveProperty("model");
    expect(body.code_language).toBe("python");
  });

  it("keeps a chosen model for LLM evals", async () => {
    const { body } = await sendUpdate({ eval_type: "llm", model: "gpt-4o" });

    expect(body.model).toBe("gpt-4o");
  });

  it("keeps a chosen model when the payload has no eval_type", () => {
    expect(toEvalUpdatePayload({ model: "gpt-4o", name: "x" })).toEqual({
      model: "gpt-4o",
      name: "x",
    });
    expect(toEvalUpdatePayload({ model: "", name: "x" })).toEqual({
      name: "x",
    });
  });
});

describe("useUpdateEval draft flag", () => {
  beforeEach(() => {
    mocks.put.mockReset();
    mocks.put.mockResolvedValue({ data: { result: {} } });
  });

  it.each([
    ["omitted options", undefined],
    ["empty options", {}],
    ["undefined isDraft", { isDraft: undefined }],
    ["null isDraft", { isDraft: null }],
    ["string isDraft", { isDraft: "true" }],
  ])("throws TypeError when %s", (_label, options) => {
    expect(() => useUpdateEval(TEMPLATE_ID, options)).toThrow(TypeError);
  });

  it("sends is_draft: true and ignores any caller payload override", async () => {
    const { url, body } = await sendUpdate(
      { instructions: "Draft {{response}}", is_draft: false },
      { isDraft: true },
    );

    expect(body).toEqual({
      instructions: "Draft {{response}}",
      is_draft: true,
    });
    expect(
      validateContractedRequestConfig({ url, method: "put", data: body }),
    ).toMatchObject({ ok: true });
  });

  it("sends is_draft: false on publish updates and validates the contract", async () => {
    const { url, body } = await sendUpdate(
      { instructions: "Ready {{response}}", publish: true },
      { isDraft: false },
    );

    expect(body).toEqual({
      instructions: "Ready {{response}}",
      publish: true,
      is_draft: false,
    });
    expect(
      validateContractedRequestConfig({ url, method: "put", data: body }),
    ).toMatchObject({ ok: true });
  });

  it("rejects publish: true on a draft hook before calling axios.put", async () => {
    const { result } = renderHook(
      () => useUpdateEval(TEMPLATE_ID, { isDraft: true }),
      { wrapper: createQueryWrapper() },
    );

    await expect(
      act(async () => {
        await result.current.mutateAsync({ publish: true });
      }),
    ).rejects.toThrow(TypeError);
    expect(mocks.put).not.toHaveBeenCalled();
  });

  it("requires every non-test caller in frontend/src to pass an explicit boolean isDraft", () => {
    const selfPath = fileURLToPath(import.meta.url);
    const srcRoot = path.resolve(path.dirname(selfPath), "../../../..");
    const skipDirs = new Set([
      "node_modules",
      "generated",
      "__snapshots__",
      "__tests__",
    ]);
    const callPattern = /\buseUpdateEval\s*\(([^)]*)\)/g;
    const draftOptionPattern = /\{\s*isDraft\s*:\s*(true|false)\s*,?\s*\}/;
    const foundByFile = {};

    const walk = (dir) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        if (entry.isDirectory()) {
          if (!skipDirs.has(entry.name)) {
            walk(path.join(dir, entry.name));
          }
          continue;
        }
        if (
          !/\.(js|jsx|ts|tsx)$/.test(entry.name) ||
          /\.test\.(js|jsx|ts|tsx)$/.test(entry.name) ||
          entry.name === "useEvalDetail.js"
        ) {
          continue;
        }
        const fullPath = path.join(dir, entry.name);
        const content = fs.readFileSync(fullPath, "utf8");
        const matches = [...content.matchAll(callPattern)];
        if (matches.length === 0) continue;

        const relPath = path.relative(srcRoot, fullPath).replaceAll("\\", "/");
        foundByFile[relPath] = matches.map((match) => {
          const argMatch = match[1].match(draftOptionPattern);
          expect(
            argMatch,
            `${relPath}: useUpdateEval(${match[1]}) must pass explicit { isDraft: true|false }`,
          ).not.toBeNull();
          return argMatch[1] === "true";
        });
      }
    };

    walk(srcRoot);

    expect(foundByFile).toEqual({
      "sections/common/EvalPicker/EvalPickerConfigFull.jsx": [true],
      "sections/common/EvalPicker/EvalPickerCreateNew.jsx": [true, false],
      "sections/evals/components/EvalCreatePage.jsx": [true, false],
      "sections/evals/components/EvalDetailPage.jsx": [true],
    });
  });
});

describe("usePublishEvalById", () => {
  beforeEach(() => {
    mocks.put.mockReset();
    mocks.put.mockResolvedValue({ data: { result: {} } });
  });

  it("publishes the id given at call time, strips a code eval's model and refreshes detail and list", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => usePublishEvalById(), {
      wrapper: createQueryWrapper(queryClient),
    });

    await act(async () => {
      await result.current.mutateAsync({
        templateId: TEMPLATE_ID,
        payload: {
          name: "quicksave",
          eval_type: "code",
          code: "def evaluate(**kwargs):\n    return True\n",
          code_language: "python",
          model: "turing_large",
          publish: true,
          is_draft: true,
        },
      });
    });

    const [url, body] = mocks.put.mock.calls[0];
    expect(url).toBe(`/model-hub/eval-templates/${TEMPLATE_ID}/update/`);
    expect(body).not.toHaveProperty("model");
    expect(body).toMatchObject({
      name: "quicksave",
      eval_type: "code",
      publish: true,
      is_draft: false,
    });
    expect(
      validateContractedRequestConfig({ url, method: "put", data: body }),
    ).toMatchObject({ ok: true });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["evals", "detail", TEMPLATE_ID],
    });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["evals", "list"] });
  });
});
