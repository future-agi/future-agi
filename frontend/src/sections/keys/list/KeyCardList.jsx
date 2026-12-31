import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { fDate } from "src/utils/format-time";
import { KeyStatusBadge, MaskedKey } from "./KeyCells";
import KeyRowMenu from "./KeyRowMenu";
import { accessText, expiryText, workspaceText } from "./keyText";

/** The table's columns do not fit a phone: one block per key instead. */
export default function KeyCardList({ rows, onChanged }) {
  return (
    <Box
      component="ul"
      aria-label="Keys"
      sx={{
        m: 0,
        p: 0,
        listStyle: "none",
        flex: 1,
        minHeight: 0,
        overflowY: "auto",
        borderTop: 1,
        borderColor: "divider",
      }}
    >
      {rows.map((row) => (
        <Stack
          key={row.id}
          component="li"
          direction="row"
          spacing={1}
          alignItems="flex-start"
          sx={{ py: 1.25, borderBottom: 1, borderColor: "divider" }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Stack
              direction="row"
              alignItems="center"
              useFlexGap
              sx={{ flexWrap: "wrap", columnGap: 1 }}
            >
              <Typography
                variant="s1"
                sx={{ fontWeight: 500, overflowWrap: "anywhere" }}
              >
                {row.key_name}
              </Typography>
              <KeyStatusBadge row={row} />
            </Stack>
            <MaskedKey value={row.api_key} />
            <Typography
              variant="s1"
              color="text.secondary"
              sx={{ display: "block", mt: 0.5 }}
            >
              {row.workspace === undefined
                ? accessText(row)
                : `${accessText(row)} · ${workspaceText(row)}`}
            </Typography>
            <Typography
              variant="s1"
              color="text.tertiary"
              sx={{ display: "block" }}
            >
              {[
                row.created_by,
                `Created ${fDate(row.created_at)}`,
                row.expires_at && `Expires ${expiryText(row)}`,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          </Box>
          <KeyRowMenu row={row} onChanged={onChanged} />
        </Stack>
      ))}
    </Box>
  );
}

KeyCardList.propTypes = {
  rows: PropTypes.array.isRequired,
  onChanged: PropTypes.func.isRequired,
};
