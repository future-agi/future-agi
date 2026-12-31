import { Box, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { PROMPT_ICON_MAPPER, PROMPT_ITEM_TYPES } from "../common";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "../../../utils/axios";
import { useNavigate, useParams } from "react-router";
import _ from "lodash";
import { Events, PropertyName, trackEvent } from "../../../utils/Mixpanel";

const NAMED_AGENTS = 5;

// What deleting it does to the Playground agents that use it.
const agentsNote = (agents) => {
  const names = agents.slice(0, NAMED_AGENTS).map((agent) => agent.name);
  const more = agents.length - names.length;
  return `Playground agents that use this prompt: ${names.join(", ")}${more > 0 ? ` and ${more} more` : ""}. A draft loses the step that uses it; saved versions keep the step and run the text saved in it.`;
};

const FOLDER_NOTE =
  "The prompts in this folder are deleted too. Playground agents that use them keep the step and run the text saved in it. To change such a step in a draft, save the agent first.";

export const DeleteItem = ({
  createdBy = null,
  id,
  open,
  onClose,
  type = PROMPT_ITEM_TYPES.FILE,
  name,
}) => {
  const queryClient = useQueryClient();
  const { folder } = useParams();
  const navigate = useNavigate();
  const { mutate, isPending: isDeleting } = useMutation({
    mutationFn: async (id) => {
      if (type === PROMPT_ITEM_TYPES.FILE) {
        const data = { ids: [id] };
        return axios.post(endpoints.develop.runPrompt.promptMultiDelete, data);
      } else if (type === PROMPT_ITEM_TYPES.TEMPLATE) {
        return axios.delete(endpoints.develop.runPrompt.promptTemplateId(id));
      } else {
        return axios.delete(endpoints.develop.runPrompt.promptFolderId(id));
      }
    },
    onSuccess: () => {
      onClose();
      if (type === PROMPT_ITEM_TYPES.FILE) {
        queryClient.invalidateQueries({
          queryKey: ["folder-items", folder],
        });
      } else if (type === PROMPT_ITEM_TYPES.TEMPLATE) {
        queryClient.invalidateQueries({
          queryKey: ["prompt-templates"],
        });
      } else {
        if (folder === id) {
          navigate("/dashboard/workbench/all");
        }
        queryClient.invalidateQueries({
          queryKey: ["prompt-folders"],
        });
        queryClient.invalidateQueries({
          queryKey: ["folder-items"],
        });
      }
    },
  });

  // Asked each time the dialog opens; Delete waits for the answer.
  const agents = useQuery({
    queryKey: ["prompt-agents", id],
    queryFn: async () => {
      const res = await axios.get(endpoints.develop.runPrompt.getPrompt(id));
      return res.data?.used_by_agents ?? [];
    },
    enabled: Boolean(open && id && type === PROMPT_ITEM_TYPES.FILE),
    staleTime: 0,
    meta: { errorHandled: true },
  });

  let note = null;
  if (type === PROMPT_ITEM_TYPES.FOLDER) note = FOLDER_NOTE;
  else if (agents.isFetching) note = "Checking which agents use this prompt…";
  else if (agents.isError)
    note =
      "Couldn't check which Playground agents use this prompt. A draft that uses it loses that step; saved versions keep it.";
  else if (agents.data?.length) note = agentsNote(agents.data);

  const handleDelete = () => {
    if (id) {
      trackEvent(Events.promptDeleteConfirmed, {
        [PropertyName.id]: id,
        [PropertyName.type]: type,
      });
      mutate(id);
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      title={`Delete ${_.toLower(type)}`}
      actionBtnTitle="Delete"
      subTitle={`Are you sure you want to delete this ${_.toLower(type)}?`}
      dialogActionSx={{
        "& button:last-of-type": {
          backgroundColor: "error.main",
          color: "common.white",
          "&:hover": {
            backgroundColor: "error.dark",
          },
        },
      }}
      onSubmit={handleDelete}
      isLoading={isDeleting}
      isValid={Boolean(id) && !agents.isFetching}
    >
      <Box
        sx={{
          borderStyle: "solid",
          borderWidth: "1px",
          borderColor: "divider",
          padding: "16px",
          borderRadius: "8px",
          display: "flex",
          flexDirection: "row",
          alignItems: "center",
          gap: "12px",
        }}
      >
        <Box
          sx={{
            height: 44,
            width: 44,
            bgcolor: "background.paper",
            display: "flex",
            justifyContent: "center",
            alignItems: "center",
          }}
        >
          <Box
            component="img"
            src={PROMPT_ICON_MAPPER[type] ?? PROMPT_ICON_MAPPER["PROMPT"]}
            sx={{
              height: 20,
              width: 20,
            }}
          />
        </Box>

        <Box sx={{ flex: 1 }}>
          <Typography fontSize={"14px"} fontWeight={500}>
            {name}
          </Typography>
          {createdBy && (
            <Typography fontSize={"11px"} fontWeight={400}>
              {`Created by ${createdBy}`}
            </Typography>
          )}
        </Box>
      </Box>
      {note && (
        <Typography
          role="status"
          variant="s1"
          color="text.primary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {note}
        </Typography>
      )}
    </ModalWrapper>
  );
};

DeleteItem.propTypes = {
  id: PropTypes.string,
  open: PropTypes.bool,
  onClose: PropTypes.func,
  name: PropTypes.string,
  type: PropTypes.string,
  createdBy: PropTypes.string,
};
