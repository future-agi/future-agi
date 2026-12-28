import { Box } from "@mui/material";
import { InspectionStepper } from "../containerImageBits";
import { StartCard } from "../startBits";
import type { ImageWorld } from "./imageWorldRules";

// The build's own order: start, reset, then grade right and wrong.
const CHECKS = [
  { id: "starts_from_pinned_image", label: "Starts from the pinned image" },
  { id: "resets_to_same_state_twice", label: "Resets to the same state" },
  { id: "reference_solution_passes", label: "Right answer passes" },
  { id: "wrong_answer_fails", label: "Wrong answer fails" },
];

/** What the build proved about the world, once its checks have run. */
export default function ImageWorldChecks({ world }: { world: ImageWorld }) {
  const ran = CHECKS.filter(({ id }) =>
    ["passed", "failed"].includes(world.checks?.[id] ?? ""),
  );
  if (!ran.length) return null;
  const passed = ran.filter(({ id }) => world.checks?.[id] === "passed").length;
  return (
    <StartCard
      title={`6. Checks (${passed} of ${CHECKS.length} passed)`}
      subtitle="Run by the build before it publishes."
    >
      <Box sx={{ p: 2 }}>
        <InspectionStepper
          label="Checks"
          stages={CHECKS.map(({ id, label }) => {
            const result = world.checks?.[id];
            return {
              id,
              label,
              status:
                result === "passed"
                  ? "done"
                  : result === "failed"
                    ? "failed"
                    : "pending",
              detail: world.check_details?.[id] ?? "",
            };
          })}
        />
      </Box>
    </StartCard>
  );
}
