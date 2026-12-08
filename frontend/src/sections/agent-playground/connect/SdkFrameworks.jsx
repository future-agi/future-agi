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
  CLI_STEPS,
  PYTHON_BUILD_AND_RUN,
} from "src/sections/simulate/environments/buildDrawer/starts/fromCode";

const MODE_OPTIONS = [
  { value: "cli", label: "CLI" },
  { value: "python", label: "Python SDK" },
];

const PYTHON_HELPER =
  "Uploads your local agent files and builds and runs in Future AGI. Create an API key pair under Build → Keys.";

const GRID_SX = (t) => ({
  display: "grid",
  gridTemplateColumns: "1fr",
  [t.breakpoints.up("md")]: {
    gridTemplateColumns: "repeat(3, 1fr)",
    columnGap: 4,
  },
});

const ROW_SX = {
  width: "100%",
  justifyContent: "flex-start",
  textAlign: "left",
  gap: 1.25,
  px: 1,
  minHeight: 36,
  borderRadius: "6px",
  "&.Mui-disabled": { opacity: 0.6 },
};

function LiveRow({ item, onPick, disabled }) {
  return (
    <ButtonBase
      disabled={disabled}
      aria-label={`Connect ${item.name}`}
      onClick={() => onPick(item)}
      sx={{
        ...ROW_SX,
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <LogoTile logo={item.logo} icon={item.icon} muted={disabled} />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          noWrap
          sx={{
            typography: "s1",
            fontWeight: 500,
            color: disabled ? "text.secondary" : "text.primary",
          }}
        >
          {item.name}
        </Typography>
      </Box>
    </ButtonBase>
  );
}
LiveRow.propTypes = {
  item: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

function SoonRow({ item }) {
  return (
    <ButtonBase disabled sx={ROW_SX}>
      <Box sx={{ display: "flex", filter: "grayscale(1)", opacity: 0.7 }}>
        <LogoTile logo={item.logo} icon={item.icon} muted />
      </Box>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          noWrap
          sx={{ typography: "s1", fontWeight: 500, color: "text.secondary" }}
        >
          {item.name}
        </Typography>
      </Box>
      <ComingSoonChip compact />
    </ButtonBase>
  );
}
SoonRow.propTypes = { item: PropTypes.object.isRequired };

export default function SdkFrameworks({
  liveItems,
  comingSoonItems,
  onPick,
  readingAvailable = true,
  readingNote = null,
}) {
  const [mode, setMode] = useState("cli");
  const supportedId = useId();
  const soonId = useId();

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
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          flexWrap="wrap"
          gap={1}
        >
          <Typography sx={{ ...T12, fontWeight: 600, color: "text.secondary" }}>
            Build from code
          </Typography>
          <SegmentedToggle
            label="SDK or CLI"
            value={mode}
            onChange={setMode}
            options={MODE_OPTIONS}
          />
        </Stack>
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
            <CodeSnippet
              key="cli-create"
              code={CLI_STEPS[1].cmd}
              copyLabel="Copy environment create command"
            />
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {CLI_STEPS[1].body}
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
              {PYTHON_HELPER}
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
        {!readingAvailable && readingNote && (
          <Typography sx={{ px: 1, pb: 0.75, ...T12, color: "text.secondary" }}>
            {readingNote}
          </Typography>
        )}
        <Box role="group" aria-labelledby={supportedId} sx={GRID_SX}>
          {liveItems.map((item) => (
            <LiveRow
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
            <SoonRow key={item.id} item={item} />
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
  readingAvailable: PropTypes.bool,
  readingNote: PropTypes.string,
};
