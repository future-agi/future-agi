import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Box } from "@mui/material";

import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import { LiveParticipantsContext } from "./LiveParticipantsContext";
import LiveParticipantsStrip from "./LiveParticipantsStrip";
import { LIVE_PARTICIPANT_STRIP_VARIANT } from "./participants.constants";
import { deriveLiveParticipantsModel } from "./participants.utils";

export function LiveParticipantsWrapper({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  stageType = null,
  participants = null,
  defaultSequenceOpen = false,
  children = null,
}) {
  const [selectedParticipantId, setSelectedParticipantId] = useState(null);
  const [jumpTarget, setJumpTarget] = useState(null);
  const jumpNonceRef = useRef(0);

  const trialKey = trial?.call_execution_id || trial?.scenario_key || "";
  useEffect(() => {
    setSelectedParticipantId(null);
    setJumpTarget(null);
  }, [trialKey]);

  const model = useMemo(
    () =>
      deriveLiveParticipantsModel({
        run,
        trial,
        evidence,
        isLive,
        participants,
      }),
    [run, trial, evidence, isLive, participants],
  );

  const handleJumpToTurn = useCallback((stepLocation) => {
    setSelectedParticipantId(null);
    jumpNonceRef.current += 1;
    setJumpTarget({
      turn: stepLocation?.turn ?? null,
      at: stepLocation?.at ?? null,
      sourceTurnIndex:
        typeof stepLocation?.sourceTurnIndex === "number"
          ? stepLocation.sourceTurnIndex
          : null,
      nonce: jumpNonceRef.current,
    });
  }, []);

  const contextValue = useMemo(
    () => ({
      hosted: model.shouldShow,
      selectedParticipantId: model.shouldShow ? selectedParticipantId : null,
      onSelectParticipant: setSelectedParticipantId,
      jumpTarget,
      onJumpToTurn: handleJumpToTurn,
    }),
    [model.shouldShow, selectedParticipantId, jumpTarget, handleJumpToTurn],
  );

  const stripVariant =
    stageType === LIVE_STAGE_TYPE.CALL && !model.hasMultipleChannels
      ? LIVE_PARTICIPANT_STRIP_VARIANT.COMPACT
      : LIVE_PARTICIPANT_STRIP_VARIANT.FULL;

  return (
    <LiveParticipantsContext.Provider value={contextValue}>
      <Box
        data-testid="live-participants-wrapper"
        sx={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <LiveParticipantsStrip
          run={run}
          trial={trial}
          evidence={evidence}
          isLive={isLive}
          participants={participants}
          variant={stripVariant}
          selectedParticipantId={selectedParticipantId}
          onSelectParticipant={setSelectedParticipantId}
          onJumpToTurn={handleJumpToTurn}
          defaultSequenceOpen={defaultSequenceOpen}
        />
        {children}
      </Box>
    </LiveParticipantsContext.Provider>
  );
}

LiveParticipantsWrapper.propTypes = {
  run: PropTypes.object,
  trial: PropTypes.object,
  evidence: PropTypes.object,
  isLive: PropTypes.bool,
  stageType: PropTypes.string,
  participants: PropTypes.arrayOf(PropTypes.object),
  defaultSequenceOpen: PropTypes.bool,
  children: PropTypes.node,
};

export default LiveParticipantsWrapper;
