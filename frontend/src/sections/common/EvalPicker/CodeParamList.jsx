import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import CodeParamField from "./CodeParamField";

// The Parameters section of a code eval. `mappableParams` (the customer's own
// code) can be mapped like an input instead of holding one fixed value.
const CodeParamList = ({
  entries,
  values,
  descriptions,
  onChange,
  mappableParams,
  mappedParams,
  onMappedChange,
}) => (
  <Box sx={{ mt: 2 }}>
    <Typography variant="subtitle2" sx={{ mb: 1 }}>
      Parameters
    </Typography>
    {entries.map(([key, schema]) => {
      const mapped = mappedParams.includes(key);
      return (
        <Box key={key} sx={{ mb: 1 }}>
          {mapped ? (
            <Typography variant="body2" color="text.secondary">
              {key} is mapped with the other variables.
            </Typography>
          ) : (
            <CodeParamField
              name={key}
              schema={schema}
              value={values?.[key]}
              helperText={descriptions?.[key] || schema?.description || ""}
              onChange={onChange}
            />
          )}
          {mappableParams.includes(key) && (
            <Button size="small" onClick={() => onMappedChange(key, !mapped)}>
              {mapped ? `Use a fixed value for ${key}` : `Map ${key} instead`}
            </Button>
          )}
        </Box>
      );
    })}
  </Box>
);

CodeParamList.propTypes = {
  entries: PropTypes.array.isRequired,
  values: PropTypes.object,
  descriptions: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  mappableParams: PropTypes.arrayOf(PropTypes.string).isRequired,
  mappedParams: PropTypes.arrayOf(PropTypes.string).isRequired,
  onMappedChange: PropTypes.func.isRequired,
};

export default CodeParamList;
