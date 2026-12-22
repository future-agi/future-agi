import React from "react";
import PropTypes from "prop-types";
import { Button, MenuItem, MenuList, Tooltip } from "@mui/material";

import CustomPopover, { usePopover } from "src/components/custom-popover";

/**
 * The request drawer's one copy action: "Copy reference". A raw id is never
 * shown as content (1122 ruling, A6); it sits behind this action. This
 * gateway records a request's generation id (the id GET /v1/generation looks
 * up) as its request id, so one button copies both. A log whose generation id
 * differs gets one menu with a request and a generation reference.
 */
export default function CopyIdsButton({ requestId, generationId, onCopy }) {
  const popover = usePopover();
  const separate = Boolean(generationId) && generationId !== requestId;

  if (!separate) {
    return (
      <Tooltip
        title={
          generationId
            ? "Copies the request reference, which is also its generation reference"
            : "Copies the request reference"
        }
        placement="top"
        arrow
        describeChild
      >
        <Button
          variant="outlined"
          onClick={() => onCopy(requestId, "Reference copied")}
        >
          Copy reference
        </Button>
      </Tooltip>
    );
  }

  const copy = (value, label) => {
    popover.onClose();
    onCopy(value, `${label} copied`);
  };

  return (
    <>
      <Button
        variant="outlined"
        aria-haspopup="menu"
        aria-expanded={popover.open ? "true" : undefined}
        onClick={popover.onOpen}
      >
        Copy reference
      </Button>
      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-right"
      >
        <MenuList autoFocusItem={Boolean(popover.open)} dense>
          <MenuItem onClick={() => copy(requestId, "Request reference")}>
            Request reference
          </MenuItem>
          <MenuItem onClick={() => copy(generationId, "Generation reference")}>
            Generation reference
          </MenuItem>
        </MenuList>
      </CustomPopover>
    </>
  );
}

CopyIdsButton.propTypes = {
  requestId: PropTypes.string.isRequired,
  generationId: PropTypes.string,
  onCopy: PropTypes.func.isRequired,
};
