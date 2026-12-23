import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import UploadVersionDialog from "../UploadVersionDialog";

const mockSnackbar = vi.fn();
const mockMutate = vi.fn();
const mockUpload = vi.fn();

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));

vi.mock("src/api/agents/agentDetail", () => ({
  useChangeVersion: () => ({ mutate: mockMutate, isPending: false }),
}));

vi.mock("src/pages/dashboard/harness/sourceUpload", async (importOriginal) => ({
  ...(await importOriginal()),
  uploadSourceFolder: (...args) => mockUpload(...args),
}));

const AGENT = { id: "agent-1", versionCount: 1 };

const renderDialog = (props = {}) => {
  const onClose = vi.fn();
  const onMade = vi.fn();
  const view = render(
    <UploadVersionDialog
      agent={AGENT}
      open
      onClose={onClose}
      onMade={onMade}
      {...props}
    />,
  );
  return { ...view, onClose, onMade };
};

const pickZip = async (filename = "agent-v2.zip") => {
  const input = document.querySelector('input[type="file"][accept*=".zip"]');
  fireEvent.change(input, {
    target: {
      files: [new File(["PK"], filename, { type: "application/zip" })],
    },
  });
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Save as v2" })).toBeEnabled(),
  );
};

beforeEach(() => {
  mockSnackbar.mockReset();
  mockMutate.mockReset();
  mockUpload.mockReset();
});

describe("UploadVersionDialog", () => {
  it("keeps the dialog open with a lasting alert when uploaded code matches an existing version", async () => {
    mockUpload.mockResolvedValueOnce({
      source_id: "src-same",
      file_count: 3,
      total_bytes: 120,
    });
    mockMutate.mockImplementation((_body, { onSuccess }) =>
      onSuccess({
        version: { id: "ver-1", version_number: 1, version_name_display: "v1" },
        created: false,
        up_to_date: true,
      }),
    );
    const { onClose, onMade } = renderDialog();

    await pickZip("same-code.zip");
    fireEvent.click(screen.getByRole("button", { name: "Save as v2" }));

    expect(mockMutate).toHaveBeenCalledWith(
      { kind: "upload", archive_artifact_id: "src-same" },
      expect.any(Object),
    );
    expect(onClose).not.toHaveBeenCalled();
    expect(onMade).not.toHaveBeenCalled();
    expect(mockSnackbar).not.toHaveBeenCalled();

    const alert = screen.getByTestId("upload-version-unchanged");
    expect(alert).toHaveAttribute("role", "alert");
    expect(alert).toHaveTextContent(
      "No code changes detected; v1 already has this code, so no new version was created. Choose a different folder or ZIP to save v2.",
    );
    expect(screen.getByRole("button", { name: "Save as v2" })).toBeDisabled();

    fireEvent.click(screen.getByText("Close"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("clears the unchanged alert and re-enables save after choosing a different archive", async () => {
    mockUpload
      .mockResolvedValueOnce({
        source_id: "src-same",
        file_count: 3,
        total_bytes: 120,
      })
      .mockResolvedValueOnce({
        source_id: "src-new",
        file_count: 4,
        total_bytes: 160,
      });
    mockMutate.mockImplementationOnce((_body, { onSuccess }) =>
      onSuccess({
        version: { id: "ver-1", version_number: 1, version_name_display: "v1" },
        created: false,
        up_to_date: true,
      }),
    );
    renderDialog();

    await pickZip("same-code.zip");
    fireEvent.click(screen.getByRole("button", { name: "Save as v2" }));
    expect(screen.getByTestId("upload-version-unchanged")).toBeInTheDocument();

    await pickZip("updated-code.zip");

    expect(screen.queryByTestId("upload-version-unchanged")).toBeNull();
    expect(screen.getByRole("button", { name: "Save as v2" })).toBeEnabled();
  });

  it("closes the dialog, notifies onMade, and shows a success snackbar when a new version is created", async () => {
    mockUpload.mockResolvedValueOnce({
      source_id: "src-v2",
      file_count: 4,
      total_bytes: 160,
    });
    mockMutate.mockImplementation((_body, { onSuccess }) =>
      onSuccess({
        version: { id: "ver-2", version_number: 2, version_name_display: "v2" },
        created: true,
        up_to_date: false,
      }),
    );
    const { onClose, onMade } = renderDialog();

    await pickZip("new-code.zip");
    fireEvent.click(screen.getByRole("button", { name: "Save as v2" }));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onMade).toHaveBeenCalledWith("ver-2");
    expect(mockSnackbar).toHaveBeenCalledWith(
      "v2 created from the upload; it is being read",
      { variant: "success" },
    );
    expect(screen.queryByTestId("upload-version-unchanged")).toBeNull();
  });

  it("keeps the dialog open and shows an error toast when saving fails", async () => {
    mockUpload.mockResolvedValueOnce({
      source_id: "src-expired",
      file_count: 4,
      total_bytes: 160,
    });
    mockMutate.mockImplementation((_body, { onError }) =>
      onError({ response: { data: { detail: "The upload expired" } } }),
    );
    const { onClose, onMade } = renderDialog();

    await pickZip("expired.zip");
    fireEvent.click(screen.getByRole("button", { name: "Save as v2" }));

    expect(onClose).not.toHaveBeenCalled();
    expect(onMade).not.toHaveBeenCalled();
    expect(mockSnackbar).toHaveBeenCalledWith("The upload expired", {
      variant: "error",
    });
  });
});
