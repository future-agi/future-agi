import { Box } from "@mui/material";
import { InspectionStepper } from "../containerImageBits";
import { StartCard } from "../startBits";
import { type ImageWorld, isBuilding } from "./imageWorldRules";

const CHECK_LABELS: Record<string, string> = {
  starts_from_pinned_image: "Starts from the pinned image",
  resets_to_same_state_twice: "Resets to the same state",
  reference_solution_passes: "Right answer passes",
  wrong_answer_fails: "Wrong answer fails",
};

const STAGE_STATUS: Record<string, "done" | "failed"> = {
  passed: "done",
  failed: "failed",
};

/** What the build proved about the world, or which check stopped it. */
export default function ImageWorldChecks({ world }: { world: ImageWorld }) {
  const building = isBuilding(world);
  if (!building && !world.checks_ran) return null;
  const stages = Object.entries(world.checks || {}).map(([id, result]) => {
    const status = STAGE_STATUS[result];
    let detail = "";
    if (status) detail = world.check_details?.[id] || "";
    else if (!building) detail = "Not run.";
    return {
      id,
      label: CHECK_LABELS[id] || id,
      status: status ?? "pending",
      detail,
    };
  });
  return (
    <StartCard
      title={
        building
          ? "6. Checks"
          : `6. Checks (${world.checks_passed ?? 0} of ${stages.length} passed)`
      }
      subtitle={
        building
          ? "The build runs these before it publishes."
          : "Run by the build before it publishes."
      }
    >
      <Box sx={{ p: 2 }}>
        <InspectionStepper label="Checks" stages={stages} />
      </Box>
    </StartCard>
  );
}
