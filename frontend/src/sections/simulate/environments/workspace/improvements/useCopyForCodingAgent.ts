import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";

import { paths } from "src/routes/paths";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import {
  codingAgentPrompt,
  getCodingAgentBrief,
  isBriefCopyable,
} from "src/api/simulate-environments/codingAgent";
import type { AgentFixFailureApi } from "src/generated/api-contracts/api.schemas";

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

export interface CopyFeedback {
  message: string;
  variant: "success" | "info";
}

export function copyFeedback(
  blocked: Pick<AgentFixFailureApi, "code"> | null | undefined,
): CopyFeedback {
  if (blocked?.code === "issue_epoch_measuring") {
    return {
      message:
        "Copied. Paste it into your coding agent. Submit your candidate after the starting Epoch finishes.",
      variant: "info",
    };
  }
  if (blocked?.code === "fix_run_active") {
    return {
      message:
        "Copied. Paste it into your coding agent. Submit your candidate after the running Epoch finishes.",
      variant: "info",
    };
  }
  return {
    message: "Copied. Paste it into your coding agent.",
    variant: "success",
  };
}

// Copies a prompt for the person's coding agent and says whether it worked.
export async function copyPrompt(
  text: string,
  feedback: CopyFeedback = copyFeedback(null),
): Promise<boolean> {
  const ok = await copyToClipboard(text);
  if (!ok) {
    enqueueSnackbar(
      "Your browser did not allow the copy. Allow clipboard access for this site, then try again.",
      { variant: "error" },
    );
    return false;
  }
  enqueueSnackbar(feedback.message, {
    variant: feedback.variant,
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
// the brief's instructions as one prompt, and says so. When only an active Epoch
// blocks submission, still copies the brief and tells the user to submit once it ends.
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
      if (!isBriefCopyable(brief)) {
        enqueueSnackbar(
          brief.blocked?.message ||
            "Could not copy the brief for your coding agent.",
          { variant: "warning" },
        );
        return;
      }
      if (
        await copyPrompt(
          codingAgentPrompt(brief, setupUrl()),
          copyFeedback(brief.blocked),
        )
      ) {
        flash();
      }
    } catch (e) {
      enqueueSnackbar(readFailure(e), { variant: "error" });
    } finally {
      setBusy(false);
    }
  };

  return { copy, copied, busy };
}
