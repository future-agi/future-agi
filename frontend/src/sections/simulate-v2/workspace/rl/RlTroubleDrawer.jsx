import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import { CELL_SX, TABLE_SX } from "./rlFormat";
import { TROUBLE_ROWS } from "./rlTroubleshooting";

/* "Something not working?": problem, then what to do, one line each. */
export default function RlTroubleDrawer({ open, onClose }) {
  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              Troubleshooting
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              What to do when training stops or looks wrong.
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <Table
            size="small"
            sx={{ ...TABLE_SX, "& tbody tr": { height: 44 } }}
          >
            <TableHead>
              <TableRow>
                <TableCell>Problem</TableCell>
                <TableCell>What to do</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {TROUBLE_ROWS.map((r) => (
                <TableRow key={r.problem}>
                  <TableCell
                    sx={{ ...CELL_SX, color: "text.primary", width: "38%" }}
                  >
                    {r.problem}
                  </TableCell>
                  <TableCell sx={CELL_SX}>{r.fix}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      </Box>
    </SideDrawer>
  );
}
RlTroubleDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
};
