import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";
import { replayBlockProps } from "src/utils/replay-block";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { servicesNotOffered, useSandboxServices } from "../api/queries";
import SandboxIcon from "../components/SandboxIcon";
import Section from "../components/Section";
import { mayResume } from "../lib/format";
import { sandboxErrorText } from "../lib/offerCopy";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
} from "../lib/routeCapabilities";

const mono = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 11,
};

const NOT_OFFERED =
  "Services and preview links are not available for sandboxes on this deployment. You can still run commands in the sandbox.";

/**
 * The services of a running sandbox and their preview links. The server is
 * asked at once, so a deployment without services says so before anyone starts
 * a server for a preview. Any other failure is shown as a failure, never as an
 * empty list; what was read before stays below it.
 */
export default function PortsPanel({ sandbox }) {
  const api = useSandboxesApi();
  const { enqueueSnackbar } = useSnackbar();
  const active =
    sandbox.state === "active" && !sandbox.pausedAt && !sandbox.readOnly;
  const services = useSandboxServices(sandbox.id, active);
  const [previews, setPreviews] = useState({});
  const [minting, setMinting] = useState(null);

  const mintPreview = async (serviceId) => {
    if (typeof api.mintPreviewToken !== "function") return;
    setMinting(serviceId);
    try {
      const result = await api.mintPreviewToken(sandbox.id, serviceId);
      if (result?.url) {
        setPreviews((prev) => ({ ...prev, [serviceId]: result.url }));
        enqueueSnackbar(`Preview URL minted for ${serviceId}`, {
          variant: "success",
        });
      }
    } catch (error) {
      enqueueSnackbar(error?.message || "Could not mint preview URL.", {
        variant: "error",
      });
    } finally {
      setMinting(null);
    }
  };

  const list = services.data ?? [];
  const refused = isRouteRefusedByGateway(services.error);
  const notOffered = servicesNotOffered(services.error);
  const failed = Boolean(services.error) && !notOffered;

  return (
    <Section
      title="Preview ports & services"
      caption="Isolated preview URLs for HTTP servers running inside this sandbox."
      testId="overview-ports"
      action={
        active && !notOffered && !services.error ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={services.isFetching || services.isPaused}
            onClick={() => void services.refetch()}
            startIcon={<SandboxIcon name="refresh" size={14} />}
            data-testid="ports-check-btn"
          >
            Check ports
          </Button>
        ) : null
      }
    >
      {active && failed && (
        <Alert
          severity="error"
          data-testid="ports-error"
          sx={list.length > 0 ? { mb: 1 } : undefined}
          action={
            <Button
              size="small"
              color="inherit"
              disabled={services.isFetching}
              onClick={() => void services.refetch()}
            >
              Try again
            </Button>
          }
        >
          Couldn&apos;t read this sandbox&apos;s services.{" "}
          {sandboxErrorText(services.error)}
          {list.length > 0 && " Below is what was read before."}
        </Alert>
      )}
      {!active ? (
        <Typography typography="s2" color="text.secondary">
          {mayResume(sandbox)
            ? "Resume this sandbox to inspect running services and preview ports."
            : "Services and preview ports are shown for your own sandboxes while they run."}
        </Typography>
      ) : notOffered ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="ports-unavailable"
        >
          {refused
            ? gatewayRefusalCopy("Previewing a sandbox's services")
            : NOT_OFFERED}
        </Typography>
      ) : failed && list.length === 0 ? null : !services.data ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="ports-reading"
        >
          {services.isPaused
            ? "Your browser has no connection. The services show when it is back."
            : "Checking active sandbox services..."}
        </Typography>
      ) : list.length === 0 ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="ports-empty"
        >
          No services in this sandbox. A service is started with the sandboxes
          API; a server started on the Run tab is not listed here.
        </Typography>
      ) : (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          {list.map((svc) => {
            const previewUrl = previews[svc.id];
            return (
              <Box
                key={svc.id}
                data-testid="service-port-row"
                sx={{
                  p: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  flexWrap: "wrap",
                  gap: 1,
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                    flexWrap: "wrap",
                  }}
                >
                  <Typography typography="s1" fontWeight="fontWeightMedium">
                    {svc.id}
                  </Typography>
                  <Chip
                    size="small"
                    color={svc.status === "running" ? "success" : "default"}
                    variant="outlined"
                    label={svc.status}
                  />
                  {(svc.ports || []).map((port) => (
                    <Chip
                      key={`${port.protocol}-${port.containerPort}`}
                      size="small"
                      variant="outlined"
                      label={`${port.protocol || "http"} :${port.containerPort}`}
                      sx={{ fontFamily: mono.fontFamily }}
                    />
                  ))}
                </Box>
                <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                  {previewUrl ? (
                    // The preview link: session replay keeps only an empty box.
                    <Link
                      {...replayBlockProps()}
                      href={previewUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      typography="s2"
                      sx={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.5,
                        ...mono,
                      }}
                    >
                      Open preview
                      <SandboxIcon name="externalLink" size={13} />
                    </Link>
                  ) : (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={minting === svc.id || svc.status !== "running"}
                      onClick={() => mintPreview(svc.id)}
                      data-testid={`mint-preview-${svc.id}`}
                    >
                      {minting === svc.id ? "Minting..." : "Preview URL"}
                    </Button>
                  )}
                </Box>
              </Box>
            );
          })}
        </Box>
      )}
    </Section>
  );
}

PortsPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
