import React, { useCallback } from "react";
import {
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import PropTypes from "prop-types";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import SvgColor from "src/components/svg-color";
import { PROMPT_START } from "src/sections/workbench/constant";
import { CREATE_PROMPT_OPTIONS } from "../common";
import { useNavigate, useParams } from "react-router";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { usePromptStore } from "../store/usePromptStore";

function PromptItem({ name, desc, icon, onClick }) {
  const theme = useTheme();
  return (
    <Stack
      component={"div"}
      onClick={onClick}
      sx={{
        padding: theme.spacing(2, 1.5),
        bgcolor: "background.default",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        cursor: "pointer",
        "&:hover": {
          bgcolor: "background.neutral",
        },
      }}
      direction={"row"}
      justifyContent={"space-between"}
      alignItems={"center"}
    >
      <Stack>
        <Typography
          variant="m3"
          fontWeight={"fontWeightMedium"}
          color={"text.primary"}
        >
          {name}
        </Typography>
        <Typography
          variant="s2"
          fontWeight={"fontWeightRegular"}
          color={"text.primary"}
        >
          {desc}
        </Typography>
      </Stack>
      <SvgColor
        src={icon}
        sx={{
          color: "text.secondary",
          height: 27,
          width: 27,
        }}
      />
    </Stack>
  );
}

PromptItem.propTypes = {
  name: PropTypes.string,
  desc: PropTypes.string,
  icon: PropTypes.string,
  onClick: PropTypes.func,
};

export default function CreateNewPrompt({ open, onClose, isLoading }) {
  const theme = useTheme();
  const { folder } = useParams();
  const navigate = useNavigate();
  const { setSelectTemplateDrawerOpen, selectTemplateDrawerOpen } =
    usePromptStore();

  // Open an unsaved local prompt workspace without eagerly POSTing create-draft.
  // The backend draft is created lazily on the user's first edit, rename, save,
  // or run inside WorkbenchProvider so leaving without edits creates zero drafts.
  const handleOpenLazyDraft = useCallback(
    (itemId) => {
      if (!folder) return;
      trackEvent(Events.promptCreateClicked, {
        [PropertyName.click]: true,
      });
      navigate("/dashboard/workbench/create/new", {
        state: {
          fromOption: itemId,
          ...(folder !== "all" && folder !== "my-templates"
            ? { promptFolder: folder }
            : {}),
        },
      });
      onClose();
      setSelectTemplateDrawerOpen(false);
    },
    [folder, navigate, onClose, setSelectTemplateDrawerOpen],
  );

  const handleAction = (itemId) => {
    trackEvent(Events.promptNewPromptModeSelected, {
      [PropertyName.type]: itemId,
    });
    switch (itemId) {
      case PROMPT_START.GENERATE:
      case PROMPT_START.IMPROVE:
      case "start_from_scratch":
        handleOpenLazyDraft(itemId);
        break;
      case "start_with_template":
        onClose();
        setSelectTemplateDrawerOpen(true);
        break;
      default:
        break;
    }
  };

  return (
    <ClosableDialog
      open={open}
      onClose={isLoading ? undefined : onClose}
      PaperProps={{
        sx: {
          width: "560px",
          borderRadius: theme.spacing(1),
          padding: theme.spacing(2),
          display: "flex",
          flexDirection: "column",
          gap: theme.spacing(2),
        },
      }}
    >
      <DialogTitle sx={{ padding: 0, lineHeight: 0 }}>
        <Typography
          typography={"m3"}
          color={"text.primary"}
          fontWeight={"fontWeightSemiBold"}
        >
          Create a new prompt
        </Typography>
      </DialogTitle>
      <DialogContent sx={{ padding: 0, lineHeight: 0 }}>
        <Stack direction={"column"} gap={1.5}>
          {CREATE_PROMPT_OPTIONS.filter((option) => {
            if (
              option?.id === "start_with_template" &&
              selectTemplateDrawerOpen
            ) {
              return false;
            }
            return true;
          }).map((option, index) => (
            <PromptItem
              key={index}
              desc={option.desc}
              icon={option.icon}
              name={option.name}
              onClick={() => handleAction(option.id)}
            />
          ))}
        </Stack>
      </DialogContent>
    </ClosableDialog>
  );
}

CreateNewPrompt.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  isLoading: PropTypes.bool,
};
