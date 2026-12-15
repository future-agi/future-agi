import { useCallback, useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { useGenerationReset } from "./useDialogGeneration";

const COPIED_RESET_MS = 2000;

// Copies the share URL one write at a time and reports success only after
// the clipboard write resolves for the URL and session that started it.
export default function useCopyLink({ url, ready, generation }) {
  const [copied, setCopied] = useState(false);
  const copyInFlight = useRef(null);
  const copiedTimer = useRef(null);
  const currentUrl = useRef(url);
  currentUrl.current = url;

  const clearCopiedTimer = useCallback(() => {
    if (copiedTimer.current) {
      clearTimeout(copiedTimer.current);
      copiedTimer.current = null;
    }
  }, []);

  useGenerationReset(generation, () => {
    copyInFlight.current = null;
    clearCopiedTimer();
    setCopied(false);
  });

  useEffect(() => {
    setCopied(false);
    return () => {
      copyInFlight.current = null;
      clearCopiedTimer();
    };
  }, [url, clearCopiedTimer]);

  const copy = useCallback(async () => {
    if (!ready || copyInFlight.current) return;
    const gen = generation.current;
    if (typeof navigator.clipboard?.writeText !== "function") {
      enqueueSnackbar(
        "Clipboard isn't available. Select the link and copy it manually.",
        { variant: "warning" },
      );
      return;
    }
    const ticket = { url, gen };
    copyInFlight.current = ticket;
    const current = () =>
      copyInFlight.current === ticket &&
      currentUrl.current === url &&
      generation.current === gen;
    try {
      await navigator.clipboard.writeText(url);
      if (!current()) return;
      setCopied(true);
      enqueueSnackbar("Link copied!", {
        variant: "success",
        autoHideDuration: 1500,
      });
      clearCopiedTimer();
      copiedTimer.current = setTimeout(() => {
        copiedTimer.current = null;
        setCopied(false);
      }, COPIED_RESET_MS);
    } catch {
      if (!current()) return;
      enqueueSnackbar(
        "Couldn't copy the link. Select it and copy it manually.",
        { variant: "warning" },
      );
    } finally {
      if (copyInFlight.current === ticket) copyInFlight.current = null;
    }
  }, [ready, url, generation, clearCopiedTimer]);

  return { copied, copy };
}
