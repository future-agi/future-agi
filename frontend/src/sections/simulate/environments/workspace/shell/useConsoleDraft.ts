import { useRef } from "react";

// Carry any typed draft across the awaiting-approval -> live workspace transition
// (two separate return branches mount different BuilderConsole instances).
export default function useConsoleDraft(envId?: string) {
  const consoleDraftRef = useRef({ envId, value: "" });
  if (consoleDraftRef.current.envId !== envId) {
    consoleDraftRef.current = { envId, value: "" };
  }
  const onConsoleDraftChange = (value: string) => {
    consoleDraftRef.current = { envId, value };
  };
  return { consoleDraftRef, onConsoleDraftChange };
}

export type ConsoleDraft = ReturnType<typeof useConsoleDraft>;
