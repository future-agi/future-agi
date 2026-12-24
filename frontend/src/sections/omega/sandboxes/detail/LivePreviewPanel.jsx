import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import { replayBlockProps } from "src/utils/replay-block";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import Section from "../components/Section";

/**
 * Signed HTTPS Preview Panel backed by api.mintPreviewToken.
 * Never invents client-side preview URLs, TTLs, or health statuses.
 */
export default function LivePreviewPanel({ sandbox }) {
  const api = useSandboxesApi();
  const [mintingId, setMintingId] = useState(null);
  const [minted, setMinted] = useState({});
  const [mintError, setMintError] = useState("");
  const [copiedId, setCopiedId] = useState("");

  if (sandbox?.state === "destroyed") return null;

  const services = Array.isArray(sandbox?.services) ? sandbox.services : [];

  const handleMint = async (serviceId) => {
    if (typeof api?.mintPreviewToken !== "function") {
      setMintError("Signed preview token API is not available on this deployment.");
      return;
    }
    setMintingId(serviceId);
    setMintError("");
    try {
      const result = await api.mintPreviewToken(sandbox.id, serviceId);
      if (!result?.url) {
        throw new Error("The server did not return a signed preview URL.");
      }
      setMinted((prev) => ({
        ...prev,
        [serviceId]: {
          url: result.url,
          expiresAt: result.expiresAt || result.expires_at || null,
        },
      }));
    } catch (err) {
      setMintError(
        err?.message ||
          "Could not mint a signed preview URL for this service.",
      );
    } finally {
      setMintingId(null);
    }
  };

  const handleCopy = (serviceId, url) => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(url).catch(() => {});
    }
    setCopiedId(serviceId);
    setTimeout(() => setCopiedId(""), 1800);
  };

  return (
    <Section
      title="Live HTTPS preview"
      caption="Mint short-lived signed preview URLs for running sandbox services from the workspace API."
      testId="sandbox-live-preview"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
        {mintError && <Alert severity="error">{mintError}</Alert>}

        {services.length === 0 ? (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="live-preview-empty"
          >
            No running preview services reported for this sandbox. Start a
            service in the sandbox to mint a signed HTTPS preview URL.
          </Typography>
        ) : (
          services.map((svc) => {
            const serviceId = svc.id || String(svc.port);
            const mintedInfo = minted[serviceId];
            return (
              <Box
                key={serviceId}
                sx={{
                  px: 1.5,
                  py: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  bgcolor: "background.default",
                  display: "flex",
                  flexDirection: "column",
                  gap: 0.75,
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    flexWrap: "wrap",
                    gap: 1,
                  }}
                >
                  <Typography typography="s2" fontWeight={600}>
                    {svc.name || `Service ${serviceId}`}
                    {svc.port ? ` (:${svc.port})` : ""}
                  </Typography>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={mintingId === serviceId}
                    onClick={() => handleMint(serviceId)}
                    data-testid={`mint-preview-${serviceId}`}
                  >
                    {mintingId === serviceId
                      ? "Minting..."
                      : mintedInfo
                        ? "Refresh preview URL"
                        : "Mint preview URL"}
                  </Button>
                </Box>
                {mintedInfo && (
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      flexWrap: "wrap",
                      gap: 1,
                    }}
                  >
                    {/* The signed preview link: replay keeps only an empty box. */}
                    <Link
                      {...replayBlockProps()}
                      href={mintedInfo.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid="live-preview-url"
                      sx={{
                        fontFamily: "monospace",
                        fontSize: 11,
                        overflowWrap: "anywhere",
                      }}
                    >
                      {mintedInfo.url}
                    </Link>
                    <Button
                      size="small"
                      variant="text"
                      color="inherit"
                      onClick={() => handleCopy(serviceId, mintedInfo.url)}
                    >
                      {copiedId === serviceId ? "Copied" : "Copy URL"}
                    </Button>
                  </Box>
                )}
              </Box>
            );
          })
        )}
      </Box>
    </Section>
  );
}

LivePreviewPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
