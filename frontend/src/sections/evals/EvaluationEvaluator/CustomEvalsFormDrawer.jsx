import { Box, Divider } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import CustomEvalsForm from "src/sections/common/EvaluationDrawer/CustomEvalsForm";
import SideDrawer from "src/components/side-drawer";

const CustomEvalsFormDrawer = ({ open, onClose, ...rest }) => {
  return (
    <SideDrawer
      open={open}
      variant="persistent"
      onClose={onClose}
      size="md"
      PaperProps={{
        sx: {
          height: "100vh",
          position: "fixed",
          zIndex: 2,
          borderRadius: "0px !important",
        },
      }}
      ModalProps={{
        BackdropProps: {
          style: {
            backgroundColor: "transparent",
            borderRadius: "0px !important",
          },
        },
      }}
    >
      <Box display="flex">
        <Divider orientation="vertical" />
        <Box sx={{ padding: "16px", overflow: "hidden" }}>
          <CustomEvalsForm onClose={onClose} showTest {...rest} />
        </Box>
      </Box>
    </SideDrawer>
  );
};

export default CustomEvalsFormDrawer;

CustomEvalsFormDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
};
