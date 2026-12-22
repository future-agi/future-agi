import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";

// Facts an admin may need but a first reading does not: closed behind an
// "Advanced details" button until asked for, and nothing is removed.
export default function AdvancedDetails({ children }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <Box>
      <Button
        size="small"
        variant="outlined"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen((value) => !value)}
      >
        Advanced details
      </Button>
      {open && <Box id={id}>{children}</Box>}
    </Box>
  );
}

AdvancedDetails.propTypes = { children: PropTypes.node };
