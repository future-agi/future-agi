import React, { useContext, useId } from "react";
import PropTypes from "prop-types";
import { useLocation } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { InfoHint } from "../../components/frame";
import { catalogBrowseState } from "../catalog/queryState";
import { copyText } from "../copyText";
import { modelPath } from "../modelLinks";
import { COMPARE_FIELDS, comparisonFacts } from "./comparisonFacts";
import { ModelCompareContext } from "./useModelCompare";

export default function ModelCompareDrawer({ data }) {
  const { ids, open, close, toggle } = useContext(ModelCompareContext);
  const location = useLocation();
  const titleId = useId();
  const { rows, catalog, status, providerAccessState } = data;
  const selected = ids.map((id) => {
    const row = rows?.find((item) => item.id === id);
    return { id, row, facts: comparisonFacts(row) };
  });
  const staleNotes = [
    !rows && (catalog.error || status.error)
      ? "Could not load comparison facts."
      : null,
    rows && (catalog.error || status.error)
      ? "Catalog or model status may be stale; check before relying on access or prices."
      : null,
    providerAccessState !== "ready" ? "Own-key access is not verified." : null,
  ].filter(Boolean);
  const retrying =
    catalog.isFetching || status.isFetching || data.providers?.isFetching;
  const retry = () => {
    if (catalog.error) catalog.refetch();
    if (status.error) status.refetch();
    if (providerAccessState !== "ready") data.providers?.refetch?.();
  };
  const browseState = { gatewayModelBrowse: catalogBrowseState(location) };
  const share = () =>
    copyText(
      new URL(
        `${location.pathname}${location.search}${location.hash}`,
        window.location.origin,
      ).href,
      "Comparison link copied",
    );
  return (
    <SideDrawer
      anchor="right"
      size="lg"
      // Transparent backdrop, as on the environment screens: the page behind stays readable.
      ModalProps={{
        BackdropProps: { style: { backgroundColor: "transparent" } },
      }}
      open={open}
      onClose={close}
      PaperProps={{
        role: "dialog",
        "aria-modal": true,
        "aria-labelledby": titleId,
        sx: {
          width: { xs: "100%", md: 960 },
          maxWidth: "100%",
          bgcolor: "background.paper",
        },
      }}
    >
      <Stack
        spacing={2}
        sx={{ p: { xs: 2, md: 3 }, minHeight: 0, height: "100%" }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          gap={2}
        >
          <Typography id={titleId} component="h2" typography="m1">
            Compare models
          </Typography>
          <IconButton size="small" aria-label="Close" onClick={close}>
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>
        <Typography typography="s2" color="text.secondary">
          Catalog facts side by side, at provider list prices in USD; no test
          requests are sent.
          <InfoHint
            label="About these prices"
            title="List prices are not proof of a configured route. With your own key, your provider bills you directly."
          />
        </Typography>
        {staleNotes.length > 0 ? (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={retrying}
                onClick={retry}
              >
                Try again
              </Button>
            }
          >
            {staleNotes.join(" ")}
          </Alert>
        ) : (
          ids.length < 2 && (
            <Alert severity="info">
              Select at least two models to compare. Close this panel to add
              another.
            </Alert>
          )
        )}
        {!rows ? (
          <Box role="status" aria-label="Loading comparison facts">
            {Array.from({ length: 6 }, (_, i) => (
              <Skeleton
                key={i}
                variant="rectangular"
                height={36}
                sx={{ mb: 0.5 }}
              />
            ))}
          </Box>
        ) : (
          <TableContainer
            tabIndex={0}
            role="region"
            aria-label="Model comparison facts"
            sx={{
              flex: 1,
              minHeight: 0,
              overflow: "auto",
            }}
          >
            <Table
              size="small"
              stickyHeader
              aria-label="Model comparison"
              sx={{
                minWidth: 200 + selected.length * 220,
                tableLayout: "fixed",
                "& th, & td": {
                  verticalAlign: "top",
                  borderColor: "divider",
                  p: 1.5,
                  overflowWrap: "anywhere",
                },
              }}
            >
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: 200, bgcolor: "background.neutral" }}>
                    Catalog fact
                  </TableCell>
                  {selected.map(({ id, row }) => (
                    <TableCell
                      key={id}
                      scope="col"
                      sx={{ bgcolor: "background.neutral" }}
                    >
                      <Stack spacing={0.75}>
                        {row && modelPath(id) ? (
                          <Link
                            color="text.link"
                            underline="hover"
                            component={RouterLink}
                            href={modelPath(id)}
                            state={browseState}
                            typography="s1"
                            fontWeight="fontWeightMedium"
                          >
                            {row.name}
                          </Link>
                        ) : (
                          <Typography typography="s1">{id}</Typography>
                        )}
                        {row && (
                          <Typography typography="s2" color="text.secondary">
                            {id}
                          </Typography>
                        )}
                        <Stack direction="row" flexWrap="wrap" gap={0.75}>
                          {row && modelPath(id) && (
                            <>
                              {row.type === "chat" && (
                                <Button
                                  component={RouterLink}
                                  href={modelPath(id, "try")}
                                  state={browseState}
                                  size="small"
                                  variant="outlined"
                                  aria-label={`Try ${row.name}`}
                                >
                                  Try
                                </Button>
                              )}
                              <Button
                                component={RouterLink}
                                href={modelPath(id, "api")}
                                state={browseState}
                                size="small"
                                variant="outlined"
                                aria-label={`API ${row.name}`}
                              >
                                API
                              </Button>
                            </>
                          )}
                          <Button
                            size="small"
                            variant="outlined"
                            aria-label={`Remove ${id}`}
                            onClick={() => toggle(id)}
                          >
                            Remove
                          </Button>
                        </Stack>
                      </Stack>
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {COMPARE_FIELDS.map(([key, label]) => (
                  <TableRow key={key}>
                    <TableCell component="th" scope="row">
                      <Typography typography="s2" fontWeight="fontWeightMedium">
                        {label}
                      </Typography>
                    </TableCell>
                    {selected.map(({ id, facts }) => (
                      <TableCell key={id}>
                        <Typography
                          typography="s1"
                          sx={{
                            whiteSpace: "pre-line",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {facts[key].value}
                        </Typography>
                        {facts[key].reason && (
                          <Typography
                            typography="s2"
                            color="text.secondary"
                            sx={{ mt: 0.5 }}
                          >
                            {facts[key].reason}
                          </Typography>
                        )}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            justifyContent: "space-between",
            gap: 1,
          }}
        >
          <Button variant="outlined" onClick={close}>
            Continue selecting
          </Button>
          <Button variant="contained" color="primary" onClick={share}>
            Copy comparison link
          </Button>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
ModelCompareDrawer.propTypes = { data: PropTypes.object.isRequired };
