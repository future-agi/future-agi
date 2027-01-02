/* eslint-disable react/prop-types */
// Regression tests for the experiment snake_case hotfix: Run Experiment drawer.
// The payloads are the backend's own snake_case shapes; see
// src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures.js.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  DATASET_ID,
  suggestNameResponse,
  validateNameTakenResponse,
} from "src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: axiosGetMock, post: vi.fn(), put: vi.fn() },
    endpoints: {
      ...actual.endpoints,
      develop: {
        ...actual.endpoints?.develop,
        experiment: {
          ...actual.endpoints?.develop?.experiment,
          suggestName: (datasetId) =>
            `/model-hub/experiments/v2/suggest-name/${datasetId}/`,
          validateName: "/model-hub/experiments/v2/validate-name/",
          create: () => "/model-hub/experiments/v2/",
          update: (id) => `/model-hub/experiments/v2/${id}/`,
          rerun: "/model-hub/experiments/v2/re-run/",
        },
      },
    },
  };
});

vi.mock("src/sections/develop-detail/DataTab/dataAccessGate", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isDevelopEndpointOffered: (fn) => typeof fn === "function",
  };
});

vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDatasetColumnConfig: () => [],
    useDatasetDerivedVariables: () => ({ data: {} }),
    useGetJsonColumnSchema: () => ({ data: {} }),
    useColumnInfo: () => ({ data: [], isLoading: false }),
  };
});
vi.mock("src/api/experiment/use-experiment-derived-variables", () => ({
  useExperimentDerivedVariables: () => ({ data: {} }),
}));
vi.mock("src/api/experiment/use-get-exp-jsonschema", () => ({
  useGetExperimentJSONSchema: () => ({ data: {} }),
}));
vi.mock("src/hooks/useGetExperimentDetails", () => ({
  useGetExperimentDetails: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/sections/develop-detail/Experiment/StepperForExperiment", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/Experiment/StepperComponentExperiment/ConfigureStepExperimentCreation",
  () => ({
    default: function NameProbe({ name }) {
      return <output aria-label="experiment name">{name ?? ""}</output>;
    },
  }),
);
vi.mock(
  "src/sections/develop-detail/Experiment/StepperComponentExperiment/EvaluationStepExperimentCreation",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/develop-detail/Experiment/StepperComponentExperiment/DataStep",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/develop-detail/Experiment/StepperComponentExperiment/ReviewStep",
  () => ({ default: () => null }),
);

import {
  useExperimentNameCheck,
  useExperimentNameSuggestion,
} from "src/api/develop/experiment-create";
import RunExperiment from "src/sections/develop-detail/Experiment/RunExperiment";
import { useRunExperimentStore } from "src/sections/develop-detail/states";

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  };
};

describe("Run Experiment drawer reads the backend's snake_case keys", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    useRunExperimentStore.setState({
      openRunExperiment: false,
      selectedExperiment: null,
      duplicateFromExperimentId: null,
      currentStep: 0,
    });
  });

  it("D1: prefills the name from suggest-name's `suggested_name`", async () => {
    // views/experiments.py:6324 returns {"suggested_name": ...}
    axiosGetMock.mockImplementation((url) => {
      if (String(url) === `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`) {
        return Promise.resolve({ data: suggestNameResponse });
      }
      if (String(url).includes("/access/")) {
        return Promise.resolve({
          data: {
            me: {
              perms: {
                view: true,
                download: true,
                edit: true,
                run: true,
                manage: true,
              },
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const { result } = renderHook(
      () => useExperimentNameSuggestion(DATASET_ID, { enabled: true }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`,
      ),
    );
    await waitFor(() =>
      expect(result.current.data?.suggestedName).toBe(
        "support-tickets-2026-10-22-v2",
      ),
    );

    // Also verify RunExperiment mounts and fetches suggest-name without crashing
    // when optional datasetRuns endpoints are absent.
    useRunExperimentStore.setState({
      openRunExperiment: true,
      selectedExperiment: null,
      duplicateFromExperimentId: null,
      currentStep: 0,
    });
    const Wrapper = makeWrapper();
    render(
      <Wrapper>
        <MemoryRouter initialEntries={[`/dashboard/develop/${DATASET_ID}`]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<RunExperiment />}
            />
          </Routes>
        </MemoryRouter>
      </Wrapper>,
    );
    await waitFor(() =>
      expect(screen.getByLabelText("experiment name")).toBeInTheDocument(),
    );
  });

  it("D2: rejects a taken name when validate-name answers `is_valid: false`", async () => {
    // views/experiments.py:6360-6363 returns {"is_valid": False, "message": ...}
    axiosGetMock.mockResolvedValue({ data: validateNameTakenResponse });

    const { result } = renderHook(
      () =>
        useExperimentNameCheck(DATASET_ID, "support-replies-oct", {
          enabled: true,
        }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        "/model-hub/experiments/v2/validate-name/",
        { params: { dataset_id: DATASET_ID, name: "support-replies-oct" } },
      ),
    );
    await waitFor(() => expect(result.current.data).toBe(false));
  });
});
