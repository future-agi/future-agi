import { useState } from "react";
import { useUrlState } from "src/routes/hooks/use-url-state";

interface AgentVersionOption {
  id: string;
  is_latest?: boolean;
}

export function useSelectedVersion(
  agentDefinitionId: string | undefined,
  versions: AgentVersionOption[],
): [string, (versionId: string) => void] {
  const [urlVersion, setUrlVersion] = useUrlState("version", "");
  const [opened, setOpened] = useState({ agentDefinitionId, versionId: "" });

  const latest = versions.find((version) => version.is_latest)?.id ?? "";
  const openedOn =
    opened.agentDefinitionId === agentDefinitionId ? opened.versionId : "";
  // Kept so a newer version from a teammate never replaces a form being edited.
  if (latest && !openedOn) setOpened({ agentDefinitionId, versionId: latest });

  return [urlVersion || openedOn || latest, setUrlVersion];
}
