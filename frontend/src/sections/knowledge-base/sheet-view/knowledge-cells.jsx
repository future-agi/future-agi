import { Box, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import { useDownloadKnowledgeBaseFile } from "src/api/knowledge-base/files";
import { usePdfPreviewStoreShallow } from "src/utils/CommonStores/pdfPreviewStore";
import { getFileIcon } from "./icons";

export function TitleCell(props) {
  const { value, data, knowledgeId } = props;
  const fileType = value ? value.split(".").pop()?.toLowerCase() : "";
  const iconSrc = getFileIcon(fileType);

  const { mutateAsync: downloadFile, isPending: loadingPreview } =
    useDownloadKnowledgeBaseFile();
  const setOpenPreviewPdfDrawer = usePdfPreviewStoreShallow(
    (state) => state.setOpenPreviewPdfDrawer,
  );

  const canPreview = Boolean(
    data?.id && knowledgeId && data?.status !== "Deleting",
  );

  const handlePreview = async (event) => {
    if (!canPreview || loadingPreview) return;
    event.stopPropagation();
    try {
      const blob = await downloadFile({ kbId: knowledgeId, fileId: data.id });
      const objectUrl = URL.createObjectURL(blob);
      setOpenPreviewPdfDrawer({
        isPublic: false,
        name: value,
        type: fileType,
        url: objectUrl,
      });
    } catch {
      enqueueSnackbar(
        "Unable to preview this file. Check your access and try again.",
        { variant: "error" },
      );
    }
  };

  const handleKeyDown = (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      handlePreview(event);
    }
  };

  return (
    <Stack
      direction={"row"}
      gap={"8px"}
      alignItems={"center"}
      sx={{
        height: "100%",
      }}
    >
      <Box
        component={"img"}
        sx={{
          height: "16px",
          width: "16px",
        }}
        alt="document icon"
        src={iconSrc}
      />
      <Typography
        fontWeight={"fontWeightRegular"}
        variant="s1"
        role={canPreview ? "button" : undefined}
        tabIndex={canPreview ? 0 : undefined}
        aria-label={canPreview ? `Preview ${value}` : undefined}
        onClick={canPreview ? handlePreview : undefined}
        onKeyDown={canPreview ? handleKeyDown : undefined}
        sx={
          canPreview
            ? {
                cursor: loadingPreview ? "wait" : "pointer",
                "&:hover": {
                  textDecoration: "underline",
                  color: "primary.main",
                },
              }
            : undefined
        }
      >
        {value}
      </Typography>
    </Stack>
  );
}

TitleCell.propTypes = {
  value: PropTypes.string,
  data: PropTypes.shape({
    id: PropTypes.string,
    status: PropTypes.string,
  }),
  knowledgeId: PropTypes.string,
};
