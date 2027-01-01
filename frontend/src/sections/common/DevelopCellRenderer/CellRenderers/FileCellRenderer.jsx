import React, { useEffect, useState } from "react";
import { Box, IconButton, Typography, useTheme } from "@mui/material";
import { useDropzone } from "react-dropzone";
import CustomTooltip from "src/components/tooltip";
import {
  formatBytes,
  useFileSize,
} from "src/sections/common/Values/MediaViewers";
import RenderMeta from "../RenderMeta";
import { commonPropTypes, tooltipSlotProp } from "./cellRendererHelper";
import DeleteMediaDialog from "src/sections/develop-detail/DataTab/DoubleClickEditCell/ConfirmDelete";
import { useParams } from "react-router";
import logger from "src/utils/logger";
import { safeDocumentUrl } from "src/utils/safeDocumentUrl";
import { enqueueSnackbar } from "notistack";
import SvgColor from "src/components/svg-color";
import {
  acceptedFilesForDataset,
  extractFilenameFromDataURL,
  getFileType,
  getFileTypeFromMime,
  isAllowedDocumentFile,
  legacyDocumentMimeOf,
  MAX_DOCUMENT_FILE_SIZE,
  normalizeDocumentDataUrl,
  storedDocumentNameOf,
  toPreviewableDocumentUrl,
} from "./common";

