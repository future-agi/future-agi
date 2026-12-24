// Creating a knowledge base, adding files to it and making a dataset from it
// need workspace write access. A Viewer's buttons are off, with the reason,
// where they used to look active and do nothing.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import InfoKnowledgeModal from "../help/InfoKnowledgeModal";
import KnowledgeBaseData from "../KnowledgeBaseData/KnowledgeBaseData";
import Actions from "../sheet-view/actions";

const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../DeleteKnowledgeBase/DeleteKnowledgeBase", () => ({
  default: ({ open }) => (open ? <p>Delete dialog</p> : null),
}));
vi.mock("../UseInEnvironmentDialog", () => ({ default: () => null }));

const CREATE_REASON =
  "Viewers can't create knowledge bases. Ask a workspace admin for Member access.";
const DELETE_REASON =
  "Viewers can't delete knowledge bases. Ask a workspace admin for Member access.";
const CHANGE_REASON =
  "Viewers can't change a knowledge base. Ask a workspace admin for Member access.";
const DATASET_REASON =
  "Viewers can't create datasets. Ask a workspace admin for Member access.";

// GetKnowledgeBaseDetailsView (GET /model-hub/knowledge-base/get/).
const LIST = {
  status: true,
  result: {
    table_data: [
      {
        id: "kb-1",
        name: "Returns policy",
        files_uploaded: 2,
        status: "Failed",
        error: "Could not read a file",
        updated_at: "2026-01-02T00:00:00Z",
        created_by: "Ada",
      },
    ],
    total_rows: 1,
  },
};

const READERS = ["workspace_viewer", "Viewer"];
// Undefined: the role has not loaded yet.
const WRITERS = ["workspace_member", "Member", undefined];

const renderAs = (role, page) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AuthContext.Provider value={{ authenticated: true, role }}>
        {page}
      </AuthContext.Provider>
    </QueryClientProvider>,
  );

const listProps = () => ({
  setHasData: vi.fn(),
  setShowHelp: vi.fn(),
  setCreateKnowledgeBase: vi.fn(),
});
const sheetProps = (patch = {}) => ({
  selectedFiles: [],
  setSelectedFiles: vi.fn(),
  setSelectedAll: vi.fn(),
  gridRef: { current: null },
  setOpenDeleteDialog: vi.fn(),
  setSearchQuery: vi.fn(),
  searchQuery: "",
  status: { status: "Completed" },
  setOpenAddRow: vi.fn(),
  knowledgeId: "kb-1",
  setOpenEditDialog: vi.fn(),
  selectedAll: false,
  totalRows: 2,
  excludingIds: [],
  onUseInEnvironment: vi.fn(),
  ...patch,
});
const selectRow = async () => {
  await screen.findByText("Returns policy");
  // The first one is the header's select-all.
  fireEvent.click(screen.getAllByRole("checkbox")[1]);
};

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue({ data: LIST });
});

describe("Create Knowledge Base in the help window", () => {
  const openHelp = (role) => {
    const onCreateKnowledge = vi.fn();
    renderAs(
      role,
      <InfoKnowledgeModal
        open
        onClose={vi.fn()}
        onCreateKnowledge={onCreateKnowledge}
      />,
    );
    return onCreateKnowledge;
  };
  const create = () =>
    screen.getByRole("button", { name: "Create Knowledge Base" });

  it.each(READERS)("is off for %s, with the reason", (role) => {
    openHelp(role);
    expect(create()).toBeDisabled();
    expect(screen.getByLabelText(CREATE_REASON)).toBeInTheDocument();
  });

  it.each(WRITERS)("works for %s", (role) => {
    const onCreateKnowledge = openHelp(role);
    expect(screen.queryByLabelText(CREATE_REASON)).toBeNull();
    fireEvent.click(create());
    expect(onCreateKnowledge).toHaveBeenCalledTimes(1);
  });
});

describe.each(READERS)("knowledge base for %s", (role) => {
  it("keeps Create, Delete and Retry off on the list", async () => {
    renderAs(role, <KnowledgeBaseData {...listProps()} />);
    expect(
      screen.getByRole("button", { name: "Create Knowledge Base" }),
    ).toBeDisabled();
    expect(screen.getByLabelText(CREATE_REASON)).toBeInTheDocument();
    await selectRow();
    expect(screen.queryByTestId("kb-retry-button")).toBeNull();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(
      screen.getByLabelText(`Delete: ${DELETE_REASON}`),
    ).toBeInTheDocument();
  });

  it("keeps rename, Create Synthetic data and Add docs off in one", () => {
    renderAs(role, <Actions {...sheetProps()} />);
    expect(screen.getByRole("button", { name: "Add docs" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Create Synthetic data" }),
    ).toBeDisabled();
    expect(screen.getAllByLabelText(CHANGE_REASON)).toHaveLength(2);
    expect(screen.getByLabelText(DATASET_REASON)).toBeInTheDocument();
  });

  it("keeps Delete off for picked files", () => {
    renderAs(
      role,
      <Actions
        {...sheetProps({ selectedFiles: [{ id: "f1", status: "Completed" }] })}
      />,
    );
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(
      screen.getByLabelText(`Delete: ${CHANGE_REASON}`),
    ).toBeInTheDocument();
  });
});

describe.each(WRITERS)("knowledge base for %s", (role) => {
  it("offers Create, Delete and Retry on the list", async () => {
    const props = listProps();
    renderAs(role, <KnowledgeBaseData {...props} />);
    expect(screen.queryByLabelText(CREATE_REASON)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Create Knowledge Base" }),
    );
    expect(props.setCreateKnowledgeBase).toHaveBeenCalledWith(true);
    await selectRow();
    expect(screen.getByTestId("kb-retry-button")).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.getByText("Delete dialog")).toBeInTheDocument();
  });

  it("opens Add docs and Create Synthetic data", () => {
    const props = sheetProps();
    renderAs(role, <Actions {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Add docs" }));
    expect(props.setOpenAddRow).toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "Create Synthetic data" }),
    ).toBeEnabled();
    expect(screen.queryByLabelText(CHANGE_REASON)).toBeNull();
  });
});
