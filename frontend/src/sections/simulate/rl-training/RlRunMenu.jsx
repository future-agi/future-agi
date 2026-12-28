import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { RL_RUNS_COPY } from "src/sections/simulate/environments/workspace/rl/rl.constants";
import {
  RL_TRAINING_COPY,
  comparePath,
  navigationOf,
  runPath,
} from "./rlTraining.constants";
import { deleteBlock } from "./runPicks";

export default function RlRunMenu({
  open,
  run,
  group,
  anchorEl,
  managed = false,
  onClose,
  onDelete,
}) {
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  if (!run) return null;
  const earlier = run.compareWith;
  const goTo = (path) => () => navigate(path, navigationOf(group));
  const items = [
    {
      label: RL_TRAINING_COPY.open,
      icon: "solar:arrow-right-linear",
      onSelect: goTo(runPath(group, run.id)),
    },
    ...(managed
      ? [
          {
            label: earlier
              ? RL_TRAINING_COPY.compareWith(earlier.name)
              : RL_RUNS_COPY.compare,
            icon: "solar:sort-horizontal-linear",
            why: earlier ? "" : RL_TRAINING_COPY.noEarlierRun,
            onSelect: goTo(
              comparePath(group, [earlier?.id, run.id], run.lock?.id),
            ),
          },
          {
            label: RL_TRAINING_COPY.delete.action,
            icon: "solar:trash-bin-trash-linear",
            why: deleteBlock(run, canEdit),
            onSelect: () => onDelete(run, group),
          },
        ]
      : []),
  ];
  return (
    <Menu
      anchorEl={anchorEl}
      open={open}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { minWidth: 220, maxWidth: 320 } } }}
    >
      {items.map(({ label, icon, why, onSelect }) => {
        const item = (
          <MenuItem
            key={icon}
            disabled={Boolean(why)}
            onClick={() => {
              onClose();
              onSelect();
            }}
            sx={{ typography: "s2", whiteSpace: "normal" }}
          >
            <ListItemIcon sx={{ minWidth: 0, mr: 1 }}>
              <Iconify icon={icon} width={16} />
            </ListItemIcon>
            <ListItemText
              primary={label}
              primaryTypographyProps={{
                sx: { typography: "s2", overflowWrap: "anywhere" },
              }}
            />
          </MenuItem>
        );
        if (!why) return item;
        return (
          <Tooltip key={icon} title={why} describeChild arrow>
            <Box component="span" tabIndex={0} sx={{ display: "block" }}>
              {item}
            </Box>
          </Tooltip>
        );
      })}
    </Menu>
  );
}

RlRunMenu.propTypes = {
  open: PropTypes.bool.isRequired,
  run: PropTypes.object,
  group: PropTypes.object,
  anchorEl: PropTypes.object,
  managed: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onDelete: PropTypes.func,
};
