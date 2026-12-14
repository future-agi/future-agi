import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderWithRouter, screen } from "src/utils/test-utils";

// Counts how many times the code editor has been mounted.
const monaco = vi.hoisted(() => ({ mounts: 0 }));

vi.mock("@monaco-editor/react", async () => {
  const { useEffect } = await vi.importActual("react");
  function EditorStub() {
    useEffect(() => {
      monaco.mounts += 1;
    }, []);
    return <div data-testid="monaco-editor" />;
  }
  const Editor = vi.fn(EditorStub);
  return { Editor, default: Editor };
});
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      addColumns: {
        preview: (id, type) => `/develops/${id}/preview/${type}/`,
        updateDynamicColumn: (id) => `/columns/${id}/update/`,
        getColumnConfig: (id) => `/columns/${id}/config/`,
      },
    },
  },
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import { Editor } from "@monaco-editor/react";
import { useExecuteCodeStore } from "../../../states";
import ExecuteCode from "../ExecuteCode";

const renderExecuteCode = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderWithRouter(
    <QueryClientProvider client={queryClient}>
      <ExecuteCode />
    </QueryClientProvider>,
  );
};

const setOpen = (value) =>
  act(() => {
    useExecuteCodeStore.getState().setOpenExecuteCode(value);
  });

describe("ExecuteCode drawer mounting", () => {
  beforeEach(() => {
    useExecuteCodeStore.setState({ openExecuteCode: false });
    Editor.mockClear();
    monaco.mounts = 0;
  });

  it("does not mount the code editor while the drawer has never been opened", () => {
    renderExecuteCode();

    expect(Editor).not.toHaveBeenCalled();
    expect(screen.queryByTestId("monaco-editor")).toBeNull();
    expect(screen.queryByText("Execute Custom Code")).toBeNull();
  });

  it("mounts the editor on first open and keeps it mounted across close and reopen", () => {
    renderExecuteCode();

    setOpen(true);
    expect(screen.getByTestId("execute-code-disabled")).toBeInTheDocument();
    expect(screen.getByText("Custom Python code")).toBeInTheDocument();
    expect(monaco.mounts).toBe(0);

    // Closing hides the drawer but keeps the form, so a draft is not lost.
    setOpen(false);
    expect(screen.getByTestId("execute-code-disabled")).toBeInTheDocument();
    expect(monaco.mounts).toBe(0);

    setOpen(true);
    expect(screen.getByTestId("execute-code-disabled")).toBeInTheDocument();
    expect(monaco.mounts).toBe(0);
  });
});
