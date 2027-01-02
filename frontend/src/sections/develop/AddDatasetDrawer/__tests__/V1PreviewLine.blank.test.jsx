import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import V1PreviewLine from "../V1PreviewLine";

vi.mock("src/utils/axios", () => ({ default: { post: vi.fn() } }));

const COLUMNS = [
  { name: "question", type: "text", role: "input" },
  { name: "answer", type: "text", role: "expected" },
];

const tree = (props) => (
  <QueryClientProvider client={new QueryClient()}>
    <V1PreviewLine name="Refund review" {...props} />
  </QueryClientProvider>
);

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("the blank-grid preview line", () => {
  it("is computed from the form and sends no request", async () => {
    render(
      tree({
        spec: {
          kind: "rows",
          number_of_rows: 2,
          number_of_columns: 2,
          columns: COLUMNS,
        },
      }),
    );

    expect(await screen.findByTestId("v1-preview")).toHaveTextContent(
      'Creates "Refund review" · 2 rows · 2 columns · roles: input, expected · your first save is v1',
    );
    expect(screen.queryByTestId("v1-preview-error")).toBeNull();
    await waitFor(() => expect(axios.post).not.toHaveBeenCalled());
  });

  it("does not claim a version before the first save", () => {
    render(
      tree({
        spec: { kind: "rows", number_of_rows: 3, columns: COLUMNS },
      }),
    );
    const line = screen.getByTestId("v1-preview").textContent;
    expect(line).not.toMatch(/at v1/);
    expect(line).toMatch(/your first save is v1$/);
  });

  it("follows rows, columns and roles as the form changes", () => {
    const spec = {
      kind: "rows",
      number_of_rows: 1,
      number_of_columns: 2,
      columns: COLUMNS,
    };
    const view = render(tree({ spec }));
    expect(screen.getByTestId("v1-preview")).toHaveTextContent(
      "1 row · 2 columns · roles: input, expected",
    );

    view.rerender(
      tree({
        spec: {
          kind: "rows",
          number_of_rows: 5,
          number_of_columns: 3,
          columns: [
            ...COLUMNS,
            { name: "tag", type: "text", role: "metadata" },
          ],
        },
      }),
    );
    expect(screen.getByTestId("v1-preview")).toHaveTextContent(
      "5 rows · 3 columns · roles: input, expected, metadata",
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("shows nothing while the form is not valid", () => {
    render(
      tree({
        enabled: false,
        spec: { kind: "rows", number_of_rows: 1, columns: COLUMNS },
      }),
    );
    expect(screen.queryByTestId("v1-preview")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });

  // The imports API takes no blank source (SourceSerializer.kind), so a request
  // for a task suite could only be refused.
  it("previews a task suite from the form too, and never asks the server", async () => {
    render(
      tree({
        name: "Suite",
        testId: "task-suite-v1-preview",
        spec: { kind: "task_suite", number_of_columns: 7 },
      }),
    );

    expect(
      await screen.findByTestId("task-suite-v1-preview"),
    ).toHaveTextContent(
      'Creates "Suite" · 0 rows · 7 columns · your first save is v1',
    );
    expect(screen.queryByText(/Preview unavailable/)).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("asks nothing on the real backend, whose imports route has no blank kind", async () => {
    setRealBackendForTests(true);
    try {
      render(
        tree({
          name: "Suite",
          testId: "task-suite-v1-preview",
          spec: { kind: "task_suite", number_of_columns: 9 },
        }),
      );
      expect(screen.getByTestId("task-suite-v1-preview")).toHaveTextContent(
        'Creates "Suite" · 0 rows · 9 columns · your first save is v1',
      );
      await waitFor(() => expect(axios.post).not.toHaveBeenCalled());
    } finally {
      setRealBackendForTests(null);
    }
  });
});
