import React, { useState, useMemo } from "react";
import { Box, IconButton, Typography, useTheme } from "@mui/material";
import { useDropzone } from "react-dropzone";
import CustomTooltip from "src/components/tooltip";
import RenderMeta from "../RenderMeta";
import { commonPropTypes, tooltipSlotProp } from "./cellRendererHelper";
import SvgColor from "src/components/svg-color";
import DeleteMediaDialog from "src/sections/develop-detail/DataTab/DoubleClickEditCell/ConfirmDelete";
import { useParams } from "react-router";
import logger from "src/utils/logger";
import { enqueueSnackbar } from "notistack";
import GridIcon from "src/components/gridIcon/GridIcon";
import { useMultiImageViewContext } from "src/sections/develop-detail/Common/MultiImageViewer";

const validateFileSize = (file) => {
  const maxSize = 5 * 1024 * 1024;
  if (file.size > maxSize) {
    enqueueSnackbar("File size must be below 5 mb", { variant: "error" });
    return false;
  }
  return true;
};

const ImagesCellRenderer = ({
  value,
  valueReason,
  formattedValueReason,
  originType,
  metadata,
  onEditCell,
  params,
  onCellValueChanged,
  editable = false,
}) => {
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [isPending] = useState(false);
  const { dataset } = useParams();
  const { setImages } = useMultiImageViewContext();
  const theme = useTheme();

  // Parse value to get array of image URLs
  const imageUrls = useMemo(() => {
    if (!value) return [];
    try {
      const parsed = typeof value === "string" ? JSON.parse(value) : value;
      return Array.isArray(parsed) ? parsed : [parsed];
    } catch {
      // If not valid JSON, treat as single URL
      return [value];
    }
  }, [value]);

  const processFiles = (files) => {
    const validFiles = files.filter(validateFileSize);
    if (validFiles.length === 0) return;

    const newImages = [...imageUrls];
    let processed = 0;
    let addedCount = 0;

    const finishFile = () => {
      processed += 1;
      if (processed === validFiles.length && addedCount > 0) {
        onCellValueChanged?.({
          ...params,
          newValue: JSON.stringify(newImages),
        });
      }
    };

    validFiles.forEach((file) => {
      const reader = new FileReader();
      reader.onload = () => {
        if (reader.result) {
          newImages.push(reader.result);
          addedCount += 1;
        }
        finishFile();
      };
      reader.onerror = () => {
        enqueueSnackbar(`Failed to read file: ${file.name}`, {
          variant: "error",
        });
        finishFile();
      };
      reader.readAsDataURL(file);
    });
  };

  const onDrop = (acceptedFiles) => {
    if (acceptedFiles.length > 0) {
      processFiles(acceptedFiles);
    }
  };

  const { getRootProps, getInputProps, isDragActive, open } = useDropzone({
    onDrop,
    onDropRejected: () => {
      enqueueSnackbar(
        "Unsupported format. Supported formats: JPEG, PNG, WebP, BMP, TIFF",
        { variant: "error" },
      );
    },
    accept: {
      "image/jpeg": [],
      "image/png": [],
      "image/webp": [],
      "image/bmp": [],
      "image/tiff": [],
    },
    multiple: true,
    noClick: true,
    noKeyboard: true,
  });

  const handleDelete = () => {
    try {
      onCellValueChanged?.({ ...params, newValue: null });
      setShowDeleteDialog(false);
    } catch (err) {
      logger.error("An error occurred while deleting the images:", err);
    }
  };

  const handleImageClick = (index) => {
    setImages(imageUrls, index);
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
            padding: "4px 8px",
            position: "relative",
            "&:hover .icon-actions": {
              opacity: 1,
            },
          }}
        >
          {imageUrls.length > 0 ? (
            <Box
              sx={{
                height: "100%",
                width: "100%",
                display: "flex",
                gap: "8px",
                overflowX: "auto",
                "&::-webkit-scrollbar": {
                  height: "4px",
                },
                "&::-webkit-scrollbar-thumb": {
                  backgroundColor: theme.palette.text.disabled,
                  borderRadius: "4px",
                },
              }}
            >
              {imageUrls.slice(0, 1).map((url, index) => (
                <GridIcon
                  key={index}
                  height="100%"
                  src={url}
                  alt={`Image ${index + 1}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleImageClick(index);
                  }}
                  onMouseEnter={(e) => {
                    window.__imageClick = true;
                    e.stopPropagation();
                  }}
                  onMouseLeave={(e) => {
                    window.__imageClick = false;
                    e.stopPropagation();
                  }}
                  sx={{
                    cursor: "pointer",
                    borderRadius: "8px",
                    minWidth: "40px",
                    maxWidth: "64px",
                    height: "100%",
                    flexShrink: 0,
                  }}
                />
              ))}
              {imageUrls.length > 1 && (
                <Box
                  component="button"
                  type="button"
                  aria-label={`${imageUrls.length} images`}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleImageClick(1);
                  }}
                  onMouseEnter={() => {
                    window.__imageClick = true;
                  }}
                  onMouseLeave={() => {
                    window.__imageClick = false;
                  }}
                  sx={{
                    alignSelf: "center",
                    flexShrink: 0,
                    px: 0.75,
                    border: 0,
                    borderRadius: 0.5,
                    cursor: "pointer",
                    typography: "s3",
                    fontWeight: 500,
                    lineHeight: "18px",
                    bgcolor: "action.hover",
                    color: "text.secondary",
                  }}
                >
                  {`+${imageUrls.length - 1}`}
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
                    borderRadius: "8px",
                    border: "1px dashed",
                    borderColor: theme.palette.divider,
                    minHeight: "60px",
                    backgroundColor: isDragActive
                      ? theme.palette.background.neutral
                      : "transparent",
                    position: "relative",
                    textAlign: "center",
                  }}
                >
                  <Typography
                    variant="s3"
                    color="text.primary"
                    textAlign="center"
                  >
                    <Box
                      component="button"
                      type="button"
                      sx={{
                        border: 0,
                        p: 0,
                        bgcolor: "transparent",
                        font: "inherit",
                        color: "primary.main",
                        cursor: "pointer",
                      }}
                      onClick={(e) => {
                        e.stopPropagation();
                        window.__imageClick = true;
                        open();
                      }}
                    >
                      Click here
                    </Box>{" "}
                    to upload images or <br />
                    drop image files here
                  </Typography>
                </Box>
              </Box>
            )
          )}

          {dataset && imageUrls.length > 0 && editable && (
            <Box
              className="icon-actions"
              sx={{
                position: "absolute",
                top: 4,
                right: 4,
                display: "flex",
                height: "30px",
                opacity: 0,
              }}
              onClick={(e) => e.stopPropagation()}
            >
              <IconButton
                size="small"
                onClick={(e) => {
                  e.stopPropagation();
                  window.__imageClick = true;
                  onEditCell?.();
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
                  window.__imageClick = true;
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
            </Box>
          )}
          <RenderMeta originType={originType} meta={metadata} />
        </Box>
      </CustomTooltip>
      <DeleteMediaDialog
        open={showDeleteDialog}
        onClose={() => setShowDeleteDialog(false)}
        onDelete={handleDelete}
        isPending={isPending}
        fileName="these images"
        fileType="image"
      />
    </>
  );
};

ImagesCellRenderer.propTypes = {
  ...commonPropTypes,
};

export default React.memo(ImagesCellRenderer);
