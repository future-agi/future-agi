import React from "react";
import {
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
  useTheme,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import PropTypes from "prop-types";
import SvgColor from "src/components/svg-color";

const UnsavedChangesDialog = ({
  open,
  onClose,
  onConfirm,
  title = "Unsaved Changes",
  message = "You have unsaved changes. Are you sure you want to discard them?",
  confirmLabel = "Discard",
}) => {
  const theme = useTheme();

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      aria-labelledby="unsaved-dialog"
      fullWidth
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 400 } }}
    >
      <DialogTitle
        id="unsaved-dialog"
        sx={{
          gap: theme.spacing(1.25),
          display: "flex",
          flexDirection: "column",
          padding: theme.spacing(2),
          paddingBottom: theme.spacing(0),
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: theme.spacing(1),
            }}
          >
            <SvgColor src="/assets/icons/ic_failed.svg" />
            <Typography
              variant="m3"
              color={"text.primary"}
              fontWeight={"fontWeightSemiBold"}
            >
              {title}
            </Typography>
          </Box>
        </Box>
      </DialogTitle>

      <DialogContent
        sx={{ paddingX: theme.spacing(2), paddingTop: theme.spacing(0) }}
      >
        <Typography
          variant="s1"
          fontWeight={"fontWeightRegular"}
          color="text.secondary"
        >
          {message}
        </Typography>
      </DialogContent>

      <DialogActions
        sx={{ paddingX: theme.spacing(2), paddingBottom: theme.spacing(2) }}
      >
        <Button
          variant="outlined"
          color="inherit"
          onClick={onClose}
          sx={{ width: "90px" }}
        >
          <Typography
            variant="s2"
            fontWeight={"fontWeightMedium"}
            color={"text.primary"}
          >
            Cancel
          </Typography>
        </Button>
        <Button
          variant="contained"
          color="error"
          onClick={onConfirm}
          sx={{ width: "90px" }}
        >
          <Typography variant="s2" fontWeight={"fontWeightMedium"}>
            {confirmLabel}
          </Typography>
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

UnsavedChangesDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
  title: PropTypes.string,
  message: PropTypes.string,
  confirmLabel: PropTypes.string,
};

export default UnsavedChangesDialog;
