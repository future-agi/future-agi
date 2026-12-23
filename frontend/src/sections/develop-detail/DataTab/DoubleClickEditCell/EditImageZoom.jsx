import { Box, Button, DialogActions, Stack, TextField, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import ErrorMessage from "./ErrorMessage";
import { LoadingButton } from "@mui/lab";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { ShowComponent } from "src/components/show";
import { enqueueSnackbar } from "notistack";
import DeleteMediaDialog from "./ConfirmDelete";
import ContentSkeleton from "src/components/content-skeleton";
import { formatBytes } from "../Versions/changeLabels";
import { useFileSize } from "src/sections/common/Values/MediaViewers";
import {
  imageDisplayName,
  imageMetaOf,
  imageTypeLabel,
  loadedImageBytes,
  storedFileName,
} from "./mediaEditorRoute";

// Formats every browser can preview and the server can store. The server
// opens every upload as an image and refuses anything it cannot read, so a
// file of another type, or one the browser cannot draw, is not offered for
// saving, with a message that says which.
const ACCEPTED_IMAGE_TYPES =
  "image/png,image/jpeg,image/gif,image/webp,image/bmp";
const SAVABLE_IMAGE_TYPES = new Set([
  ...ACCEPTED_IMAGE_TYPES.split(","),
  "image/x-ms-bmp",
]);
const UNREADABLE_IMAGE_MESSAGE =
  "This file can't be shown as an image. Choose a PNG, JPEG, GIF, WebP or BMP.";
const UNSAVABLE_TYPE_MESSAGE =
  "This file type can't be saved. Choose a PNG, JPEG, GIF, WebP or BMP.";
const READ_FAILED_MESSAGE = "Couldn't read this file. Choose another image.";
const INVALID_URL_MESSAGE = "Enter a valid http:// or https:// image URL.";
const INACCESSIBLE_URL_MESSAGE =
  "Couldn't load an image from this URL. Check that the link is accessible and points to an image.";

export function validateImageUrl(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) {
    return { valid: false, error: INVALID_URL_MESSAGE, url: "" };
  }
  try {
    const parsed = new URL(trimmed);
    if (!["http:", "https:"].includes(parsed.protocol)) {
      return { valid: false, error: INVALID_URL_MESSAGE, url: "" };
    }
    return { valid: true, error: "", url: parsed.toString() };
  } catch {
    return { valid: false, error: INVALID_URL_MESSAGE, url: "" };
  }
}

// "PNG image · 300 × 200 px · 1.2 KB", leaving out what is not known. The
// size is in the Save version dialog's KB (1024 bytes), so one image reads
// the same size on both.
const describeImage = ({ type, width, height, bytes }) =>
  [
    type ? `${type} image` : "Image",
    width && height ? `${width} × ${height} px` : "",
    bytes ? formatBytes(bytes) ?? "" : "",
  ]
    .filter(Boolean)
    .join(" · ");

