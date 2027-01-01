import { Box, DialogActions, Stack, Typography, useTheme } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React, { useState } from "react";
import { getFileIcon } from "src/sections/knowledge-base/sheet-view/icons";
import SvgColor from "src/components/svg-color";
import { LoadingButton } from "@mui/lab";
import DeleteMediaDialog from "./ConfirmDelete";
import ReplaceMediaDialog from "./ReplaceMediaDialog";
import _ from "lodash";
import {
  getFileType,
  MAX_DOCUMENT_FILE_SIZE,
  normalizeDocumentDataUrl,
  storedDocumentNameOf,
  toPreviewableDocumentUrl,
} from "../../../common/DevelopCellRenderer/CellRenderers/common";
import { documentMetaOf } from "./mediaEditorRoute";
import { usePdfPreviewStoreShallow } from "src/utils/CommonStores/pdfPreviewStore";
import { safeDocumentUrl } from "src/utils/safeDocumentUrl";

const getTempFileData = (tempFile) => {
  if (!tempFile) {
    return { type: "", name: "" };
  }
  if (tempFile instanceof File) {
    const ext = tempFile.name.includes(".")
      ? tempFile.name.split(".").pop()
      : "";
    return {
      type: _.upperCase(getFileType(ext)),
      name: tempFile.name,
    };
  }
  if (typeof tempFile === "string") {
    const meta = documentMetaOf(tempFile);
    return {
      type: _.upperCase(meta.fileType),
      name: meta.fileName,
    };
  }
  return { type: "", name: "" };
};

