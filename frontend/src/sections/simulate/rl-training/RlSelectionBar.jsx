import PropTypes from "prop-types";
import { useRef } from "react";
import { Collapse } from "@mui/material";
import SelectionBar from "src/components/selection-bar";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import { RL_RUNS_COPY } from "src/sections/simulate/environments/workspace/rl/rl.constants";
import { RL_TRAINING_COPY } from "./rlTraining.constants";

export default function RlSelectionBar({
  count,
  deletableCount,
  selectableCount,
  canDelete,
  whyNoCompare,
  whyNoDelete,
  onCompare,
  onDelete,
  onSelectAll,
  onClear,
}) {
  const reduceMotion = usePrefersReducedMotion();
  const latest = {
    count,
    deletableCount,
    selectableCount,
    whyNoCompare,
    whyNoDelete,
  };
  const lastShown = useRef(latest);
  if (count) lastShown.current = latest;
  const shown = lastShown.current;
  const { action, some } = RL_TRAINING_COPY.delete;
  return (
    <Collapse
      in={count > 0}
      timeout={reduceMotion ? 0 : "auto"}
      unmountOnExit
      sx={{ flexShrink: 0 }}
    >
      <SelectionBar
        count={shown.count}
        noun="run"
        actions={[
          {
            label: RL_TRAINING_COPY.selectAll(shown.selectableCount),
            icon: "solar:check-square-linear",
            tooltip: RL_TRAINING_COPY.selectAllTip,
            hidden: !shown.selectableCount,
            onClick: onSelectAll,
          },
          {
            label: RL_RUNS_COPY.compare,
            icon: "solar:sort-horizontal-linear",
            onClick: onCompare,
            disabled: Boolean(shown.whyNoCompare),
            tooltip: shown.whyNoCompare,
          },
          {
            label:
              shown.deletableCount && shown.deletableCount < shown.count
                ? some(shown.deletableCount)
                : action,
            icon: "solar:trash-bin-trash-linear",
            onClick: onDelete,
            disabled: Boolean(shown.whyNoDelete),
            tooltip: shown.whyNoDelete,
            hidden: !canDelete,
          },
        ]}
        onCancel={onClear}
        sx={{ mb: 1 }}
      />
    </Collapse>
  );
}

RlSelectionBar.propTypes = {
  count: PropTypes.number.isRequired,
  deletableCount: PropTypes.number.isRequired,
  selectableCount: PropTypes.number.isRequired,
  canDelete: PropTypes.bool.isRequired,
  whyNoCompare: PropTypes.string.isRequired,
  whyNoDelete: PropTypes.string.isRequired,
  onCompare: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
  onSelectAll: PropTypes.func.isRequired,
  onClear: PropTypes.func.isRequired,
};
