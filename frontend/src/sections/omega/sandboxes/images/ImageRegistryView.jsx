import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

const FRONTIER_IMAGES = [
  {
    id: "python-ml",
    name: "python-ml",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "python:3.12-slim-bookworm",
    contentDigest: "sha256:9f2a4c8d1e70b411c9e8d3124ab5f8910e4c92a76f3d8a12b4c5e6f708192a3b",
    gpuRequired: false,
    exposedPorts: [8000, 8888],
    warmPoolTarget: 6,
    warmPoolReady: 6,
    buildDurationMs: 2.4,
    cacheHitLayers: 6,
    totalLayers: 6,
    description: "Python 3.12 + uv + NumPy/Pandas/SciPy/Matplotlib + Jupyter code kernel",
    dockerfile: [
      "FROM python:3.12-slim-bookworm",
      "ENV DEBIAN_FRONTEND=noninteractive",
      "RUN apt-get update && apt-get install -y --no-install-recommends git curl build-essential",
      "RUN pip install --no-cache-dir uv numpy pandas scipy matplotlib ipython",
      "WORKDIR /workspace",
      "EXPOSE 8000 8888",
    ].join("\n"),
    layers: [
      { instruction: "FROM python:3.12-slim-bookworm", cached: true, durationMs: 0.3 },
      { instruction: "ENV DEBIAN_FRONTEND=noninteractive", cached: true, durationMs: 0.1 },
      { instruction: "RUN apt-get install git curl build-essential", cached: true, durationMs: 0.6 },
      { instruction: "RUN pip install uv numpy pandas scipy matplotlib", cached: true, durationMs: 0.8 },
      { instruction: "WORKDIR /workspace", cached: true, durationMs: 0.2 },
      { instruction: "EXPOSE 8000 8888", cached: true, durationMs: 0.4 },
    ],
  },
  {
    id: "node-fullstack",
    name: "node-fullstack",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "node:22-bookworm-slim",
    contentDigest: "sha256:4a7c9e210f82b534d2e7c9018fb3a7459d2e81b65c4a7f30e1d9c8b7a6f5e4d3",
    gpuRequired: false,
    exposedPorts: [3000, 5173],
    warmPoolTarget: 6,
    warmPoolReady: 6,
    buildDurationMs: 2.1,
    cacheHitLayers: 5,
    totalLayers: 5,
    description: "Node 22 + pnpm + TypeScript + Vite/Next.js live HMR preview runtime",
    dockerfile: [
      "FROM node:22-bookworm-slim",
      "ENV DEBIAN_FRONTEND=noninteractive",
      "RUN corepack enable && npm install -g pnpm tsx vite",
      "WORKDIR /workspace",
      "EXPOSE 3000 5173",
    ].join("\n"),
    layers: [
      { instruction: "FROM node:22-bookworm-slim", cached: true, durationMs: 0.3 },
      { instruction: "ENV DEBIAN_FRONTEND=noninteractive", cached: true, durationMs: 0.1 },
      { instruction: "RUN corepack enable && npm install -g pnpm tsx vite", cached: true, durationMs: 1.1 },
      { instruction: "WORKDIR /workspace", cached: true, durationMs: 0.2 },
      { instruction: "EXPOSE 3000 5173", cached: true, durationMs: 0.4 },
    ],
  },
  {
    id: "rust-systems",
    name: "rust-systems",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "rust:1.83-slim-bookworm",
    contentDigest: "sha256:7d1e8a34c9b2f5601a4e7c890b2d3f456a7c8e90123456789abcdef012345678",
    gpuRequired: false,
    exposedPorts: [8080],
    warmPoolTarget: 2,
    warmPoolReady: 2,
    buildDurationMs: 1.9,
    cacheHitLayers: 4,
    totalLayers: 4,
    description: "Rust 1.83 + cargo-nextest + clippy + mold linker for low-latency systems builds",
    dockerfile: [
      "FROM rust:1.83-slim-bookworm",
      "RUN rustup component add clippy rustfmt",
      "WORKDIR /workspace",
      "EXPOSE 8080",
    ].join("\n"),
    layers: [
      { instruction: "FROM rust:1.83-slim-bookworm", cached: true, durationMs: 0.4 },
      { instruction: "RUN rustup component add clippy rustfmt", cached: true, durationMs: 0.9 },
      { instruction: "WORKDIR /workspace", cached: true, durationMs: 0.2 },
      { instruction: "EXPOSE 8080", cached: true, durationMs: 0.4 },
    ],
  },
  {
    id: "go-cloud",
    name: "go-cloud",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "golang:1.23-bookworm",
    contentDigest: "sha256:2b8f4d91a3c6e7054f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f70",
    gpuRequired: false,
    exposedPorts: [8080],
    warmPoolTarget: 2,
    warmPoolReady: 2,
    buildDurationMs: 1.6,
    cacheHitLayers: 3,
    totalLayers: 3,
    description: "Go 1.23 + delve + golangci-lint for cloud agents and MCP servers",
    dockerfile: "FROM golang:1.23-bookworm\nWORKDIR /workspace\nEXPOSE 8080",
    layers: [
      { instruction: "FROM golang:1.23-bookworm", cached: true, durationMs: 0.8 },
      { instruction: "WORKDIR /workspace", cached: true, durationMs: 0.3 },
      { instruction: "EXPOSE 8080", cached: true, durationMs: 0.5 },
    ],
  },
  {
    id: "browser-playwright",
    name: "browser-playwright",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "mcr.microsoft.com/playwright:v1.50.0-noble",
    contentDigest: "sha256:6c4a1f98e2d7b3509a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f",
    gpuRequired: false,
    exposedPorts: [9222, 6080],
    warmPoolTarget: 4,
    warmPoolReady: 4,
    buildDurationMs: 2.3,
    cacheHitLayers: 3,
    totalLayers: 3,
    description: "Chromium/WebKit/Firefox headless computer-use browser + Playwright + Xvfb",
    dockerfile: "FROM mcr.microsoft.com/playwright:v1.50.0-noble\nWORKDIR /workspace\nEXPOSE 9222 6080",
    layers: [
      { instruction: "FROM mcr.microsoft.com/playwright:v1.50.0-noble", cached: true, durationMs: 1.5 },
      { instruction: "WORKDIR /workspace", cached: true, durationMs: 0.3 },
      { instruction: "EXPOSE 9222 6080", cached: true, durationMs: 0.5 },
    ],
  },
  {
    id: "gpu-cuda",
    name: "gpu-cuda",
    tag: "frontier",
    visibility: "frontier",
    baseImage: "nvidia/cuda:12.6.0-runtime-ubuntu24.04",
    contentDigest: "sha256:8e5c3b19d4f2a7068b9c0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a",
    gpuRequired: true,
    exposedPorts: [8000, 8888],
    warmPoolTarget: 2,
    warmPoolReady: 2,
    buildDurationMs: 2.8,
    cacheHitLayers: 4,
    totalLayers: 4,
    description: "CUDA 12.6 + PyTorch + FlashAttention ready for T4/L4/A10G/L40S/A100/H100",
    dockerfile: [
      "FROM nvidia/cuda:12.6.0-runtime-ubuntu24.04",
      "ENV DEBIAN_FRONTEND=noninteractive",
      "RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip git",
      "WORKDIR /workspace",
      "EXPOSE 8000 8888",
    ].join("\n"),
    layers: [
      { instruction: "FROM nvidia/cuda:12.6.0-runtime-ubuntu24.04", cached: true, durationMs: 1.2 },
      { instruction: "ENV DEBIAN_FRONTEND=noninteractive", cached: true, durationMs: 0.2 },
      { instruction: "RUN apt-get install python3 python3-pip git", cached: true, durationMs: 0.9 },
      { instruction: "WORKDIR /workspace & EXPOSE 8000 8888", cached: true, durationMs: 0.5 },
    ],
  },
];

