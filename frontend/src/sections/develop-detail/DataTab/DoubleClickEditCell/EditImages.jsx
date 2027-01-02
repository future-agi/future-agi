import { Box, DialogActions, Typography, IconButton } from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useRef, useState } from "react";
import ErrorMessage from "./ErrorMessage";
import { LoadingButton } from "@mui/lab";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import { ShowComponent } from "src/components/show";
import { enqueueSnackbar } from "notistack";
import DeleteMediaDialog from "./ConfirmDelete";
import { useDropzone } from "react-dropzone";
import GridIcon from "src/components/gridIcon/GridIcon";
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  rectSortingStrategy,
  arrayMove,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import ContentSkeleton from "src/components/content-skeleton";

// Sortable Image Item Component
const SortableImageItem = ({ id, url, index, onDelete }) => {
  const {
    attributes,
    listeners,
    setActivatorNodeRef,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    zIndex: isDragging ? 1000 : 1,
  };

  return (
    <Box
      ref={setNodeRef}
      className="sortable-image-item"
      style={style}
      sx={{
        position: "relative",
        aspectRatio: "1",
        userSelect: "none",
        "&:hover .delete-btn": {
          opacity: 1,
        },
        "&:hover .drag-handle, &:focus-within .drag-handle": {
          opacity: 1,
        },
      }}
    >
      <Box
        ref={setActivatorNodeRef}
        className="drag-handle"
        {...attributes}
        {...listeners}
        aria-label={`Reorder image ${index + 1}`}
        style={{ touchAction: "none" }}
        sx={{
          position: "absolute",
          top: 4,
          left: 4,
          opacity: { xs: 1, sm: isDragging ? 1 : 0 },
          "@media (hover: none)": { opacity: 1 },
          bgcolor: "background.paper",
          color: "text.primary",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 0.5,
          p: 0.25,
          cursor: isDragging ? "grabbing" : "grab",
          transition: "opacity 0.2s",
          zIndex: 2,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Iconify icon="solar:hamburger-menu-linear" width={14} />
      </Box>
      <GridIcon
        src={url}
        alt={`Image ${index + 1}`}
        draggable={false}
        sx={{
          width: "100%",
          height: "100%",
          objectFit: "cover",
          borderRadius: "8px",
          pointerEvents: "none",
        }}
      />
      <IconButton
        className="delete-btn"
        size="small"
        onPointerDown={(e) => {
          e.stopPropagation();
        }}
        onClick={(e) => {
          e.stopPropagation();
          onDelete(id);
        }}
        sx={{
          position: "absolute",
          top: 4,
          right: 4,
          opacity: 0,
          backgroundColor: "rgba(0,0,0,0.6)",
          transition: "opacity 0.2s",
          zIndex: 2,
          "&:hover": {
            backgroundColor: "rgba(0,0,0,0.8)",
          },
        }}
      >
        <SvgColor
          src="/assets/icons/components/ic_delete.svg"
          sx={{ width: 14, height: 14, color: "common.white" }}
        />
      </IconButton>
    </Box>
  );
};

SortableImageItem.propTypes = {
  id: PropTypes.string.isRequired,
  url: PropTypes.string.isRequired,
  index: PropTypes.number.isRequired,
  onDelete: PropTypes.func.isRequired,
};

const EditImages = ({ params, onClose, onCellValueChanged }) => {
  const fileInputRef = useRef(null);
  const nextIdRef = useRef(0);
  const createImageItem = useCallback(
    (url) => ({ id: `image-${nextIdRef.current++}`, url }),
    [],
  );
  const [images, setImages] = useState([]);
  const [error, setError] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [isDeleteDialogOpen, setIsDeleteDialogOpen] = useState(false);
  const [deleteId, setDeleteId] = useState(null);

  // DnD sensors
  const sensors = useSensors(
    useSensor(PointerSensor, {
      activationConstraint: {
        distance: 5,
      },
    }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  );

  // Parse initial value
  useEffect(() => {
    if (params?.value) {
      try {
        const parsed =
          typeof params.value === "string"
            ? JSON.parse(params.value)
            : params.value;
        const urls = Array.isArray(parsed) ? parsed : [parsed];
        setImages(urls.map(createImageItem));
      } catch {
        setImages([createImageItem(params.value)]);
      }
    } else {
      setImages([]);
    }
  }, [params?.value, createImageItem]);

  const handleDragEnd = (event) => {
    const { active, over } = event;
    if (!over || active.id === over.id) return;

    setImages((items) => {
      const oldIndex = items.findIndex((item) => item.id === active.id);
      const newIndex = items.findIndex((item) => item.id === over.id);
      if (oldIndex === -1 || newIndex === -1) return items;
      return arrayMove(items, oldIndex, newIndex);
    });
  };

  const handleClose = () => {
    onClose();
  };

  const handleButtonClick = () => {
    fileInputRef?.current?.click();
  };

  const onSubmit = (e) => {
    e.preventDefault();
    try {
      const urls = images.map((item) => item.url);
      const newValue = urls.length > 0 ? JSON.stringify(urls) : null;
      onCellValueChanged({
        ...params,
        newValue,
        onSuccess: () => {
          enqueueSnackbar("Images have been updated", { variant: "success" });
        },
      });
      handleClose();
    } catch (err) {
      setError(
        err?.errors?.[0]?.message ||
          "An error occurred while saving the images",
      );
    }
  };

  const handleConfirmDelete = () => {
    if (deleteId !== null) {
      setImages((prev) => prev.filter((item) => item.id !== deleteId));
    }
    setIsDeleteDialogOpen(false);
    setDeleteId(null);
  };

  const handleDeleteAll = () => {
    setImages([]);
    setIsDeleteDialogOpen(false);
    setDeleteId(null);
  };

  const processFiles = (files) => {
    setIsLoading(true);
    const validFiles = files.filter((file) => {
      const maxSize = 5 * 1024 * 1024;
      if (file.size > maxSize) {
        enqueueSnackbar(`${file.name} exceeds 5MB limit`, { variant: "error" });
        return false;
      }
      return true;
    });

    if (validFiles.length === 0) {
      setIsLoading(false);
      return;
    }

    let processed = 0;
    const newUrls = new Array(validFiles.length);

    const finishFile = () => {
      processed += 1;
      if (processed === validFiles.length) {
        const orderedUrls = newUrls.filter(Boolean);
        if (orderedUrls.length > 0) {
          setImages((prev) => [...prev, ...orderedUrls.map(createImageItem)]);
        }
        setIsLoading(false);
      }
    };

    validFiles.forEach((file, index) => {
      const reader = new FileReader();
      reader.onload = () => {
        newUrls[index] = reader.result;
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

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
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
    noClick: false,
    noKeyboard: true,
  });

  const handleImageChange = (event) => {
    const files = Array.from(event?.target?.files || []);
    if (event?.target) event.target.value = "";
    if (files.length > 0) {
      processFiles(files);
    }
  };

  const handleDeleteClick = (id) => {
    setDeleteId(id);
    setIsDeleteDialogOpen(true);
  };

  const containerStyles = {
    display: "grid",
    gridTemplateColumns: "repeat(auto-fill, minmax(120px, 1fr))",
    gap: "12px",
    padding: "16px",
    minHeight: "200px",
    maxHeight: "400px",
    overflowY: "auto",
    backgroundColor: isDragActive ? "action.hover" : "transparent",
    border: "2px dashed",
    borderColor: isDragActive ? "primary.main" : "divider",
    borderRadius: "8px",
    transition: "all 0.2s ease",
  };

  const sortableItems = images.map((item) => item.id);
  const deletePosition =
    deleteId !== null ? images.findIndex((item) => item.id === deleteId) : -1;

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
          <ShowComponent condition={isLoading}>
            <Box
              sx={{
                ...containerStyles,
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
              }}
            >
              <ContentSkeleton variant="panel" />
            </Box>
          </ShowComponent>

          <ShowComponent condition={!isLoading && images.length === 0}>
            <Box {...getRootProps()} sx={containerStyles}>
              <input {...getInputProps()} />
              <Box
                sx={{
                  gridColumn: "1 / -1",
                  display: "flex",
                  flexDirection: "column",
                  justifyContent: "center",
                  alignItems: "center",
                  minHeight: "150px",
                  gap: 2,
                }}
              >
                <img
                  src="/assets/placeholder.svg"
                  alt="No images placeholder"
                  style={{
                    width: "80px",
                    height: "80px",
                    opacity: 0.6,
                  }}
                />
                <Box sx={{ textAlign: "center" }}>
                  <Typography
                    variant="body1"
                    fontWeight={600}
                    color="text.secondary"
                    sx={{ mb: 0.5 }}
                  >
                    No images added
                  </Typography>
                  <Typography variant="body2" color="text.secondary">
                    Click or drag images here to upload
                  </Typography>
                  <Typography
                    variant="caption"
                    color="text.disabled"
                    sx={{ display: "block", mt: 0.5 }}
                  >
                    Supported formats: JPEG, PNG, WebP, BMP, TIFF
                  </Typography>
                </Box>
              </Box>
            </Box>
          </ShowComponent>

          <ShowComponent condition={!isLoading && images.length > 0}>
            <DndContext
              sensors={sensors}
              collisionDetection={closestCenter}
              onDragEnd={handleDragEnd}
            >
              <SortableContext
                items={sortableItems}
                strategy={rectSortingStrategy}
              >
                <Box sx={containerStyles}>
                  {images.map((item, index) => (
                    <SortableImageItem
                      key={item.id}
                      id={item.id}
                      url={item.url}
                      index={index}
                      onDelete={handleDeleteClick}
                    />
                  ))}
                </Box>
              </SortableContext>
            </DndContext>
          </ShowComponent>

          {error && (
            <ErrorMessage isError={Boolean(error)} errorMessage={error} />
          )}

          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 2,
              mt: 1,
            }}
          >
            <Box>
              <Typography variant="body2" color="text.secondary">
                {images.length} image{images.length !== 1 ? "s" : ""}
              </Typography>
              {images.length > 1 && (
                <Typography variant="caption" color="text.secondary">
                  Drag to reorder
                </Typography>
              )}
            </Box>

            <Box sx={{ display: "flex", gap: 1 }}>
              <LoadingButton
                size="small"
                startIcon={
                  <SvgColor
                    width={22}
                    src="/assets/icons/components/ic_replace.svg"
                    sx={{ color: "text.primary" }}
                  />
                }
                onClick={handleButtonClick}
                sx={{
                  color: "text.primary",
                }}
              >
                Add More
                <input
                  type="file"
                  accept="image/jpeg,image/png,image/webp,image/bmp,image/tiff"
                  multiple
                  ref={fileInputRef}
                  style={{ display: "none" }}
                  onChange={handleImageChange}
                />
              </LoadingButton>
              {images.length > 0 && (
                <LoadingButton
                  size="small"
                  startIcon={
                    <SvgColor
                      width={22}
                      src="/assets/icons/components/ic_delete.svg"
                      sx={{ color: "text.primary" }}
                    />
                  }
                  onClick={() => {
                    setDeleteId(null);
                    setIsDeleteDialogOpen(true);
                  }}
                  sx={{
                    color: "text.primary",
                  }}
                >
                  Delete All
                </LoadingButton>
              )}
            </Box>
          </Box>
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
              src="/assets/icons/components/ic_save.svg"
              sx={{
                width: 18,
                height: 18,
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
        onClose={() => {
          setIsDeleteDialogOpen(false);
          setDeleteId(null);
        }}
        onDelete={deleteId !== null ? handleConfirmDelete : handleDeleteAll}
        isPending={false}
        fileName={
          deletePosition !== -1 ? `Image ${deletePosition + 1}` : "all images"
        }
        fileType="image"
      />
    </>
  );
};

export default EditImages;

EditImages.propTypes = {
  params: PropTypes.object,
  onClose: PropTypes.func,
  onCellValueChanged: PropTypes.func,
};
