import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { expect, waitFor } from "storybook/test";
import ChipPopover from "./ChipPopover";
import { stripSources } from "./whyApi";
import { TOOL_EVENT_ROW, toolExplanation } from "./__tests__/whyFixtures";

// The tool chip's popover as the page opens it, under its chip: a tool change
// ruled out because the sessions without the leading change held.

const noop = () => {};

function OpenToolChip({ explanation }) {
  const anchor = useRef(null);
  const [anchorEl, setAnchorEl] = useState(null);
  // The popover opens once its chip is on the page.
  useEffect(() => setAnchorEl(anchor.current), []);
  const source =
    stripSources(explanation.result).find((item) => item.lane === "tool") ??
    null;
  return (
    <Box sx={{ p: 2 }}>
      <Box ref={anchor} component="span">
        Tool
      </Box>
      <ChipPopover
        anchorEl={anchorEl}
        source={source}
        explanation={explanation}
        onClose={noop}
      />
    </Box>
  );
}

OpenToolChip.propTypes = { explanation: PropTypes.object.isRequired };

// The popover renders outside the story's root, in the page's body.
const popover = () =>
  waitFor(() => {
    const found = document.body.querySelector('[role="dialog"]');
    if (!found) throw new Error("The chip's popover is not open yet");
    return found;
  });

// At the popover's 320px, the tool's speed and the sessions that held sit
// side by side: both drawn, one top, the held one to the right, and both
// inside the popover.
const sideBySide = async () => {
  const dialog = await popover();
  const box = dialog.getBoundingClientRect();
  await expect(box.width).toBeLessThanOrEqual(320);
  const columns = ["why-tool-speed", "why-tool-held"].map((id) =>
    dialog.querySelector(`[data-testid="${id}"]`).getBoundingClientRect(),
  );
  const pictures = [
    ...dialog.querySelectorAll(
      '[data-testid="why-tool-proof"] svg[role="img"]',
    ),
  ].map((picture) => picture.getBoundingClientRect());
  await expect(pictures).toHaveLength(2);
  for (const rect of pictures) {
    await expect(rect.width).toBeGreaterThan(0);
    await expect(rect.height).toBeGreaterThan(0);
    await expect(rect.left).toBeGreaterThanOrEqual(box.left);
    await expect(rect.right).toBeLessThanOrEqual(box.right);
  }
  const [speed, held] = columns;
  await expect(Math.abs(held.top - speed.top)).toBeLessThan(1);
  await expect(held.left).toBeGreaterThanOrEqual(speed.right);
};

export default {
  title: "Sections/InsightsHub/Why/ChipPopover",
  component: ChipPopover,
};

export const ToolChangeRuledOut = {
  render: () => <OpenToolChip explanation={toolExplanation()} />,
  play: sideBySide,
};

// One hour with enough calls: the measured change in words, no line.
export const ToolChangeWithOneHour = {
  render: () => (
    <OpenToolChip
      explanation={toolExplanation({
        event: {
          ...TOOL_EVENT_ROW,
          diff: {
            ...TOOL_EVENT_ROW.diff,
            series: TOOL_EVENT_ROW.diff.series.slice(3, 4),
          },
        },
      })}
    />
  ),
};
