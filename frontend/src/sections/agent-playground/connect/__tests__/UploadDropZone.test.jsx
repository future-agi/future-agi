import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import UploadDropZone from "../UploadDropZone";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

const mockUpload = vi.fn();
const mockStartScan = vi.fn();
const mockScan = vi.fn();
const mockStopScan = vi.fn();

vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  ...(await importOriginal()),
  useStartScan: () => ({ mutate: mockStartScan, isPending: false }),
  useAgentScan: () => mockScan(),
  useStopScan: () => mockStopScan,
}));

vi.mock("src/pages/dashboard/harness/sourceUpload", async (importOriginal) => ({
  ...(await importOriginal()),
  uploadSourceFolder: (...args) => mockUpload(...args),
  uploadErrorText: () => "The upload failed",
}));

const auth = vi.hoisted(() => ({ role: "Member" }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: auth.role }),
}));

const picked = (path) =>
  new File(["x"], path.split("/").at(-1), { type: "text/plain" });
const withPath = (path) => {
  const file = picked(path);
  Object.defineProperty(file, "webkitRelativePath", { value: path });
  return file;
};
const folderInput = (container) =>
  container.querySelector('input[type="file"][webkitdirectory]');

describe("UploadDropZone", () => {
  beforeEach(() => {
    mockScan.mockReturnValue({ data: undefined, isError: false });
    auth.role = "Member";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
    mockUpload.mockReset();
    mockStartScan.mockReset();
    mockStopScan.mockReset();
  });

  it("asks for a folder on the page itself", () => {
    render(<UploadDropZone onScanned={vi.fn()} />);

    expect(
      screen.getByText("Choose a folder or drag & drop it here"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Browse folder" })).toBeEnabled();
  });

  it("uploads a picked folder, reads it, and hands over the scan", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-1" }),
    );
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(mockStartScan.mock.calls[0][0]).toEqual({
      kind: "archive",
      archive_artifact_id: "src-1",
    });
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "folder",
        name: "agent",
        files: 1,
        bytes: 1,
        sourceId: "src-1",
      },
      scanId: "scan-1",
      kind: "folder",
    });
  });

  it("shows the folder while it uploads", async () => {
    mockUpload.mockReturnValue(new Promise(() => {}));
    const { container } = render(<UploadDropZone onScanned={vi.fn()} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });

    expect(await screen.findByText("Uploading 0%")).toBeInTheDocument();
    expect(screen.getByText("agent")).toBeInTheDocument();
    expect(screen.getByText(/^1 file · /)).toBeInTheDocument();
  });

  it("shows a ZIP as a ZIP while it uploads", async () => {
    mockUpload.mockReturnValue(new Promise(() => {}));
    const { container } = render(<UploadDropZone onScanned={vi.fn()} />);

    fireEvent.change(
      container.querySelector('input[type="file"][accept*=".zip"]'),
      {
        target: {
          files: [
            new File(["PK"], "support-desk.zip", { type: "application/zip" }),
          ],
        },
      },
    );

    expect(await screen.findByText("Uploading 0%")).toBeInTheDocument();
    expect(screen.getByText("support-desk.zip")).toBeInTheDocument();
    expect(screen.getByText(/^ZIP · /)).toBeInTheDocument();
    expect(screen.queryByText(/files? ·/)).toBeNull();
  });

  it("says why an upload failed and keeps the drop zone", async () => {
    mockUpload.mockRejectedValue(new Error("boom"));
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });

    expect(await screen.findByText("The upload failed")).toBeInTheDocument();
    expect(
      screen.getByText("Choose a folder or drag & drop it here"),
    ).toBeInTheDocument();
    expect(onScanned).not.toHaveBeenCalled();
  });

  it("won't let a viewer upload", async () => {
    auth.role = "Viewer";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    const { container } = render(<UploadDropZone onScanned={vi.fn()} />);

    const browseButton = screen.getByRole("button", { name: "Browse folder" });
    const zipButton = screen.getByRole("button", { name: "Choose a ZIP" });
    expect(browseButton).toBeDisabled();
    expect(zipButton).toBeDisabled();
    expect(folderInput(container)).toBeNull();
    fireEvent.mouseOver(browseButton.parentElement);
    expect(
      await screen.findByText(
        "You don't have permission to upload or connect agents.",
      ),
    ).toBeInTheDocument();
  });

  it("disables folder and ZIP upload controls and shows the reason when unavailableNote is set", () => {
    const note =
      "Code connections are unavailable because agent reading is turned off.";
    const { container } = render(
      <UploadDropZone onScanned={vi.fn()} disabled unavailableNote={note} />,
    );

    expect(
      screen.getByRole("button", { name: "Browse folder" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeDisabled();
    expect(folderInput(container)).toBeNull();
    expect(
      container.querySelector('input[type="file"][accept*=".zip"]'),
    ).toBeNull();
    expect(screen.getByText(note)).toBeInTheDocument();
  });

  it("drops its folder picker while the drawer is open", () => {
    const { container } = render(
      <UploadDropZone onScanned={vi.fn()} disabled />,
    );

    expect(folderInput(container)).toBeNull();
  });

  it("ignores a second folder while the first one uploads", async () => {
    mockUpload.mockReturnValue(new Promise(() => {}));
    const { container } = render(<UploadDropZone onScanned={vi.fn()} />);
    const zone = screen.getByTestId("connect-upload-folder");

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });
    expect(await screen.findByText("Uploading 0%")).toBeInTheDocument();

    const second = withPath("other/app.py");
    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [second], types: ["Files"] },
      });
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(mockUpload).toHaveBeenCalledTimes(1);
    expect(screen.getByText("agent")).toBeInTheDocument();
  });

  it("keeps a scan that finishes after another way was opened, for Open", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    let finish;
    mockStartScan.mockImplementation((_source, { onSuccess }) => {
      finish = () => onSuccess({ id: "scan-1" });
    });
    const onScanned = vi.fn();
    const { container, rerender } = render(
      <UploadDropZone onScanned={onScanned} />,
    );

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });
    await waitFor(() => expect(mockStartScan).toHaveBeenCalled());

    // Another way opens, then closes again, before the scan is back.
    rerender(<UploadDropZone onScanned={onScanned} disabled />);
    rerender(<UploadDropZone onScanned={onScanned} />);
    act(() => finish());

    expect(onScanned).not.toHaveBeenCalled();
    // Before the first poll nothing is claimed; not "read" until the scan has finished.
    const ready = await screen.findByTestId("connect-upload-ready");
    expect(
      within(ready).getByTestId("draft-status-loading"),
    ).toBeInTheDocument();
    expect(ready).not.toHaveTextContent("Finding agents");
    mockScan.mockReturnValue({ data: { status: "running" }, isError: false });
    rerender(<UploadDropZone onScanned={onScanned} />);
    expect(ready).toHaveTextContent("Finding agents");
    mockScan.mockReturnValue({ data: { status: "completed" }, isError: false });
    rerender(<UploadDropZone onScanned={onScanned} />);
    expect(screen.getByTestId("connect-upload-ready")).toHaveTextContent(
      "Uploaded and read",
    );

    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "folder",
        name: "agent",
        files: 1,
        bytes: 1,
        sourceId: "src-1",
      },
      scanId: "scan-1",
      kind: "folder",
    });
    expect(screen.queryByTestId("connect-upload-ready")).toBeNull();
  });

  it("can discard a scan that came back late", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    let finish;
    mockStartScan.mockImplementation((_source, { onSuccess }) => {
      finish = () => onSuccess({ id: "scan-1" });
    });
    const onScanned = vi.fn();
    const { container, rerender } = render(
      <UploadDropZone onScanned={onScanned} />,
    );

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });
    await waitFor(() => expect(mockStartScan).toHaveBeenCalled());
    rerender(<UploadDropZone onScanned={onScanned} disabled />);
    act(() => finish());

    // Still covered by the other way: Open waits.
    expect(screen.getByRole("button", { name: "Open" })).toBeDisabled();
    rerender(<UploadDropZone onScanned={onScanned} />);

    fireEvent.click(
      screen.getByRole("button", { name: "Discard this folder" }),
    );
    expect(onScanned).not.toHaveBeenCalled();
    expect(mockStopScan).toHaveBeenCalledWith("scan-1");
    expect(
      screen.getByText("Choose a folder or drag & drop it here"),
    ).toBeInTheDocument();
  });

  it("drops a scan that finishes after the zone is gone", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    let finish;
    mockStartScan.mockImplementation((_source, { onSuccess }) => {
      finish = () => onSuccess({ id: "scan-1" });
    });
    const onScanned = vi.fn();
    const { container, unmount } = render(
      <UploadDropZone onScanned={onScanned} />,
    );

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });
    await waitFor(() => expect(mockStartScan).toHaveBeenCalled());

    unmount();
    finish();

    expect(onScanned).not.toHaveBeenCalled();
    expect(mockStopScan).toHaveBeenCalledWith("scan-1");
  });

  it("keeps a scan that comes back while the zone is shown", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-1" }),
    );
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(mockStopScan).not.toHaveBeenCalledWith("scan-1");
  });

  it("stops a held scan once another folder is picked", async () => {
    mockUpload.mockResolvedValueOnce({ source_id: "src-1" });
    let finish;
    mockStartScan.mockImplementation((_source, { onSuccess }) => {
      finish = () => onSuccess({ id: "scan-1" });
    });
    const onScanned = vi.fn();
    const { container, rerender } = render(
      <UploadDropZone onScanned={onScanned} />,
    );

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("agent/main.py")] },
    });
    await waitFor(() => expect(mockStartScan).toHaveBeenCalled());
    rerender(<UploadDropZone onScanned={onScanned} disabled />);
    rerender(<UploadDropZone onScanned={onScanned} />);
    act(() => finish());
    await screen.findByTestId("connect-upload-ready");
    expect(mockStopScan).not.toHaveBeenCalledWith("scan-1");

    mockUpload.mockReturnValueOnce(new Promise(() => {}));
    fireEvent.change(folderInput(container), {
      target: { files: [withPath("other/app.py")] },
    });

    await waitFor(() => expect(mockStopScan).toHaveBeenCalledWith("scan-1"));
  });

  it("uploads a picked ZIP archive and hands over the scan", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-zip-1",
      file_count: 4,
      total_bytes: 120,
    });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-zip-1" }),
    );
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);
    const zipInput = container.querySelector(
      'input[type="file"][accept*=".zip"]',
    );
    const zipFile = new File(["PK"], "rides-platform.zip", {
      type: "application/zip",
    });

    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeEnabled();
    fireEvent.change(zipInput, { target: { files: [zipFile] } });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(mockStartScan.mock.calls[0][0]).toEqual({
      kind: "archive",
      archive_artifact_id: "src-zip-1",
    });
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "zip",
        name: "rides-platform.zip",
        files: 4,
        bytes: 120,
        sourceId: "src-zip-1",
      },
      scanId: "scan-zip-1",
      kind: "zip",
    });
  });

  it("accepts a dropped ZIP archive", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-zip-2",
      file_count: 2,
      total_bytes: 64,
    });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-zip-2" }),
    );
    const onScanned = vi.fn();
    render(<UploadDropZone onScanned={onScanned} />);
    const zone = screen.getByTestId("connect-upload-folder");
    const zipFile = new File(["PK"], "agent.zip", { type: "application/zip" });

    await act(async () => {
      fireEvent.drop(zone, {
        dataTransfer: { files: [zipFile], types: ["Files"] },
      });
    });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "zip",
        name: "agent.zip",
        files: 2,
        bytes: 64,
        sourceId: "src-zip-2",
      },
      scanId: "scan-zip-2",
      kind: "zip",
    });
  });

  it("says why a ZIP upload failed and keeps the drop zone", async () => {
    mockUpload.mockRejectedValue(new Error("bad archive"));
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);
    const zipInput = container.querySelector(
      'input[type="file"][accept*=".zip"]',
    );
    const zipFile = new File(["PK"], "broken.zip", { type: "application/zip" });

    fireEvent.change(zipInput, { target: { files: [zipFile] } });

    expect(await screen.findByText("bad archive")).toBeInTheDocument();
    expect(
      screen.getByText("Choose a folder or drag & drop it here"),
    ).toBeInTheDocument();
    expect(onScanned).not.toHaveBeenCalled();
  });

  it("hands off backend uploaded.name alongside the original ZIP filename", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-zip-3",
      name: "support-desk",
      file_count: 3,
      total_bytes: 512,
    });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-zip-3" }),
    );
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);
    const zipInput = container.querySelector(
      'input[type="file"][accept*=".zip"]',
    );

    fireEvent.change(zipInput, {
      target: {
        files: [
          new File(["PK"], "support-desk.zip", { type: "application/zip" }),
        ],
      },
    });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "zip",
        name: "support-desk.zip",
        uploadedName: "support-desk",
        files: 3,
        bytes: 512,
        sourceId: "src-zip-3",
      },
      scanId: "scan-zip-3",
      kind: "zip",
    });
  });

  it("hands off a plain folder literally named release.zip without stripping", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-rel",
      name: "release.zip",
      file_count: 1,
      total_bytes: 1,
    });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-rel" }),
    );
    const onScanned = vi.fn();
    const { container } = render(<UploadDropZone onScanned={onScanned} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("release.zip/main.py")] },
    });

    await waitFor(() => expect(onScanned).toHaveBeenCalled());
    expect(onScanned).toHaveBeenCalledWith({
      folder: {
        kind: "folder",
        name: "release.zip",
        uploadedName: "release.zip",
        files: 1,
        bytes: 1,
        sourceId: "src-rel",
      },
      scanId: "scan-rel",
      kind: "folder",
    });
  });
});
