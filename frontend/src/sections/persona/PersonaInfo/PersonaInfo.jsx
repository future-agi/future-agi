import React from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { AGENT_TYPES } from "src/sections/agents/constants";
import PersonaInfoPanel from "./PersonaInfoPanel";
import {
  getBasicInfoRows,
  getBehaviourRows,
  getChatRows,
  getConversationRows,
} from "./personaInfoRows";

const PersonaInfo = ({ persona, onClose, onUseInEnvironment }) => {
  const isChat = persona?.simulationType === AGENT_TYPES.CHAT;
  const isVoice = persona?.simulationType === AGENT_TYPES.VOICE;
  const basicInfoRows = getBasicInfoRows(persona);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{
          pl: 2,
          pr: onClose ? 2 : 6,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          component="h2"
          typography="m1"
          fontWeight="fontWeightSemiBold"
          color="text.primary"
          sx={{ flex: 1 }}
        >
          Persona info
        </Typography>
        {onClose ? (
          <IconButton size="small" aria-label="Close" onClick={onClose}>
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        ) : null}
      </Stack>

      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          overflowY: "auto",
          p: 2,
          display: "flex",
          flexDirection: "column",
          gap: 2,
        }}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
          <Typography
            typography="m3"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            {persona?.name}
          </Typography>
          {persona?.description ? (
            <Typography typography="s1" color="text.secondary">
              {persona.description}
            </Typography>
          ) : null}
        </Box>

        {basicInfoRows.length > 0 ? (
          <PersonaInfoPanel
            title="Basic info"
            rows={basicInfoRows}
            testId="persona-info-basic"
          />
        ) : null}
        <PersonaInfoPanel
          title="Behavioural settings"
          rows={getBehaviourRows(persona)}
          emptyText="None added"
          testId="persona-info-behaviour"
        />
        {isVoice ? (
          <PersonaInfoPanel
            title="Conversation settings"
            rows={getConversationRows(persona)}
            emptyText="None added"
            testId="persona-info-conversation"
          />
        ) : null}
        {isChat ? (
          <PersonaInfoPanel
            title="Chat settings"
            rows={getChatRows(persona)}
            emptyText="None added"
            testId="persona-info-chat"
          />
        ) : null}
      </Box>

      {onUseInEnvironment && persona?.id ? (
        <Stack
          direction="row"
          justifyContent="flex-end"
          sx={{
            px: 2,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Button
            variant="contained"
            color="primary"
            size="small"
            startIcon={<Iconify icon="solar:play-linear" width={16} />}
            onClick={() => onUseInEnvironment(persona)}
          >
            Use in environment
          </Button>
        </Stack>
      ) : null}
    </Box>
  );
};

PersonaInfo.propTypes = {
  persona: PropTypes.object,
  onClose: PropTypes.func,
  onUseInEnvironment: PropTypes.func,
};

export default PersonaInfo;
