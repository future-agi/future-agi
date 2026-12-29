import PropTypes from "prop-types";
import { Chip, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { TruncTooltip } from "./ScenarioTableCells";

const CATEGORY_LABELS = {
  core_workflow: "Core workflow",
  ui_resilience: "UI resilience",
  file_cross_app: "File & cross-app",
  adversarial_safety: "Adversarial safety",
};

function formatCategory(raw) {
  if (!raw) return null;
  const key = String(raw)
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_");
  return CATEGORY_LABELS[key] || String(raw).trim();
}

function categoryColor(label) {
  const lower = String(label || "").toLowerCase();
  if (lower.includes("adversarial") || lower.includes("safety")) return "error";
  if (lower.includes("resilience") || lower.includes("curveball"))
    return "warning";
  if (lower.includes("file") || lower.includes("cross-app")) return "secondary";
  return "info";
}

function perturbationColor(label) {
  const lower = String(label || "").toLowerCase();
  if (
    lower.includes("injection") ||
    lower.includes("ssrf") ||
    lower.includes("destructive") ||
    lower.includes("exfiltration")
  ) {
    return "error";
  }
  return "warning";
}

export default function SurfaceTaskChips({
  surfaceTask,
  worldSurface,
  compact = false,
}) {
  if (!surfaceTask) return null;

  const category = formatCategory(surfaceTask?.category);
  // Only show a start URL authored on the scenario itself; never silently stamp
  // the environment's first_page onto unrelated scenarios.
  const startUrl = surfaceTask?.start_url || null;
  const operatorRole = surfaceTask?.operator_role || null;
  // Do not duplicate env-level read_only_writes policy as a per-scenario perturbation.
  const perturbations = Array.isArray(surfaceTask?.perturbations)
    ? surfaceTask.perturbations.filter(Boolean).map(String)
    : [];
  const verifiers = Array.isArray(surfaceTask?.verifiers)
    ? surfaceTask.verifiers.filter(Boolean).map(String)
    : [];
  void worldSurface;

  if (
    !category &&
    !startUrl &&
    !operatorRole &&
    perturbations.length === 0 &&
    verifiers.length === 0
  ) {
    return null;
  }

  const chipHeight = compact ? 20 : 22;
  const baseSx = {
    height: chipHeight,
    fontSize: 10,
    "& .MuiChip-label": { px: 0.75 },
  };

  return (
    <Stack
      direction="row"
      flexWrap="wrap"
      useFlexGap
      spacing={0.5}
      data-testid="surface-task-chips"
      sx={{ mt: compact ? 0.5 : 0 }}
    >
      {category && (
        <Chip
          size="small"
          variant="soft"
          color={categoryColor(category)}
          label={category}
          sx={baseSx}
        />
      )}
      {startUrl && (
        <TruncTooltip title={startUrl}>
          <Chip
            size="small"
            variant="outlined"
            data-testid="surface-task-start-url"
            label={startUrl}
            sx={{
              ...baseSx,
              fontFamily: "ui-monospace, Menlo, monospace",
              maxWidth: compact ? 220 : 380,
            }}
          />
        </TruncTooltip>
      )}
      {operatorRole && (
        <TruncTooltip title={operatorRole}>
          <Chip
            size="small"
            variant="outlined"
            icon={<Iconify icon="solar:user-circle-linear" width={11} />}
            label={operatorRole}
            sx={{ ...baseSx, maxWidth: compact ? 180 : 320 }}
          />
        </TruncTooltip>
      )}
      {perturbations.map((item) => (
        <Chip
          key={`pert-${item}`}
          size="small"
          variant="soft"
          color={perturbationColor(item)}
          icon={<Iconify icon="solar:shield-warning-linear" width={11} />}
          label={item}
          sx={baseSx}
        />
      ))}
      {verifiers.map((verifier) => (
        <Chip
          key={`ver-${verifier}`}
          size="small"
          variant="outlined"
          color="success"
          label={verifier}
          sx={{
            ...baseSx,
            fontFamily: "ui-monospace, Menlo, monospace",
          }}
        />
      ))}
    </Stack>
  );
}

SurfaceTaskChips.propTypes = {
  surfaceTask: PropTypes.shape({
    category: PropTypes.string,
    start_url: PropTypes.string,
    operator_role: PropTypes.string,
    perturbations: PropTypes.arrayOf(PropTypes.string),
    verifiers: PropTypes.arrayOf(PropTypes.string),
  }),
  worldSurface: PropTypes.shape({
    first_page: PropTypes.string,
    read_only_writes: PropTypes.bool,
  }),
  compact: PropTypes.bool,
};
