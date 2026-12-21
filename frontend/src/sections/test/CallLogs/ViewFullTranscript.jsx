import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Typography,
} from "@mui/material";
import React from "react";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import _ from "lodash";
import ConversationCard from "../../test-detail/TestDetailDrawer/ConversationCard";
import { ShowComponent } from "../../../components/show";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { getContentMessage } from "./common";

const ViewFullTranscript = ({
  open,
  onClose,
  transcript,
  agentName,
  simulatorName,
  callType,
  simulationCallType,
}) => {
  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle sx={{ display: "flex", justifyContent: "space-between" }}>
        Call Transcript
        <IconButton onClick={onClose} aria-label="Close">
          <Iconify icon="solar:close-linear" width={14} height={14} />
        </IconButton>
      </DialogTitle>
      <DialogContent sx={{ maxHeight: 300, overflowY: "auto" }}>
        <Box
          sx={{
            borderRadius: 1,

            gap: 1.5,
            display: "flex",
            flexDirection: "column",
          }}
        >
          <ShowComponent condition={transcript?.length === 0}>
            <Typography typography="s1" fontWeight="fontWeightSemiBold">
              No transcript available
            </Typography>
          </ShowComponent>
          {transcript?.map((entry, index) => {
            if (!entry) return null;
            const {
              id,
              speaker_role: speakerRole,
              role,
              created_at: createdAtSnake,
              createdAt,
              end_time_seconds: endTimeSnake,
              endTimeSeconds,
              start_time_seconds: startTimeSnake,
              startTimeSeconds,
            } = entry;
            const resolvedRole = speakerRole ?? role;
            const content = getContentMessage(entry, simulationCallType);
            const startSec = startTimeSnake ?? startTimeSeconds;
            const endSec = endTimeSnake ?? endTimeSeconds;
            const duration =
              typeof startSec === "number" &&
              typeof endSec === "number" &&
              Number.isFinite(endSec - startSec)
                ? Math.floor((endSec - startSec) / 1000)
                : undefined;

            return (
              <ConversationCard
                key={id ?? index}
                role={resolvedRole}
                content={content}
                align={resolvedRole === "user" ? "flex-end" : "flex-start"}
                timeStamp={createdAtSnake ?? createdAt}
                duration={duration}
                agentName={agentName}
                simulatorName={simulatorName}
                callType={callType}
                simulationCallType={simulationCallType}
              />
            );
          })}
        </Box>
      </DialogContent>
      <DialogActions>
        <Button
          variant="outlined"
          size="small"
          onClick={onClose}
          sx={{ lineHeight: 1 }}
        >
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
};

ViewFullTranscript.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  transcript: PropTypes.array,
  agentName: PropTypes.string,
  simulatorName: PropTypes.string,
  callType: PropTypes.string,
  simulationCallType: PropTypes.string,
};

export default ViewFullTranscript;
