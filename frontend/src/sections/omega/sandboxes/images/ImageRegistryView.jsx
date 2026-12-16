import React, { useCallback, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import CircularProgress from "@mui/material/CircularProgress";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";

function sdkSnippetFor(image) {
  const imageRef = image.baseImage || image.id;
  const ports = Array.isArray(image.exposedPorts) && image.exposedPorts.length
    ? image.exposedPorts.join(", ")
    : "8000";
  return [
    "# Python SDK (omega_client)",
    "from omega_client import Sandbox",
    "",
    `with Sandbox.create(image="${imageRef}", cpu=2, memory_mb=4096${image.gpuRequired ? ', gpu="L4"' : ""}) as sbx:`,
    '    print(sbx.exec("uname -a").stdout)',
    `# Exposed ports: ${ports}`,
  ].join("\n");
}

/**
 * Custom Images & Templates Registry backed by the real workspace sandboxes API.
 * Never fabricates images, digests, build progress, or warm pool slots locally.
 */
export default function ImageRegistryView({
  caps = null,
  onLaunchWithImage,
  pythonSdkReleased = false,
}) {
  const api = useSandboxesApi();
  const imagesRouteEnabled = isSandboxRouteEnabled(caps, "images");
  const [routeRefused, setRouteRefused] = useState(false);
  const builderEnabled = useMemo(() => {
    if (!imagesRouteEnabled || routeRefused) return false;
    if (caps && typeof caps === "object") {
      return Boolean(
        caps.imageBuilder === true ||
          caps.imageBuilderEnabled === true ||
          caps.features?.imageBuilder === true,
      );
    }
    return typeof api?.buildImage === "function";
  }, [caps, api, imagesRouteEnabled, routeRefused]);
  const [images, setImages] = useState([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [specTab, setSpecTab] = useState("dockerfile");
  const [buildingOpen, setBuildingOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [name, setName] = useState("");
  const [tag, setTag] = useState("v1");
  const [gpuRequired, setGpuRequired] = useState(false);
  const [dockerfileText, setDockerfileText] = useState(
    "FROM python:3.12-slim-bookworm\nRUN pip install --no-cache-dir uv fastapi uvicorn\nWORKDIR /workspace\nEXPOSE 8000\n",
  );
  const [buildError, setBuildError] = useState("");

  const fetchImages = useCallback(
    async (signal) => {
      if (!imagesRouteEnabled) {
        setImages([]);
        setLoading(false);
        setRouteRefused(true);
        setLoadError(gatewayRefusalCopy("The image registry"));
        return;
      }
      if (typeof api?.listImages !== "function") {
        setImages([]);
        setLoading(false);
        setLoadError("Image registry API is not available in this workspace.");
        return;
      }
      setLoading(true);
      setLoadError("");
      setRouteRefused(false);
      try {
        const list = await api.listImages({ signal });
        const normalized = Array.isArray(list) ? list : [];
        setImages(normalized);
        setSelectedId((prev) =>
          normalized.some((item) => item.id === prev)
            ? prev
            : (normalized[0]?.id ?? null),
        );
      } catch (err) {
        if (err?.name === "AbortError") return;
        setImages([]);
        if (isRouteRefusedByGateway(err)) {
          setRouteRefused(true);
          setBuildingOpen(false);
          setLoadError(gatewayRefusalCopy("The image registry"));
        } else {
          setLoadError(
            err?.message ||
              "Could not load workspace sandbox images from the server.",
          );
        }
      } finally {
        setLoading(false);
      }
    },
    [api, imagesRouteEnabled],
  );

  useEffect(() => {
    const controller = new AbortController();
    fetchImages(controller.signal);
    return () => controller.abort();
  }, [fetchImages]);

  const selected = useMemo(
    () => images.find((img) => img.id === selectedId) || images[0] || null,
    [images, selectedId],
  );

  const handleBuildSubmit = async (event) => {
    event.preventDefault();
    const cleanName = name.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(cleanName)) {
      setBuildError(
        "Use lowercase letters, numbers, dots, underscores, or hyphens.",
      );
      return;
    }
    const lines = dockerfileText
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter((l) => l && !l.startsWith("#"));
    if (lines.length === 0) {
      setBuildError("Add at least one Dockerfile instruction.");
      return;
    }
    if (typeof api?.buildImage !== "function") {
      setBuildError("Image build API is not enabled on this deployment.");
      return;
    }
    setSubmitting(true);
    setBuildError("");
    try {
      const response = await api.buildImage({
        name: cleanName,
        tag: tag.trim() || "latest",
        dockerfile: dockerfileText,
        gpuRequired,
      });
      const created = response?.image || response;
      if (!created?.id) {
        throw new Error(
          "Server did not return a built image record. Check the sandbox build backend.",
        );
      }
      setImages((prev) => [
        created,
        ...prev.filter((item) => item.id !== created.id),
      ]);
      setSelectedId(created.id);
      setBuildingOpen(false);
      setName("");
    } catch (err) {
      setBuildError(
        err?.message ||
          "Image build request failed. Ensure the sandbox build service is configured.",
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Box
      data-testid="sandbox-image-registry"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1.5,
        }}
      >
        <Box>
          <Typography typography="h5" fontWeight={600}>
            Images &amp; templates registry
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Workspace OCI images reported by your connected sandbox engine.
          </Typography>
        </Box>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          {!routeRefused && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => fetchImages()}
              disabled={loading}
            >
              Refresh
            </Button>
          )}
          {builderEnabled ? (
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={() => setBuildingOpen((open) => !open)}
              data-testid="toggle-image-builder"
            >
              {buildingOpen ? "Close builder" : "Build custom image"}
            </Button>
          ) : !routeRefused ? (
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="image-builder-unavailable"
            >
              Custom image builds are disabled on this host.
            </Typography>
          ) : null}
        </Box>
      </Box>

      {buildingOpen && (
        <Box
          component="form"
          onSubmit={handleBuildSubmit}
          data-testid="image-builder-form"
          sx={{
            p: 2,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            display: "flex",
            flexDirection: "column",
            gap: 1.5,
          }}
        >
          <Typography typography="s1" fontWeight={600}>
            Build workspace image
          </Typography>
          {buildError && <Alert severity="error">{buildError}</Alert>}
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: { xs: "1fr", sm: "1.6fr 1fr" },
              gap: 1.25,
            }}
          >
            <TextField
              size="small"
              label="Image name"
              placeholder="my-agent-runtime"
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ "data-testid": "builder-image-name" }}
            />
            <TextField
              size="small"
              label="Tag"
              value={tag}
              onChange={(e) => setTag(e.target.value)}
            />
          </Box>
          <TextField
            size="small"
            label="Dockerfile"
            multiline
            minRows={5}
            value={dockerfileText}
            onChange={(e) => setDockerfileText(e.target.value)}
            InputProps={{ sx: { fontFamily: "monospace", fontSize: 12 } }}
          />
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <FormControlLabel
              control={
                <Checkbox
                  size="small"
                  checked={gpuRequired}
                  onChange={(e) => setGpuRequired(e.target.checked)}
                />
              }
              label="Requires GPU runtime"
            />
            <Button
              size="small"
              type="submit"
              variant="contained"
              color="primary"
              disabled={submitting}
              data-testid="builder-submit"
            >
              {submitting ? "Submitting build..." : "Start image build"}
            </Button>
          </Box>
        </Box>
      )}

      {loading && (
        <Box
          sx={{
            p: 3,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            gap: 1.5,
          }}
        >
          <CircularProgress size={18} />
          <Typography typography="s2" color="text.secondary">
            Loading images from sandbox engine...
          </Typography>
        </Box>
      )}

      {!loading && loadError && (
        <Alert
          severity="info"
          data-testid="image-registry-unavailable"
          action={
            routeRefused ? undefined : (
              <Button color="inherit" size="small" onClick={() => fetchImages()}>
                Retry
              </Button>
            )
          }
        >
          {loadError}
        </Alert>
      )}

      {!loading && !loadError && images.length === 0 && (
        <Box
          data-testid="image-registry-empty"
          sx={{
            p: 3,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Typography typography="s1" fontWeight={600} gutterBottom>
            No sandbox images registered yet
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Build a workspace image above or register a base template on your
            connected sandbox host to launch sandboxes from this registry.
          </Typography>
        </Box>
      )}

      {!loading && !loadError && selected && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "280px 1fr" },
            gap: 2,
            alignItems: "start",
          }}
        >
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1.5,
              overflow: "hidden",
              bgcolor: "background.paper",
            }}
          >
            {images.map((img, idx) => {
              const active = img.id === selected.id;
              return (
                <Box
                  key={img.id}
                  role="button"
                  tabIndex={0}
                  onClick={() => setSelectedId(img.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setSelectedId(img.id);
                    }
                  }}
                  sx={{
                    px: 1.5,
                    py: 1.25,
                    cursor: "pointer",
                    bgcolor: active ? "action.selected" : "transparent",
                    borderBottom:
                      idx < images.length - 1 ? "1px solid" : "none",
                    borderColor: "divider",
                  }}
                >
                  <Typography typography="s2" fontWeight={600}>
                    {img.name}
                    {img.tag ? `:${img.tag}` : ""}
                  </Typography>
                  <Typography typography="s3" color="text.secondary">
                    {img.status || "registered"}
                    {img.contentDigest
                      ? ` · ${String(img.contentDigest).slice(0, 19)}`
                      : ""}
                  </Typography>
                </Box>
              );
            })}
          </Box>

          <Box
            sx={{
              p: 2,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1.5,
              bgcolor: "background.paper",
              display: "flex",
              flexDirection: "column",
              gap: 1.5,
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "flex-start",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: 1,
              }}
            >
              <Box>
                <Typography typography="h6" fontWeight={600}>
                  {selected.name}
                  {selected.tag ? `:${selected.tag}` : ""}
                </Typography>
                {selected.description && (
                  <Typography typography="s2" color="text.secondary">
                    {selected.description}
                  </Typography>
                )}
              </Box>
              {typeof onLaunchWithImage === "function" && (
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  onClick={() => onLaunchWithImage(selected)}
                  data-testid="launch-with-image"
                >
                  Launch sandbox
                </Button>
              )}
            </Box>

            {selected.contentDigest && (
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ fontFamily: "monospace", overflowWrap: "anywhere" }}
              >
                Digest: {selected.contentDigest}
              </Typography>
            )}

            {selected.warmPoolAvailable !== false &&
              selected.warmPoolSource !== "virtual" &&
              (selected.warmPoolAvailable === true ||
                selected.warmPoolSource === "live" ||
                selected.warmPoolSource === "containers" ||
                caps?.warmPool === true ||
                caps?.features?.warmPool === true) &&
              (Number(selected.warmPoolReady) > 0 ||
                Number(selected.warmPoolTarget) > 0) && (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  data-testid="image-warm-pool-status"
                >
                  Warm pool reported by host: {Number(selected.warmPoolReady) || 0}{" "}
                  ready / {Number(selected.warmPoolTarget) || 0} target
                </Typography>
              )}

            <Box sx={{ display: "flex", gap: 1 }}>
              <Button
                size="small"
                variant={specTab === "dockerfile" ? "contained" : "outlined"}
                color={specTab === "dockerfile" ? "primary" : "inherit"}
                onClick={() => setSpecTab("dockerfile")}
              >
                Dockerfile
              </Button>
              {pythonSdkReleased && (
                <Button
                  size="small"
                  variant={specTab === "sdk" ? "contained" : "outlined"}
                  color={specTab === "sdk" ? "primary" : "inherit"}
                  onClick={() => setSpecTab("sdk")}
                >
                  SDK snippet
                </Button>
              )}
            </Box>

            <Box
              component="pre"
              sx={{
                m: 0,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.default",
                fontFamily: "monospace",
                fontSize: 12,
                whiteSpace: "pre-wrap",
                overflowX: "auto",
              }}
            >
              {!pythonSdkReleased || specTab === "dockerfile"
                ? selected.dockerfile || "No Dockerfile recorded by the server."
                : sdkSnippetFor(selected)}
            </Box>
          </Box>
        </Box>
      )}
    </Box>
  );
}

ImageRegistryView.propTypes = {
  caps: PropTypes.object,
  onLaunchWithImage: PropTypes.func,
  pythonSdkReleased: PropTypes.bool,
};
