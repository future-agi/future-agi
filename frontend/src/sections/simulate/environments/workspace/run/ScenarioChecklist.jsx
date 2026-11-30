import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";

// Rows drawn at a time; more come as the list scrolls to its end.
const PAGE = 50;
const ROW_SX = {
  px: 1,
  minHeight: 36,
  borderBottom: "1px solid",
  borderColor: "divider",
  "&:last-of-type": { borderBottom: 0 },
};
// Loading rows: a checkbox and a name, each a little shorter, as a list looks.
const SKELETON_WIDTHS = ["52%", "44%", "48%", "38%"];
// The design system's skeleton tone, which reads on the drawer in both themes.
const SKELETON_SX = { "& .MuiSkeleton-root": { bgcolor: "divider" } };

/**
 * Which scenarios run: the scenario version's whole list, ticked as picked, in a box of its own height so the plan
 * above stays in view. Rows render a page at a time as the list scrolls.
 */
export default function ScenarioChecklist({
  members,
  loading = false,
  isPicked,
  pickedCount,
  heldBack = 0,
  versionLabel,
  disabled = false,
  onToggle,
  onAll,
  onNone,
}) {
  const [shown, setShown] = useState(PAGE);
  const listRef = useRef(null);
  const endRef = useRef(null);
  const total = members?.length ?? 0;
  useEffect(() => {
    const end = endRef.current;
    if (!end || shown >= total) return undefined;
    const watch = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) setShown((n) => n + PAGE);
      },
      { root: listRef.current, rootMargin: "120px" },
    );
    watch.observe(end);
    return () => watch.disconnect();
  }, [shown, total]);

  return (
    <Stack spacing={1} data-testid="run-scenarios">
      <Typography sx={{ typography: "s1" }}>
        <Box component="span" sx={{ fontWeight: "fontWeightMedium" }}>
          {COPY.scenariosTitle}
        </Box>
        {heldBack > 0 && (
          <Box component="span" sx={{ color: "text.tertiary" }}>
            {` · ${COPY.cantRunHere(heldBack)}`}
          </Box>
        )}
      </Typography>
      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 1.5, py: 0.75 }}
        >
          {members ? (
            <Typography noWrap sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
              <Box component="span" sx={{ fontWeight: "fontWeightMedium" }}>
                {COPY.selectedCount(pickedCount)}
              </Box>
              <Box component="span" sx={{ color: "text.secondary" }}>
                {` · ${COPY.inVersion(total, versionLabel)}`}
              </Box>
            </Typography>
          ) : (
            // No count until the list is read: "0 selected" would be wrong.
            <Box sx={{ flex: 1, ...SKELETON_SX }}>
              <Skeleton variant="rounded" width={180} height={12} />
            </Box>
          )}
          <Button
            size="small"
            color="inherit"
            disabled={disabled || !total || pickedCount === total}
            onClick={onAll}
            sx={{ py: 0, color: "text.secondary" }}
          >
            {COPY.selectAll}
          </Button>
          <Button
            size="small"
            color="inherit"
            disabled={disabled || pickedCount === 0}
            onClick={onNone}
            sx={{ py: 0 }}
          >
            {COPY.selectNone}
          </Button>
        </Stack>
        <Box
          ref={listRef}
          sx={{
            maxHeight: 320,
            overflowY: "auto",
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {loading && !members ? (
            <Box
              role="progressbar"
              aria-busy="true"
              aria-label={COPY.scenariosTitle}
              sx={SKELETON_SX}
            >
              {SKELETON_WIDTHS.map((width) => (
                <Stack
                  key={width}
                  direction="row"
                  alignItems="center"
                  spacing={1.5}
                  sx={ROW_SX}
                >
                  <Skeleton variant="rounded" width={16} height={16} />
                  <Skeleton variant="rounded" width={width} height={12} />
                </Stack>
              ))}
            </Box>
          ) : (
            (members || []).slice(0, shown).map((member) => (
              <Stack
                key={member.scenario_key}
                component="label"
                direction="row"
                alignItems="center"
                spacing={1}
                sx={{
                  ...ROW_SX,
                  cursor: disabled ? "default" : "pointer",
                  "&:hover": { bgcolor: disabled ? undefined : "action.hover" },
                }}
              >
                <Checkbox
                  size="small"
                  checked={isPicked(member.scenario_key)}
                  disabled={disabled}
                  onChange={() => onToggle(member.scenario_key)}
                />
                <Typography noWrap sx={{ typography: "s1", minWidth: 0 }}>
                  {member.name || member.scenario_key}
                  {member.use_case && (
                    <Box component="span" sx={{ color: "text.tertiary" }}>
                      {` · ${member.use_case}`}
                    </Box>
                  )}
                </Typography>
              </Stack>
            ))
          )}
          {shown < total && <Box ref={endRef} sx={{ height: 1 }} />}
        </Box>
      </Box>
    </Stack>
  );
}

ScenarioChecklist.propTypes = {
  // The scenario version's members, in order; undefined until they load.
  members: PropTypes.arrayOf(
    PropTypes.shape({
      scenario_key: PropTypes.string.isRequired,
      name: PropTypes.string,
      use_case: PropTypes.string,
    }),
  ),
  loading: PropTypes.bool,
  isPicked: PropTypes.func.isRequired,
  pickedCount: PropTypes.number.isRequired,
  // Scenarios readiness holds back for these versions.
  heldBack: PropTypes.number,
  versionLabel: PropTypes.string,
  disabled: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  onAll: PropTypes.func.isRequired,
  onNone: PropTypes.func.isRequired,
};
