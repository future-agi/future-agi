import { Alert } from "@mui/material";

interface ObservabilityRefusal {
  code?: string;
  details?: unknown;
}

// Why the platform left observability off; the Environment builds either way.
function refusalReason(refusal: ObservabilityRefusal): string {
  if (refusal.code === "agent_not_stored")
    return "the agent's code could not be read";
  if (refusal.code === "bound") {
    return "the run uses an existing agent; turn it on from the agent page";
  }
  const details =
    refusal.details && typeof refusal.details === "object"
      ? refusal.details
      : {};
  const messages = Object.values(details)
    .map((list) => (Array.isArray(list) ? list[0] : undefined))
    .filter((message) => typeof message === "string" && message);
  return messages.length
    ? messages.join("; ")
    : "the project could not be created";
}

export default function ObservabilityRefusalAlert({
  refusal,
}: {
  refusal: unknown;
}) {
  if (!refusal || typeof refusal !== "object" || Array.isArray(refusal))
    return null;
  return (
    <Alert severity="warning" role="status" sx={{ mx: 2, mt: 2 }}>
      {`Observability was not turned on: ${refusalReason(refusal)}`}
    </Alert>
  );
}
