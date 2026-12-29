import {
  Box,
  Button,
  Divider,
  Grid,
  Typography,
  ButtonBase,
} from "@mui/material";
import React, { useState } from "react";
import {
  createAgentDefinitionSchema,
  defaultAgentDefinitionValues,
  stepFields,
} from "./agentDefinitionSchema";
import {
  buildAgentDefinitionPayload,
  NEW_AGENT,
} from "./agentDefinitionPayload";
import { FormProvider, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import {
  getAgentDefinitionCreationErrorMessage,
  useCreateAgentDefinition,
} from "src/api/agent-definition/agent-definition-version";
import { useNavigate } from "react-router";
import { paths } from "src/routes/paths";
import { useSnackbar } from "notistack";
import SvgColor from "src/components/svg-color";
import StepsTracker from "./CreateNewAgent/StepsTracker";
import NextStepButton from "./CreateNewAgent/NextStepButton";
import AgentConfigurationStep from "./CreateNewAgent/AgentConfigurationStep/AgentConfigurationStep";
import AgentBasicInfoStepRightSection from "./CreateNewAgent/AgentBasicInfoStep/AgentBasicInfoStepRightSection";
import AgentBasicInfoStep from "./CreateNewAgent/AgentBasicInfoStep/AgentBasicInfoStep";
import AgentConfigurationStepRightSection from "./CreateNewAgent/AgentConfigurationStep/AgentConfigurationStepRightSection";
import AgentBehaviourStepRightSection from "./CreateNewAgent/AgentBehaviourStep/AgentBehaviourStepRightSection";
import AgentBehaviourStep from "./CreateNewAgent/AgentBehaviourStep/AgentBehaviourStep";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { agentDefinitionEventFields } from "./agentDefinitionEventFields";

const CreateNewAgentDefinitionView = () => {
  const { canCreate } = useSimulationAccess();
  const [currentStep, setCurrentStep] = useState(0);
  const [validatedSteps, setValidatedSteps] = useState([false, false, false]);
  const methods = useForm({
    mode: "onSubmit",
    resolver: zodResolver(createAgentDefinitionSchema(), undefined, {
      mode: "async",
    }),
    defaultValues: defaultAgentDefinitionValues,
  });
  const {
    control,
    handleSubmit,
    getValues,
    formState: { errors, isSubmitting },
    trigger,
  } = methods;

  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  const create = useCreateAgentDefinition({
    networkMode: "always",
    onSuccess: (response) =>
      enqueueSnackbar(response.data?.message || "Agent created successfully!", {
        variant: "success",
      }),
    onError: (error) =>
      enqueueSnackbar(getAgentDefinitionCreationErrorMessage(error), {
        variant: "error",
      }),
  });

  const handleNext = async () => {
    // @ts-ignore
    const valid = await trigger(stepFields[currentStep]);
    setValidatedSteps((steps) =>
      steps.map((validated, index) =>
        index === currentStep ? valid : validated,
      ),
    );

    if (valid) setCurrentStep(currentStep + 1);
  };

  const onSubmit = (data) => {
    const payload = buildAgentDefinitionPayload(data, { rules: NEW_AGENT });

    trackEvent(Events.createAgentDefClicked, {
      [PropertyName.formFields]: agentDefinitionEventFields(payload),
    });

    create.mutate(payload, {
      onSuccess: (response) => {
        const newAgentDefId = response?.data?.agent?.id;
        navigate(
          `${paths.dashboard.simulate.agentDefinition}/${newAgentDefId}`,
          {
            state: {
              newAgent: true,
              agentDefinitionId: newAgentDefId,
            },
          },
        );
      },
    });
  };

  const isLastStep = currentStep === stepFields.length - 1;
  return (
    <>
      <Box sx={{ backgroundColor: "background.paper" }}>
        <Box p={2}>
          <Box
            sx={{
              display: "flex",
              gap: "12px",
            }}
          >
            <ButtonBase
              onClick={() => {
                navigate(paths.dashboard.simulate.agentDefinition);
              }}
              sx={{
                typography: "m3",
                fontWeight: "fontWeightMedium",
                color: "text.disabled",
              }}
            >
              All Agent Definitions
            </ButtonBase>
            <SvgColor src="/assets/icons/custom/lucide--chevron-right.svg" />
            <Typography typography="m3" fontWeight="fontWeightMedium">
              Create new agent definition
            </Typography>
          </Box>
        </Box>
        <Divider sx={{ borderColor: "divider" }} />
      </Box>
      <Box
        sx={{
          height: "calc(100vh - 60px)",
          overflow: "hidden",
        }}
      >
        <Grid container height="100%">
          {/* LEFT SECTION (7 parts) */}
          <Grid
            item
            xs={7}
            sx={{
              backgroundColor: "background.paper",
              display: "flex",
              flexDirection: "column",
              height: "100%",
              borderRight: "1px solid",
              borderColor: "divider",
              minHeight: 0,
            }}
          >
            {/* StepsTracker */}
            <Box p={2}>
              <StepsTracker
                currentStep={currentStep}
                validatedSteps={validatedSteps}
                onStepChange={setCurrentStep}
              />
            </Box>

            {/* Main scrollable content */}
            <Box
              flexGrow={1} // takes remaining space
              mt={2}
              p={2}
              sx={{
                overflow: "auto",
                "&::-webkit-scrollbar": { width: "6px" },
                "&::-webkit-scrollbar-thumb": {
                  backgroundColor: "border.strong",
                  borderRadius: "4px",
                },
                "&::-webkit-scrollbar-track": {
                  backgroundColor: "transparent",
                },
              }}
            >
              <FormProvider {...methods}>
                {currentStep === 0 && <AgentBasicInfoStep control={control} />}
                {currentStep === 1 && (
                  <AgentConfigurationStep
                    control={control}
                    getValues={getValues}
                  />
                )}
                {currentStep === 2 && (
                  <AgentBehaviourStep
                    control={control}
                    errors={errors}
                    trigger={trigger}
                  />
                )}
              </FormProvider>
            </Box>

            {/* Footer Buttons */}
            <Box
              mb={1.5}
              p={2}
              display="flex"
              justifyContent="space-between"
              borderTop="1px solid"
              borderColor="divider"
              flexShrink={0}
            >
              <Button
                startIcon={
                  <Iconify
                    icon="solar:alt-arrow-left-linear"
                    width={14}
                    height={14}
                    color={"text.primary"}
                  />
                }
                onClick={() => setCurrentStep(currentStep - 1)}
                disabled={currentStep === 0}
                variant="outlined"
                sx={{
                  color: "text.primary",
                  borderColor: "action.selected",
                }}
              >
                Back
              </Button>

              {!isLastStep ? (
                <NextStepButton
                  control={control}
                  step={currentStep}
                  onNext={handleNext}
                />
              ) : (
                <LoadingButton
                  endIcon={
                    <Iconify
                      icon="solar:alt-arrow-right-linear"
                      width={14}
                      height={14}
                    />
                  }
                  onClick={handleSubmit(onSubmit)}
                  variant="contained"
                  loading={isSubmitting || create.isPending}
                  disabled={!canCreate}
                  color="primary"
                >
                  Create agent definition
                </LoadingButton>
              )}
            </Box>
          </Grid>

          {/* RIGHT SECTION (5 parts) */}
          <Grid
            item
            xs={5}
            sx={{
              backgroundColor: "background.paper",
              overflow: "auto",
              p: 2,
            }}
          >
            <Box>
              {currentStep === 0 && <AgentBasicInfoStepRightSection />}
              {currentStep === 1 && (
                <AgentConfigurationStepRightSection
                  control={control}
                  getValues={getValues}
                />
              )}
              {currentStep === 2 && (
                <AgentBehaviourStepRightSection control={control} />
              )}
            </Box>
          </Grid>
        </Grid>
      </Box>
    </>
  );
};

export default CreateNewAgentDefinitionView;
