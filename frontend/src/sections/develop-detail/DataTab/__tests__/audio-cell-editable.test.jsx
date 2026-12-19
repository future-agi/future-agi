import { describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn(), put: vi.fn() },
  endpoints: { develop: { dataset: {} } },
}));

vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/TestAudioPlayer",
  () => ({
    default: () => <div data-testid="audio-player" />,
  }),
);

vi.mock(
  "src/sections/develop-detail/DataTab/DoubleClickEditCell/ConfirmDelete",
  () => ({
    default: () => null,
  }),
);

import { getColumnConfig } from "../common";
import AudioCellRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/AudioCellRenderer";

const baseCol = {
  id: "col_audio",
  name: "Audio",
  data_type: "audio",
  origin_type: "custom",
  is_frozen: false,
  is_visible: true,
};

describe("audio column editability", () => {
  it("enables cellRendererParams.editable for audio while keeping inline editable false", () => {
    const colDef = getColumnConfig({
      eachCol: baseCol,
      queryClient: {},
      dataset: "ds-1",
      isViewerRole: false,
    });

    expect(colDef.editable).toBe(false);
    expect(colDef.cellRendererParams.editable).toBe(true);
  });

  it("keeps cellRendererParams.editable false for viewer role or non-editable origin", () => {
    const viewerCol = getColumnConfig({
      eachCol: baseCol,
      queryClient: {},
      dataset: "ds-1",
      isViewerRole: true,
    });
    expect(viewerCol.cellRendererParams.editable).toBe(false);

    const evalCol = getColumnConfig({
      eachCol: { ...baseCol, origin_type: "evaluation" },
      queryClient: {},
      dataset: "ds-1",
      isViewerRole: false,
    });
    expect(evalCol.cellRendererParams.editable).toBe(false);
  });

  it("renders the audio upload dropzone when empty cell receives colDef editable flag", () => {
    const colDef = getColumnConfig({
      eachCol: baseCol,
      queryClient: {},
      dataset: "ds-1",
      isViewerRole: false,
    });

    const { container } = render(
      <AudioCellRenderer
        value=""
        editable={colDef.cellRendererParams.editable}
        dataset="ds-1"
      />,
    );

    expect(container.querySelector('input[type="file"]')).not.toBeNull();
  });
});
