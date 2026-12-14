import PropTypes from "prop-types";
import { useId, useState } from "react";
import { Box, ButtonBase, Collapse, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ComingSoonChip from "src/sections/simulate/environments/components/ComingSoonChip";
import LogoTile from "src/sections/simulate/environments/buildDrawer/LogoTile";
import {
  T12,
  focusRing,
} from "src/sections/simulate/environments/buildDrawer/drawerStyles";
import { SegmentedToggle } from "src/sections/simulate/environments/buildDrawer/forms/formBits";
import CodeSnippet from "src/sections/simulate/environments/buildDrawer/forms/shared/CodeSnippet";
import {
  BUILD_FROM_CODE_NEEDS,
  CLI_STEPS,
  PYTHON_BUILD_AND_RUN,
  PYTHON_BUILD_HELPER,
} from "src/sections/simulate/environments/buildDrawer/starts/fromCode";

const MODE_OPTIONS = [
  { value: "cli", label: "CLI" },
  { value: "python", label: "Python SDK" },
];

// Shorter than the Build environment drawer's copy; same facts.
const CLI_BUILD_NOTE =
  "Builds in the cloud from your agent folder; nothing runs locally. Add --dry-run to check readiness and secrets first.";
const CLI_ENV_NOTE =
  "Results land in My environments, billed to your workspace. Keys: Build → Keys (Owner or Admin). Self-hosted: set FI_BASE_URL.";

const GRID_SX = (t) => ({
  display: "grid",
  gridTemplateColumns: "minmax(0, 1fr)",
  [t.breakpoints.up("md")]: {
    gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
    columnGap: 4,
  },
});

const ROW_SX = {
  width: "100%",
  minWidth: 0,
  maxWidth: "100%",
  overflow: "hidden",
  justifyContent: "flex-start",
  textAlign: "left",
  gap: 1.25,
  px: 1,
  minHeight: 36,
  borderRadius: "6px",
  "&.Mui-disabled": { opacity: 0.6 },
};

function FrameworkRow({ item, onPick, disabled = false, soon = false }) {
  const inactive = soon || disabled;
  return (
    <ButtonBase
      disabled={inactive}
      aria-label={soon ? undefined : `Connect ${item.name}`}
      onClick={soon ? undefined : () => onPick(item)}
      sx={{
        ...ROW_SX,
        ...(!soon && {
          "&:hover": { bgcolor: "action.hover" },
          "&.Mui-focusVisible": focusRing,
        }),
      }}
    >
      {soon ? (
        <Box sx={{ display: "flex", filter: "grayscale(1)", opacity: 0.7 }}>
          <LogoTile logo={item.logo} icon={item.icon} muted />
        </Box>
      ) : (
        <LogoTile logo={item.logo} icon={item.icon} muted={disabled} />
      )}
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          noWrap
          sx={{
            typography: "s1",
            fontWeight: 500,
            color: inactive ? "text.secondary" : "text.primary",
          }}
        >
          {item.name}
        </Typography>
      </Box>
      {soon && <ComingSoonChip compact />}
    </ButtonBase>
  );
}
FrameworkRow.propTypes = {
  item: PropTypes.object.isRequired,
  onPick: PropTypes.func,
  disabled: PropTypes.bool,
  soon: PropTypes.bool,
};

export default function SdkFrameworks({
  liveItems,
  comingSoonItems,
  onPick,
  readingNote = null,
  disabled = false,
}) {
  const [mode, setMode] = useState("cli");
  const supportedId = useId();
  const noteId = useId();
  const soonId = useId();
  const soonListId = useId();
  const [soonOpen, setSoonOpen] = useState(false);
  const readingAvailable = !readingNote;

  return (
    <Box>
      <Stack
        spacing={1}
        sx={{
          px: 2,
          pt: 1.5,
          pb: 1.75,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <SegmentedToggle
          label="SDK or CLI"
          value={mode}
          onChange={setMode}
          options={MODE_OPTIONS}
        />
        {mode === "cli" ? (
          <>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {BUILD_FROM_CODE_NEEDS.cli}
            </Typography>
            <CodeSnippet
              key="cli-install"
              code={CLI_STEPS[0].cmd}
              copyLabel="Copy install and login command"
            />
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {CLI_STEPS[0].hint}
            </Typography>
            <CodeSnippet
              key="cli-create"
              code={CLI_STEPS[1].cmd}
              copyLabel="Copy environment create command"
            />
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {CLI_BUILD_NOTE}
            </Typography>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {CLI_ENV_NOTE}
            </Typography>
          </>
        ) : (
          <>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {BUILD_FROM_CODE_NEEDS.python}
            </Typography>
            <CodeSnippet
              key="python-sdk"
              code={PYTHON_BUILD_AND_RUN}
              copyLabel="Copy Python SDK snippet"
            />
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {PYTHON_BUILD_HELPER}
            </Typography>
          </>
        )}
      </Stack>

      <Box sx={{ px: 1, pt: 1.25, pb: 1.25 }}>
        <Typography
          id={supportedId}
          sx={{
            px: 1,
            pb: 0.75,
            ...T12,
            fontWeight: 600,
            color: "text.secondary",
          }}
        >
          Supported now · connect via GitHub or folder upload
        </Typography>
        {readingNote && (
          <Typography
            id={noteId}
            sx={{ px: 1, pb: 0.75, ...T12, color: "text.secondary" }}
          >
            {`${readingNote} SDK and CLI builds above still work.`}
          </Typography>
        )}
        <Box
          role="group"
          aria-labelledby={supportedId}
          aria-describedby={readingNote ? noteId : undefined}
          sx={GRID_SX}
        >
          {liveItems.map((item) => (
            <FrameworkRow
              key={item.id}
              item={item}
              onPick={onPick}
              disabled={!readingAvailable || disabled}
            />
          ))}
        </Box>
      </Box>

      <Box
        sx={{
          px: 1,
          pt: 1.25,
          pb: 1.25,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        {/* Closed by default: what's not live yet shouldn't compete with what is. */}
        <ButtonBase
          id={soonId}
          aria-expanded={soonOpen}
          aria-controls={soonListId}
          onClick={() => setSoonOpen((o) => !o)}
          sx={{
            gap: 0.5,
            px: 1,
            py: 0.25,
            borderRadius: "4px",
            ...T12,
            fontWeight: 600,
            color: "text.secondary",
            "&:hover": { color: "text.primary" },
            "&.Mui-focusVisible": focusRing,
          }}
        >
          <Iconify
            icon={
              soonOpen
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={12}
          />
          Coming soon
          <Box component="span" sx={{ fontWeight: 400 }}>
            {comingSoonItems.length}
          </Box>
        </ButtonBase>
        <Collapse in={soonOpen} id={soonListId}>
          <Box
            role="group"
            aria-label="Coming soon"
            sx={[GRID_SX, { pt: 0.75 }]}
          >
            {comingSoonItems.map((item) => (
              <FrameworkRow key={item.id} item={item} soon />
            ))}
          </Box>
        </Collapse>
      </Box>
    </Box>
  );
}
SdkFrameworks.propTypes = {
  liveItems: PropTypes.array.isRequired,
  comingSoonItems: PropTypes.array.isRequired,
  onPick: PropTypes.func.isRequired,
  readingNote: PropTypes.string,
  disabled: PropTypes.bool,
};
