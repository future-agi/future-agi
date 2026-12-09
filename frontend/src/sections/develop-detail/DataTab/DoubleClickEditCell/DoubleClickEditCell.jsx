import React, { useMemo } from "react";
import {
  Box,
  Dialog,
  DialogTitle,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import EditImageZoom from "./EditImageZoom";
import EditImages from "./EditImages";
import AudioWaveformModal from "src/components/custom-audio/AudioPlayerModal";
import { useEditCellStore } from "../../states";
import { cellWriter } from "../common";
import { useQueryClient } from "@tanstack/react-query";
import EditFile from "./EditFile";
import { documentMetaOf } from "./mediaEditorRoute";
import { MEDIA_TYPES } from "../Versions/versionedCellEdit";
import EditPersona from "./EditPersona";
import TextCellSheet from "./TextCellSheet";
import PropTypes from "prop-types";

const DoubleClickEditCell = ({ dataset }) => {
  const theme = useTheme();
  const { editCell: params, setEditCell } = useEditCellStore();
  const onClose = () => {
    setEditCell(null);
  };
  const open = Boolean(params);
  const [, setImageZoomModal] = React.useState(false);
  const dataType = params?.colDef?.dataType;
  // A text cell on a phone opens as a bottom sheet, not this dialog. A media
  // cell (an image, a file) always opens its own editor here, whatever grid
  // editor its column falls back to, so its stored URL or data is not shown
  // as text.
  const textSheet =
    params?.colDef?.cellEditor === "TextCellEditor" &&
    !MEDIA_TYPES.includes(dataType);
  // The cell being edited, as the grid shows it: "Row 3 · screenshot".
  const rowNumber = Number.isFinite(params?.data?.order)
    ? params.data.order + 1
    : null;
  const columnName = params?.colDef?.headerName || params?.colDef?.col?.name;
  const dialogTitle =
    rowNumber && columnName
      ? `Row ${rowNumber} · ${columnName}`
      : `Edit ${dataType ?? ""}`.trim();
  const queryClient = useQueryClient();

  // The column's own writer: on the versioned dataset grid a dialog edit is
  // one pending change (Save version commits it); scenario grids write now.
  const versioned = Boolean(params?.colDef?.cellRendererParams?.versioned);
  const onCellValueChanged = cellWriter({ versioned, queryClient, dataset });

  const formattedValue = useMemo(() => {
    if (dataType !== "persona") return {};
    if (!params?.value) return {};
    try {
      if (typeof params?.value === "string") {
        return JSON.parse(params?.value);
      }
      return params?.value;
    } catch (_) {
      return {};
    }
  }, [params?.value, dataType]);

  // The same header as the Save version dialog: sentence-case title, a plain
  // Close button.
  const TitleComponent = () => (
    <DialogTitle sx={{ p: 2, pb: 1 }}>
      <Stack direction="row" alignItems="center" gap={1}>
        <Typography
          typography="m2"
          fontWeight="fontWeightBold"
          noWrap
          data-testid="edit-cell-dialog-title"
          sx={{ minWidth: 0 }}
        >
          {dialogTitle}
        </Typography>
        <Box sx={{ flex: 1 }} />
        <IconButton onClick={onClose} aria-label="Close">
          <Iconify icon="mdi:close" />
        </IconButton>
      </Stack>
    </DialogTitle>
  );

  return (
    <>
      <Dialog
        open={open && dataType !== "persona" && !textSheet}
        onClose={onClose}
        maxWidth={false}
        PaperProps={{
          sx: {
            // Centred and inside the screen at every width: on a phone the
            // dialog spans the width less a 16px gutter each side.
            maxWidth: "min(960px, calc(100% - 32px))",
            minWidth: "250px",
            m: { xs: 2, sm: 4 },
            width: { xs: "calc(100% - 32px)", sm: "auto" },
            // Dark: a hairline border sets the dialog off from the page and
            // there is no glowing halo around it.
            ...(theme.palette.mode === "dark" && {
              border: "1px solid",
              borderColor: "border.default",
              boxShadow: "none",
            }),
          },
        }}
      >
        {open && dataType !== null && <TitleComponent />}
        {open && dataType === "audio" ? (
          <AudioWaveformModal
            params={params}
            onClose={onClose}
            onCellValueChanged={onCellValueChanged}
          />
        ) : open && dataType === "image" ? (
          <EditImageZoom
            params={params}
            onClose={onClose}
            onCellValueChanged={onCellValueChanged}
            setImageZoomModal={setImageZoomModal}
          />
        ) : open && dataType === "images" ? (
          <EditImages
            params={params}
            onClose={onClose}
            onCellValueChanged={onCellValueChanged}
          />
        ) : open && dataType === "document" ? (
          <EditFile
            // Review 2 (S5): the name and type the cell shows (documentMetaOf).
            params={{ ...documentMetaOf(params?.value), ...params }}
            onClose={onClose}
            onCellValueChanged={onCellValueChanged}
          />
        ) : null}
      </Dialog>
      <TextCellSheet
        open={open && textSheet}
        params={params}
        onClose={onClose}
        onCellValueChanged={onCellValueChanged}
      />
      <EditPersona
        editPersona={formattedValue}
        open={open && dataType === "persona"}
        onClose={onClose}
        params={params}
        onCellValueChanged={onCellValueChanged}
      />
    </>
  );
};

DoubleClickEditCell.propTypes = {
  dataset: PropTypes.string,
};
export default DoubleClickEditCell;

DoubleClickEditCell.propTypes = {};
