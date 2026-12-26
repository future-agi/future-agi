import React, { useMemo } from "react";
import { Box, Typography, useTheme } from "@mui/material";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router";
import LandingPageCard from "src/components/LandingPageCard/LandingPageCard";

import { createDraftPayload, PROMPT_START } from "./constant";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const WorkbenchLandingPage = () => {
  const theme = useTheme();
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const {
    mutate: createDraft,
    isPending: isLoadingCreate,
    variables: startedWith,
  } = useMutation({
    mutationFn: () =>
      axios.post(
        endpoints.develop.runPrompt.createPromptDraft,
        createDraftPayload,
      ),
    onSuccess: (data, fromOption) => {
      enqueueSnackbar("Prompt created successfully.", {
        variant: "success",
      });
      trackEvent(Events.promptCreateNewClicked, {
        [PropertyName.click]: true,
        [PropertyName.promptId]: data?.data?.result?.root_template,
      });
      navigate(
        `/dashboard/workbench/create/${data?.data?.result?.root_template}`,
        fromOption ? { state: { fromOption } } : undefined,
      );
    },
  });

  // Every card creates a draft and opens the editor on it; Generate and
  // Improve also ask the editor to open their window.
  const prompts = useMemo(() => {
    const disabled =
      isLoadingCreate || !RolePermission.PROMPTS[PERMISSIONS.CREATE][role];
    const card = (fromOption) => ({
      availableFeature: true,
      disabled,
      loading: isLoadingCreate && startedWith === fromOption,
      onClick: disabled ? undefined : () => createDraft(fromOption),
    });
    return [
      {
        image: "/assets/prompt/write-prompt.svg",
        title: "Write a prompt from scratch",
        description:
          "Start from scratch to create a clear, goal-oriented prompt tailored to your needs.",
        ...card(undefined),
      },
      {
        image: "/assets/prompt/generate-prompt.svg",
        title: "Generate a Prompt",
        description:
          "Start with a ready-made prompt template. Select an option and tailor it to fit your specific needs.",
        ...card(PROMPT_START.GENERATE),
      },
      {
        image: "/assets/prompt/improve-prompt.svg",
        title: "Improve an Existing Prompt",
        description:
          "Refine what you have to make your output clearer, smarter, and more effective.",
        ...card(PROMPT_START.IMPROVE),
      },
    ];
  }, [createDraft, isLoadingCreate, role, startedWith]);

  return (
    <Box
      padding={theme.spacing(2)}
      height={"100%"}
      sx={{
        backgroundColor: "background.paper",
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Box
        sx={{
          textAlign: "center",
          height: "100%",
          alignContent: "center",
        }}
      >
        <Box display={"flex"} flexDirection={"column"} gap={0.5}>
          <Typography
            variant="m1"
            fontWeight={"fontWeightSemiBold"}
            color="text.primary"
            sx={{ marginBottom: "4px" }}
          >
            Prompt Management
          </Typography>
          <Typography
            variant="s1"
            fontWeight={"fontWeightRegular"}
            sx={{ marginBottom: "24px", color: "text.disabled" }}
          >
            Generate a new prompt or improve an existing one to get better, more
            accurate results.
          </Typography>
        </Box>
        <Box
          display="flex"
          justifyContent="center"
          gap={theme.spacing(2)}
          flexWrap={"wrap"}
        >
          {prompts.map((item, index) => (
            <Box
              flex={1}
              key={index}
              onClick={item.onClick}
              sx={{ cursor: item.disabled ? "default" : "pointer" }}
            >
              <LandingPageCard
                title={item.title}
                description={item.description}
                image={item.image}
                showAction={true}
                {...item}
              />
            </Box>
          ))}
        </Box>
      </Box>
    </Box>
  );
};

export default WorkbenchLandingPage;
