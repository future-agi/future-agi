import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import DatasetLoader from "../DatasetLoader";

describe("DatasetLoader synthetic generation failure state", () => {
  it("renders an actionable error message and hides the 0% progress bar on failure", () => {
    const onAction = vi.fn();
    const actionableError =
      "No LLM provider credentials are configured for synthetic data generation. Configure an OpenRouter, OpenAI, or Anthropic API key and retry.";

    render(
      <DatasetLoader
        isSyntheticDataset
        status="failed-to-generate-synthetic"
        errorMessage={actionableError}
        onAction={onAction}
        gridApiRef={{ current: null }}
        updateProcessingSyntheticData={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Failed to generate synthetic data"),
    ).toBeVisible();
    expect(screen.getByTestId("synthetic-generation-error")).toHaveTextContent(
      actionableError,
    );
    expect(screen.queryByText(/% completed/i)).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /Configure Synthetic Data/i }),
    );
    expect(onAction).toHaveBeenCalledTimes(1);
  });

  it("falls back to typo-free default error copy when no errorMessage is provided", () => {
    render(
      <DatasetLoader
        isSyntheticDataset
        status="failed-to-generate-synthetic"
        onAction={vi.fn()}
        gridApiRef={{ current: null }}
        updateProcessingSyntheticData={vi.fn()}
      />,
    );

    const err = screen.getByTestId("synthetic-generation-error");
    expect(err).toHaveTextContent(/configure to re-generate/i);
    expect(err).not.toHaveTextContent(/\brto\b/i);
  });

  it("wraps long unbroken failure messages inside the container", () => {
    const longToken = "x".repeat(120);
    render(
      <DatasetLoader
        isSyntheticDataset
        status="failed-to-generate-synthetic"
        errorMessage={longToken}
        onAction={vi.fn()}
        gridApiRef={{ current: null }}
        updateProcessingSyntheticData={vi.fn()}
      />,
    );

    const err = screen.getByTestId("synthetic-generation-error");
    expect(err).toHaveTextContent(longToken);
    expect(getComputedStyle(err).overflowWrap).toBe("anywhere");
  });
});
