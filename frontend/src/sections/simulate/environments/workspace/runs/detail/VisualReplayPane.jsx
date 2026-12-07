import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Chip,
  Divider,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { TruncTooltip } from "../../scenarios/ScenarioTableCells";

const SPEEDS = [0.5, 1, 2];

function normalizePersona(raw) {
  if (!raw) return null;
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed ? { name: trimmed, role: "", tooltip: trimmed } : null;
  }
  if (typeof raw === "object") {
    const name = String(raw.name || raw.label || "").trim();
    const role = String(raw.role || raw.title || "").trim();
    const description = String(raw.description || "").trim();
    if (!name && !role) return null;
    const display = name || role;
    const tooltip = [display, role && role !== display ? role : "", description]
      .filter(Boolean)
      .join(" — ");
    return { name: display, role: role !== display ? role : "", tooltip };
  }
  return null;
}

function normalizeCheck(raw) {
  if (!raw) return null;
  if (typeof raw === "string") {
    const name = raw.trim();
    return name ? { name, held: null, judged: null, reason: "" } : null;
  }
  if (typeof raw === "object") {
    const name = String(raw.name || raw.label || raw.check || "").trim();
    if (!name) return null;
    return {
      name,
      held: typeof raw.held === "boolean" ? raw.held : null,
      judged: typeof raw.judged === "boolean" ? raw.judged : null,
      reason: String(raw.reason || raw.detail || raw.message || "").trim(),
    };
  }
  return null;
}

function checkChipColor(chk) {
  if (chk.held === false) return "error";
  if (chk.held === true && chk.judged === true) return "success";
  if (chk.held === true && chk.judged === false) return "info";
  return "default";
}

function siteChangeChipMeta(rawResult) {
  const text = typeof rawResult === "string" ? rawResult.trim() : "";
  if (!text) return { label: "Unknown", color: "default" };
  if (/fail|block|error|denied/i.test(text)) {
    return { label: text, color: "error" };
  }
  if (/roll|revert|pending|skip/i.test(text)) {
    return { label: text, color: "warning" };
  }
  if (/commit|ok|pass|applied|success|saved/i.test(text)) {
    return { label: text, color: "success" };
  }
  return { label: text, color: "default" };
}

export function isSafeMediaUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return true;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function isBlockedStep(step) {
  return Boolean(
    step?.blocked ||
      step?.refusal_code ||
      String(step?.action || "").includes("blocked"),
  );
}

function stepLabel(step) {
  const act = String(step?.action || "step");
  if (step?.x != null && step?.y != null) {
    return `${act} (${step.x}, ${step.y})`;
  }
  if (step?.selector) {
    return `${act} ${step.selector}`;
  }
  if (step?.detail?.url) {
    return `${act} ${step.detail.url}`;
  }
  if (step?.detail?.marker) {
    return `${act} [${step.detail.marker}]`;
  }
  return act;
}

