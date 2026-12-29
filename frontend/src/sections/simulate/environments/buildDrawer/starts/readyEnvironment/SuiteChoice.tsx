import { useState } from "react";
import { Box, ButtonBase, Menu, MenuItem, Typography } from "@mui/material";
import { T12, T13 } from "../../drawerStyles";
import { caseCountOf, suiteLabel, suitesOf } from "./readyWorldText";
import type { ReadyWorld, WorldSuite } from "./readyWorld.types";

interface SuiteChoiceProps {
  world: ReadyWorld;
  suite: WorldSuite;
  disabled: boolean;
  onChange: (suiteId: string) => void;
}

/** The suite the agent is measured on, and the menu to change it. */
export default function SuiteChoice({
  world,
  suite,
  disabled,
  onChange,
}: SuiteChoiceProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  return (
    <>
      <Typography sx={{ ...T12, color: "text.secondary", minWidth: 0 }}>
        <Box component="span" sx={{ color: "text.primary", fontWeight: 500 }}>
          {caseCountOf(world, suite)}
        </Box>
        {` · ${suiteLabel(suite)} · `}
        <ButtonBase
          disabled={disabled}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{
            ...T12,
            fontWeight: 500,
            color: "text.primary",
            textDecoration: "underline",
            textUnderlineOffset: 3,
            verticalAlign: "baseline",
          }}
        >
          Change
        </ButtonBase>
      </Typography>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
      >
        {suitesOf(world).map((one) => (
          <MenuItem
            key={one.id}
            selected={one.id === suite.id}
            onClick={() => {
              onChange(one.id);
              setAnchor(null);
            }}
            sx={{ ...T13, gap: 2 }}
          >
            <Box component="span" sx={{ flex: 1 }}>
              {suiteLabel(one)}
            </Box>
            <Box
              component="span"
              sx={{
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {one.scenario_count}
            </Box>
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
