import { Box, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "src/components/iconify";

const statusMessage = {
  Processing: {
    label: "Processing New Files",
    tone: "info",
    icon: "solar:clock-circle-linear",
    // No files to count: a knowledge base made from a dataset's rows.
    message: (count) =>
      count
        ? `You've added ${count} ${count > 1 ? "files" : "file"}. We're updating the knowledge base to reflect the new data.`
        : "We're indexing this knowledge base.",
  },
  Deleting: {
    label: "Updating Knowledge Base",
    tone: "info",
    icon: "solar:clock-circle-linear",
    message: (count) =>
      `You've deleted ${count} ${count > 1 ? "files" : "file"}. We're processing the changes to update the knowledge base.`,
  },
  Failed: {
    label: "Indexing Failed",
    tone: "error",
    icon: "solar:danger-triangle-linear",
    message: (count) => {
      if (!count)
        return "Indexing failed. The reason is next to its status in the list of knowledge bases. To try again, delete this knowledge base and create a new one.";
      return count > 1
        ? `${count} files failed to index. Fix or remove failed files before using this knowledge base.`
        : "Indexing failed for this file. Fix or remove the failed file before using this knowledge base.";
    },
  },
};
export default function Status({ sx, status }) {
  const entry = statusMessage[status?.status];
  const tone = entry?.tone || "info";
  const icon = entry?.icon || "solar:clock-circle-linear";
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: `status.${tone}.border`,
        backgroundColor: `status.${tone}.bg`,
        padding: "12px",
        borderRadius: "4px",
        ...sx,
      }}
    >
      <Stack direction={"column"} gap={"4px"}>
        <Stack direction={"row"} alignItems={"center"} gap={"8px"}>
          <Iconify
            sx={{
              color: `status.${tone}.fg`,
              height: "14px",
              width: "14px",
            }}
            icon={icon}
          />
          <Typography
            variant="s1"
            color={`status.${tone}.fg`}
            fontWeight={"fontWeightSemiBold"}
          >
            {entry?.label}
          </Typography>
        </Stack>
        <Typography
          variant="s2"
          fontWeight={"fontWeightRegular"}
          color={`status.${tone}.fg`}
        >
          {entry?.message(status?.status_count)}
        </Typography>
      </Stack>
    </Box>
  );
}

Status.propTypes = {
  sx: PropTypes.object,
  status: PropTypes.object,
};
