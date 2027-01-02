import { Box, Button, useTheme } from "@mui/material";
import React from "react";
import EmptyState from "src/components/empty-state";
import { ShowComponent } from "src/components/show";
import { AudioPlaybackProvider } from "../../../components/custom-audio/context-provider/AudioPlaybackContext";
import PromptContainer from "./PromptContainer";
import WorkbenchProvider from "./WorkbenchProvider";
import VersionHistoryDrawer from "./VersionHistory/VersionHistoryDrawer";
import { usePromptWorkbenchContext } from "./WorkbenchContext";
import CompareContainer from "./Compare/CompareContainer";
import LoadingTemplate from "../LoadingTemplate";
import { useLocation } from "react-router";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

const WorkbenchContainers = () => {
  const { selectedVersions, loadingPrompt, promptAccessState } =
    usePromptWorkbenchContext();
  const location = useLocation();

  const isSingleVersion = selectedVersions?.length <= 1;

  if (loadingPrompt && location?.state?.fromOption === "use-template") {
    return <LoadingTemplate />;
  }
  if (promptAccessState === "no_saved_version") {
    return (
      <Box
        sx={{
          width: "100%",
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <EmptyState
          icon="solar:document-text-linear"
          title="This prompt has no saved version yet"
          description="A workspace editor needs to save a version before viewers can open this prompt."
        />
      </Box>
    );
  }
  if (promptAccessState === "forbidden") {
    return (
      <Box
        sx={{
          width: "100%",
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <EmptyState
          icon="solar:lock-linear"
          title="You don't have access to this prompt"
          description="Ask a workspace admin if you think you should be able to view it."
        />
      </Box>
    );
  }
  if (promptAccessState === "not_found") {
    return (
      <Box
        sx={{
          width: "100%",
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <EmptyState
          icon="solar:document-text-linear"
          title="Prompt not found"
          description="It may have been deleted, or it may belong to another workspace."
          action={
            <Button
              component={RouterLink}
              href={paths.dashboard.workbench}
              variant="outlined"
              size="small"
            >
              Back to Prompts
            </Button>
          }
        />
      </Box>
    );
  }
  return (
    <>
      <AudioPlaybackProvider>
        <ShowComponent condition={isSingleVersion}>
          <PromptContainer />
        </ShowComponent>
        <ShowComponent condition={selectedVersions?.length > 1}>
          <CompareContainer />
        </ShowComponent>
      </AudioPlaybackProvider>
    </>
  );
};

const CreatePrompt = () => {
  const theme = useTheme();

  return (
    <WorkbenchProvider>
      <Box
        height={"100%"}
        sx={{
          backgroundColor: "background.paper",
          display: "flex",
          flexDirection: "column",
          gap: theme.spacing(3),
        }}
      >
        <Box
          height={"100%"}
          sx={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "flex-start",
            gap: theme.spacing(2),
            flexDirection: "column",
          }}
        >
          <WorkbenchContainers />
          <Box sx={{ padding: 2 }}>
            <VersionHistoryDrawer />
          </Box>
        </Box>
      </Box>
    </WorkbenchProvider>
  );
};

export default CreatePrompt;
