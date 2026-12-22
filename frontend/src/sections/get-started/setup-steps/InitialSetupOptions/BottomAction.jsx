import { Box, Button, Divider, Stack } from "@mui/material";
import PropTypes from "prop-types";
import React, { useMemo } from "react";
import { useNavigate } from "react-router";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";
import { getNextStepLabel, menuesConstant } from "../../constant";

const BottomAction = ({ currentLabel, setCurrentLabel }) => {
  const navigate = useNavigate();
  const stepKey = menuesConstant.keySelector[currentLabel] || currentLabel;
  const nextLabel = getNextStepLabel(currentLabel);

  const currentAction = useMemo(() => {
    const goNext = () => {
      trackPostHogEvent("get_started_cta_clicked", {
        step: stepKey,
        cta: "next",
      });
      setCurrentLabel(nextLabel);
    };

    switch (currentLabel) {
      case "SetupObsabilityInApplication":
        return {
          secondaryText: "Go to observe",
          secondaryAction: () => {
            trackPostHogEvent("get_started_cta_clicked", {
              step: stepKey,
              cta: "view_trace",
            });
            navigate("/dashboard/observe");
          },
          buttonText: "Next",
          buttonAction: goNext,
        };
      case "createFirstDataset":
      case "createFirstEvaluation":
      case "addKeys":
        return {
          buttonText: "Next",
          buttonAction: goNext,
        };
      case "RunFirstExperiment":
        return {
          secondaryText: "Go to experiments",
          secondaryAction: () => navigate("/dashboard/develop"),
          buttonText: "Next",
          buttonAction: goNext,
        };
      case "inviteTeamMembers":
        return {
          buttonText: "Complete the setup",
          buttonAction: () => setCurrentLabel("completed"),
        };
      default:
        return {
          buttonText: "",
          buttonAction: () => {},
        };
    }
  }, [currentLabel, navigate, nextLabel, setCurrentLabel, stepKey]);

  return (
    <Box sx={{ bgcolor: "background.paper" }}>
      <Divider orientation="horizontal" />
      <Box
        px={2}
        py={1.5}
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          alignItems: "center",
          height: "100%",
        }}
      >
        <Stack direction="row" spacing={1} alignItems="center">
          {currentAction.secondaryText && (
            <Button
              color="primary"
              variant="outlined"
              onClick={currentAction.secondaryAction}
            >
              {currentAction.secondaryText}
            </Button>
          )}
          <Button
            color="primary"
            variant="contained"
            onClick={currentAction.buttonAction}
            sx={{ minWidth: 120 }}
          >
            {currentAction?.buttonText}
          </Button>
        </Stack>
      </Box>
    </Box>
  );
};

export default BottomAction;

BottomAction.propTypes = {
  setCurrentLabel: PropTypes.func,
  currentLabel: PropTypes.string,
};
