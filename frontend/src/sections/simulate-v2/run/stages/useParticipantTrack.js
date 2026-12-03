/* A call's participants on the call's clock, or null for a single agent. */
import { useMemo } from "react";
import { useParams } from "react-router-dom";
import { participantsOf } from "../../_mock/participants";
import { useEnvState } from "../../store";
import { timelineOf, trackOf } from "./callTimeline";

export default function useParticipantTrack(task) {
  const { envId } = useParams();
  const { envState } = useEnvState(envId);
  const agent = envState?.agent;
  return useMemo(() => {
    if (!task?.steps?.length) return null;
    const p = participantsOf({ agent, task });
    return trackOf(p, timelineOf(task.steps, task.callLog?.calls));
  }, [agent, task]);
}
