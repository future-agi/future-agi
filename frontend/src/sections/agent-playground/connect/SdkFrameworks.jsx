import PropTypes from "prop-types";
import { useId, useState } from "react";
import { Box, ButtonBase, Stack, Typography } from "@mui/material";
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
  CLI_ENV_LOCATION,
  CLI_STEPS,
  PYTHON_BUILD_AND_RUN,
  PYTHON_BUILD_HELPER,
} from "src/sections/simulate/environments/buildDrawer/starts/fromCode";

const MODE_OPTIONS = [
  { value: "cli", label: "CLI" },
  { value: "python", label: "Python SDK" },
];

const CLI_ENV_NOTE = `${CLI_ENV_LOCATION} Builds and runs are billed to your workspace (create keys in Build → Keys as Owner or Admin; set FI_BASE_URL for self-hosted installs).`;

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
}) {
  const [mode, setMode] = useState("cli");
  const supportedId = useId();
  const noteId = useId();
  const soonId = useId();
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
              {CLI_STEPS[1].body} {CLI_STEPS[1].hint}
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
              disabled={!readingAvailable}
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
        <Typography
          id={soonId}
          sx={{
            px: 1,
            pb: 0.75,
            ...T12,
            fontWeight: 600,
            color: "text.secondary",
          }}
        >
          Coming soon
        </Typography>
        <Box role="group" aria-labelledby={soonId} sx={GRID_SX}>
          {comingSoonItems.map((item) => (
            <FrameworkRow key={item.id} item={item} soon />
          ))}
        </Box>
      </Box>
    </Box>
  );
}
SdkFrameworks.propTypes = {
  liveItems: PropTypes.array.isRequired,
  comingSoonItems: PropTypes.array.isRequired,
  onPick: PropTypes.func.isRequired,
  readingNote: PropTypes.string,
};
