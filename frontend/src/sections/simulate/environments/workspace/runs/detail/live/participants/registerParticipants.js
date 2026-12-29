import { registerParticipantsWrapper } from "../stageFor";
import LiveParticipantsWrapper from "./LiveParticipantsWrapper";

export function registerLiveParticipantsWrapper() {
  registerParticipantsWrapper(LiveParticipantsWrapper);
  return LiveParticipantsWrapper;
}

registerLiveParticipantsWrapper();
