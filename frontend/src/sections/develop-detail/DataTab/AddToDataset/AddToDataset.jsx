import React from "react";
import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";

const AddToDataset = ({ title, content, actionButton, open, onClose }) => {
  return (
    <ClosableDialog open={open} onClose={onClose} fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>{content}</DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" color="primary">
          {actionButton}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

AddToDataset.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  actionButton: PropTypes.node,
  title: PropTypes.node || PropTypes.string,
  content: PropTypes.node,
};

export default AddToDataset;
