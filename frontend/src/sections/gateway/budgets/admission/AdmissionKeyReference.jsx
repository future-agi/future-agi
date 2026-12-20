import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import CopyReference from "../CopyReference";

export default function AdmissionKeyReference({ label, name, value, onEdit }) {
  return (
    <Stack spacing={0.25}>
      <Typography variant="s3" color="text.secondary">
        {label}
      </Typography>
      <Stack direction="row" alignItems="center" gap={0.5} flexWrap="wrap">
        <Typography variant="s1" sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
          {name}
        </Typography>
        <CopyReference value={value} label={name} />
        <Button
          variant="outlined"
          size="small"
          aria-label={`Edit ${label} reference`}
          onClick={onEdit}
        >
          Edit reference
        </Button>
      </Stack>
    </Stack>
  );
}

AdmissionKeyReference.propTypes = {
  label: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onEdit: PropTypes.func.isRequired,
};
