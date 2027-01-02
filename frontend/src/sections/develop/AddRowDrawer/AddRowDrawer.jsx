import PropTypes from "prop-types";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { Box, Button, IconButton, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import React, { useState } from "react";
import { notify } from "src/sections/common/ux/toast";
import { openAddData } from "src/sections/common/AddData/addDataStore";
import { useChangeSet } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import useRowViewUrl from "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl";
import UploadFileModal from "./UploadFileModal";
import SetEmptyRow from "./SetEmptyRow";
import { useNavigate } from "react-router";
import AddSDKModal from "./AddSDKModal";
import DatasetOptions from "../AddDatasetDrawer/DatasetOptions";
import { useParams } from "react-router";
import ExistingDatasetModal from "./ExistingDatasetModal";
import SyntheticDataDrawer from "./CreateSyntheticData";
import { useDevelopDetailContext } from "src/sections/develop-detail/Context/DevelopDetailContext";
import {
  ADD_ROWS_OPTIONS,
  ROW_IMPORT_OPTIONS,
  huggingFaceImportNeedsRetry,
  rowImportOption,
} from "../importOptions";
import { PROPOSED_ADD_ROWS_COPY } from "../importAvailabilityCopy";
import { useGenerateRows } from "src/sections/common/AddData/GenerateRowsDialog";
import PasteRowsDialog from "./PasteRowsDialog";
import {
  addRowsTiles,
  isLaunchBuild,
  isSurfaceShown,
} from "src/launch/launchSwitch";
import { gridWritesClassic } from "../realBackendCaps";
import { usesClassicDatasetWrites } from "src/sections/develop-detail/DataTab/dataAccessGate";
import { endpoints } from "src/utils/axios";
import SideDrawer from "src/components/side-drawer";

// SDK instructions stay visible; Hugging Face follows its server capability.
// The remaining tiles keep their existing visibility and order.
const sheetTiles = (options) => {
  const shown = new Set(addRowsTiles(options).map((o) => o.id));
  return options.filter(
    (o) =>
      o.id === "addSdk" || o.id === "importFromHuggingface" || shown.has(o.id),
  );
};

const AddRowDrawer = ({ open, onClose, readOnly = false }) => {
  const huggingFaceCapability = useFeatureAllowed(
    CAPABILITY.HUGGING_FACE_IMPORT,
  );
  const [uploadFileModalOpen, setUploadFileModalOpen] = useState(false);
  const [emptyRow, setEmptyRow] = useState(false);
  const [sdkModal, setSdkModal] = useState(false);
  const [existingDataset, setExistingDataset] = useState(false);
  const [syntheticDataDrawerOpen, setSyntheticDataDrawerOpen] = useState(false);
  const [pasteOpen, setPasteOpen] = useState(false);
  const { dataset } = useParams();
  const navigate = useNavigate();
  const { refreshGrid } = useDevelopDetailContext();
  // In a versioned build a blank row is a pending change: it shows as `New`
  // in the grid and opens in the Row view; classic builds use SetEmptyRow.
  const { addOp, revert } = useChangeSet(dataset);
  const { openRow } = useRowViewUrl();
  const addBlankRow = () => {
    if (readOnly) return;
    const tempId = `new-${Date.now().toString(36)}`;
    addOp({ op: "add_row", temp_id: tempId, cells: {}, split_ids: [] });
    onClose();
    openRow(tempId);
    // v2.1 g8 (rows:blank-row): the toast offers Undo, which drops the
    // pending row (the same Undo as the toolbar's Add row).
    notify("Added a blank row · unsaved until you save a version", {
      key: "row-add-blank",
      undo: { onUndo: () => revert(tempId) },
    });
  };

  const closeDrawerAfterUpload = () => {
    onClose();
  };

  const handleClose = () => {
    onClose();
    setSyntheticDataDrawerOpen(false);
    setExistingDataset(false);
  };

  return (
    <>
      <UploadFileModal
        open={uploadFileModalOpen}
        onClose={() => setUploadFileModalOpen(false)}
        refreshGrid={refreshGrid}
        datasetId={dataset}
        closeDrawer={closeDrawerAfterUpload}
      />
      <SetEmptyRow
        open={emptyRow}
        onClose={() => setEmptyRow(false)}
        refreshGrid={refreshGrid}
        datasetId={dataset}
        closeDrawer={closeDrawerAfterUpload}
        onSuccess={() => {
          navigate(`/dashboard/develop/${dataset}?tab=data`);
        }}
      />
      <AddSDKModal
        open={sdkModal}
        onClose={() => setSdkModal(false)}
        datasetId={dataset}
        closeDrawer={closeDrawerAfterUpload}
      />
      <PasteRowsDialog
        open={pasteOpen}
        datasetId={dataset}
        onClose={(added) => {
          setPasteOpen(false);
          if (added) {
            onClose();
            refreshGrid?.();
          }
        }}
      />
      <SyntheticDataDrawer
        open={syntheticDataDrawerOpen}
        onClose={() => {
          setSyntheticDataDrawerOpen(false);
          onClose();
        }}
        datasetId={dataset}
        refreshGrid={refreshGrid}
      />
      <SideDrawer
        open={open}
        size="sm"
        onClose={handleClose}
        PaperProps={{
          sx: {
            width: "auto",
            height: "100vh",
            position: "fixed",
            zIndex: 9999,
          },
        }}
        ModalProps={{
          BackdropProps: {
            style: { backgroundColor: "transparent" },
          },
        }}
      >
        <Box sx={{ display: "flex", flexDirection: "row-reverse" }}>
          <Box
            sx={{
              width: { xs: "100vw", sm: 500 },
              maxWidth: "100vw",
            }}
          >
            <IconButton
              onClick={handleClose}
              aria-label="Close"
              sx={{ position: "absolute", top: "10px", right: "12px" }}
            >
              <Iconify icon="solar:close-linear" color="text.primary" />
            </IconButton>
            <Box
              sx={{
                padding: 2,
                gap: "28px",
                display: "flex",
                flexDirection: "column",
              }}
            >
              <Box>
                <Typography
                  variant="m3"
                  fontWeight={"fontWeightMedium"}
                  color="text.primary"
                >
                  Add rows
                </Typography>
                <Typography typography="s2" color="text.secondary">
                  {isLaunchBuild()
                    ? PROPOSED_ADD_ROWS_COPY.sheetSubtitle
                    : "New rows land as unsaved changes; Save version keeps them."}
                </Typography>
              </Box>
              <Box
                sx={{ display: "flex", flexDirection: "column", gap: "16px" }}
              >
                {/* IT-R1 G5 P3: on a dataset page, production first and
                    the blank row last; Paste added. */}
                {/* L6 launch switch: only tiles a lane made real. */}
                {sheetTiles(
                  dataset ? ADD_ROWS_OPTIONS : ROW_IMPORT_OPTIONS,
                ).map((option) => (
                  <DatasetOptions
                    key={option.id}
                    {...rowImportOption(option, huggingFaceCapability)}
                    onClick={() => {
                      if (readOnly) return;
                      if (option.id === "uploadFile")
                        setUploadFileModalOpen(true);
                      if (option.id === "paste") setPasteOpen(true);
                      if (option.id === "empty-row") {
                        // Follow the Row view's write mode: a staged `new-`
                        // row can't take update_cell_value/ writes.
                        if (
                          dataset &&
                          !usesClassicDatasetWrites(
                            gridWritesClassic(),
                            endpoints,
                          ) &&
                          isSurfaceShown("dataset.versions")
                        ) {
                          addBlankRow();
                        } else {
                          // v1.56.1: persist num_rows through add_empty_rows,
                          // then refresh the grid rather than staging add_row.
                          setEmptyRow(true);
                        }
                      }
                      if (option.id === "fromProduction") {
                        // Close first: this drawer sits above the sheet.
                        onClose();
                        openAddData({
                          source: { kind: "sessions" },
                          target: dataset ? { dataset_id: dataset } : null,
                        });
                      }
                      if (option.id === "importFromHuggingface") {
                        navigate("/dashboard/huggingface", {
                          state: {
                            datasetId: dataset,
                            additionalData: "hugging-face-drawer",
                          },
                        });
                      }
                      if (option.id === "generateRows" && dataset) {
                        onClose();
                        useGenerateRows
                          .getState()
                          .open({ datasetId: dataset, rowIds: [] });
                      }
                      if (option.id === "addSdk") setSdkModal(true);
                      if (option.id === "addFromExistingDataset")
                        setExistingDataset(true);
                    }}
                  />
                ))}
                {huggingFaceImportNeedsRetry(huggingFaceCapability) && (
                  <Button
                    onClick={() => huggingFaceCapability.refetch()}
                    disabled={huggingFaceCapability.isFetching}
                  >
                    Retry Hugging Face availability
                  </Button>
                )}
              </Box>
            </Box>
          </Box>
          <Box>
            <ExistingDatasetModal
              open={existingDataset}
              onClose={() => {
                setExistingDataset(false);
                onClose();
              }}
              refreshGrid={refreshGrid}
              datasetId={dataset}
              closeDrawer={closeDrawerAfterUpload}
            />
          </Box>
        </Box>
      </SideDrawer>
    </>
  );
};

AddRowDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  readOnly: PropTypes.bool,
};

export default AddRowDrawer;
