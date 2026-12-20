import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import DuplicateDataset from "../DuplicateDataset/DuplicateDataset";
import ManuallyCreateDataset from "../AddDatasetDrawer/ManuallyCreateDataset";
import HelpCreateSyntheticData from "../AddRowDrawer/CreateSyntheticData/HelpCreateSyntheticData";
import UploadDatasetFileModal from "../AddDatasetDrawer/UploadFileModal";
import UploadRowFileModal from "../AddRowDrawer/UploadFileModal";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    develop: {
      cloneDataset: (id) => `/clone/${id}`,
      createDatasetManually: "/create-manual",
      uploadDatasetLocalFile: "/upload-local",
      uploadDatasetRow: "/upload-row",
    },
  },
}));
vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

const withClient = (ui) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    {ui}
  </QueryClientProvider>
);

const toRgb = (c) => {
  if (c.startsWith("#")) {
    return [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16));
  }
  return c
    .match(/[\d.]+/g)
    .slice(0, 3)
    .map(Number);
};

const lum = (c) => {
  const [r, g, b] = toRgb(c).map((v) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

const contrast = (a, b) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

describe("Datasets popups migrated to ClosableDialog", () => {
  it.each([
    [
      "DuplicateDataset",
      (onClose) =>
        withClient(
          <DuplicateDataset
            open
            onClose={onClose}
            refreshGrid={vi.fn()}
            selected={{ id: "ds-1", datasetType: "GenerativeLLM" }}
          />,
        ),
    ],
    [
      "ManuallyCreateDataset",
      (onClose) =>
        withClient(
          <ManuallyCreateDataset
            open
            onClose={onClose}
            refreshGrid={vi.fn()}
          />,
        ),
    ],
    [
      "HelpCreateSyntheticData",
      (onClose) => <HelpCreateSyntheticData open onClose={onClose} />,
    ],
    [
      "AddDatasetDrawer/UploadFileModal",
      (onClose) =>
        withClient(
          <UploadDatasetFileModal
            open
            onClose={onClose}
            refreshGrid={vi.fn()}
          />,
        ),
    ],
    [
      "AddRowDrawer/UploadFileModal",
      (onClose) =>
        withClient(
          <UploadRowFileModal
            open
            onClose={onClose}
            refreshGrid={vi.fn()}
            datasetId="ds-1"
            closeDrawer={vi.fn()}
          />,
        ),
    ],
  ])(
    "%s renders exactly one close cross button wired to onClose",
    (_, factory) => {
      const onClose = vi.fn();
      render(factory(onClose));
      const closeButtons = screen.getAllByRole("button", { name: /close/i });
      expect(closeButtons).toHaveLength(1);
      fireEvent.click(closeButtons[0]);
      expect(onClose).toHaveBeenCalledTimes(1);
    },
  );
});

describe.each(["light", "dark"])(
  "Drawer status token contrast (%s)",
  (mode) => {
    const theme = createTheme({ palette: palette(mode) });

    it.each(["danger", "warning", "success", "info"])(
      "status.%s.fg achieves >= 4.5:1 against paper and neutral drawer surfaces",
      (role) => {
        const fg = theme.palette.status[role].fg;
        expect(
          contrast(fg, theme.palette.background.paper),
        ).toBeGreaterThanOrEqual(4.5);
        expect(
          contrast(fg, theme.palette.background.neutral),
        ).toBeGreaterThanOrEqual(4.5);
      },
    );
  },
);
