import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import SectionCard from "../../components/SectionCard";
import { MONO, WORLD_COPY, toolNamesOf } from "./world.constants";

const C = WORLD_COPY.noWorld;

function ToolNames({ names }) {
  return (
    <>
      {C.toolsLead}
      <Box component="span" sx={{ fontFamily: MONO, color: "text.primary" }}>
        {names.join(", ")}
      </Box>
      {C.toolsTail}
    </>
  );
}
ToolNames.propTypes = { names: PropTypes.arrayOf(PropTypes.string) };

// `bare` drops the card, for a page that sets it right above another card.
export default function ConnectOnlyWorld({ env, sx, bare = false }) {
  const names = toolNamesOf(env);
  if (bare) {
    return (
      <Box sx={sx}>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {C.title}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
          {C.subtitle}
        </Typography>
        {names.length > 0 && (
          <Typography
            sx={{ typography: "s2", color: "text.secondary", mt: 0.5 }}
          >
            <ToolNames names={names} />
          </Typography>
        )}
      </Box>
    );
  }
  return (
    <SectionCard roomy title={C.title} subtitle={C.subtitle} sx={sx}>
      {names.length > 0 && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "120px minmax(0, 1fr)",
            columnGap: 2,
            px: 2.5,
            py: 1.25,
          }}
        >
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {C.tools(names.length)}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            <ToolNames names={names} />
          </Typography>
        </Box>
      )}
    </SectionCard>
  );
}

ConnectOnlyWorld.propTypes = {
  env: PropTypes.object,
  sx: PropTypes.object,
  bare: PropTypes.bool,
};
