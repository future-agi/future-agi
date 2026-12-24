import Box from "@mui/material/Box/Box";
import React from "react";
import InitialSetup from "./InitialSetup";
import { Divider } from "@mui/material";
import InitialSetupOptions from "./InitialSetupOptions/InitialSetupOptions";
import PropTypes from "prop-types";

const SetupStepsView = ({
  setShowDemoModal,
  data,
  setCurrentLabel,
  currentLabel,
  refetchChecks,
}) => {
  return (
    <Box
      sx={{
        width: "100%",
        minHeight: "480px",
        // The page is a column of fixed height: without this the step box is
        // squeezed to its minimum and a step's own button falls below it.
        flexShrink: 0,
        // mt:'24px',
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "background.neutral",
        display: "flex",
        // On a phone the step list sits above the open step, each the full
        // width; side by side the open step was squeezed to a word a line.
        flexDirection: { xs: "column", md: "row" },
        // gap: "5px",
      }}
    >
      <InitialSetup
        currentLabel={currentLabel}
        setCurrentLabel={setCurrentLabel}
        setShowDemoModal={setShowDemoModal}
        data={data}
      />
      <Divider
        orientation="vertical"
        flexItem
        sx={{
          borderBottomWidth: { xs: "thin", md: 0 },
          borderRightWidth: { xs: 0, md: "thin" },
        }}
      />
      <InitialSetupOptions
        currentLabel={currentLabel}
        setCurrentLabel={setCurrentLabel}
        data={data}
        refetchChecks={refetchChecks}
      />
    </Box>
  );
};

export default SetupStepsView;

SetupStepsView.propTypes = {
  setShowDemoModal: PropTypes.func,
  data: PropTypes.object,
  setCurrentLabel: PropTypes.func,
  currentLabel: PropTypes.string,
  refetchChecks: PropTypes.func,
};
