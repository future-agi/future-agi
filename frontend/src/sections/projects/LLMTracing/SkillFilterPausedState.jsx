import { Box } from "@mui/material";
import EmptyState from "src/components/empty-state";

// eslint-disable-next-line react-refresh/only-export-components
export const SKILL_FILTER_PAUSED = Object.freeze({
  title: "Skill filters are unavailable",
  description: "This list has a skill filter. Remove it to see results.",
});

// Shown inside an Observe trace or span list's root element, in place of the
// grid, while its filters include a skill filter and skill traces are off.
// Reading the list without that filter would show traces it leaves out, so
// the list waits instead. The filter's chip stays in the filter bar, where it
// can be removed.
export default function SkillFilterPausedState() {
  return (
    <Box role="status">
      <EmptyState
        variant="no-results"
        icon="solar:filter-linear"
        title={SKILL_FILTER_PAUSED.title}
        description={SKILL_FILTER_PAUSED.description}
      />
    </Box>
  );
}
