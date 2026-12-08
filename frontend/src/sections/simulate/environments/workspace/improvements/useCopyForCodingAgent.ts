import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";

import { paths } from "src/routes/paths";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import {
  codingAgentPrompt,
  getCodingAgentBrief,
} from "src/api/simulate-environments/codingAgent";

const COPIED_MS = 2000;

// A failed read as the app's axios rejects it (the body spread plus statusCode), or
// an axios-style one with a response.
interface ReadError {
  response?: { status?: number };
  statusCode?: number;
}

export interface CopyForCodingAgent {
  copy: () => Promise<void>;
  copied: boolean;
  busy: boolean;
}

export const setupUrl = () =>
  `${window.location.origin}${paths.dashboard.settings.mcpServer}`;

const statusOf = (error: ReadError | null | undefined) =>
  error?.response?.status ?? error?.statusCode;

export function readFailure(error: unknown): string {
  if (statusOf(error as ReadError | null | undefined) === 404) {
    return "Future AGI has no brief for this run. The run may have been deleted. Reload the page and try again.";
  }
  return (
    fixErrorOf(error).message ||
    "Could not read the brief for your coding agent. Try again."
  );
}

// Copies a prompt for the person's coding agent and says whether it worked.
export async function copyPrompt(text: string): Promise<boolean> {
  const ok = await copyToClipboard(text);
  if (!ok) {
    enqueueSnackbar(
      "Your browser did not allow the copy. Allow clipboard access for this site, then try again.",
      { variant: "error" },
    );
    return false;
  }
  enqueueSnackbar("Copied. Paste it into your coding agent.", {
    variant: "success",
  });
  return true;
}

// "Copied" for a moment after a copy that worked.
export function useCopiedFlash(): { copied: boolean; flash: () => void } {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);
  const flash = () => {
    setCopied(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(false), COPIED_MS);
  };
  return { copied, flash };
}

// "Copy for coding agent" on a finished run: reads the brief fresh on each click (an
// attempt submitted from the CLI changes how many are left), copies the setup and
// the brief's instructions as one prompt, and says so. A blocked brief copies nothing
// and shows the platform's reason.
export default function useCopyForCodingAgent(
  sourceRunId: string | null | undefined,
): CopyForCodingAgent {
  const { copied, flash } = useCopiedFlash();
  const [busy, setBusy] = useState(false);

  const copy = async () => {
    if (!sourceRunId || busy) return;
    setBusy(true);
    try {
      const brief = await getCodingAgentBrief(sourceRunId);
      if (brief.blocked) {
        enqueueSnackbar(brief.blocked.message, { variant: "warning" });
        return;
      }
      if (await copyPrompt(codingAgentPrompt(brief, setupUrl()))) flash();
    } catch (e) {
      enqueueSnackbar(readFailure(e), { variant: "error" });
    } finally {
      setBusy(false);
    }
  };

  return { copy, copied, busy };
}
