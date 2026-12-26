import React, { forwardRef, useEffect, useMemo, useRef, useState } from "react";
import { Box, Popper, Typography } from "@mui/material";
import PropTypes from "prop-types";
import { getPopperDimensions } from "src/sections/develop-detail/DataTab/DoubleClickEditCell/editHelper";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { useNavigate } from "react-router";

import { createDraftPayload, PROMPT_START } from "../constant";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

const menuItemProps = {
  display: "flex",
  flexDirection: "column",
  justifyContent: "center",
  height: "26px",
  p: "4px",
};

const ShowPromptsComponents = forwardRef(({ open, onClose, id }, ref) => {
  const [position, setPosition] = useState();
  const popperRef = useRef(null);
  const navigate = useNavigate();

  const fieldWidth = useMemo(() => {
    return ref?.current?.offsetWidth
      ? ref?.current?.offsetWidth
      : position?.width;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, ref, position]);

  useEffect(() => {
    if (popperRef) {
      setPosition(getPopperDimensions);
    }
  }, [popperRef]);

  useEffect(() => {
    function handleClickOutside(event) {
      if (popperRef?.current && !popperRef?.current?.contains(event.target)) {
        onClose();
      }
    }

    document.addEventListener("mousedown", handleClickOutside);
    return () => {
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [popperRef, open, onClose]);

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
      trackEvent(Events.promptCreateClicked, {
        [PropertyName.click]: true,
      });
      navigate(
        `/dashboard/workbench/create/${data?.data?.result?.root_template}`,
        fromOption ? { state: { fromOption } } : undefined,
      );
    },
  });

  // Every row creates a draft and opens the editor on it; Generate and
  // Improve also ask the editor to open their window.
  const disabled =
    isLoadingCreate || !RolePermission.PROMPTS[PERMISSIONS.CREATE][role];
  const prompts = [
    { title: "Write a prompt from scratch", fromOption: undefined },
    { title: "Generate a prompt", fromOption: PROMPT_START.GENERATE },
    { title: "Improve an existing prompt", fromOption: PROMPT_START.IMPROVE },
  ];

  return (
    <Popper
      id={id}
      anchorEl={ref?.current}
      open={open}
      ref={popperRef}
      placement="bottom-end"
      modifiers={modifier}
      onClick={(e) => e.stopPropagation()}
    >
      <Box
        sx={{
          maxHeight: position?.height,
          minWidth: fieldWidth,
          bgcolor: "background.paper",
          border: "1px solid",
          borderColor: "divider",
          p: "8px",
          top: "2px",
          overflowY: "auto",
          borderRadius: "4px",
          position: "relative",
        }}
      >
        <Box display={"flex"} flexDirection={"column"} gap={0.5}>
          {prompts.map((item, index) => (
            <Box
              key={index}
              sx={{
                ...menuItemProps,
                cursor: disabled ? "not-allowed" : "pointer",
                whiteSpace: "nowrap",
              }}
              aria-disabled={disabled || undefined}
              onClick={
                disabled ? undefined : () => createDraft(item.fromOption)
              }
            >
              <Typography
                variant="s2"
                fontWeight={"fontWeightRegular"}
                color={disabled ? "text.disabled" : "text.primary"}
              >
                {isLoadingCreate && startedWith === item.fromOption
                  ? "Creating..."
                  : item.title}
              </Typography>
            </Box>
          ))}
        </Box>
      </Box>
    </Popper>
  );
});

export default ShowPromptsComponents;

ShowPromptsComponents.displayName = "ShowPromptsComponents";

ShowPromptsComponents.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  id: PropTypes.string,
};

const modifier = [
  {
    name: "flip",
    enabled: true,
    options: {
      altBoundary: true,
      rootBoundary: "document",
    },
  },
  {
    name: "preventOverflow",
    enabled: true,
    options: {
      altAxis: true,
      altBoundary: true,
      tether: true,
      rootBoundary: "document",
    },
  },
];
