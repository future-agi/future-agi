import { Box } from "@mui/material";

import DesignProgress from "src/pages/dashboard/harness/DesignProgress";
import type { WorkspaceJob } from "./workspaceShell.types";

/** A design's own progress. Nothing for a build that isn't a design. */
export default function DesignProgressPanel({
  designJob,
}: {
  designJob?: WorkspaceJob | null;
}) {
  // A completed design shows no progress, so no padded, bordered band either.
  if (!designJob || designJob.status?.stage === "completed") return null;
  return (
    <Box sx={{ px: 2, pt: 1.5, borderBottom: 1, borderColor: "divider" }}>
      <DesignProgress
        job={designJob.job}
        conversation={designJob.conversation}
        stage={designJob.status?.stage}
        failure={designJob.status?.failure ?? designJob.status?.public_failure}
      />
    </Box>
  );
}
