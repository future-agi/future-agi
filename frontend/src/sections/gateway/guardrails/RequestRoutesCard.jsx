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

// Which requests a Before LLM check reads, route by route, as the gateway
// enforces it (constants/guardrailRequestRoutes.js, from
// api_contracts/gateway/guardrail-request-routes.json). Collapsed by default:
// the summary line says what holds on every route.
const RequestRoutesCard = () => {
  const [open, setOpen] = useState(false);

  return (
    <Box component="section" aria-label="Requests before LLM checks read">
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={2}
      >
        <Box>
          <Typography component="h3" typography="label_md">
            Requests before LLM checks read
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Before LLM checks read the request on {REQUEST_CHECK_ROUTES.length}{" "}
            routes; what a check cannot read is refused if it would block or
            mask.
          </Typography>
        </Box>
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          onClick={() => setOpen((v) => !v)}
          endIcon={
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={16}
            />
          }
          sx={{ flexShrink: 0 }}
        >
          {open ? "Hide routes" : "Show routes"}
        </Button>
      </Stack>
      <Collapse in={open} unmountOnExit>
        <TableContainer sx={{ mt: 1.5 }}>
          <Table size="small" aria-label="Routes Before LLM checks read">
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
                  <TableCell>
                    <Typography
                      typography="s1"
                      sx={{ fontFamily: GATEWAY_MONO, whiteSpace: "nowrap" }}
                    >
                      {r.route}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography typography="s1">{r.reads}</Typography>
                    {r.note && (
                      <Typography typography="s3" color="text.secondary">
                        {r.note}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography typography="s1" color="text.secondary">
                      {r.unread || "—"}
                    </Typography>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
        <Typography typography="s3" color="text.secondary" component="p" mt={1}>
          Images, audio and files inside a chat, Messages, Gemini or Responses
          request are not read and are not refused. This gateway has no route
          for {REQUEST_CHECK_NOT_SERVED.join(", ")}; Realtime answers 501.
        </Typography>
      </Collapse>
    </Box>
  );
};

export default RequestRoutesCard;
