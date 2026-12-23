import PropTypes from "prop-types";
import React from "react";
import { agentDefinitionSections } from "../helper";
import { Box, Stack, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";

const StepsTracker = ({ currentStep, validatedSteps, onStepChange }) => {
  return (
    <Stack
      direction="row"
      alignItems="center"
      sx={{
        flexWrap: "wrap",
        backgroundColor: "background.paper",
        borderRadius: 2,
        gap: 3,
      }}
    >
      {agentDefinitionSections.map((section, index) => {
        const isActive = currentStep === index;
        const isValidated = validatedSteps[index];

        return (
          <Box
            key={section.id}
            display="flex"
            alignItems="center"
            gap={2}
            sx={{
              flexShrink: 0,
              cursor:
                isValidated || index === currentStep ? "pointer" : "default",
              opacity: isValidated || index === currentStep ? 1 : 0.5,
            }}
            onClick={() => {
              if (isValidated || index === currentStep) onStepChange(index);
            }}
          >
            {/* Step Number or Check */}
            <Box
              sx={{
                width: 32,
                height: 32,
                borderRadius: "50%",
                border: isValidated ? "none" : "1px solid",
                borderColor: isActive
                  ? "text.primary"
                  : "text.disabled !important",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                fontWeight: "fontWeightMedium",
                transition: "all 0.2s ease",
                backgroundColor: isValidated
                  ? "status.success.solid"
                  : "transparent",
              }}
            >
              {isValidated ? (
                <SvgColor
                  src="/assets/icons/ic_check.svg"
                  sx={{ width: 22, height: 22, color: "common.white" }}
                />
              ) : (
                index + 1
              )}
            </Box>

            {/* Step Title */}
            <Typography
              typography="m3"
              fontWeight="fontWeightMedium"
              color={
                isActive || isValidated
                  ? "text.primary"
                  : "text.disabled !important"
              }
            >
              {section.title}
            </Typography>

            {/* Connector */}
            {index < agentDefinitionSections.length - 1 && (
              <SvgColor
                src="/assets/icons/navbar/ic_nav_close_toggle.svg"
                sx={{
                  height: 23,
                  width: 23,
                  transition: "opacity 0.2s ease",
                  opacity:
                    currentStep === index || validatedSteps[index] ? 1 : 0.3,
                }}
              />
            )}
          </Box>
        );
      })}
    </Stack>
  );
};

StepsTracker.propTypes = {
  currentStep: PropTypes.number.isRequired,
  validatedSteps: PropTypes.arrayOf(PropTypes.bool).isRequired,
  onStepChange: PropTypes.func.isRequired,
};

export default StepsTracker;
