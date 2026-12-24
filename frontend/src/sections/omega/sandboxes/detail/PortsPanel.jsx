import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";
import { replayBlockProps } from "src/utils/replay-block";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { useSandboxServices } from "../api/queries";
import SandboxIcon from "../components/SandboxIcon";
import Section from "../components/Section";

const mono = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 11,
};

/**
 * Preview ports & long-running sandbox services panel.
 *
 * Queries `GET /workspace/sandboxes/:id/services` when active and lets the
 * sandbox owner mint isolated per-service preview URLs when the deployment has
 * a separate preview domain configured.
 */
export default function PortsPanel({ sandbox, caps }) {
  const api = useSandboxesApi();
  const { enqueueSnackbar } = useSnackbar();
  const active =
    sandbox.state === "active" && !sandbox.pausedAt && !sandbox.readOnly;
  const autoQuery =
    active &&
    (caps?.services?.supported === true ||
      Array.isArray(sandbox.services));
  const [checked, setChecked] = useState(false);
  const services = useSandboxServices(sandbox.id, autoQuery || (active && checked));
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
  const unavailable =
    services.error?.code === "services_unavailable" ||
    services.error?.status === 503;

  return (
    <Section
      title="Preview ports & services"
      caption="Isolated preview URLs for HTTP servers running inside this sandbox."
      testId="overview-ports"
      action={
        active ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => {
              if (!checked && !autoQuery) setChecked(true);
              else void services.refetch();
            }}
            startIcon={<SandboxIcon name="refresh" size={14} />}
            data-testid="ports-check-btn"
          >
            Check ports
          </Button>
        ) : null
      }
    >
      {!active ? (
        <Typography typography="s2" color="text.secondary">
          Resume this sandbox to inspect running services and preview ports.
        </Typography>
      ) : !autoQuery && !checked ? (
        <Typography typography="s2" color="text.secondary" data-testid="ports-idle">
          Start an HTTP service inside Terminal tab or click Check ports to
          inspect published container ports and mint isolated preview URLs.
        </Typography>
      ) : unavailable ? (
        <Typography typography="s2" color="text.secondary" data-testid="ports-unavailable">
          Preview URLs require a separate wildcard preview domain on this
          deployment. Commands, interactive terminal, and files remain fully
          active.
        </Typography>
      ) : services.isLoading ? (
        <Typography typography="s2" color="text.secondary">
          Checking active sandbox services...
        </Typography>
      ) : list.length === 0 ? (
        <Typography typography="s2" color="text.secondary" data-testid="ports-empty">
          No services running on published container ports. Start a server from
          Terminal tab or via the Sandboxes services API.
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
                <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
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
                      sx={{ display: "inline-flex", alignItems: "center", gap: 0.5, ...mono }}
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
  caps: PropTypes.object,
};
