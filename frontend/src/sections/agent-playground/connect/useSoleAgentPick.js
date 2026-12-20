import { useEffect, useRef } from "react";

const UNFINISHED = new Set(["pending", "running", "failed", "error"]);

const soleAgentOf = (scan) =>
  scan && !UNFINISHED.has(scan.status) && scan.agents?.length === 1
    ? scan.agents[0]
    : null;

export default function useSoleAgentPick({
  scan,
  scanId,
  picked,
  manual,
  onPick,
  settledScanId = null,
}) {
  const handled = useRef(settledScanId);
  const sole = soleAgentOf(scan);
  useEffect(() => {
    if (!sole || !scanId || handled.current === scanId) return;
    handled.current = scanId;
    if (!picked && !manual) onPick(sole);
  }, [sole, scanId, picked, manual, onPick]);
}
