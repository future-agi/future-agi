import React from "react";
import PropTypes from "prop-types";
import { Box, Button } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useFormContext } from "react-hook-form";

/**
 * Footer pinned to the bottom of the node drawer: Discard puts the form back
 * to the node's saved values, Save runs the form's own save.
 */
export default function NodeDrawerFooter({
  onSave,
  isPending = false,
  saveDisabled = false,
  saveLabel = "Save",
}) {
  const { reset } = useFormContext();

  return (
    <Box
      sx={{
        mt: "auto",
        position: "sticky",
        bottom: 0,
        zIndex: 1,
        bgcolor: "background.paper",
        display: "flex",
        justifyContent: "flex-end",
        gap: 1,
        pt: 1.5,
        borderTop: 1,
        borderColor: "divider",
      }}
    >
      <Button
        type="button"
        variant="text"
        color="inherit"
        size="small"
        disabled={isPending}
        onClick={() => reset()}
      >
        Discard
      </Button>
      <LoadingButton
        type="submit"
        variant="outlined"
        size="small"
        loading={isPending}
        disabled={saveDisabled}
        onClick={onSave}
      >
        {saveLabel}
      </LoadingButton>
    </Box>
  );
}

NodeDrawerFooter.propTypes = {
  onSave: PropTypes.func.isRequired,
  isPending: PropTypes.bool,
  saveDisabled: PropTypes.bool,
  saveLabel: PropTypes.string,
};
