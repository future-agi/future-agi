import { useRef } from "react";

/** Starts a mutation once: a second click can come before the button is locked. */
export default function useStartOnce(mutation) {
  const running = useRef(false);
  return () => {
    if (running.current) return;
    running.current = true;
    mutation.mutate(undefined, {
      onSettled: () => {
        running.current = false;
      },
    });
  };
}
