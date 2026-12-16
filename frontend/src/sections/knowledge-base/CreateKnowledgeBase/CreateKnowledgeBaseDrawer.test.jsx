import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { act, render, screen } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  useParams: vi.fn(() => ({})),
  capturedOnDrop: null,
  lastAccept: null,
  enqueueSnackbar: vi.fn(),
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPatch: vi.fn(),
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => mocks.useParams(),
  };
});

vi.mock("react-dropzone", () => ({
  useDropzone: vi.fn((props) => {
    mocks.capturedOnDrop = props.onDrop;
    mocks.lastAccept = props.accept;
    return {
      getRootProps: () => ({}),
      getInputProps: () => ({}),
      isDragActive: false,
      isDragReject: false,
      fileRejections: [],
    };
  }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
}));

vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ refetch: vi.fn() }),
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

import CreateKnowledgeBaseDrawer from "./CreateKnowledgeBaseDrawer";

describe("CreateKnowledgeBaseDrawer PDF and DOCX support in Create and Add-docs modes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.capturedOnDrop = null;
    mocks.lastAccept = null;
    mocks.axiosGet.mockResolvedValue({ data: { result: { code: "" } } });
  });

  it.each([
    { label: "Create mode", params: {}, heading: "Create knowledge base" },
    {
      label: "Add-documents mode",
      params: { knowledgeId: "kb-123" },
      heading: "Add files",
    },
  ])(
    "accepts PDF and DOCX files in $label",
    async ({ params, heading }) => {
      mocks.useParams.mockReturnValue(params);
      render(
        <CreateKnowledgeBaseDrawer
          open
          onClose={vi.fn()}
          setHasData={vi.fn()}
          refreshGrid={vi.fn()}
        />,
      );

      expect(screen.getByText(heading)).toBeInTheDocument();
      const extensions = Object.values(mocks.lastAccept || {}).flat();
      expect(extensions).toEqual(
        expect.arrayContaining([".pdf", ".docx", ".txt", ".md", ".rtf"]),
      );

      const pdf = new File(["%PDF-1.4"], "guide.pdf", {
        type: "application/pdf",
      });
      const docx = new File(["PK"], "policy.docx", {
        type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      });
      act(() => {
        mocks.capturedOnDrop([pdf, docx], []);
      });

      expect(await screen.findByText("guide.pdf")).toBeInTheDocument();
      expect(screen.getByText("policy.docx")).toBeInTheDocument();
      expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    },
  );
});
