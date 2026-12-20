import React from "react";
import { describe, it, expect, vi } from "vitest";
import { screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import datasetSdkModalSource from "../AddDatasetDrawer/AddSDKModal.jsx?raw";
import rowSdkModalSource from "../AddRowDrawer/AddSDKModal.jsx?raw";
import addRowDataSource from "../../develop-detail/DataTab/AddRowData.jsx?raw";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => new Promise(() => {})),
    post: vi.fn(() => new Promise(() => {})),
  },
  endpoints: new Proxy({}, { get: () => new Proxy({}, { get: () => "/x" }) }),
}));
vi.mock("src/components/form-code-editor", () => ({
  FormCodeEditor: () => null,
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/content-skeleton", () => ({ default: () => null }));

import AddDatasetSDKModal from "src/sections/develop/AddDatasetDrawer/AddSDKModal";
import AddRowSDKModal from "src/sections/develop/AddRowDrawer/AddSDKModal";
import AddRowData from "src/sections/develop-detail/DataTab/AddRowData";
import {
  MODEL_PROVIDERS,
  CustomModalOptions,
} from "src/pages/dashboard/settings/constants";

const SENTENCE =
  "Datasets can be used for evals, prompt experimentation, or fine-tuning.";

const renderWithQuery = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

describe("dataset helper copy", () => {
  it("AddDatasetDrawer AddSDKModal renders the corrected sentence", () => {
    renderWithQuery(
      <AddDatasetSDKModal open onClose={vi.fn()} refreshGrid={vi.fn()} />,
    );
    expect(screen.getAllByText(SENTENCE).length).toBeGreaterThan(0);
    expect(screen.queryByText(/used to for/)).toBeNull();
  });

  it("AddRowDrawer AddSDKModal renders the corrected sentence", () => {
    renderWithQuery(
      <AddRowSDKModal
        open
        onClose={vi.fn()}
        datasetId="d1"
        closeDrawer={vi.fn()}
      />,
    );
    expect(screen.getAllByText(SENTENCE).length).toBeGreaterThan(0);
    expect(screen.queryByText(/used to for/)).toBeNull();
  });

  it("AddRowData renders the corrected sentence", () => {
    renderWithQuery(<AddRowData dataset="d1" />);
    expect(screen.getAllByText(SENTENCE).length).toBeGreaterThan(0);
    expect(screen.queryByText(/used to for/)).toBeNull();
  });

  it("no source file keeps the old typo", () => {
    for (const src of [
      datasetSdkModalSource,
      rowSdkModalSource,
      addRowDataSource,
    ]) {
      expect(src).not.toMatch(/used to for evals/);
      expect(src).not.toMatch(/fine - tuning/);
    }
  });
});

describe("provider pickers", () => {
  it("custom-model provider options do not offer PaLM", () => {
    const values = [
      ...Object.values(MODEL_PROVIDERS),
      ...CustomModalOptions.map((o) => `${o.value} ${o.label ?? ""}`),
    ].map((v) => String(v).toLowerCase());
    for (const v of values) expect(v).not.toMatch(/\bpalm\b/);
  });
});
