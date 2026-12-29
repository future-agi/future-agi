import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  readiness: { data: undefined, isLoading: false },
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPatch: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => ({}),
  };
});

vi.mock("react-dropzone", () => ({
  useDropzone: vi.fn(() => ({
    getRootProps: () => ({}),
    getInputProps: () => ({}),
    isDragActive: false,
    isDragReject: false,
    fileRejections: [],
  })),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ refetch: vi.fn() }),
}));

vi.mock("src/api/knowledge-base/readiness", () => ({
  useKnowledgeBaseReadiness: () => mocks.readiness,
}));

vi.mock("src/hooks/useBeforeUnload", () => ({
  useBeforeUnload: vi.fn(),
}));

vi.mock("src/utils/prototype", () => ({
  isPrototypeMode: () => false,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.axiosGet(...args),
    post: (...args) => mocks.axiosPost(...args),
    patch: (...args) => mocks.axiosPatch(...args),
  },
  endpoints: {
    knowledge: {
      knowledgeBase: "/model-hub/knowledge-base/",
    },
  },
}));

import CreateKnowledgeBaseDrawer from "../CreateKnowledgeBaseDrawer";

const renderDrawer = () =>
  render(
    <CreateKnowledgeBaseDrawer
      open
      onClose={vi.fn()}
      setHasData={vi.fn()}
      refreshGrid={vi.fn()}
    />,
  );

describe("CreateKnowledgeBaseDrawer indexing readiness notice", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.axiosGet.mockResolvedValue({ data: { result: { code: "" } } });
    mocks.readiness = { data: undefined, isLoading: false };
  });

  it("renders the readiness warning notice when indexing is unavailable", () => {
    mocks.readiness = {
      data: {
        ready: false,
        message: "Knowledge base indexing is currently unavailable.",
      },
      isLoading: false,
    };

    renderDrawer();

    const notice = screen.getByTestId("kb-indexing-readiness-notice");
    expect(notice).toBeInTheDocument();
    expect(notice).toHaveTextContent(
      "Knowledge base indexing is currently unavailable.",
    );
  });

  it("hides the readiness notice when indexing is ready", () => {
    mocks.readiness = {
      data: { ready: true, message: "" },
      isLoading: false,
    };

    renderDrawer();

    expect(
      screen.queryByTestId("kb-indexing-readiness-notice"),
    ).not.toBeInTheDocument();
  });

  it("does not flash the readiness notice while readiness is still loading", () => {
    mocks.readiness = {
      data: undefined,
      isLoading: true,
    };

    renderDrawer();

    expect(
      screen.queryByTestId("kb-indexing-readiness-notice"),
    ).not.toBeInTheDocument();
  });
});