const EditImageZoom = ({
  setImageZoomModal,
  params,
  onClose,
  onCellValueChanged,
}) => {
  const fileInputRef = useRef(null);
  const [selectedFile, setSelectedFile] = useState("");
  const [imageUrl, setImageUrl] = useState("");
  const [urlInput, setUrlInput] = useState("");
  const [showUrlEditor, setShowUrlEditor] = useState(false);
  const [error, setError] = useState("");
  const [zoom] = useState(1); // Zoom level
  const [rotation] = useState(0);
  const [imgDimensions, setImgDimensions] = useState({ width: 0, height: 0 });
  const [isLoading, setIsLoading] = useState(Boolean(params?.value));
  const [isDeleteDialogOpen, setIsDeleteDialogOpen] = useState(false);
  // Counts file choices: a read or decode result of an earlier choice
  // arrives late and is ignored.
  const pickRef = useRef(0);
  // True while a chosen file, being read or shown, owns the preview.
  const pickOwnsPreviewRef = useRef(false);
  // The cell's own image size, to put back after a refused file.
  const cellImageSizeRef = useRef({ width: 0, height: 0 });
  // The size of the cell's linked image as the browser loaded it, when the
  // server shares it (a data: URL's size is read from the data itself).
  const [cellBytes, setCellBytes] = useState(null);

  useEffect(() => {
    cellImageSizeRef.current = { width: 0, height: 0 };
    setCellBytes(null);
    if (params?.value) {
      setIsLoading(true);
      setImageUrl(params.value);
      setImgDimensions({ width: 0, height: 0 });

      const img = new window.Image();
      img.onload = () => {
        const size = { width: img.naturalWidth, height: img.naturalHeight };
        cellImageSizeRef.current = size;
        setCellBytes(loadedImageBytes(params.value));
        if (pickOwnsPreviewRef.current) return;
        setImgDimensions(size);
        setIsLoading(false);
      };
      img.onerror = () => {
        if (pickOwnsPreviewRef.current) return;
        setIsLoading(false);
      };
      img.src = params.value;
    } else {
      // No image value, so we're not loading
      setIsLoading(false);
    }
  }, [params?.value]);

  const handleClose = () => {
    setImageZoomModal(false);
    onClose();
  };

  const handleButtonClick = () => {
    // Trigger the file input click programmatically
    fileInputRef?.current?.click();
  };

  const onSubmit = (e) => {
    e.preventDefault();
    try {
      onCellValueChanged({
        ...params,
        newValue: imageUrl,
        onSuccess: () => {
          enqueueSnackbar("Image has been updated", { variant: "success" });
        },
      });
      handleClose();
    } catch (err) {
      setError(
        err?.errors[0]?.message || "An error occurred while saving the image",
      );
    }
  };

  const handleConfirmDelete = () => {
    // A file still being read must not come back after the delete.
    pickRef.current += 1;
    pickOwnsPreviewRef.current = false;
    setIsLoading(false);
    setImageUrl("");
    setSelectedFile("");
    setUrlInput("");
    setShowUrlEditor(false);
    setError("");
    setIsDeleteDialogOpen(false);
  };

  const handleImageChange = (event) => {
    const file = event?.target?.files?.[0];
    // Picking the same file again after a delete must still fire `change`.
    if (event?.target) event.target.value = "";
    if (file) {
      pickRef.current += 1;
      const pick = pickRef.current;
      const isCurrent = () => pickRef.current === pick;

      // Go back to the cell's own image at its own size, so Save stays off
      // and the dropzone (or the image with Replace) is there to choose
      // another file.
      const refuseFile = (message) => {
        if (!isCurrent()) return;
        pickOwnsPreviewRef.current = false;
        setSelectedFile("");
        setImageUrl(params?.value || "");
        setImgDimensions(cellImageSizeRef.current);
        setIsLoading(false);
        setError(message);
      };

      if (!SAVABLE_IMAGE_TYPES.has(file.type)) {
        refuseFile(UNSAVABLE_TYPE_MESSAGE);
        return;
      }

      pickOwnsPreviewRef.current = true;
      setIsLoading(true);
      setError("");
      setImgDimensions({ width: 0, height: 0 });
      setSelectedFile(file);

      const reader = new FileReader();
      // load fires only for a successful read; a failed one fires error
      // (and then loadend with no result).
      reader.onload = () => {
        if (!isCurrent()) return;
        const base64String = reader.result;

        const img = new window.Image();
        img.onload = () => {
          if (!isCurrent()) return;
          setImgDimensions({
            width: img.naturalWidth,
            height: img.naturalHeight,
          });
          setImageUrl(base64String);
          setIsLoading(false);
          setShowUrlEditor(false);
        };
        // A file the browser cannot draw is not a usable image either:
        // saving it would fail, so say so instead of keeping it.
        img.onerror = () => {
          refuseFile(UNREADABLE_IMAGE_MESSAGE);
        };
        img.src = base64String;
      };
      reader.onerror = () => {
        refuseFile(READ_FAILED_MESSAGE);
      };

      reader.readAsDataURL(file);
    }
  };

  const handleApplyImageUrl = () => {
    const check = validateImageUrl(urlInput);
    if (!check.valid) {
      setError(check.error);
      return;
    }

    pickRef.current += 1;
    const pick = pickRef.current;
    const isCurrent = () => pickRef.current === pick;

    pickOwnsPreviewRef.current = true;
    setIsLoading(true);
    setError("");
    setImgDimensions({ width: 0, height: 0 });

    const img = new window.Image();
    img.onload = () => {
      if (!isCurrent()) return;
      setSelectedFile("");
      setImageUrl(check.url);
      setImgDimensions({
        width: img.naturalWidth,
        height: img.naturalHeight,
      });
      setIsLoading(false);
      setShowUrlEditor(false);
    };
    img.onerror = () => {
      if (!isCurrent()) return;
      pickOwnsPreviewRef.current = false;
      setImageUrl(params?.value || "");
      setImgDimensions(cellImageSizeRef.current);
      setIsLoading(false);
      setError(INACCESSIBLE_URL_MESSAGE);
    };
    img.src = check.url;
  };

  const imageStyles = {
    transform: `scale(${zoom}) rotate(${rotation}deg)`,
    transition: "transform 0.2s ease",
    maxWidth: "100%",
    maxHeight: "100%",
    objectFit: "contain",
  };

  const containerStyles = {
    position: "relative",
    display: "flex",
    justifyContent: "center",
    alignItems: "center",
    flexDirection: "column",
    backgroundColor: "background.neutral",
    width: imgDimensions.width || "500px",
    height: imgDimensions.height || "500px",
    minHeight: "120px",
    minWidth: "160px",
    maxHeight: "500px",
    // Fits a phone-width dialog as well as a desktop one.
    maxWidth: "min(500px, 100%)",
    overflow: "hidden",
  };

  const isEmpty = !isLoading && !imageUrl;

  const emptyContainerStyles = {
    position: "relative",
    display: "flex",
    justifyContent: "center",
    alignItems: "center",
    width: "100%",
    height: "140px",
    border: "1px dashed",
    borderColor: "divider",
    borderRadius: "6px",
    overflow: "hidden",
    transition: "border-color 0.2s ease",
    "&:hover": { borderColor: "primary.main" },
  };

  // No image: the dropzone is the only way to upload, so no buttons.
  // Replace and Delete need an image to act on.
  const imageButtons = imageUrl
    ? [
        {
          icon: "ic_replace",
          title: "Replace",
          action: handleButtonClick,
        },
        {
          icon: "ic_replace",
          title: "Replace by URL",
          action: () => {
            setShowUrlEditor((prev) => !prev);
            setUrlInput(
              typeof imageUrl === "string" && /^https?:\/\//i.test(imageUrl)
                ? imageUrl
                : "",
            );
            setError("");
          },
        },
        {
          icon: "ic_delete",
          title: "Remove",
          action: () => setIsDeleteDialogOpen(true),
        },
      ]
    : [];

  const originalUrl = params?.value || "";
  const isReplacing = Boolean(originalUrl) && Boolean(selectedFile?.name);
  const canSave = !isLoading && imageUrl !== originalUrl;
  // The image on show when no file has been chosen: the cell's own.
  const urlMeta = imageMetaOf(imageUrl);
  // A saved image's link holds only a storage key: the name the dataset
  // stores with it (and the type its extension tells) is used instead.
  const savedName =
    imageUrl && imageUrl === originalUrl && !urlMeta.name
      ? storedFileName(params)
      : "";
  const currentMeta = savedName
    ? {
        ...urlMeta,
        name: savedName,
        type:
          urlMeta.type ||
          imageTypeLabel(
            savedName.includes(".") ? savedName.split(".").pop() : "",
          ),
      }
    : urlMeta;
  // Its original file name, or "<column> image": a storage key is not a name.
  const columnName =
    params?.colDef?.headerName ||
    (params?.colDef?.context?.col ?? params?.colDef?.col)?.name;
  const currentName = imageDisplayName(currentMeta, columnName);
  // A linked image's size: from the browser's own load when it shares it,
  // else from the storage's reply to a size check (useFileSize).
  const linkedBytes = useFileSize(
    typeof originalUrl === "string" && !originalUrl.startsWith("data:")
      ? originalUrl
      : null,
  );
  const currentBytes =
    currentMeta.bytes ??
    (imageUrl === originalUrl ? cellBytes ?? linkedBytes : null);
  const selectedType = imageTypeLabel(selectedFile?.type?.split("/")[1]);
  const fileNameStyles = {
    maxWidth: "100%",
    fontSize: "11px",
    lineHeight: "20px",
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
    color: "text.primary",
  };

  const buttonStyles = {
    color: "text.primary",
    fontSize: "11px",
    fontWeight: 400,
    lineHeight: "20px",
  };

  const iconStyles = {
    width: 24,
    height: 24,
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
          gap: "10px",
        }}
        component="form"
        onSubmit={onSubmit}
      >
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            padding: "12px",
            backgroundColor: "background.paper",
          }}
        >
          <Box
            sx={{
              display: "flex",
              flexDirection: "row",
              justifyContent: "center",
            }}
          >
            <Box
              sx={isEmpty ? emptyContainerStyles : containerStyles}
              data-testid={isEmpty ? "edit-image-dropzone" : undefined}
            >
              <input
                type="file"
                accept={ACCEPTED_IMAGE_TYPES}
                style={{
                  position: "absolute",
                  opacity: 0,
                  top: 0,
                  left: 0,
                  right: 0,
                  bottom: 0,
                  cursor: "pointer",
                }}
                onChange={handleImageChange}
              />
              <ShowComponent condition={isLoading}>
                <Box
                  sx={{
                    display: "flex",
                    justifyContent: "center",
                    alignItems: "center",
                    width: "100%",
                    height: "100%",
                  }}
                >
                  <ContentSkeleton variant="panel" />
                </Box>
              </ShowComponent>
              <ShowComponent condition={!isLoading && Boolean(imageUrl)}>
                <Box
                  sx={{
                    width: "100%",
                    height: "100%",
                    backgroundColor: "transparent",
                    display: "flex",
                    flexDirection: "row",
                    justifyContent: "center",
                    position: "relative",
                    "&:hover .image-action-buttons": {
                      opacity: "1 !important",
                    },
                  }}
                >
                  <img src={imageUrl} alt="Editable" style={imageStyles} />
                </Box>
              </ShowComponent>
              <ShowComponent condition={isEmpty}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    flexDirection: "column",
                    gap: 0.5,
                    textAlign: "center",
                    px: 2,
                    pointerEvents: "none",
                  }}
                >
                  <Iconify
                    icon="solar:gallery-linear"
                    width={25}
                    sx={{ color: "text.disabled" }}
                  />
                  <Typography typography="s1" color="text.primary">
                    Drop an image or click to upload
                  </Typography>
                  <Typography typography="s2" color="text.secondary">
                    Supported formats: PNG, JPEG, GIF, WebP or BMP. No size limit.
                  </Typography>
                </Box>
              </ShowComponent>
            </Box>
          </Box>
          {isEmpty && !showUrlEditor && (
            <Box sx={{ display: "flex", justifyContent: "flex-end", mt: 0.75 }}>
              <Button
                type="button"
                size="small"
                variant="text"
                onClick={() => {
                  setShowUrlEditor(true);
                  setError("");
                }}
                data-testid="edit-image-url-toggle"
                sx={buttonStyles}
              >
                Use image URL
              </Button>
            </Box>
          )}
          {showUrlEditor && (
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              sx={{ mt: 1.25 }}
              data-testid="edit-image-url-bar"
            >
              <TextField
                size="small"
                fullWidth
                value={urlInput}
                onChange={(e) => {
                  setUrlInput(e.target.value);
                  if (error) setError("");
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    handleApplyImageUrl();
                  }
                }}
                placeholder="https://example.com/image.png"
                inputProps={{
                  "aria-label": "Image URL",
                  "data-testid": "edit-image-url-input",
                }}
              />
              <Button
                type="button"
                size="small"
                variant="outlined"
                onClick={handleApplyImageUrl}
                disabled={isLoading}
                data-testid="edit-image-url-apply"
                sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
              >
                Use URL
              </Button>
            </Stack>
          )}
          {error && (
            <ErrorMessage isError={Boolean(error)} errorMessage={error} />
          )}
          <Box
            sx={{
              display: isEmpty ? "none" : "flex",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 2,
              mt: 1,
            }}
          >
            <Box sx={{ flex: "1 1 180px", minWidth: 0 }}>
              {selectedFile?.name && selectedFile?.size ? (
                <>
                  <Typography
                    data-testid="edit-image-file-status"
                    fontWeight={500}
                    sx={fileNameStyles}
                  >
                    {isReplacing && !isLoading
                      ? `Replaced · ${selectedFile.name}`
                      : selectedFile.name}
                  </Typography>
                  <Typography
                    data-testid="edit-image-meta"
                    sx={{ color: "text.secondary", fontSize: "11px" }}
                  >
                    {isLoading
                      ? "Reading image…"
                      : describeImage({
                          type: selectedType,
                          width: imgDimensions.width,
                          height: imgDimensions.height,
                          bytes: selectedFile.size,
                        })}
                  </Typography>
                </>
              ) : imageUrl && !isLoading ? (
                <>
                  <Typography
                    data-testid="edit-image-file-status"
                    fontWeight={500}
                    title={currentName}
                    sx={fileNameStyles}
                  >
                    {currentName}
                  </Typography>
                  <Typography
                    data-testid="edit-image-meta"
                    sx={{ color: "text.secondary", fontSize: "11px" }}
                  >
                    {describeImage({
                      type: currentMeta.type,
                      width: imgDimensions.width,
                      height: imgDimensions.height,
                      bytes: currentBytes,
                    })}
                  </Typography>
                </>
              ) : (
                <Box sx={{ height: "38px" }} />
              )}
            </Box>

            <Box sx={{ display: "flex", gap: 1 }}>
              <input
                type="file"
                accept={ACCEPTED_IMAGE_TYPES}
                ref={fileInputRef}
                style={{ display: "none" }}
                onChange={handleImageChange}
              />
              {imageButtons.map((button, index) => (
                <LoadingButton
                  key={index}
                  size="small"
                  startIcon={
                    <SvgColor
                      src={`/assets/icons/components/${button.icon}.svg`}
                      sx={iconStyles}
                    />
                  }
                  onClick={button.action}
                  sx={buttonStyles}
                >
                  {button.title}
                </LoadingButton>
              ))}
            </Box>
          </Box>
        </Box>
        <DialogActions
          disableSpacing
          sx={{
            justifyContent: "flex-end",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 1,
            padding: 0,
            pt: 0.5,
          }}
        >
          {!canSave && !isLoading && (
            <Typography
              data-testid="edit-image-save-hint"
              typography="s2"
              color="text.secondary"
              // On a phone the hint takes its own line, so Cancel and Save
              // image stay side by side.
              sx={{
                flexBasis: { xs: "100%", sm: "auto" },
                textAlign: { xs: "right", sm: "left" },
              }}
            >
              {originalUrl
                ? "Choose a different image to save"
                : "Choose an image to save"}
            </Typography>
          )}
          <Box
            data-testid="edit-image-footer-buttons"
            sx={{ display: "flex", flexWrap: "nowrap", gap: 1, flexShrink: 0 }}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={handleClose}
              sx={{ px: 3 }}
            >
              Cancel
            </Button>
            <LoadingButton
              variant="contained"
              color="primary"
              type="submit"
              size="small"
              disabled={!canSave}
              sx={{
                px: 2,
                // A disabled Save stays readable, in both themes.
                "&.Mui-disabled": {
                  backgroundColor: "action.disabledBackground",
                  color: "text.secondary",
                },
              }}
            >
              Save image
            </LoadingButton>
          </Box>
        </DialogActions>
      </Box>
      <DeleteMediaDialog
        open={isDeleteDialogOpen}
        onClose={() => setIsDeleteDialogOpen(false)}
        onDelete={handleConfirmDelete}
        isPending={false}
        fileName={selectedFile?.name || currentName}
        fileType="image"
      />
    </>
  );
};

export default EditImageZoom;

EditImageZoom.propTypes = {
  gridApiRef: PropTypes.object,
  setImageZoomModal: PropTypes.func,
  params: PropTypes.object,
  onClose: PropTypes.func,
  onCellValueChanged: PropTypes.func,
};