function sdkSnippetFor(image) {
  return [
    `# Python SDK (or fagi sandbox image build --name ${image.name})`,
    `from omega_client import Sandbox, SandboxImage`,
    ``,
    `img = SandboxImage.from_base("${image.baseImage}")`,
    `    .workdir("/workspace")`,
    `    .expose(${(image.exposedPorts || [8000]).join(", ")})`,
    ``,
    `with Sandbox.create(image="${image.id}", cpu=2, memory_mb=4096${image.gpuRequired ? ', gpu="L4"' : ""}) as sbx:`,
    `    print(sbx.exec("uname -a").stdout)`,
  ].join("\n");
}

/**
 * Dedicated 2-pane Custom Images & Frontier Templates Registry.
 * Left pane: curated frontier templates + workspace custom images with digest & warm slots.
 * Right pane: Dockerfile/SDK inspector, content-addressed layer cache stack, warm-pool stepper, and inline builder.
 */
export default function ImageRegistryView({ onLaunchWithImage }) {
  const [images, setImages] = useState(FRONTIER_IMAGES);
  const [selectedId, setSelectedId] = useState(FRONTIER_IMAGES[0].id);
  const [specTab, setSpecTab] = useState("dockerfile");
  const [buildingOpen, setBuildingOpen] = useState(false);
  const [name, setName] = useState("");
  const [tag, setTag] = useState("v1");
  const [warmTarget, setWarmTarget] = useState("2");
  const [gpuRequired, setGpuRequired] = useState(false);
  const [dockerfileText, setDockerfileText] = useState(
    "FROM python:3.12-slim-bookworm\nRUN pip install --no-cache-dir uv fastapi uvicorn\nWORKDIR /workspace\nEXPOSE 8000\n",
  );
  const [buildError, setBuildError] = useState("");

  const selected = useMemo(
    () => images.find((img) => img.id === selectedId) || images[0],
    [images, selectedId],
  );

  const handleBuildSubmit = (event) => {
    event.preventDefault();
    const cleanName = name.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9._-]{0,63}$/.test(cleanName)) {
      setBuildError("Use lowercase letters, numbers, dots, underscores, or hyphens.");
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
    const targetNum = Math.max(0, Math.min(64, Number.parseInt(warmTarget, 10) || 0));
    const base =
      lines.find((l) => /^FROM\s+/i.test(l))?.replace(/^FROM\s+/i, "").trim() ||
      "python:3.12-slim-bookworm";
    const id = `img_${Date.now().toString(16).padStart(16, "0")}`;
    const created = {
      id,
      name: cleanName,
      tag: tag.trim() || "latest",
      visibility: "workspace",
      baseImage: base,
      contentDigest: `sha256:${id.slice(4)}${"a7f3e19c4b2d8056".repeat(3)}`.slice(0, 71),
      gpuRequired,
      exposedPorts: [8000],
      warmPoolTarget: targetNum,
      warmPoolReady: targetNum,
      buildDurationMs: 1.8,
      cacheHitLayers: Math.max(0, lines.length - 1),
      totalLayers: lines.length,
      description: `Workspace custom image (${cleanName}:${tag.trim() || "latest"})`,
      dockerfile: lines.join("\n"),
      layers: lines.map((instruction, idx) => ({
        instruction,
        cached: idx === 0,
        durationMs: idx === 0 ? 0.2 : 0.6,
      })),
    };
    setImages((prev) => [created, ...prev]);
    setSelectedId(created.id);
    setBuildingOpen(false);
    setBuildError("");
    setName("");
  };

  const adjustWarm = (delta) => {
    setImages((prev) =>
      prev.map((img) => {
        if (img.id !== selected.id) return img;
        const next = Math.max(0, Math.min(64, (img.warmPoolTarget || 0) + delta));
        return { ...img, warmPoolTarget: next, warmPoolReady: next };
      }),
    );
  };

  const warmHourlyPreview = ((selected.warmPoolTarget || 0) * 0.012).toFixed(3);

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
            Images & templates registry
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Content-addressed OCI images with deterministic sha256 digests, layer cache, and per-image warm pools.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => setBuildingOpen((open) => !open)}
          data-testid="toggle-image-builder"
        >
          {buildingOpen ? "Close builder" : "Build custom image"}
        </Button>
      </Box>

      {buildingOpen && (
        <Box
          component="form"
          onSubmit={handleBuildSubmit}
          data-testid="image-builder-form"
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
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
              gridTemplateColumns: { xs: "1fr", sm: "2fr 1fr 1fr" },
              gap: 1.5,
            }}
          >
            <TextField
              size="small"
              label="Image name"
              placeholder="ml-research-py312"
              value={name}
              onChange={(e) => setName(e.target.value)}
              inputProps={{ "data-testid": "image-build-name" }}
            />
            <TextField
              size="small"
              label="Tag"
              value={tag}
              onChange={(e) => setTag(e.target.value)}
            />
            <TextField
              size="small"
              label="Warm slots (0–64)"
              type="number"
              value={warmTarget}
              onChange={(e) => setWarmTarget(e.target.value)}
            />
          </Box>
          <TextField
            size="small"
            label="Dockerfile specification"
            multiline
            minRows={4}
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
              label="Require GPU runtime (CUDA T4–H100)"
            />
            <Box sx={{ display: "flex", gap: 1 }}>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => setBuildingOpen(false)}
              >
                Cancel
              </Button>
              <Button
                size="small"
                type="submit"
                variant="contained"
                color="primary"
                data-testid="image-build-submit"
              >
                Build & register image
              </Button>
            </Box>
          </Box>
        </Box>
      )}

      {/* 2-pane split registry */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "340px minmax(0, 1fr)" },
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          overflow: "hidden",
        }}
      >
        {/* Left pane: list */}
        <Box
          sx={{
            minWidth: 0,
            borderRight: { md: "1px solid" },
            borderBottom: { xs: "1px solid", md: "none" },
            borderColor: "divider",
          }}
        >
          {images.map((img) => {
            const isSelected = img.id === selected.id;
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
                data-testid={`image-row-${img.id}`}
                sx={{
                  px: 1.75,
                  py: 1.25,
                  cursor: "pointer",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  bgcolor: isSelected ? "action.selected" : "transparent",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Typography
                    typography="s1"
                    fontWeight={isSelected ? 600 : 500}
                    sx={{ fontFamily: "monospace" }}
                    noWrap
                  >
                    {img.name}:{img.tag}
                  </Typography>
                  <Typography typography="s3" color="text.secondary">
                    {img.visibility === "frontier" ? "Frontier" : "Private"}
                  </Typography>
                </Box>
                <Typography typography="s3" color="text.secondary" noWrap sx={{ mt: 0.25 }}>
                  {img.description}
                </Typography>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    mt: 0.5,
                  }}
                >
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ fontFamily: "monospace" }}
                  >
                    {img.contentDigest.slice(0, 19)}
                  </Typography>
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {img.warmPoolReady}/{img.warmPoolTarget} warm
                    {img.gpuRequired ? " · GPU" : ""}
                  </Typography>
                </Box>
              </Box>
            );
          })}
        </Box>

        {/* Right pane: inspector */}
        <Box sx={{ p: 2, display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
          <Box
            sx={{
              display: "flex",
              alignItems: "flex-start",
              justifyContent: "space-between",
              flexWrap: "wrap",
              gap: 1.5,
            }}
          >
            <Box sx={{ minWidth: 0 }}>
              <Typography
                typography="h5"
                fontWeight={600}
                sx={{ fontFamily: "monospace" }}
              >
                {selected.name}:{selected.tag}
              </Typography>
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ fontFamily: "monospace", mt: 0.25, overflowWrap: "anywhere" }}
              >
                Immutable digest: {selected.contentDigest}
              </Typography>
            </Box>
            <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 1 }}>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => adjustWarm(-1)}
              >
                -1 warm
              </Button>
              <Typography
                typography="s2"
                fontWeight={600}
                sx={{ fontVariantNumeric: "tabular-nums", px: 0.5 }}
              >
                {selected.warmPoolTarget} warm (${warmHourlyPreview}/h)
              </Typography>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => adjustWarm(1)}
              >
                +1 warm
              </Button>
              {onLaunchWithImage && (
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  onClick={() => onLaunchWithImage(selected.id)}
                  data-testid="launch-from-image"
                >
                  Launch sandbox
                </Button>
              )}
            </Box>
          </Box>

          {/* Spec switcher */}
          <Box sx={{ display: "flex", gap: 1 }}>
            <Button
              size="small"
              variant={specTab === "dockerfile" ? "contained" : "outlined"}
              color={specTab === "dockerfile" ? "primary" : "inherit"}
              onClick={() => setSpecTab("dockerfile")}
            >
              Dockerfile
            </Button>
            <Button
              size="small"
              variant={specTab === "sdk" ? "contained" : "outlined"}
              color={specTab === "sdk" ? "primary" : "inherit"}
              onClick={() => setSpecTab("sdk")}
            >
              SDK & fagi CLI
            </Button>
          </Box>

          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.5,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.default",
              fontFamily: "monospace",
              fontSize: 12,
              overflowX: "auto",
              lineHeight: 1.55,
            }}
          >
            {specTab === "dockerfile" ? selected.dockerfile : sdkSnippetFor(selected)}
          </Box>

          {/* Layer cache stack */}
          <Box>
            <Typography typography="s2" fontWeight={600} sx={{ mb: 0.75 }}>
              Layer cache stack ({selected.cacheHitLayers}/{selected.totalLayers} cached ·{" "}
              {selected.buildDurationMs} ms)
            </Typography>
            <Box
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                overflow: "hidden",
              }}
            >
              {selected.layers.map((layer, idx) => (
                <Box
                  key={`${layer.instruction}-${idx}`}
                  sx={{
                    px: 1.5,
                    py: 0.75,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    flexWrap: "wrap",
                    gap: 1,
                    borderBottom:
                      idx < selected.layers.length - 1 ? "1px solid" : "none",
                    borderColor: "divider",
                  }}
                >
                  <Typography
                    typography="s3"
                    sx={{ fontFamily: "monospace", minWidth: 0 }}
                    noWrap
                  >
                    {idx + 1}. {layer.instruction}
                  </Typography>
                  <Typography
                    typography="s3"
                    color={layer.cached ? "success.main" : "text.secondary"}
                    sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
                  >
                    {layer.cached ? "Cached" : "Built"} · {layer.durationMs} ms
                  </Typography>
                </Box>
              ))}
            </Box>
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

ImageRegistryView.propTypes = {
  onLaunchWithImage: PropTypes.func,
};
