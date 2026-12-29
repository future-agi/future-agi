import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { rawResultParts } from "../../connectors/tool-form";

import JsonBlock from "./JsonBlock";

function RecordedResult({ value, label, maxHeight }) {
  const { text, metadata } = rawResultParts(value);
  return (
    <>
      <JsonBlock value={text} label={label} maxHeight={maxHeight} />
      {metadata && (
        <Box sx={{ mt: 1 }}>
          <Typography typography="s3" color="text.secondary" sx={{ mb: 0.5 }}>
            Result metadata
          </Typography>
          <JsonBlock
            value={metadata}
            label="Result metadata"
            maxHeight={maxHeight}
          />
        </Box>
      )}
    </>
  );
}

RecordedResult.propTypes = {
  value: PropTypes.any,
  label: PropTypes.string,
  maxHeight: PropTypes.number,
};

// Format the recorded answer only after the person opens the disclosure.
export default function RawResult({ value, label = "Raw result", maxHeight }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <Box>
      <Button
        size="small"
        variant="outlined"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen((current) => !current)}
      >
        {open ? "Hide raw result" : "Show raw result"}
      </Button>
      <Box id={id} hidden={!open}>
        {open && (
          <RecordedResult value={value} label={label} maxHeight={maxHeight} />
        )}
      </Box>
    </Box>
  );
}

RawResult.propTypes = {
  value: PropTypes.any,
  label: PropTypes.string,
  maxHeight: PropTypes.number,
};
