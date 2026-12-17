// Regression tests for the experiment snake_case hotfix: Run Experiment drawer.
// The payloads are the backend's own snake_case shapes; see
// src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures.js.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  DATASET_ID,
  suggestNameResponse,
  validateNameTakenResponse,
} from "src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock, post: vi.fn(), put: vi.fn() },
  endpoints: {
    develop: {
      experiment: {
        suggestName: (datasetId) =>
          `/model-hub/experiments/v2/suggest-name/${datasetId}/`,
        validateName: "/model-hub/experiments/v2/validate-name/",
        create: () => "/model-hub/experiments/v2/",
        update: (id) => `/model-hub/experiments/v2/${id}/`,
        rerun: "/model-hub/experiments/v2/re-run/",
      },
    },
  },
}));

import {
  useExperimentNameCheck,
  useExperimentNameSuggestion,
} from "src/api/develop/experiment-create";

function SuggestedNameProbe() {
  const { data } = useExperimentNameSuggestion(DATASET_ID);
  return <output aria-label="experiment name">{data?.suggestedName ?? ""}</output>;
}

function NameCheckProbe() {
  const { data, isFetched } = useExperimentNameCheck(
    DATASET_ID,
    "support-replies-oct",
  );
  return (
    <output aria-label="name check">
      {isFetched ? String(data) : "pending"}
    </output>
  );
}

describe("Run Experiment drawer reads the backend's snake_case keys", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
  });

  it("D1: prefills the name from suggest-name's `suggested_name`", async () => {
    // views/experiments.py:6324 returns {"suggested_name": ...}
    axiosGetMock.mockResolvedValue({ data: suggestNameResponse });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <SuggestedNameProbe />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`,
      ),
    );
    await waitFor(() =>
      expect(screen.getByLabelText("experiment name")).toHaveTextContent(
        "support-tickets-2026-10-22-v2",
      ),
    );
  });

  it("D2: rejects a taken name when validate-name answers `is_valid: false`", async () => {
    // views/experiments.py:6360-6363 returns {"is_valid": False, "message": ...}
    axiosGetMock.mockResolvedValue({ data: validateNameTakenResponse });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <NameCheckProbe />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        "/model-hub/experiments/v2/validate-name/",
        { params: { dataset_id: DATASET_ID, name: "support-replies-oct" } },
      ),
    );
    await waitFor(() =>
      expect(screen.getByLabelText("name check")).toHaveTextContent("false"),
    );
  });
});
