import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPut: vi.fn(),
  updateDraftMutate: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useParams: () => ({ draftId: "draft-123" }),
    useNavigate: () => mocks.navigate,
    useSearchParams: () => [new URLSearchParams(), vi.fn()],
    useBeforeUnload: vi.fn(),
  };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mocks.axiosGet,
    post: mocks.axiosPost,
    put: mocks.axiosPut,
  },
  endpoints: {
    develop: {
      apiKey: { status: "/provider-status" },
      modelList: "/models",
      eval: {
        getEvalDetail: (id) => `/evals/${id}`,
        createEvalTemplateV2: "/evals/",
        evalPlayground: "/playground",
      },
      w7: { createDag: "/create-dag/" },
    },
    knowledge: { list: "/knowledge" },
  },
}));

vi.mock("src/hooks/useCapabilities", async (original) => {
  const actual = await original();
  return {
    ...actual,
    useFeatureLocked: () => ({ locked: false, isLoading: false }),
    useFeatureDenied: () => false,
    useErrorLocalizationAvailable: () => true,
  };
});

vi.mock("src/sections/evals/hooks/useEvalDetail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useUpdateEval: () => ({
      mutate: mocks.updateDraftMutate,
      mutateAsync: vi.fn(),
      isPending: false,
    }),
    usePublishEvalById: () => ({
      mutate: vi.fn(),
      mutateAsync: vi.fn(),
      isPending: false,
    }),
  };
});

vi.mock("src/sections/evals/hooks/useGatewayConnectors", () => ({
  useGatewayConnectors: () => ({ data: [], isLoading: false }),
}));

vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/TestPlayground", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => null,
}));

import EvalCreatePage from "../EvalCreatePage";

describe("EvalCreatePage draft reasoning_effort null reset (P1-2)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.axiosGet.mockImplementation((url) => {
      if (url === "/evals/draft-123") {
        return Promise.resolve({
          data: {
            result: {
              id: "draft-123",
              name: "reasoning-draft",
              eval_type: "agent",
              instructions: "Check quality",
              output_type_normalized: "pass_fail",
              reasoning_effort: "high",
              config: {
                model: "claude-opus-4-6",
                reasoning_effort: "high",
              },
            },
          },
        });
      }
      if (url === "/models") {
        return Promise.resolve({
          data: {
            results: [
              {
                model_name: "claude-opus-4-6",
                providers: "anthropic",
                is_available: true,
                supports_reasoning: true,
                reasoning_levels: ["low", "medium", "high", "max"],
              },
            ],
          },
        });
      }
      return Promise.resolve({
        data: { result: { providers: [] }, results: [] },
      });
    });
  });

  it("sends explicit reasoning_effort: null on draft autosave when reset from high to Auto", async () => {
    render(<EvalCreatePage />);

    const pill = await screen.findByTestId("thinking-level-pill");
    await waitFor(() => {
      expect(pill).toHaveTextContent(/High/i);
    });

    fireEvent.click(pill);
    fireEvent.click(await screen.findByTestId("thinking-level-option-auto"));

    await waitFor(
      () => {
        expect(mocks.updateDraftMutate).toHaveBeenCalled();
        const lastCall =
          mocks.updateDraftMutate.mock.calls[
            mocks.updateDraftMutate.mock.calls.length - 1
          ][0];
        expect(lastCall).toHaveProperty("reasoning_effort", null);
      },
      { timeout: 4000 },
    );
  });
});
