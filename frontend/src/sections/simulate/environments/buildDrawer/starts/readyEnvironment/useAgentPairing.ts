import { useState } from "react";
import { useAdaptedVersion, useFit, versionNotReadyText } from "../useAgentFit";
import { pairedRows, pairingOf } from "../worldFit";
import type { FitReading } from "./agentFitRules";
import type { AgentFit, AgentVersion, ToolPairing } from "./readyWorld.types";

interface PairingScope {
  agentId: string | null;
  /** The picked agent is one of those offered. */
  hasAgent: boolean;
  suiteId: string;
}

/** The picked agent's version, how it fits the suite, and the pairing the person changed. */
export function useAgentPairing({ agentId, hasAgent, suiteId }: PairingScope) {
  const versions = useAdaptedVersion(agentId);
  const version: AgentVersion | null = versions.version;
  // The pairing the person changed for this version (null: the suggestion).
  const [edited, setEdited] = useState<{
    versionId: string | null;
    pairing: ToolPairing | null;
  }>({ versionId: null, pairing: null });

  const versionId = hasAgent ? version?.id || null : null;
  const notReady = hasAgent ? versionNotReadyText(version) : null;
  const pairing = edited.versionId === versionId ? edited.pairing : null;
  const query = useFit({
    suiteId,
    agentVersionId: notReady ? null : versionId,
    pairing,
  });
  // The rows show the person's pairing at once; the count follows it.
  const fit: AgentFit | null = query.fit && {
    ...query.fit,
    rows: pairedRows(query.fit, pairing),
  };

  const reading: FitReading = {
    version,
    versionLoading: versions.isLoading,
    versionsError: versions.error,
    notReady,
    fit,
    counted: query.counted,
    reading: query.reading,
    running: query.running,
    fitError: query.error,
    progress: query.progress,
  };

  return {
    versionId,
    pairing,
    reading,
    retry: versions.error && !version ? versions.refetch : query.retry,
    pair: (worldTool: string, agentTool: string | null) => {
      if (!fit) return;
      setEdited((was) => {
        const before: ToolPairing =
          (was.versionId === versionId && was.pairing) || pairingOf(fit.rows);
        // One agent tool may stand in for several world tools (a coarse tool), so it
        // keeps its other pairs.
        return { versionId, pairing: { ...before, [worldTool]: agentTool } };
      });
    },
    clearPairing: () => setEdited({ versionId: null, pairing: null }),
  };
}
