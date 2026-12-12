import React, { useMemo, useState } from "react";
import { Box, Button, Divider, Stack, useTheme } from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import PageHeader from "src/components/page-header";
import { useParams } from "react-router";
import { usePromptStore } from "./store/usePromptStore";
import ActionBar from "./components/ActionBar";
import FolderListView from "./components/FolderListView";
import { ROOT_ROUTES } from "./common";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "../../utils/axios";
import { useDebounce } from "../../hooks/use-debounce";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import SvgColor from "src/components/svg-color";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

export default function FolderView() {
  const { folder } = useParams();
  const isMain = !ROOT_ROUTES.includes(folder);
  const theme = useTheme();
  const { role } = useAuthContext();
  const {
    searchQuery,
    onSearchQueryChange,
    setNewPromptModal,
    setSelectTemplateDrawerOpen,
  } = usePromptStore();
  const debouncedSearchQuery = useDebounce(searchQuery, 300);

  const [sortConfig, setSortConfig] = useState({
    field: "updated_at",
    direction: "desc",
  });

  const { data: folders } = useQuery({
    queryKey: ["prompt-folders"],
    queryFn: () => axios.get(endpoints.develop.runPrompt.promptFolder),
    select: (d) => (Array.isArray(d.data?.result) ? d.data.result : []),
    enabled: false,
  });

  const selectedFolder = useMemo(() => {
    return Array.isArray(folders)
      ? folders.find((f) => f?.id === folder)
      : undefined;
  }, [folders, folder]);

  const placeholder = useMemo(() => {
    if (folder === "my-templates") {
      return "Search in templates";
    } else {
      return "Search in prompts";
    }
  }, [folder]);

  const handleUseTemplate = () => {
    trackEvent(Events.promptUseTemplateClicked, {
      [PropertyName.click]: true,
    });
    setSelectTemplateDrawerOpen(true);
  };

  const handleCreateTemplate = () => {
    trackEvent(Events.promptCreateClicked, {
      [PropertyName.click]: true,
    });
    setNewPromptModal(true);
  };

  const pageTitle = useMemo(() => {
    if (selectedFolder?.name) return selectedFolder.name;
    if (folder === "my-templates") return "My Templates";
    return "Prompts";
  }, [selectedFolder, folder]);

  return (
    <Box
      sx={{
        flex: 1,
        paddingY: theme.spacing(2),
        height: "100%",
        backgroundColor: "background.paper",
        position: "relative",
      }}
    >
      <Box sx={{ px: 2 }}>
        <PageHeader title={pageTitle} />
      </Box>
      <Stack
        sx={{
          p: theme.spacing(2),
          pt: 0,
          // Below the field's floor the button group moves to its
          // own row, so Create prompt is never cut at the right edge.
          flexWrap: "wrap",
        }}
        display={"flex"}
        direction={"row"}
        alignItems={"center"}
        justifyContent={"space-between"}
        gap={2}
      >
        <FormSearchField
          placeholder={placeholder}
          // The field gives way first (one row at 1024 px);
          // the buttons themselves never wrap.
          sx={{
            minWidth: "160px",
            flexGrow: 1,
            flexShrink: 1,
            flexBasis: "160px",
          }}
          searchQuery={searchQuery}
          onChange={(e) => onSearchQueryChange(e.target.value)}
        />

        <Stack
          sx={{
            ml: "auto",
            // When the three buttons do not fit on one row (a
            // phone), they wrap onto another row, right-aligned; each label
            // stays on one line.
            minWidth: 0,
            maxWidth: "100%",
            flexWrap: "wrap",
            justifyContent: "flex-end",
            rowGap: 1,
            "& .MuiButton-root": { whiteSpace: "nowrap", flexShrink: 0 },
          }}
          direction={"row"}
          alignItems={"center"}
          gap={theme.spacing(2)}
        >
          <Button
            variant="outlined"
            size="medium"
            sx={{
              color: "text.primary",
              borderColor: "divider",
            }}
            startIcon={<SvgColor src="/assets/icons/ic_docs_single.svg" />}
            component="a"
            href="https://docs.futureagi.com/docs/prompt/"
            target="_blank"
          >
            View Docs
          </Button>
          <Button
            onClick={handleUseTemplate}
            color="primary"
            variant="outlined"
            disabled={!RolePermission.PROMPTS[PERMISSIONS.CREATE][role]}
          >
            Use template
          </Button>
          <Button
            onClick={handleCreateTemplate}
            variant="contained"
            color="primary"
            disabled={!RolePermission.PROMPTS[PERMISSIONS.CREATE][role]}
          >
            Create prompt
          </Button>
        </Stack>
      </Stack>
      {!debouncedSearchQuery && (
        <>
          <Divider
            sx={{
              borderColor: "divider",
            }}
          />
          <ActionBar
            items={
              isMain
                ? [
                    {
                      id: folder,
                      name: selectedFolder?.name,
                    },
                  ]
                : []
            }
            sortConfig={sortConfig}
            setSortConfig={setSortConfig}
          />
        </>
      )}
      <Divider
        sx={{
          borderColor: "divider",
        }}
      />

      <FolderListView key={folder} sortConfig={sortConfig} />
    </Box>
  );
}
