import { forwardRef } from "react";
import { Box } from "@mui/material";
import EmptyState from "src/components/empty-state";

export const SKILL_FILTER_PAUSED = Object.freeze({
  title: "Skill filters are unavailable",
  description: "This list has a skill filter. Remove it to see results.",
});

// Shown in place of an Observe list whose filters include a skill filter
// while skill traces are off. The list is not read without that filter, since
// that would show traces the filter excludes; its chip stays in the filter
// bar, where it can be removed.
const SkillFilterPausedState = forwardRef(
  function SkillFilterPausedState(_props, ref) {
    return (
      <Box ref={ref} role="status">
        <EmptyState
          variant="no-results"
          icon="solar:filter-linear"
          title={SKILL_FILTER_PAUSED.title}
          description={SKILL_FILTER_PAUSED.description}
        />
      </Box>
    );
  },
);

export default SkillFilterPausedState;
