import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import FolderUploadField from "../FolderUploadField";

const mockUpload = vi.fn();

vi.mock("src/pages/dashboard/harness/sourceUpload", async (importOriginal) => ({
  ...(await importOriginal()),
  uploadSourceFolder: (...args) => mockUpload(...args),
}));

const folderInput = (container) =>
  container.querySelector('input[type="file"][webkitdirectory]');
const zipInput = (container) =>
  container.querySelector('input[type="file"][accept*=".zip"]');

const withPath = (path) => {
  const file = new File(["x"], path.split("/").at(-1));
  Object.defineProperty(file, "webkitRelativePath", { value: path });
  return file;
};

const pickFolder = (container) =>
  fireEvent.change(folderInput(container), {
    target: {
      files: [withPath("support-desk/main.py"), withPath("support-desk/a.py")],
    },
  });

const pickZip = (container) =>
  fireEvent.change(zipInput(container), {
    target: {
      files: [
        new File(["PK"], "support-desk.zip", { type: "application/zip" }),
      ],
    },
  });

describe("FolderUploadField", () => {
  beforeEach(() => {
    mockUpload.mockReset();
  });

  it("asks for a folder and offers a ZIP before anything is picked", () => {
    render(<FolderUploadField onUploaded={vi.fn()} />);

    expect(screen.getByText("Choose a folder")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeEnabled();
    expect(screen.queryByText("Change")).toBeNull();
  });

  it("shows a picked folder as a folder with no switch link", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    const onUploaded = vi.fn();
    const { container } = render(<FolderUploadField onUploaded={onUploaded} />);

    pickFolder(container);

    await waitFor(() =>
      expect(onUploaded).toHaveBeenCalledWith(
        expect.objectContaining({
          kind: "folder",
          name: "support-desk",
          files: 2,
          sourceId: "src-1",
        }),
      ),
    );
    expect(screen.getByText("support-desk")).toBeInTheDocument();
    expect(screen.getByText(/^2 files · /)).toBeInTheDocument();
    expect(screen.getByText("Change")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Choose a ZIP" })).toBeNull();
  });

  it("reopens the folder picker from Change on a folder", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    const { container } = render(<FolderUploadField onUploaded={vi.fn()} />);
    pickFolder(container);
    const folderClick = vi.spyOn(folderInput(container), "click");
    const zipClick = vi.spyOn(zipInput(container), "click");
    await screen.findByText("Change");

    fireEvent.click(screen.getByTestId("upload-folder"));

    expect(folderClick).toHaveBeenCalledTimes(1);
    expect(zipClick).not.toHaveBeenCalled();
  });

  it("shows a picked ZIP as a ZIP with no switch link", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-zip",
      file_count: 38,
      total_bytes: 2048,
    });
    const onUploaded = vi.fn();
    const { container } = render(<FolderUploadField onUploaded={onUploaded} />);

    pickZip(container);

    await waitFor(() =>
      expect(onUploaded).toHaveBeenCalledWith(
        expect.objectContaining({
          kind: "zip",
          name: "support-desk.zip",
          files: 38,
          bytes: 2048,
          sourceId: "src-zip",
        }),
      ),
    );
    expect(screen.getByText("support-desk.zip")).toBeInTheDocument();
    expect(screen.getByText(/^ZIP · 38 files · /)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Choose a ZIP" })).toBeNull();
  });

  it("shows only the size of a ZIP whose file count is unknown", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-zip" });
    const { container } = render(<FolderUploadField onUploaded={vi.fn()} />);

    pickZip(container);

    expect(await screen.findByText(/^ZIP · /)).toBeInTheDocument();
    expect(screen.queryByText(/files? ·/)).toBeNull();
  });

  it("reopens the ZIP picker from Change on a ZIP", async () => {
    mockUpload.mockResolvedValue({ source_id: "src-zip" });
    const { container } = render(<FolderUploadField onUploaded={vi.fn()} />);
    pickZip(container);
    const folderClick = vi.spyOn(folderInput(container), "click");
    const zipClick = vi.spyOn(zipInput(container), "click");
    await screen.findByText("Change");

    fireEvent.click(screen.getByTestId("upload-folder"));

    expect(zipClick).toHaveBeenCalledTimes(1);
    expect(folderClick).not.toHaveBeenCalled();
  });

  it("shows a stored ZIP the caller passes back as a ZIP", () => {
    render(
      <FolderUploadField
        folder={{
          kind: "zip",
          name: "support-desk.zip",
          files: 38,
          bytes: 2048,
        }}
        onUploaded={vi.fn()}
      />,
    );

    expect(screen.getByText("support-desk.zip")).toBeInTheDocument();
    expect(screen.getByText(/^ZIP · 38 files · /)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Choose a ZIP" })).toBeNull();
  });

  it("tells the caller which kind is uploading", async () => {
    mockUpload.mockReturnValue(new Promise(() => {}));
    const onUploading = vi.fn();
    const { container } = render(
      <FolderUploadField onUploaded={vi.fn()} onUploading={onUploading} />,
    );

    pickZip(container);

    await waitFor(() => expect(onUploading).toHaveBeenCalledWith(true, "zip"));
  });

  it("keeps the backend uploaded.name alongside the original ZIP filename", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-zip",
      name: "support-desk",
      file_count: 3,
      total_bytes: 512,
    });
    const onUploaded = vi.fn();
    const { container } = render(<FolderUploadField onUploaded={onUploaded} />);

    pickZip(container);

    await waitFor(() =>
      expect(onUploaded).toHaveBeenCalledWith(
        expect.objectContaining({
          kind: "zip",
          name: "support-desk.zip",
          uploadedName: "support-desk",
          sourceId: "src-zip",
        }),
      ),
    );
    expect(screen.getByText("support-desk.zip")).toBeInTheDocument();
  });

  it("preserves a plain folder literally named release.zip via uploaded.name", async () => {
    mockUpload.mockResolvedValue({
      source_id: "src-folder",
      name: "release.zip",
      file_count: 1,
      total_bytes: 64,
    });
    const onUploaded = vi.fn();
    const { container } = render(<FolderUploadField onUploaded={onUploaded} />);

    fireEvent.change(folderInput(container), {
      target: { files: [withPath("release.zip/main.py")] },
    });

    await waitFor(() =>
      expect(onUploaded).toHaveBeenCalledWith(
        expect.objectContaining({
          kind: "folder",
          name: "release.zip",
          uploadedName: "release.zip",
          sourceId: "src-folder",
        }),
      ),
    );
  });
});
