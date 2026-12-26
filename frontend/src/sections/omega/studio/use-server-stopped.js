// Whether the server behind a connected Studio has stopped. Studio sees it at
// once and says so in its frame, but has no message for the page around it, so
// the bar above would stay green. The page looks for itself, as it does when a
// frame never says hello (embed/diagnosis.js): a request that carries no key and
// whose answer the browser keeps to itself.
import { useEffect, useState } from "react";

import { localNetworkState, probeServer } from "src/sections/omega/embed";

import { isLoopbackHostname } from "./connect-link";
import { STUDIO_PROBE_PATH } from "./studio-copy";

export const LOOK_EVERY_MS = 5000;

/**
 * True once two looks in a row were refused, and false again when the server
 * answers. A browser that lets no such request out (Safari, Brave) refuses the
 * first one as well: with no answer at all there is nothing to say. Where the
 * browser would first ask the person about the local network, nothing is sent:
 * Studio works already, and a question now would come out of nowhere. (It never
 * asks a page of this computer, but still answers "prompt" there.)
 */
export function useServerStopped(
  origin,
  connected,
  page = window.location.hostname,
) {
  const [stopped, setStopped] = useState(false);
  useEffect(() => {
    setStopped(false);
    if (!connected || typeof fetch === "undefined") return undefined;
    const url = new URL(STUDIO_PROBE_PATH, origin).toString();
    let over = false;
    let timer = null;
    let everAnswered = false;
    let refused = 0;
    const local = isLoopbackHostname(page);
    const look = async () => {
      const seen = document.visibilityState !== "hidden";
      if (seen && (local || !(await localNetworkState(navigator)))) {
        const answer = await probeServer(url, fetch, "HEAD");
        everAnswered = everAnswered || answer === "answered";
        // omega dev that starts itself anew is away for a moment only.
        refused = answer === "refused" ? refused + 1 : 0;
        if (!over && answer !== "timeout")
          setStopped(everAnswered && refused > 1);
      }
      if (!over) timer = setTimeout(look, LOOK_EVERY_MS);
    };
    look();
    return () => {
      over = true;
      clearTimeout(timer);
    };
  }, [origin, connected, page]);
  return stopped;
}
