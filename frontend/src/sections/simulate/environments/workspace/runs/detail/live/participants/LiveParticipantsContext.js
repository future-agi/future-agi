import { createContext, useContext } from "react";

const DEFAULT_HOST_CONTEXT = Object.freeze({
  hosted: false,
  selectedParticipantId: null,
  onSelectParticipant: null,
  jumpTarget: null,
  onJumpToTurn: null,
});

export const LiveParticipantsContext = createContext(DEFAULT_HOST_CONTEXT);

export function useLiveParticipantsHost() {
  return useContext(LiveParticipantsContext);
}
