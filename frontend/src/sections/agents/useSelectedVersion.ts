import { useCallback, useEffect, useRef, useState } from "react";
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

  const openAgent = useRef<string>();
  useEffect(() => {
    openAgent.current = agentDefinitionId;
    return () => {
      openAgent.current = undefined;
    };
  }, [agentDefinitionId]);

  // A save can answer after the person went to another page or agent: it must not move them.
  const openVersion = useCallback(
    (versionId: string) => {
      if (openAgent.current === agentDefinitionId) setUrlVersion(versionId);
    },
    [agentDefinitionId, setUrlVersion],
  );

  return [urlVersion || openedOn || latest, openVersion];
}
