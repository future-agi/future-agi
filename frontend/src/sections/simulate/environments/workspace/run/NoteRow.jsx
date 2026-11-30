import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

/** One row of the box: its label and count, a quiet note, an action on the right, then what it lists. */
export default function NoteRow({
  label,
  count,
  note,
  action,
  children,
  ...rest
}) {
  return (
    <Box
      sx={{
        px: 1.5,
        pt: 1,
        pb: 1,
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
      {...rest}
    >
      <Stack direction="row" alignItems="center" spacing={1}>
        <Typography sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
          <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
            {label}
          </Box>
          <Box component="span" sx={{ color: "text.secondary" }}>
            {` · ${count}`}
          </Box>
          {note && (
            <Box
              component="span"
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {` · ${note}`}
            </Box>
          )}
        </Typography>
        {action}
      </Stack>
      <Box sx={{ minWidth: 0, mt: 0.5 }}>{children}</Box>
    </Box>
  );
}
NoteRow.propTypes = {
  label: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  note: PropTypes.string,
  action: PropTypes.node,
  children: PropTypes.node,
};
