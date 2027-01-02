import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useDropzone } from "react-dropzone";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import AudioCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/AudioCellRenderer";
import FileCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/FileCellRenderer";
import ImageCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/ImageCellRenderer";
import ImagesCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/ImagesCellRenderer";
import { useEditCellStore } from "../../states";
import { resetCellWriteQueueForTests } from "../cellWriteQueue";
import { onCellValueChangedWrapper } from "../common";
import DoubleClickEditCell from "../DoubleClickEditCell/DoubleClickEditCell";

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "ds" }),
}));
vi.mock("react-dropzone", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useDropzone: vi.fn(actual.useDropzone) };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-audio/TestAudioPlayer", () => ({
  default: () => null,
}));

const photos = ["https://example.com/a.png", "https://example.com/b.png"];
const saved = JSON.stringify(photos);

function cell(dataType, value) {
  const colDef = { dataType };
  const data = { row_id: "row", media: { cell_value: value } };
  const node = { data };
  return {
    api: { getRowNode: () => node, refreshCells: vi.fn() },
    column: { colId: "media", colDef },
    colDef,
    data,
    value,
  };
}

afterEach(() => {
  cleanup();
  useEditCellStore.setState({ editCell: null });
  resetCellWriteQueueForTests();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe("dataset media cell writes", () => {
  it("keeps both images on reopen and retry after a 400", async () => {
    const post = vi
      .spyOn(axios, "post")
      .mockRejectedValueOnce({ statusCode: 400 })
      .mockResolvedValue({ status: 200 });
    const params = cell("images", saved);
    useEditCellStore.setState({ editCell: params });
    render(<DoubleClickEditCell dataset="ds" />);

    const addAndSave = async (file) => {
      const add = await screen.findByRole("button", { name: "Add More" });
      fireEvent.change(add.querySelector('input[type="file"]'), {
        target: { files: [file] },
      });
      await screen.findByAltText("Image 3");
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
    };

    await addAndSave(new File(["bad"], "broken.png", { type: "image/png" }));
    await waitFor(() =>
      expect(params.api.refreshCells).toHaveBeenCalledOnce(),
    );
    expect(JSON.parse(post.mock.calls[0][1].new_value)).toEqual([
      ...photos,
      "data:image/png;base64,YmFk",
    ]);
    const current = params.data.media.cell_value;
    expect(current).toBe(saved);
    expect(useEditCellStore.getState().editCell).toBeNull();

    act(() => {
      useEditCellStore.getState().setEditCell({ ...params, value: current });
    });
    const first = await screen.findByAltText("Image 1");
    expect(first).toHaveAttribute("src", photos[0]);
    expect(screen.getByAltText("Image 2")).toHaveAttribute("src", photos[1]);
    await addAndSave(new File(["new"], "next.png", { type: "image/png" }));
    await waitFor(() =>
      expect(params.api.refreshCells).toHaveBeenCalledTimes(2),
    );
    const next = JSON.stringify([...photos, "data:image/png;base64,bmV3"]);
    expect(post.mock.calls[1][1].new_value).toBe(next);
    expect(params.data.media.cell_value).toBe(next);
  });

  it.each([
    ["image", ImageCellRenderer, photos[0], "image/png"],
    ["images", ImagesCellRenderer, saved, "image/png"],
    ["audio", AudioCellRenderer, "saved.wav", "audio/wav"],
    [
      "document",
      FileCellRenderer,
      "data:application/pdf;base64,YQ==",
      "application/pdf",
    ],
  ])(
    "restores the %s renderer value on a refused upload",
    async (type, Renderer, value, mime) => {
      vi.spyOn(axios, "post").mockRejectedValue({ statusCode: 400 });
      const params = cell(type, value);
      const write = vi.fn(onCellValueChangedWrapper(null, "ds"));
      render(
        <Renderer
          editable
          params={params}
          value={value}
          formattedValueReason={() => ""}
          onCellValueChanged={write}
        />,
      );

      // Filled cells normally open the dialog. Exercise the renderer's own
      // upload callback with a saved value so losing it is observable.
      const { onDrop } = useDropzone.mock.calls[0][0];
      act(() => onDrop([new File(["broken"], "upload", { type: mime })], []));
      await waitFor(() =>
        expect(params.api.refreshCells).toHaveBeenCalledOnce(),
      );
      expect(write.mock.calls[0][0].oldValue).toBe(value);
      expect(write.mock.calls[0][0].newValue).toContain("base64,");
      expect(params.data.media.cell_value).toBe(value);
    },
  );

  it("still clears the image after a confirmed delete succeeds", async () => {
    vi.spyOn(axios, "post").mockResolvedValue({ status: 200 });
    const params = cell("image", photos[0]);
    const write = vi.fn(onCellValueChangedWrapper(null, "ds"));
    render(
      <ImageCellRenderer
        editable
        params={params}
        value={params.value}
        onCellValueChanged={write}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(params.api.refreshCells).toHaveBeenCalledOnce(),
    );
    expect(write.mock.calls[0][0]).toMatchObject({
      oldValue: photos[0],
      newValue: null,
    });
    expect(params.data.media.cell_value).toBe("");
  });

  it("restores an empty inline cell after a rejected edit", async () => {
    vi.spyOn(axios, "post").mockRejectedValue({ statusCode: 400 });
    const params = cell("text", "rejected");
    onCellValueChangedWrapper(null, "ds")({
      ...params,
      type: "cellValueChanged",
      source: "edit",
      oldValue: undefined,
      newValue: "rejected",
    });
    await waitFor(() =>
      expect(params.api.refreshCells).toHaveBeenCalledOnce(),
    );
    expect(params.data.media.cell_value).toBeUndefined();
  });
});
