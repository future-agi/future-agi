import React, { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  REQUEST_CHECK_NOT_SERVED,
  REQUEST_CHECK_ROUTES,
} from "../constants/guardrailRequestRoutes";
import { GATEWAY_MONO } from "../utils/fonts";
import InfoTip from "../components/InfoTip";

// Which requests a Before LLM check reads, route by route, as the gateway
// enforces it (constants/guardrailRequestRoutes.js, from
// api_contracts/gateway/guardrail-request-routes.json). Collapsed by default:
// one line in the Pipeline section (not a card inside it), with what holds
// on every route in its tooltip, and the routes in a plain table.
const READS_RULE =
  "A request a check blocks never reaches the model, and a mask or redaction reaches it or the request is refused. Where a check cannot read part of a request (an audio file, a document, token ids), a check that would block or mask it refuses the request.";
const RequestRoutesCard = () => {
  const [open, setOpen] = useState(false);

  return (
    <Box
      component="section"
      aria-label="Requests Before LLM checks read"
      sx={{ borderTop: "1px solid", borderColor: "divider", pt: 1.5 }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={2}
      >
        <Box
          sx={{ display: "flex", alignItems: "center", gap: 0.25, minWidth: 0 }}
        >
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            color="text.primary"
            noWrap
          >
            Requests Before LLM checks read
          </Typography>
          <Typography
            typography="s1"
            color="text.secondary"
            noWrap
            sx={{ ml: 0.75 }}
          >
            {REQUEST_CHECK_ROUTES.length} routes
          </Typography>
          <InfoTip title={READS_RULE} label="What happens on a route" />
        </Box>
        <Button
          variant="outlined"
          size="small"
          onClick={() => setOpen((v) => !v)}
          endIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={18}
            />
          }
          sx={{ flexShrink: 0 }}
        >
          {open ? "Hide routes" : "Show routes"}
        </Button>
      </Stack>
      <Collapse in={open} unmountOnExit>
        <TableContainer sx={{ mt: 1 }}>
          <Table aria-label="Routes Before LLM checks read">
            <TableHead>
              <TableRow>
                <TableCell>Route</TableCell>
                <TableCell>What the checks read</TableCell>
                <TableCell>
                  Not read: refused by a check that blocks or masks
                </TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {REQUEST_CHECK_ROUTES.map((r) => (
                <TableRow key={r.route}>
                  {/* The design system's table: 12 px values in the
                        secondary colour, the route as the row title, notes
                        and empty marks in the tertiary colour. */}
                  <TableCell
                    sx={{
                      fontFamily: GATEWAY_MONO,
                      whiteSpace: "nowrap",
                      color: "text.primary",
                    }}
                  >
                    {r.route}
                  </TableCell>
                  <TableCell>
                    {r.reads}
                    {r.note && (
                      <Typography
                        component="div"
                        typography="s2"
                        color="text.tertiary"
                      >
                        {r.note}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell
                    sx={r.unread ? undefined : { color: "text.tertiary" }}
                  >
                    {r.unread || "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
        <Typography typography="s2" color="text.tertiary" component="p" mt={1}>
          Images, audio and files inside a chat, Messages, Gemini or Responses
          request are not read and are not refused. This gateway has no route
          for {REQUEST_CHECK_NOT_SERVED.join(", ")}; Realtime answers 501.
        </Typography>
      </Collapse>
    </Box>
  );
};

export default RequestRoutesCard;