export default function EditFile({ params, onClose, onCellValueChanged }) {
  const theme = useTheme();
  const [isDeleteDialogOpen, setIsDeleteDialogOpen] = useState(false);
  const [openReplaceDialog, setOpenReplaceDialog] = useState(false);
  const [tempFile, setTempFile] = useState(null);
  const setOpenPreviewPdfDrawer = usePdfPreviewStoreShallow(
    (state) => state.setOpenPreviewPdfDrawer,
  );

  const cellValueInfos =
    params?.data?.[params?.column?.colId]?.value_infos ||
    params?.valueInfos ||
    null;
  const storedName = storedDocumentNameOf(cellValueInfos);
  const {
    fileName: paramFileName = "",
    fileType = "",
    setFileName = () => {},
    setFileType = () => {},
  } = params;
  const fileName = storedName || paramFileName;

  const handleClose = () => {
    onClose();
    setTempFile(null);
  };

  const handlePreview = () => {
    if (tempFile instanceof File) {
      const meta = getTempFileData(tempFile);
      setOpenPreviewPdfDrawer({
        isPublic: false,
        name: meta.name,
        type: getFileType(meta.type),
        url: URL.createObjectURL(tempFile),
      });
      return;
    }
    const rawTarget = typeof tempFile === "string" ? tempFile : params?.value;
    const previewUrl =
      safeDocumentUrl(rawTarget) ||
      safeDocumentUrl(cellValueInfos?.document_url) ||
      safeDocumentUrl(cellValueInfos?.documentUrl) ||
      toPreviewableDocumentUrl(rawTarget);
    const meta = tempFile
      ? getTempFileData(tempFile)
      : { name: fileName, type: fileType };
    setOpenPreviewPdfDrawer({
      isPublic: false,
      name: meta.name || fileName,
      type: getFileType(meta.type || fileType),
      url: previewUrl,
    });
  };

  const onSubmit = (e) => {
    e.preventDefault();

    try {
      // Case 2: No new file selected, just closing/saving current state
      if (!tempFile) {
        handleClose();
        return;
      }

      // Case 1: User selected a new file (tempFile exists)
      const { name, type } = getTempFileData(tempFile);
      if (tempFile instanceof File) {
        if (tempFile.size > MAX_DOCUMENT_FILE_SIZE) {
          enqueueSnackbar("File size must be below 10 MB", {
            variant: "error",
          });
          return;
        }
        // Process the file to base64
        const reader = new FileReader();
        reader.onload = () => {
          const rawResult = reader.result;
          if (typeof rawResult !== "string" || !rawResult) {
            enqueueSnackbar("Error reading file", { variant: "error" });
            return;
          }
          const base64String = normalizeDocumentDataUrl(rawResult, name);

          // Update cell with new file
          onCellValueChanged({
            ...params,
            newValue: base64String,
            fileName: name,
            onSuccess: () => {
              enqueueSnackbar("File has been updated", { variant: "success" });
              setFileName(name);
              setFileType(getFileType(type));
            },
          });

          handleClose();
        };

        reader.onerror = () => {
          enqueueSnackbar("Error reading file", { variant: "error" });
        };

        reader.readAsDataURL(tempFile);
      } else if (typeof tempFile === "string") {
        // Update cell with new link
        onCellValueChanged({
          ...params,
          newValue: tempFile,
          fileName: name,
          onSuccess: () => {
            enqueueSnackbar("File has been updated", { variant: "success" });
            setFileName(name);
            setFileType(getFileType(type));
          },
        });

        handleClose();
      } else {
        handleClose();
      }
    } catch (err) {
      enqueueSnackbar("Error updating document", {
        variant: "error",
      });
    }
  };

  const handleConfirmDelete = () => {
    if (tempFile) {
      setTempFile(null);
    }
    setIsDeleteDialogOpen(false);
    onCellValueChanged({ ...params, newValue: null, fileName: null });
    handleClose();
  };

  const hasExistingOrTemp = Boolean(tempFile || fileName || params?.value);
  const canPreview = Boolean(tempFile || params?.value);
  const actionButtons = [
    ...(canPreview
      ? [
          {
            icon: "/assets/icons/ic_preveiew.svg",
            title: "Preview",
            action: handlePreview,
          },
        ]
      : []),
    {
      icon: "/assets/icons/components/ic_replace.svg",
      title: hasExistingOrTemp ? "Replace" : "Upload",
      action: () => setOpenReplaceDialog(true),
    },
    ...(hasExistingOrTemp
      ? [
          {
            icon: "/assets/icons/components/ic_delete.svg",
            title: "Delete",
            action: () => setIsDeleteDialogOpen(true),
          },
        ]
      : []),
  ];

  const buttonStyles = {
    color: "text.primary",
    fontSize: "11px",
    fontWeight: 400,
    lineHeight: "16px",
  };

  const iconStyles = {
    width: 16,
    height: 16,
    color: "text.primary",
  };

  return (
    <>
      <Box
        sx={{
          padding: "16px",
          paddingTop: "0px",
          display: "flex",
          flexDirection: "column",
          gap: theme.spacing(4),
          minWidth: "400px",
        }}
        component="form"
        onSubmit={onSubmit}
      >
        <Box
          sx={{
            padding: theme.spacing(1.5),
            border: "1px solid",
            borderColor: "divider",
            borderRadius: theme.spacing(1),
          }}
        >
          <Stack
            direction={"row"}
            alignItems={"flex-start"}
            gap={theme.spacing(1.5)}
          >
            <Box
              component={"img"}
              sx={{
                height: "20px",
                width: "20px",
              }}
              alt="document icon"
              src={getFileIcon(
                tempFile
                  ? _.toLower(getTempFileData(tempFile)?.type)
                  : fileType,
                "pdf",
              )}
            />
            <Stack direction={"column"} gap={theme.spacing(0.25)}>
              <Typography
                variant="s2"
                color={hasExistingOrTemp ? "text.primary" : "text.secondary"}
                fontWeight={"fontWeightMedium"}
              >
                {tempFile
                  ? getTempFileData(tempFile)?.name
                  : fileName || "No file uploaded"}
              </Typography>
              <Typography
                variant="s3"
                color={"text.disabled"}
                fontWeight={"fontWeightRegular"}
              >
                {tempFile
                  ? getTempFileData(tempFile)?.type
                  : fileType
                    ? _.upperCase(fileType)
                    : ""}
              </Typography>
            </Stack>
            <Box sx={{ display: "flex", gap: 1, ml: "auto", mt: -1 }}>
              {actionButtons.map((button, index) => (
                <LoadingButton
                  key={index}
                  size="small"
                  type="button"
                  startIcon={<SvgColor src={button.icon} sx={iconStyles} />}
                  onClick={button?.action}
                  sx={buttonStyles}
                >
                  {button.title}
                </LoadingButton>
              ))}
            </Box>
          </Stack>
        </Box>
        <DialogActions sx={{ justifyContent: "flex-end", padding: 0 }}>
          <LoadingButton
            variant="contained"
            type="submit"
            size="medium"
            sx={{
              backgroundColor: "primary.main",
              "&:hover": { backgroundColor: "primary.main" },
              width: "205px",
            }}
          >
            <SvgColor
              src={`/assets/icons/components/ic_save.svg`}
              sx={{
                width: 14,
                height: 14,
                mr: 1,
                color: "divider",
              }}
            />
            Save
          </LoadingButton>
        </DialogActions>
      </Box>
      <DeleteMediaDialog
        open={isDeleteDialogOpen}
        onClose={() => setIsDeleteDialogOpen(false)}
        onDelete={handleConfirmDelete}
        fileName={tempFile ? getTempFileData(tempFile)?.name : fileName}
        fileType="file"
      />
      <ReplaceMediaDialog
        type={hasExistingOrTemp ? "replace" : "upload"}
        open={openReplaceDialog}
        onClose={() => setOpenReplaceDialog(false)}
        onUpload={(value) => {
          setTempFile(value);
        }}
      />
    </>
  );
}

EditFile.propTypes = {
  params: PropTypes.object,
  onClose: PropTypes.func,
  onCellValueChanged: PropTypes.func,
};
