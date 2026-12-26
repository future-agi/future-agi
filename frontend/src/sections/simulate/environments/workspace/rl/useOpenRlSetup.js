import { useSearchParams } from "react-router-dom";
import { RL_SETUP_PARAM } from "./rl.constants";

// Opens the RL training drawer: sets ?rlSetup=1 and keeps the rest of the URL.
export default function useOpenRlSetup() {
  const [, setParams] = useSearchParams();
  return () =>
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.set(RL_SETUP_PARAM, "1");
        return next;
      },
      { replace: true },
    );
}
