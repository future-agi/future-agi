import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { isApprovalId } from "./approvalId";

export default function useLinkedApproval() {
  const [searchParams] = useSearchParams();
  const [linkedCard, setLinkedCard] = useState(null);
  const approvalParam = searchParams.get("approval");

  // The URL can arrive before the approvals list. Scroll once the matching
  // card mounts, without moving the page again on ordinary list refreshes.
  useEffect(() => {
    linkedCard?.scrollIntoView?.({ block: "start" });
  }, [linkedCard]);

  return {
    hasLinkedApproval: approvalParam !== null,
    linkedApprovalId: isApprovalId(approvalParam) ? approvalParam : null,
    linkedApprovalRef: setLinkedCard,
  };
}