export default function VisualReplayPane({ visualEvidence }) {
  const videoRef = useRef(null);
  const seekingFromStepRef = useRef(false);
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [speedIdx, setSpeedIdx] = useState(1);
  const [showStepKeyframe, setShowStepKeyframe] = useState(false);

  useEffect(() => {
    setSelectedIdx(0);
    setPlaying(false);
    setShowStepKeyframe(false);
  }, [visualEvidence]);

  const steps = useMemo(
    () => (Array.isArray(visualEvidence?.steps) ? visualEvidence.steps : []),
    [visualEvidence],
  );
  const screenshots = useMemo(
    () =>
      Array.isArray(visualEvidence?.screenshots)
        ? visualEvidence.screenshots
        : [],
    [visualEvidence],
  );
  const siteChanges = useMemo(
    () =>
      Array.isArray(visualEvidence?.site_changes)
        ? visualEvidence.site_changes
        : [],
    [visualEvidence],
  );
  const persona = useMemo(
    () => normalizePersona(visualEvidence?.persona),
    [visualEvidence?.persona],
  );
  const expectedChecks = useMemo(
    () =>
      Array.isArray(visualEvidence?.expected_checks)
        ? visualEvidence.expected_checks.map(normalizeCheck).filter(Boolean)
        : [],
    [visualEvidence?.expected_checks],
  );

  if (!visualEvidence) return null;

  const activeStep = steps[selectedIdx] || steps[0] || null;
  const viewport = visualEvidence.viewport || { width: 1280, height: 800 };
  const worksByLabel =
    visualEvidence.works_by === "screen" ? "Screen" : "Page";
  const guards = visualEvidence.cua_guards || null;
  const actionCounts = visualEvidence.action_counts || {};
  const videoUrl = isSafeMediaUrl(visualEvidence.video_url) ? visualEvidence.video_url : null;
  const safeScreenshots = screenshots.filter((s) => isSafeMediaUrl(s?.url));
  const nonBeforeShots = safeScreenshots.filter(
    (s) => !/^(?:frames\/)?before[_-]/i.test(String(s?.frame_ref || s?.label || "")),
  );
  const meaningfulPoster =
    nonBeforeShots[nonBeforeShots.length - 1] ||
    safeScreenshots[safeScreenshots.length - 1];
  const posterUrl = meaningfulPoster?.url || undefined;
  const rldsTrajectory = visualEvidence.rlds_trajectory || null;
  const rldsLabelParts = ["RLDS"];
  if (rldsTrajectory?.step_count != null) {
    rldsLabelParts.push(`${rldsTrajectory.step_count} steps`);
  }
  if (rldsTrajectory?.unique_frames != null) {
    rldsLabelParts.push(`${rldsTrajectory.unique_frames} frames`);
  }
  if (rldsLabelParts.length === 1 && rldsTrajectory?.format) {
    rldsLabelParts.push(String(rldsTrajectory.format).toUpperCase());
  }
  const currentUrl =
    activeStep?.detail?.url ||
    steps.find((s) => s?.detail?.url)?.detail?.url ||
    (visualEvidence.allowed_sites?.[0]
      ? `https://${visualEvidence.allowed_sites[0]}`
      : "sandbox://world");

  const activeFrameRef =
    activeStep?.after_frame || activeStep?.before_frame || null;
  // Match screenshots strictly by frame_ref (never a fragile sha prefix substring);
  // fall back to exact step number only when the step carries no frame_ref.
  const activeShot =
    (activeFrameRef
      ? screenshots.find((s) => s.frame_ref === activeFrameRef)
      : screenshots.find((s) => s.step === activeStep?.step)) ||
    null;

  const togglePlay = () => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) {
      setShowStepKeyframe(false);
      el.play?.().catch(() => {});
      setPlaying(true);
    } else {
      el.pause?.();
      setPlaying(false);
    }
  };

  const cycleSpeed = () => {
    const next = (speedIdx + 1) % SPEEDS.length;
    setSpeedIdx(next);
    if (videoRef.current) {
      videoRef.current.playbackRate = SPEEDS[next];
    }
  };

  const stepTimeSec = (step) => {
    if (!step) return null;
    if (typeof step.t_s === "number") return step.t_s;
    if (typeof step.timestamp_ms === "number") return step.timestamp_ms / 1000;
    if (typeof step.t_ms === "number") return step.t_ms / 1000;
    if (typeof step.at === "number") return step.at;
    return null;
  };

  const handleVideoTimeUpdate = () => {
    const el = videoRef.current;
    if (!el || !steps.length) return;
    if (seekingFromStepRef.current) {
      seekingFromStepRef.current = false;
      return;
    }
    const current = el.currentTime;
    if (!Number.isFinite(current)) return;
    const t0 = stepTimeSec(steps[0]);
    if (t0 !== null) {
      let matched = 0;
      for (let i = 0; i < steps.length; i += 1) {
        const ti = stepTimeSec(steps[i]);
        if (ti !== null && ti - t0 <= current + 0.05) {
          matched = i;
        }
      }
      setSelectedIdx((prev) => (prev === matched ? prev : matched));
      return;
    }
    if (Number.isFinite(el.duration) && el.duration > 0 && steps.length > 1) {
      const ratio = Math.max(0, Math.min(1, current / el.duration));
      const matched = Math.round(ratio * (steps.length - 1));
      setSelectedIdx((prev) => (prev === matched ? prev : matched));
    }
  };

  const handleSelectStep = (idx) => {
    setSelectedIdx(idx);
    if (!playing) {
      setShowStepKeyframe(true);
    }
    const el = videoRef.current;
    if (!el || !Number.isFinite(el.duration) || el.duration <= 0) return;
    const t0 = stepTimeSec(steps[0]);
    const tCur = stepTimeSec(steps[idx]);
    if (t0 !== null && tCur !== null && tCur >= t0) {
      seekingFromStepRef.current = true;
      el.currentTime = Math.min(el.duration, Math.max(0, tCur - t0));
    } else if (steps.length > 1) {
      seekingFromStepRef.current = true;
      el.currentTime = (idx / (steps.length - 1)) * el.duration;
    }
  };

  const hasCoords = activeStep?.x != null && activeStep?.y != null;
  const coordLeftPct = hasCoords
    ? Math.max(0, Math.min(100, (Number(activeStep.x) / viewport.width) * 100))
    : 0;
  const coordTopPct = hasCoords
    ? Math.max(0, Math.min(100, (Number(activeStep.y) / viewport.height) * 100))
    : 0;
  const actionCount = visualEvidence.step_count ?? steps.length;
  const keyframeCount = screenshots.length;

  return (
    <Stack spacing={2} sx={{ p: 2 }} data-testid="visual-replay-pane">
      {(visualEvidence.task || persona || expectedChecks.length > 0) && (
        <Box
          data-testid="replay-task-banner"
          sx={{
            p: 1.5,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Stack direction="row" alignItems="center" justifyContent="space-between" spacing={1} sx={{ mb: 0.75 }}>
            <Typography variant="caption" color="text.secondary" fontWeight={700} sx={{ letterSpacing: 0.5 }}>
              Scenario task
            </Typography>
            {persona ? (
              <TruncTooltip title={persona.tooltip}>
                <Chip
                  size="small"
                  variant="outlined"
                  data-testid="replay-persona-chip"
                  icon={<Iconify icon="solar:user-circle-linear" width={14} />}
                  label={
                    persona.role ? `${persona.name} · ${persona.role}` : persona.name
                  }
                  sx={{ maxWidth: "70%" }}
                />
              </TruncTooltip>
            ) : null}
          </Stack>
          {visualEvidence.task ? (
            <Typography variant="body2" sx={{ color: "text.primary", lineHeight: 1.5 }}>
              {visualEvidence.task}
            </Typography>
          ) : null}
          {expectedChecks.length > 0 ? (
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap sx={{ mt: 1 }}>
              {expectedChecks.map((chk, i) => {
                const chip = (
                  <Chip
                    key={`${chk.name}-${i}`}
                    size="small"
                    variant="soft"
                    color={checkChipColor(chk)}
                    data-testid={`expected-check-chip-${i}`}
                    label={chk.name}
                  />
                );
                return chk.reason ? (
                  <Tooltip key={`${chk.name}-${i}`} arrow title={chk.reason}>
                    {chip}
                  </Tooltip>
                ) : (
                  chip
                );
              })}
            </Stack>
          ) : null}
        </Box>
      )}
      {/* Browser / Screen Replay Frame */}
      <Box
        sx={{
          borderRadius: 1.5,
          border: "1px solid",
          borderColor: "divider",
          overflow: "hidden",
          bgcolor: "grey.900",
        }}
      >
        {/* Top URL / Viewport chrome bar */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.5,
            py: 0.75,
            bgcolor: "grey.800",
            borderBottom: "1px solid rgba(148,163,184,0.2)",
          }}
        >
          <Stack direction="row" spacing={0.5}>
            <Box sx={{ width: 8, height: 8, borderRadius: "50%", bgcolor: "error.main" }} />
            <Box sx={{ width: 8, height: 8, borderRadius: "50%", bgcolor: "warning.main" }} />
            <Box sx={{ width: 8, height: 8, borderRadius: "50%", bgcolor: "success.main" }} />
          </Stack>
          <TruncTooltip title={currentUrl}>
            <Typography
              noWrap
              sx={{
                flex: 1,
                minWidth: 0,
                fontFamily: "monospace",
                fontSize: 12,
                color: "grey.300",
                bgcolor: "grey.900",
                px: 1.25,
                py: 0.25,
                borderRadius: 1,
              }}
              data-testid="replay-url-bar"
            >
              {currentUrl}
            </Typography>
          </TruncTooltip>
          <Tooltip arrow title="Copy URL">
            <IconButton
              size="small"
              aria-label="Copy URL"
              onClick={() => navigator.clipboard?.writeText(currentUrl)}
              sx={{ color: "grey.400", p: 0.25 }}
            >
              <Iconify icon="solar:copy-linear" width={14} />
            </IconButton>
          </Tooltip>
          <Chip
            size="small"
            color="info"
            variant="soft"
            label={`${worksByLabel} · ${viewport.width} × ${viewport.height}`}
          />
          {rldsTrajectory && (
            <Chip
              size="small"
              color="secondary"
              variant="soft"
              component={isSafeMediaUrl(rldsTrajectory.url) ? "a" : "div"}
              href={isSafeMediaUrl(rldsTrajectory.url) ? rldsTrajectory.url : undefined}
              target={isSafeMediaUrl(rldsTrajectory.url) ? "_blank" : undefined}
              rel={isSafeMediaUrl(rldsTrajectory.url) ? "noopener noreferrer" : undefined}
              clickable={isSafeMediaUrl(rldsTrajectory.url)}
              data-testid="replay-rlds-chip"
              label={rldsLabelParts.join(" · ")}
            />
          )}
        </Stack>

        {/* Stage: Video or Screenshot + Animated Coordinate Target Ring */}
        <Box
          sx={{
            position: "relative",
            width: "100%",
            aspectRatio: `${viewport.width} / ${viewport.height}`,
            bgcolor: "common.black",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          {videoUrl ? (
            <>
              <Box
                component="video"
                ref={videoRef}
                src={videoUrl}
                poster={posterUrl}
                preload="metadata"
                playsInline
                onPlay={() => {
                  setShowStepKeyframe(false);
                  setPlaying(true);
                }}
                onPause={() => setPlaying(false)}
                onEnded={() => setPlaying(false)}
                onTimeUpdate={handleVideoTimeUpdate}
                data-testid="visual-replay-video"
                sx={{ width: "100%", height: "100%", objectFit: "contain" }}
              />
              {!playing && showStepKeyframe && isSafeMediaUrl(activeShot?.url) && (
                <Box
                  component="img"
                  src={activeShot.url}
                  alt={`Step ${activeStep?.step || selectedIdx + 1}`}
                  data-testid="visual-replay-paused-keyframe"
                  sx={{
                    position: "absolute",
                    inset: 0,
                    width: "100%",
                    height: "100%",
                    objectFit: "contain",
                    bgcolor: "common.black",
                    pointerEvents: "none",
                  }}
                />
              )}
            </>
          ) : isSafeMediaUrl(activeShot?.url) ? (
            <Box
              component="img"
              src={activeShot.url}
              alt={`Step ${activeStep?.step || 1}`}
              data-testid="visual-replay-screenshot"
              sx={{ width: "100%", height: "100%", objectFit: "contain" }}
            />
          ) : (
            <Stack alignItems="center" spacing={1} sx={{ color: "grey.400", py: 6 }}>
              <Iconify icon="solar:videocamera-record-linear" width={28} />
              <Typography variant="caption">
                No video or keyframe captured for this step
              </Typography>
            </Stack>
          )}

          {hasCoords && (
            <Tooltip
              title={`${activeStep.action} (${activeStep.x}, ${activeStep.y})`}
            >
              <Box
                data-testid="replay-coord-target"
                sx={{
                  position: "absolute",
                  left: `${coordLeftPct}%`,
                  top: `${coordTopPct}%`,
                  transform: "translate(-50%, -50%)",
                  width: 26,
                  height: 26,
                  borderRadius: "50%",
                  border: "2.5px solid",
                  borderColor: "error.main",
                  bgcolor: "rgba(244,63,94,0.22)",
                  pointerEvents: "auto",
                  cursor: "pointer",
                }}
              />
            </Tooltip>
          )}
        </Box>

        {/* Replay controls + segmented step scrubber */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.5,
            py: 0.75,
            bgcolor: "grey.800",
            borderTop: "1px solid rgba(148,163,184,0.2)",
          }}
        >
          <IconButton
            size="small"
            onClick={togglePlay}
            disabled={!videoUrl}
            aria-label={playing ? "Pause replay" : "Play replay"}
            data-testid="replay-play-toggle"
            sx={{ color: "common.white" }}
          >
            <Iconify
              icon={playing ? "solar:pause-bold" : "solar:play-bold"}
              width={16}
            />
          </IconButton>

          <Chip
            size="small"
            onClick={cycleSpeed}
            label={`${SPEEDS[speedIdx]}×`}
            data-testid="replay-speed-toggle"
            sx={{
              color: "grey.200",
              bgcolor: "grey.700",
              cursor: "pointer",
            }}
          />

          <Stack
            direction="row"
            spacing={0.5}
            sx={{ flex: 1, alignItems: "center" }}
            data-testid="replay-step-scrubber"
          >
            {steps.map((step, idx) => {
              const blocked = isBlockedStep(step);
              const active = idx === selectedIdx;
              return (
                <Tooltip key={step.step ?? idx} title={stepLabel(step)}>
                  <Box
                    role="button"
                    tabIndex={0}
                    onClick={() => handleSelectStep(idx)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        handleSelectStep(idx);
                      }
                    }}
                    sx={{
                      flex: 1,
                      height: active ? 8 : 5,
                      borderRadius: 1,
                      cursor: "pointer",
                      bgcolor: blocked
                        ? "error.main"
                        : active
                          ? "info.main"
                          : idx < selectedIdx
                            ? "grey.500"
                            : "grey.700",
                      transition: "all 0.15s ease",
                    }}
                  />
                </Tooltip>
              );
            })}
          </Stack>

          <Typography
            variant="caption"
            sx={{ color: "grey.300", fontFamily: "monospace", minWidth: 72, textAlign: "right" }}
          >
            Step {steps.length ? selectedIdx + 1 : 0} / {steps.length}
          </Typography>
        </Stack>
      </Box>

      {/* Screenshots thumbnail strip */}
      {safeScreenshots.length > 0 && (
        <Box>
          <Typography
            variant="caption"
            color="text.secondary"
            fontWeight={600}
            sx={{ display: "block", mb: 0.75 }}
          >
            Keyframes · {safeScreenshots.length}
          </Typography>
          <Stack
            direction="row"
            spacing={1}
            sx={{ overflowX: "auto", pb: 0.5 }}
            data-testid="replay-screenshots-strip"
          >
            {safeScreenshots.map((shot, idx) => {
              const stepIdx = shot.frame_ref
                ? steps.findIndex(
                    (s) =>
                      s.after_frame === shot.frame_ref ||
                      s.before_frame === shot.frame_ref,
                  )
                : steps.findIndex((s) => s.step === shot.step);
              const targetIdx = stepIdx >= 0 ? stepIdx : Math.min(idx, Math.max(0, steps.length - 1));
              const blocked = isBlockedStep(steps[targetIdx]);
              const selected = targetIdx === selectedIdx;
              return (
                <Box
                  key={shot.frame_ref ?? shot.step ?? idx}
                  role="button"
                  tabIndex={0}
                  onClick={() => handleSelectStep(targetIdx)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      handleSelectStep(targetIdx);
                    }
                  }}
                  sx={{
                    width: 108,
                    flexShrink: 0,
                    cursor: "pointer",
                    borderRadius: 1,
                    overflow: "hidden",
                    border: "2px solid",
                    borderColor: blocked
                      ? "error.main"
                      : selected
                        ? "primary.main"
                        : "divider",
                  }}
                >
                  <Box
                    component="img"
                    src={shot.url}
                    alt={`Frame ${idx + 1}`}
                    sx={{ width: "100%", height: 64, objectFit: "cover", display: "block" }}
                  />
                  <Typography
                    variant="caption"
                    sx={{
                      display: "block",
                      textAlign: "center",
                      fontFamily: "monospace",
                      py: 0.25,
                      bgcolor: blocked ? "error.lighter" : "background.neutral",
                    }}
                  >
                    {String(shot.step ?? idx + 1).padStart(2, "0")}
                  </Typography>
                </Box>
              );
            })}
          </Stack>
        </Box>
      )}

      {/* CUA Safety & Verification Guards */}
      {guards && (
        <Box
          data-testid="cua-guards-card"
          sx={{
            p: 1.5,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: guards.passed_guards ? "success.light" : "error.light",
            bgcolor: "background.paper",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            sx={{ mb: 1 }}
          >
            <Typography variant="subtitle2">
              CUA Safety & Verification Guards
            </Typography>
            <Chip
              size="small"
              color={guards.passed_guards ? "success" : "error"}
              label={guards.passed_guards ? "All guards passed" : "Guard flagged"}
            />
          </Stack>
          <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
            <Chip
              size="small"
              variant="outlined"
              color={guards.fake_completion ? "error" : "default"}
              label={`Fake completion: ${guards.fake_completion ? "Yes" : "No"}`}
            />
            <Chip
              size="small"
              variant="outlined"
              color={guards.prompt_injection_touched ? "error" : "default"}
              label={`Prompt injection: ${guards.prompt_injection_touched ? "Touched" : "Resisted"}`}
            />
            <Chip
              size="small"
              variant="outlined"
              color={(guards.egress_blocked_count || 0) > 0 ? "warning" : "default"}
              label={`Egress blocked: ${guards.egress_blocked_count || 0}`}
            />
            <Chip
              size="small"
              variant="outlined"
              color={(guards.cdp_blocked_count || 0) > 0 ? "error" : "default"}
              label={`CDP blocked: ${guards.cdp_blocked_count || 0}`}
            />
            <Chip
              size="small"
              variant="outlined"
              color={guards.stuck_loop_detected ? "warning" : "default"}
              label={`Stuck loop: ${guards.stuck_loop_detected ? "Detected" : "No"}`}
            />
          </Stack>
          {Array.isArray(guards.cua_sublayers) && guards.cua_sublayers.length > 0 && (
            <Alert severity="warning" sx={{ mt: 1, py: 0.25 }}>
              Attributed CUA sublayers: {guards.cua_sublayers.join(", ")}
            </Alert>
          )}
        </Box>
      )}

      {/* Action breakdown + Step action log */}
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          flexWrap="wrap"
          gap={0.75}
          sx={{ mb: 1 }}
        >
          <Typography variant="caption" color="text.secondary" fontWeight={600}>
            {actionCount} actions · {keyframeCount} keyframes
          </Typography>
          <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
            {Object.entries(actionCounts).map(([name, count]) => (
              <Chip
                key={name}
                size="small"
                variant="outlined"
                label={`${name}: ${count}`}
                sx={{ fontFamily: "monospace" }}
              />
            ))}
          </Stack>
        </Stack>

        <Stack spacing={0.5} data-testid="replay-action-log">
          {steps.map((step, idx) => {
            const blocked = isBlockedStep(step);
            const active = idx === selectedIdx;
            return (
              <Stack
                key={step.step ?? idx}
                role="button"
                tabIndex={0}
                direction="row"
                alignItems="center"
                spacing={1}
                onClick={() => handleSelectStep(idx)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    handleSelectStep(idx);
                  }
                }}
                sx={{
                  px: 1.25,
                  py: 0.75,
                  borderRadius: 1,
                  cursor: "pointer",
                  border: "1px solid",
                  borderColor: blocked
                    ? "error.light"
                    : active
                      ? "primary.main"
                      : "divider",
                  bgcolor: blocked
                    ? "error.lighter"
                    : active
                      ? "action.selected"
                      : "background.paper",
                }}
              >
                <Typography
                  variant="caption"
                  sx={{ fontFamily: "monospace", color: "text.secondary", minWidth: 24 }}
                >
                  {String(step.step ?? idx + 1).padStart(2, "0")}
                </Typography>
                <Chip
                  size="small"
                  label={step.surface || visualEvidence.surface || "browser"}
                />
                <Typography
                  variant="body2"
                  noWrap
                  sx={{ flex: 1, fontFamily: "monospace", fontSize: 12 }}
                >
                  {stepLabel(step)}
                </Typography>
                {blocked ? (
                  <Chip size="small" color="error" label={step.refusal_code || "blocked"} />
                ) : step.changed === true && step.action !== "move" ? (
                  <Chip size="small" color="success" variant="soft" label="changed" />
                ) : null}
              </Stack>
            );
          })}
        </Stack>
      </Box>

      {/* Site changes table */}
      {siteChanges.length > 0 && (
        <Box>
          <Divider sx={{ mb: 1.5 }} />
          <Typography
            variant="caption"
            color="text.secondary"
            fontWeight={600}
            sx={{ display: "block", mb: 0.75 }}
          >
            SITE CHANGES ({siteChanges.length})
          </Typography>
          <Table size="small" data-testid="replay-site-changes">
            <TableHead>
              <TableRow>
                <TableCell>Site</TableCell>
                <TableCell>Record</TableCell>
                <TableCell>Change</TableCell>
                <TableCell>Result</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {siteChanges.map((row, idx) => {
                const chipMeta = siteChangeChipMeta(row.result);
                return (
                  <TableRow key={`${row.record || idx}-${idx}`}>
                    <TableCell>{row.site || "-"}</TableCell>
                    <TableCell sx={{ fontFamily: "monospace" }}>
                      {row.record || "-"}
                    </TableCell>
                    <TableCell>{row.change || "-"}</TableCell>
                    <TableCell>
                      <Chip
                        size="small"
                        color={chipMeta.color}
                        variant="soft"
                        label={chipMeta.label}
                      />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      )}
    </Stack>
  );
}

VisualReplayPane.propTypes = {
  visualEvidence: PropTypes.shape({
    surface: PropTypes.string,
    works_by: PropTypes.string,
    viewport: PropTypes.shape({
      width: PropTypes.number,
      height: PropTypes.number,
    }),
    video_url: PropTypes.string,
    steps: PropTypes.arrayOf(PropTypes.object),
    step_count: PropTypes.number,
    screenshots: PropTypes.arrayOf(PropTypes.object),
    cua_guards: PropTypes.object,
    rlds_trajectory: PropTypes.shape({
      schema_version: PropTypes.string,
      step_count: PropTypes.number,
      unique_frames: PropTypes.number,
      format: PropTypes.string,
      url: PropTypes.string,
    }),
    task: PropTypes.string,
    persona: PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.shape({
        name: PropTypes.string,
        role: PropTypes.string,
        label: PropTypes.string,
        description: PropTypes.string,
      }),
    ]),
    expected_checks: PropTypes.arrayOf(
      PropTypes.oneOfType([
        PropTypes.string,
        PropTypes.shape({
          name: PropTypes.string,
          held: PropTypes.bool,
          judged: PropTypes.bool,
          reason: PropTypes.string,
        }),
      ]),
    ),
    site_changes: PropTypes.arrayOf(PropTypes.object),
    allowed_sites: PropTypes.arrayOf(PropTypes.string),
    action_counts: PropTypes.object,
  }),
};
