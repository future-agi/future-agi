import { Box } from "@mui/material";
import { InspectionStepper } from "../containerImageBits";
import { StartCard } from "../startBits";
import { type ImageWorld, isBuilding } from "./imageWorldRules";

// The build's own order: start, reset, then grade right and wrong.
const CHECKS = [
  { id: "starts_from_pinned_image", label: "Starts from the pinned image" },
  { id: "resets_to_same_state_twice", label: "Resets to the same state" },
  { id: "reference_solution_passes", label: "Right answer passes" },
  { id: "wrong_answer_fails", label: "Wrong answer fails" },
];

const STATUS_OF: Record<string, "done" | "failed"> = {
  passed: "done",
  failed: "failed",
};

/** What the build proved about the world, or which check stopped it. */
export default function ImageWorldChecks({ world }: { world: ImageWorld }) {
  // Results reach us when the build ends: until then any we hold are an earlier build's.
  const building = isBuilding(world);
  const stages = CHECKS.map(({ id, label }) => {
    const status = building
      ? undefined
      : STATUS_OF[world.checks?.[id] ?? "not_run"];
    return {
      id,
      label,
      status: status ?? "pending",
      detail: status
        ? world.check_details?.[id] || ""
        : building
          ? ""
          : "Not run.",
    };
  });
  const ran = stages.some(({ status }) => status !== "pending");
  if (!building && !ran) return null;
  const passed = stages.filter(({ status }) => status === "done").length;
  return (
    <StartCard
      title={
        building
          ? "6. Checks"
          : `6. Checks (${passed} of ${CHECKS.length} passed)`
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
