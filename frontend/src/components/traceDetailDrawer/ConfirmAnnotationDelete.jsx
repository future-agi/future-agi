import { LoadingButton } from "@mui/lab";
import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import Iconify from "../iconify";

const ConfirmAnnotationDelete = ({ open, onClose, onConfirm, loading }) => {
  return (
    <Dialog open={open} onClose={onClose} PaperProps={{ sx: { width: 560 } }}>
      <DialogTitle
        sx={{
          p: 2,
          pb: 0,
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
        }}
      >
        Archive Label
        <IconButton onClick={onClose}>
          <Iconify icon="solar:close-linear" width={18} />
        </IconButton>
      </DialogTitle>
      <DialogContent sx={{ px: 2 }}>
        <Typography variant="s1" color="text.secondary">
          Archiving this label keeps its existing annotations. You can restore
          it later from Annotations &gt; Labels &gt; Archived. Are you sure you
          want to proceed?
        </Typography>
      </DialogContent>
      <DialogActions sx={{ p: 2 }}>
        <Button
          variant="outlined"
          size="small"
          onClick={onClose}
          sx={{ lineHeight: 1.5 }}
        >
          Cancel
        </Button>
        <LoadingButton
          aria-label="Confirm-delete-annotation"
          variant="contained"
          onClick={onConfirm}
          color="error"
          loading={loading}
          sx={{ lineHeight: 1.5 }}
        >
          Archive
        </LoadingButton>
      </DialogActions>
    </Dialog>
  );
};

ConfirmAnnotationDelete.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onConfirm: PropTypes.func,
  loading: PropTypes.bool,
};

export default ConfirmAnnotationDelete;
