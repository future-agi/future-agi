import React, { useState } from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Tab,
  Tabs,
  Typography,
  useTheme,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import SvgColor from "src/components/svg-color";
import PropTypes from "prop-types";
import { ShowComponent } from "../../../../components/show";
import { useForm } from "react-hook-form";
import { LoadingButton } from "@mui/lab";
import _ from "lodash";
import { RHFUpload } from "src/components/hook-form";
import Iconify from "src/components/iconify";
import FormTextFieldV2 from "../../../../components/FormTextField/FormTextFieldV2";
import { enqueueSnackbar } from "notistack";
import { getFileIcon } from "../../../knowledge-base/sheet-view/icons";
import {
  isAllowedDocumentFile,
  MAX_DOCUMENT_FILE_SIZE,
} from "src/sections/common/DevelopCellRenderer/CellRenderers/common";

const tabItems = [
  { label: "Upload", value: "upload" },
  { label: "Link", value: "link" },
];

const titleMapper = {
  replace: "Replace File",
  upload: "Upload File",
};

const validateDocumentLink = (raw) => {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    if (!["http:", "https:"].includes(parsed.protocol)) {
      return "";
    }
    return parsed.toString();
  } catch {
    return "";
  }
};

export default function ReplaceMediaDialog({
  open,
  onClose,
  type = "replace",
  onUpload,
}) {
  const description = `Upload a file from your system`;
  const theme = useTheme();

  const [currentTab, setCurrentTab] = useState("upload");
  const { control, reset, handleSubmit, watch, setValue } = useForm({
    defaultValues: {
      file: null,
      link: "",
    },
  });

  const watchedFile = watch("file");

  const handleFileChange = (acceptedFiles) => {
    let hasError = false;
    let validFile = null;

    for (const file of acceptedFiles) {
      if (!isAllowedDocumentFile(file)) {
        enqueueSnackbar(
          `Invalid file type: ${file.name}. Use PDF, DOCX, DOC, or TXT.`,
          {
            variant: "error",
          },
        );
        hasError = true;
        continue;
      }
      if (file.size > MAX_DOCUMENT_FILE_SIZE) {
        enqueueSnackbar(`File size must be below 10 MB: ${file.name}`, {
          variant: "error",
        });
        hasError = true;
        continue;
      }
      validFile = file; // only take the first valid file
      break;
    }

    if (validFile) {
      setValue("file", validFile, { shouldValidate: true });
    } else if (hasError) {
      setValue("file", null, { shouldValidate: true });
    }
  };

  const handleDropRejected = (rejections) => {
    const firstError = rejections?.[0]?.errors?.[0];
    if (firstError?.code === "file-too-large") {
      enqueueSnackbar("File size must be below 10 MB", { variant: "error" });
      return;
    }
    enqueueSnackbar("File must be PDF, DOCX, DOC, or TXT format", {
      variant: "error",
    });
  };

  const handleClose = () => {
    onClose();
    setCurrentTab("upload");
    reset({ file: null, link: "" });
  };

  const onSubmit = (data) => {
    if (currentTab === "upload") {
      if (!data?.file) return;
      onUpload(data.file);
      handleClose();
      return;
    }
    const validUrl = validateDocumentLink(data?.link);
    if (!validUrl) {
      enqueueSnackbar("Enter a valid http:// or https:// document URL", {
        variant: "error",
      });
      return;
    }
    onUpload(validUrl);
    handleClose();
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      sx={{}}
      PaperProps={{
        sx: {
          minWidth: "560px",
          minHeight: "300px",
          padding: theme.spacing(2),
          display: "flex",
          flexDirection: "column",
          gap: theme.spacing(2),
        },
      }}
    >
      <DialogTitle
        sx={{
          p: 0,
        }}
      >
        <Stack>
          <Stack
            direction={"row"}
            alignItems={"center"}
            justifyContent={"space-between"}
          >
            <Typography
              variant="m3"
              color={"text.primary"}
              fontWeight={"fontWeightSemiBold"}
            >
              {titleMapper[type]}
            </Typography>
          </Stack>
          <Typography
            variant="s1"
            color={"text.primary"}
            fontWeight={"fontWeightRegular"}
          >
            {description}
          </Typography>
        </Stack>
      </DialogTitle>
      <DialogContent
        sx={{
          p: 0,
        }}
      >
        <Box
          sx={{
            mb: theme.spacing(2),
          }}
        >
          <Tabs
            textColor="primary"
            value={currentTab}
            onChange={(e, value) => {
              setCurrentTab(value);
            }}
            sx={{
              boxShadow: "none",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {tabItems.map((tab) => (
              <Tab
                disabled={tab.disabled}
                key={tab.value}
                label={tab.label}
                value={tab.value}
              />
            ))}
          </Tabs>
        </Box>
        <ShowComponent condition={currentTab === "upload"}>
          {watchedFile ? (
            <Stack
              sx={{
                padding: theme.spacing(3),
                border: "1px dashed var(--border-default)",
                borderRadius: theme.spacing(1),
              }}
              direction={"row"}
              justifyContent={"space-between"}
            >
              <Stack direction={"row"} gap={theme.spacing(1.5)}>
                <Box
                  component={"img"}
                  sx={{
                    height: "20px",
                    width: "20px",
                  }}
                  alt="document icon"
                  src={getFileIcon(
                    watchedFile?.name?.split(".").pop()?.toLowerCase(),
                  )}
                />
                <Stack>
                  <Typography
                    variant="s2"
                    color={"text.primary"}
                    fontWeight={"fontWeightMedium"}
                  >
                    {watchedFile?.name}
                  </Typography>
                  <Typography
                    variant="s3"
                    color={"text.disabled"}
                    fontWeight={"fontWeightRegular"}
                  >
                    {watchedFile?.name?.split(".").pop()}
                  </Typography>
                </Stack>
              </Stack>
              <LoadingButton
                size="small"
                startIcon={
                  <SvgColor
                    width={14}
                    src={`/assets/icons/components/ic_delete.svg`}
                    sx={{ color: "text.primary" }}
                  />
                }
                onClick={() => setValue("file", null, { shouldValidate: true })}
                sx={{
                  color: "text.primary",
                  lineHeight: "16px",
                  ml: "auto",
                }}
              >
                Delete
              </LoadingButton>
            </Stack>
          ) : (
            <RHFUpload
              control={control}
              showDropRejection={false}
              name="file"
              hidePreview={true}
              uploadIcon={
                <Iconify
                  icon="solar:download-minimalistic-bold"
                  height={22}
                  width={22}
                  color="primary.main"
                />
              }
              heading="Choose a file or drag & drop it here"
              description="PDF, DOCX, DOC, TXT up to 10 MB"
              actionButton={
                <Button
                  variant="outlined"
                  size="small"
                  sx={{
                    paddingY: (theme) => theme.spacing(0.75),
                    paddingX: (theme) => theme.spacing(3),
                    background: (theme) => theme.palette.background.paper,
                    color: "text.primary",
                    borderColor: "text.disabled",
                  }}
                >
                  Browse files
                </Button>
              }
              multiple={false}
              showIllustration={false}
              accept={{
                "application/pdf": [".pdf"],
                "application/msword": [".doc"],
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                  [".docx"],
                "text/plain": [".txt"],
              }}
              sx={{ paddingY: (theme) => theme.spacing(3) }}
              onDrop={handleFileChange}
              onDropRejected={handleDropRejected}
            />
          )}
        </ShowComponent>
        <ShowComponent condition={currentTab === "link"}>
          <FormTextFieldV2
            control={control}
            label="Link"
            fieldName="link"
            placeholder="https://example.com/document.pdf"
            fullWidth
            size="small"
          />
        </ShowComponent>
      </DialogContent>
      <DialogActions
        sx={{
          mt: theme.spacing(2),
          p: 0,
        }}
      >
        <LoadingButton
          color="primary"
          variant="contained"
          startIcon={
            <SvgColor width={22} src="/icons/datasets/upload_file.svg" />
          }
          onClick={handleSubmit(onSubmit)}
          sx={{
            minWidth: "200px",
          }}
          disabled={
            (currentTab === "upload" && !watchedFile) ||
            (currentTab === "link" && !String(watch("link") || "").trim())
          }
        >
          Upload
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

ReplaceMediaDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  type: PropTypes.string,
  onUpload: PropTypes.func,
};