const extensionOfPath = (val) => {
  if (typeof val !== "string" || !val) return "";
  const clean = val.split(/[?#]/)[0];
  const leaf = clean.split("/").pop() || "";
  if (!leaf.includes(".")) return "";
  return leaf.split(".").pop().toLowerCase();
};

const documentMetaOf = (val) => {
  if (typeof val !== "string" || !val) return { fileName: "", fileType: "" };
  if (val.startsWith("data:")) {
    return {
      fileName: extractFilenameFromDataURL(val) ?? "",
      fileType: getFileType(
        getFileTypeFromMime(val.match(/^data:([^;,]+)/)?.[1] ?? ""),
      ),
    };
  }
  const clean = val.split(/[?#]/)[0];
  const rawLeaf = clean.split("/").pop() || val;
  let fileName = rawLeaf;
  try {
    fileName = decodeURIComponent(rawLeaf);
  } catch {
    fileName = rawLeaf;
  }
  return {
    fileName,
    fileType: getFileType(extensionOfPath(clean)),
  };
};
import ReplaceMediaDialog from "../../../develop-detail/DataTab/DoubleClickEditCell/ReplaceMediaDialog";
import { getFileIcon } from "../../../knowledge-base/sheet-view/icons";

import { usePdfPreviewStoreShallow } from "src/utils/CommonStores/pdfPreviewStore";
const validateFileSize = (file) => {
  if (file.size > MAX_DOCUMENT_FILE_SIZE) {
    enqueueSnackbar("File size must be below 10 MB", { variant: "error" });
    return false;
  }
  return true;
};

const validateFileType = (file) => {
  if (!isAllowedDocumentFile(file)) {
    enqueueSnackbar("File must be PDF, DOCX, DOC, or TXT format", {
      variant: "error",
    });
    return false;
  }
  return true;
};

const FileCellRenderer = ({
  value,
  valueReason,
  formattedValueReason,
  originType,
  metadata,
  setFileUrl,
  onEditCell,
  params,
  onCellValueChanged,
  editable = false,
  valueInfos,
}) => {
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [isPending] = useState(false);
  const [fileName, setFileName] = useState("");
  const [fileType, setFileType] = useState("");
  const { dataset } = useParams();
  const { experimentId } = useParams();
  const [openMediaUpload, setOpenMediaUpload] = useState(false);
  // The size of a data: file is read from its text; any other is requested.
  const fileSize = useFileSize(
    typeof value === "string" && value.startsWith("data:")
      ? value
      : safeDocumentUrl(value),
  );
  const storedDocName = storedDocumentNameOf(valueInfos);
  const legacyDocMime = legacyDocumentMimeOf(valueInfos);

  useEffect(() => {
    if (value) {
      if (typeof value === "string" && value.startsWith("data:")) {
        // An uploaded file (a pending edit carries it as a data: URL): its
        // `name=` and MIME type, not the base64 payload (documentMetaOf,
        // the rule EditFile shows too).
        const meta = documentMetaOf(value);
        setFileName(meta.fileName);
        setFileType(meta.fileType);
      } else if (typeof value === "string") {
        const meta = documentMetaOf(value);
        const urlExt = extensionOfPath(value);
        const storedExt = extensionOfPath(storedDocName);
        let resolvedType = meta.fileType;
        if (acceptedFilesForDataset.includes(urlExt)) {
          resolvedType = urlExt;
        } else if (acceptedFilesForDataset.includes(storedExt)) {
          resolvedType = storedExt;
        } else if (legacyDocMime) {
          resolvedType = getFileType(getFileTypeFromMime(legacyDocMime));
        }
        setFileName(storedDocName || meta.fileName);
        setFileType(resolvedType);
      }
    } else {
      setFileName("");
      setFileType("");
    }
  }, [value, storedDocName, legacyDocMime]);

  const processFile = (file) => {
    if (typeof file === "string") {
      onCellValueChanged({
        ...params,
        newValue: file,
        fileName: file,
      });
      return;
    }
    if (!validateFileSize(file) || !validateFileType(file)) {
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const rawResult = reader.result;
      if (typeof rawResult !== "string" || !rawResult) {
        enqueueSnackbar("Error reading file", { variant: "error" });
        return;
      }
      if (file?.name) {
        setFileName(file.name);
      }
      const base64String = normalizeDocumentDataUrl(rawResult, file?.name);
      onCellValueChanged({
        ...params,
        newValue: base64String,
        fileName: file?.name,
      });
    };
    reader.onerror = () => {
      enqueueSnackbar("Error reading file", { variant: "error" });
    };
    reader.readAsDataURL(file);
  };

  const onDrop = (acceptedFiles, rejectedFiles) => {
    if (rejectedFiles.length > 0) {
      enqueueSnackbar("File must be PDF, DOCX, DOC, or TXT format", {
        variant: "error",
      });
      return;
    }

    if (acceptedFiles.length > 0) {
      const file = acceptedFiles[0];
      processFile(file);
    }
  };

  // Only enable dropzone when there's no existing file
  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    onDrop,
    accept: {
      "application/pdf": [".pdf"],
      "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        [".docx"],
      "application/msword": [".doc"],
      "text/plain": [".txt"],
    },
    multiple: false,
    noClick: true,
    noKeyboard: true,
    disabled: Boolean(value), // Disable when there's already a file
  });

  const handleDelete = () => {
    try {
      onCellValueChanged({ ...params, newValue: null });
      setShowDeleteDialog(false);
    } catch (err) {
      logger.error("An error occurred while deleting the file:", err);
    }
  };

  const theme = useTheme();
  const setOpenPreviewPdfDrawer = usePdfPreviewStoreShallow(
    (state) => state.setOpenPreviewPdfDrawer,
  );
  const onPreviewClick = () => {
    const resolvedUrl =
      safeDocumentUrl(valueInfos?.document_url) ||
      safeDocumentUrl(valueInfos?.documentUrl) ||
      safeDocumentUrl(value) ||
      toPreviewableDocumentUrl(value);
    setOpenPreviewPdfDrawer({
      isPublic: false,
      name: fileName,
      type: fileType,
      // The dataset and experiment APIs return snake_case document metadata.
      // Keep the older camelCase shape readable, with the cell URL or staged
      // blob URL as fallback.
      url: resolvedUrl,
    });
  };

  const handleFileClick = (e) => {
    e.stopPropagation();
    window.__fileClick = true;
    if (setFileUrl) {
      setFileUrl(value);
      return;
    }
    onPreviewClick();
  };

  return (
    <>
      <CustomTooltip
        show={Boolean(valueReason?.length)}
        title={formattedValueReason()}
        enterDelay={500}
        enterNextDelay={500}
        leaveDelay={100}
        arrow
        slotProps={tooltipSlotProp}
      >
        <Box
          sx={{
            display: "flex",
            height: "100%",
            justifyContent: "flex-start",
            padding: theme.spacing(0.5, 1),
            position: "relative",
            "&:hover .icon-actions": {
              opacity: 1,
            },
          }}
        >
          {value ? (
            <Box
              sx={{
                height: "100%",
                width: "100%",
                display: "flex",
                alignItems: "center",
                cursor: "pointer",
                borderRadius: "6px",
                padding: theme.spacing(0.25, 1),
                border: "1px solid",
                borderColor: theme.palette.divider,
                backgroundColor: theme.palette.background.paper,
                position: "relative",
                "&:hover": {
                  backgroundColor: theme.palette.background.default,
                },
              }}
            >
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  width: "100%",
                  minWidth: 0,
                }}
                onClick={handleFileClick}
              >
                <Box
                  component={"img"}
                  sx={{
                    height: "16px",
                    width: "16px",
                  }}
                  alt="document icon"
                  src={getFileIcon(fileType, "pdf")}
                />
                <Typography
                  variant="s2"
                  fontWeight={"fontWeightMedium"}
                  noWrap
                  color={"text.primary"}
                  sx={{ flex: 1, minWidth: 0 }}
                >
                  {fileName}
                  {fileSize ? (
                    <Typography
                      component="span"
                      variant="s2"
                      color="text.secondary"
                      fontWeight={"fontWeightRegular"}
                    >
                      {` · ${formatBytes(fileSize)}`}
                    </Typography>
                  ) : null}
                </Typography>
              </Box>
              {(dataset || experimentId) && value && (
                <Box
                  className="icon-actions"
                  sx={{
                    position: "absolute",
                    top: 4,
                    right: 4,
                    display: "flex",
                    height: "30px",
                    opacity: 0,
                    backgroundColor: theme.palette.background.paper,
                    borderRadius: "4px",
                    padding: "2px",
                  }}
                  onClick={(e) => e.stopPropagation()}
                >
                  <IconButton
                    size="small"
                    aria-label="preview"
                    onClick={(e) => {
                      e.stopPropagation();
                      window.__fileClick = true;
                      onPreviewClick();
                    }}
                  >
                    <SvgColor
                      sx={{ width: 14, color: "text.primary" }}
                      src="/assets/icons/ic_preveiew.svg"
                    />
                  </IconButton>
                  {dataset && editable && (
                    <>
                      <IconButton
                        size="small"
                        onClick={(e) => {
                          e.stopPropagation();
                          window.__fileClick = true;
                          onEditCell?.({
                            fileName,
                            fileType,
                            setFileName,
                            setFileType,
                          });
                        }}
                        aria-label="edit"
                      >
                        <SvgColor
                          src={`/assets/icons/ic_edit.svg`}
                          sx={{
                            width: 14,
                            height: 14,
                            color: theme.palette.text.primary,
                            pointerEvents: "none",
                          }}
                        />
                      </IconButton>

                      <IconButton
                        size="small"
                        onClick={(e) => {
                          e.stopPropagation();
                          window.__fileClick = true;
                          setShowDeleteDialog(true);
                        }}
                        aria-label="delete"
                      >
                        <SvgColor
                          src={"/assets/icons/components/ic_delete.svg"}
                          sx={{
                            width: 14,
                            height: 14,
                            color: theme.palette.text.primary,
                            pointerEvents: "none",
                          }}
                        />
                      </IconButton>
                    </>
                  )}
                </Box>
              )}
            </Box>
          ) : (
            dataset &&
            editable && (
              <Box
                {...getRootProps()}
                sx={{ height: "100%", width: "100%", display: "flex" }}
              >
                <input {...getInputProps()} />
                <Box
                  sx={{
                    height: "100%",
                    width: "100%",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    borderRadius: "6px",
                    border: "1px dashed",
                    borderColor: theme.palette.divider,
                    backgroundColor: isDragActive
                      ? theme.palette.background.neutral
                      : "transparent",
                  }}
                >
                  <CustomTooltip
                    show
                    size="small"
                    placement="top"
                    title="Or drop a PDF, DOCX, DOC or TXT file here"
                  >
                    <Typography
                      variant="s3"
                      component="button"
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        window.__fileClick = true;
                        setOpenMediaUpload(true);
                      }}
                      sx={{
                        border: 0,
                        p: 0,
                        bgcolor: "transparent",
                        color: "primary.main",
                        cursor: "pointer",
                      }}
                    >
                      Upload file
                    </Typography>
                  </CustomTooltip>
                </Box>
              </Box>
            )
          )}

          <RenderMeta originType={originType} meta={metadata} />
        </Box>
      </CustomTooltip>
      <DeleteMediaDialog
        open={showDeleteDialog}
        onClose={() => setShowDeleteDialog(false)}
        onDelete={handleDelete}
        isPending={isPending}
        fileName={fileName}
        fileType="file"
      />
      <ReplaceMediaDialog
        type="upload"
        open={openMediaUpload}
        onClose={() => setOpenMediaUpload(false)}
        onUpload={(value) => {
          processFile(value);
        }}
      />
    </>
  );
};

FileCellRenderer.propTypes = {
  ...commonPropTypes,
};

export default React.memo(FileCellRenderer);
