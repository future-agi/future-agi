import { ClosableDialog } from "src/components/custom-dialog";
import React from "react";
import HelpKnowledgeBase from "./HelpKnowledgeBase";
import PropTypes from "prop-types";
import { Box, DialogTitle, Typography } from "@mui/material";

const InfoKnowledgeModal = ({ open, onClose, onCreateKnowledge }) => {
  return (
    <ClosableDialog open={open} onClose={onClose} fullWidth maxWidth="sm">
      <Box sx={{ padding: 2 }}>
        <DialogTitle sx={{ padding: 0, margin: 0 }}>
          <Typography
            // @ts-ignore
            variant="m1"
            fontWeight={"fontWeightSemiBold"}
            color="text.primary"
          >
            Steps to create knowledge base
          </Typography>
        </DialogTitle>
        <HelpKnowledgeBase
          helpIcon={true}
          onCreateKnowledge={onCreateKnowledge}
        />
      </Box>
    </ClosableDialog>
  );
};

export default InfoKnowledgeModal;

InfoKnowledgeModal.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onCreateKnowledge: PropTypes.func,
};
