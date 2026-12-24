import type { ComponentProps, ReactElement } from "react";
import { Box, Link } from "@mui/material";
import EmptyContent from "src/components/empty-content";
import { RouterLink } from "src/routes/components";
import { useProjectCallProvider } from "src/api/agents/callLogs";
import { useSimulationAgents } from "src/hooks/useDashboards";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { agentDetailPath } from "src/sections/agent-playground/connected/detail/agentDetailTabs";
import {
  OBSERVE_KNOWN_ISSUES_URL,
  VOICE_OBSERVE_NOTICE,
} from "src/utils/platformObserveAvailability";

// Providers whose calls the scheduled job fetches, every 600 s
// (futureagi/tfc/temporal/schedules/tracer.py). LiveKit and code agents have
// no hosted call history, so the fetch line would be wrong for them.
const FETCHED_VOICE_PROVIDERS = new Set([
  "vapi",
  "retell",
  "eleven_labs",
  "bland",
  "twilio",
]);
const PROVIDER_FETCH_COPY =
  "Calls from your connected provider are fetched about every 10 minutes.";
const KEY_REJECTED_COPY =
  "Last fetch failed: the provider rejected the API key.";
const CHECK_SETTINGS_COPY =
  "Check the API key and assistant ID in your agent's settings";

// The shared component is untyped JavaScript, so TypeScript reads each of its
// props as required.
const EmptyCalls = EmptyContent as (
  props: Partial<ComponentProps<typeof EmptyContent>>,
) => ReactElement;

interface ProjectProps {
  projectId?: string;
}

interface ObservedAgent {
  id?: string;
  observability_project_id?: string | null;
}

// The Connected agents Definition tab shows the assistant ID and API key.
function AgentSettingsLink({ projectId }: ProjectProps) {
  const { data: agents } = useSimulationAgents();
  const agent = (agents || []).find(
    (candidate: ObservedAgent | null) =>
      candidate?.observability_project_id === projectId,
  );
  return (
    <Link
      component={RouterLink}
      href={
        agent?.id
          ? agentDetailPath(agent.id, "definition")
          : CONNECTED_AGENTS_PATH
      }
      sx={{ fontSize: 11, fontWeight: 500 }}
    >
      {CHECK_SETTINGS_COPY}
    </Link>
  );
}

// An empty project call list says how calls from a connected provider arrive,
// whether the provider rejected the key on the last fetch, the release notice,
// and where the key is set.
export default function ProjectCallsEmptyState({ projectId }: ProjectProps) {
  const { data: provider } = useProjectCallProvider(projectId);
  const fetched = FETCHED_VOICE_PROVIDERS.has(provider?.provider ?? "");
  const lastStatus = Number(provider?.last_fetch_error?.status_code);
  const syncErrorCode = provider?.sync_health?.last_error_code;
  const keyRejected =
    syncErrorCode === "auth_failed" || lastStatus === 401 || lastStatus === 403;

  return (
    <EmptyCalls
      title="No calls found"
      // AG Grid overlays ignore the pointer unless the content opts back in.
      sx={{ pointerEvents: "auto" }}
      description={
        fetched ? (
          <>
            <Box component="span" sx={{ display: "block" }}>
              {PROVIDER_FETCH_COPY}
            </Box>
            {keyRejected && (
              <Box
                component="span"
                sx={{
                  display: "block",
                  mt: 1,
                  color: "status.danger.fg",
                  fontWeight: 500,
                }}
              >
                {KEY_REJECTED_COPY}
              </Box>
            )}
            <Box component="span" sx={{ display: "block", mt: 1 }}>
              {VOICE_OBSERVE_NOTICE}{" "}
              <Link
                href={OBSERVE_KNOWN_ISSUES_URL}
                target="_blank"
                rel="noopener noreferrer"
                sx={{ textDecoration: "underline" }}
              >
                Release notes: Known issues
              </Link>
            </Box>
          </>
        ) : undefined
      }
      action={fetched ? <AgentSettingsLink projectId={projectId} /> : undefined}
    />
  );
}
