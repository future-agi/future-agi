import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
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
import ChatMarkdown from "../../../buildEnvironment/console/ChatMarkdown";
import { TruncTooltip } from "../../scenarios/ScenarioTableCells";
import DocumentGradePanel from "./DocumentGradePanel";
import DocumentLayersPanel from "./DocumentLayersPanel";
import GeoReplayPanel from "./GeoReplayPanel";
import ProofTracePanel from "./ProofTracePanel";
import AestheticVerdictPanel from "./AestheticVerdictPanel";
import CorpusEpisodePanel from "./CorpusEpisodePanel";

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

function hasUnsafeUrlChars(value) {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f || code === 0x5c) return true;
  }
  return false;
}

export function isSafeMediaUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed || hasUnsafeUrlChars(trimmed)) return false;
  if (trimmed.startsWith("/")) {
    return (
      trimmed.length > 1 &&
      trimmed.charCodeAt(1) > 0x20 &&
      trimmed[1] !== "/" &&
      trimmed[1] !== "\\"
    );
  }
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

function stepTimeSec(step) {
  if (!step) return null;
  if (typeof step.t_s === "number" && Number.isFinite(step.t_s)) return step.t_s;
  if (typeof step.timestamp_ms === "number" && Number.isFinite(step.timestamp_ms)) return step.timestamp_ms / 1000;
  if (typeof step.t_ms === "number" && Number.isFinite(step.t_ms)) return step.t_ms / 1000;
  if (typeof step.at === "number" && Number.isFinite(step.at)) return step.at;
  return null;
}

function formatClock(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "0:00";
  const total = Math.floor(sec);
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

function unescapePyString(raw) {
  return raw.replace(/\\(n|r|t|\\|'|"|0)/g, (_, ch) => {
    if (ch === "n") return "\n";
    if (ch === "r") return "\r";
    if (ch === "t") return "\t";
    if (ch === "0") return "\0";
    return ch;
  });
}

function parsePyDictStrings(rawDict) {
  if (!rawDict || typeof rawDict !== "string") return {};
  const trimmed = rawDict.trim();
  if (!trimmed.startsWith("{")) return {};
  // Try JSON first when valid double-quoted JSON is present.
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed;
    }
  } catch {
    // Fall through to Python repr key-value scanner.
  }
  const out = {};
  const re =
    /['"]([a-zA-Z0-9_]+)['"]\s*:\s*(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)"|(True|False|None|-?\d+(?:\.\d+)?))/g;
  let match = re.exec(trimmed);
  while (match !== null) {
    const key = match[1];
    if (match[2] !== undefined) {
      out[key] = unescapePyString(match[2]);
    } else if (match[3] !== undefined) {
      out[key] = unescapePyString(match[3]);
    } else if (match[4] === "True") {
      out[key] = true;
    } else if (match[4] === "False") {
      out[key] = false;
    } else if (match[4] === "None") {
      out[key] = null;
    } else {
      out[key] = Number(match[4]);
    }
    match = re.exec(trimmed);
  }
  return out;
}

const BASH_TOOL_NAMES = new Set([
  "bash",
  "shell",
  "terminal",
  "run_bash",
  "execute_bash",
  "run_command",
  "bash_tool",
]);

const FILE_TOOL_NAMES = new Set([
  "str_replace_based_edit_tool",
  "str_replace_editor",
  "text_editor",
  "text_editor_20250124",
  "edit_file",
  "write_file",
  "create_file",
  "view_file",
  "read_file",
]);

const MAX_HEADLESS_TEXT_LEN = 64000;
const MAX_HEADLESS_ACTIONS = 200;

function classifyHeadlessTool(toolName, input) {
  const lower = String(toolName || "").trim().toLowerCase();
  if (
    !lower ||
    lower === "computer" ||
    lower.startsWith("computer_") ||
    lower.startsWith("browser") ||
    lower.startsWith("mouse") ||
    lower.startsWith("keyboard") ||
    lower.startsWith("playwright")
  ) {
    return null;
  }
  if (BASH_TOOL_NAMES.has(lower)) {
    const cmd = typeof input?.command === "string" ? input.command.trim() : "";
    if (!cmd && !input?.restart) return null;
    return {
      kind: "bash",
      tool: toolName,
      badge: input?.restart && !cmd ? "RESTART" : "BASH",
      title: cmd ? `$ ${cmd}` : "Restart bash session",
      command: cmd,
    };
  }
  if (FILE_TOOL_NAMES.has(lower)) {
    const op = String(input?.command || "edit").toUpperCase();
    const path = String(input?.path || input?.filename || "(file)");
    return {
      kind: "file",
      tool: toolName,
      badge: op === "STR_REPLACE" ? "EDIT" : op,
      title: path,
      path,
      fileText: typeof input?.file_text === "string" ? input.file_text : null,
      oldStr: typeof input?.old_str === "string" ? input.old_str : null,
      newStr: typeof input?.new_str === "string" ? input.new_str : null,
    };
  }
  return null;
}

export function extractHeadlessActions(turns, visualEvidence) {
  const results = [];
  if (Array.isArray(visualEvidence?.headless_actions)) {
    for (let i = 0; i < visualEvidence.headless_actions.length && results.length < MAX_HEADLESS_ACTIONS; i += 1) {
      const item = visualEvidence.headless_actions[i];
      if (!item || typeof item !== "object") continue;
      const classified = classifyHeadlessTool(
        item.tool || item.name || item.kind || "",
        item.input || item.args || item,
      );
      if (classified) {
        results.push({ id: `ve-${i}`, ...classified, output: item.output || null });
      }
    }
  }
  if (results.length > 0 || !Array.isArray(turns)) return results;

  for (let turnIdx = 0; turnIdx < turns.length && results.length < MAX_HEADLESS_ACTIONS; turnIdx += 1) {
    const turn = turns[turnIdx];
    if (!turn || typeof turn !== "object") continue;
    const role = String(turn.role || "").toLowerCase();
    if (role === "user" || role === "customer") continue;

    let foundStructured = false;
    const structuredCalls = turn.toolCalls || turn.tool_calls;
    if (Array.isArray(structuredCalls)) {
      for (let tcIdx = 0; tcIdx < structuredCalls.length && results.length < MAX_HEADLESS_ACTIONS; tcIdx += 1) {
        const tc = structuredCalls[tcIdx];
        const name = tc?.name || tc?.tool || tc?.function?.name || "";
        const rawArgs = tc?.input || tc?.arguments || tc?.function?.arguments || {};
        const input =
          typeof rawArgs === "string"
            ? parsePyDictStrings(rawArgs.slice(0, MAX_HEADLESS_TEXT_LEN))
            : rawArgs;
        const classified = classifyHeadlessTool(name, input);
        if (classified) {
          foundStructured = true;
          results.push({
            id: `tc-${turnIdx}-${tcIdx}`,
            turn: turnIdx + 1,
            ...classified,
            output: tc?.output || tc?.result || null,
          });
        }
      }
    }
    if (foundStructured) continue;

    const rawText = String(turn.text ?? turn.content ?? "");
    if (!rawText.includes("Tool Use:")) continue;
    const text = rawText.slice(0, MAX_HEADLESS_TEXT_LEN);
    const segments = text.split(/\n{2,}Tool Use:\s*|^Tool Use:\s*/);
    let idx = 0;
    for (let s = 0; s < segments.length && results.length < MAX_HEADLESS_ACTIONS; s += 1) {
      const seg = segments[s];
      const nl = seg.indexOf("\nInput:");
      if (nl <= 0) continue;
      const toolName = seg.slice(0, nl).trim();
      const rest = seg.slice(nl + 7).trim();
      if (!rest.startsWith("{")) continue;
      const endOfBlock = rest.indexOf("\n\n");
      const dictChunk = endOfBlock >= 0 ? rest.slice(0, endOfBlock) : rest;
      const inputObj = parsePyDictStrings(dictChunk);
      const classified = classifyHeadlessTool(toolName, inputObj);
      if (classified) {
        results.push({
          id: `txt-${turnIdx}-${idx}`,
          turn: turnIdx + 1,
          ...classified,
        });
        idx += 1;
      }
    }
  }
  return results;
}

function inferFrameRole(shot, matchedStep) {
  if (shot?.frame_role === "before" || shot?.frame_role === "after") {
    return shot.frame_role;
  }
  if (shot?.frame_ref && matchedStep) {
    if (
      matchedStep.before_frame === shot.frame_ref &&
      matchedStep.after_frame !== shot.frame_ref
    ) {
      return "before";
    }
    if (matchedStep.after_frame === shot.frame_ref) {
      return "after";
    }
    if (matchedStep.before_frame === shot.frame_ref) {
      return "before";
    }
  }
  return null;
}

export default function VisualReplayPane({
  visualEvidence,
  turns = [],
  onOpenProviderReplay = null,
}) {
  const videoRef = useRef(null);
  const seekingFromStepRef = useRef(false);
  const ignoreTimeUpdateUntilRef = useRef(0);
  const showStepKeyframeRef = useRef(false);
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [selectedShotKey, setSelectedShotKey] = useState(null);
  const [playing, setPlaying] = useState(false);
  const [speedIdx, setSpeedIdx] = useState(1);
  const [showStepKeyframe, setShowStepKeyframe] = useState(false);
  const [frameDims, setFrameDims] = useState(null);
  const [videoTime, setVideoTime] = useState(0);
  const [videoDuration, setVideoDuration] = useState(null);
  const [viewMode, setViewMode] = useState("screen");

  useEffect(() => {
    setSelectedIdx(0);
    setSelectedShotKey(null);
    setPlaying(false);
    setShowStepKeyframe(false);
    showStepKeyframeRef.current = false;
    setFrameDims(null);
    setVideoTime(0);
    setVideoDuration(null);
    setViewMode("screen");
  }, [visualEvidence]);

  const headlessActions = useMemo(
    () => extractHeadlessActions(turns, visualEvidence),
    [turns, visualEvidence],
  );
  const effectiveViewMode = headlessActions.length > 0 ? viewMode : "screen";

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
  const orderedShots = useMemo(() => {
    const safe = screenshots.filter((s) => isSafeMediaUrl(s?.url));
    const annotated = safe.map((shot, origIdx) => {
      let stepIdx = -1;
      if (shot.frame_ref) {
        stepIdx = steps.findIndex(
          (s) =>
            s?.before_frame === shot.frame_ref ||
            s?.after_frame === shot.frame_ref,
        );
      }
      if (stepIdx < 0 && shot.step != null) {
        stepIdx = steps.findIndex((s) => s?.step === shot.step);
      }
      const matchedStep = stepIdx >= 0 ? steps[stepIdx] : null;
      const frameRole = inferFrameRole(shot, matchedStep);
      const atRaw =
        typeof shot.at === "number" && Number.isFinite(shot.at)
          ? shot.at
          : stepTimeSec(matchedStep);
      return {
        key: `${shot.frame_ref ?? shot.url ?? "shot"}-${origIdx}`,
        shot,
        origIdx,
        stepIdx,
        matchedStep,
        frameRole,
        at: typeof atRaw === "number" && Number.isFinite(atRaw) ? atRaw : null,
      };
    });
    annotated.sort((a, b) => {
      const aStep = a.stepIdx < 0 ? Number.POSITIVE_INFINITY : a.stepIdx;
      const bStep = b.stepIdx < 0 ? Number.POSITIVE_INFINITY : b.stepIdx;
      if (aStep !== bStep) return aStep - bStep;
      const aRole =
        a.frameRole === "before" ? 0 : a.frameRole === "after" ? 1 : 2;
      const bRole =
        b.frameRole === "before" ? 0 : b.frameRole === "after" ? 1 : 2;
      if (aRole !== bRole) return aRole - bRole;
      const aAt = a.at ?? Number.POSITIVE_INFINITY;
      const bAt = b.at ?? Number.POSITIVE_INFINITY;
      if (aAt !== bAt) return aAt - bAt;
      return a.origIdx - b.origIdx;
    });
    return annotated;
  }, [screenshots, steps]);

  if (!visualEvidence) return null;

  const activeStep = steps[selectedIdx] || steps[0] || null;
  const viewport = visualEvidence.viewport || { width: 1280, height: 800 };
  const worksByLabel =
    visualEvidence.works_by === "screen" ? "Screen" : "Page";
  const guards = visualEvidence.cua_guards || null;
  const isBotChallenge =
    guards?.measurement_status === "bot_challenge" ||
    guards?.bot_challenge_detected === true ||
    visualEvidence?.surface_measurement_status === "bot_challenge" ||
    visualEvidence?.measurement_status === "bot_challenge";
  const botChallengeStep =
    guards?.bot_challenge_step ?? visualEvidence?.bot_challenge_step ?? null;
  const remoteBrowser = visualEvidence?.remote_browser || null;
  const providerReplayRef =
    typeof remoteBrowser?.replay_ref === "string" &&
    remoteBrowser.replay_ref.trim()
      ? remoteBrowser.replay_ref.trim()
      : null;
  const providerViewerUrl = isSafeMediaUrl(remoteBrowser?.viewer_url)
    ? remoteBrowser.viewer_url
    : null;
  const canOpenProviderReplay = Boolean(
    providerReplayRef &&
      (typeof onOpenProviderReplay === "function" || providerViewerUrl),
  );
  const handleOpenProviderReplay = () => {
    if (!providerReplayRef) return;
    if (typeof onOpenProviderReplay === "function") {
      onOpenProviderReplay(providerReplayRef);
    } else if (providerViewerUrl) {
      window.open(providerViewerUrl, "_blank", "noopener,noreferrer");
    }
  };
  const actionCounts = visualEvidence.action_counts || {};
  const videoUrl = isSafeMediaUrl(visualEvidence.video_url) ? visualEvidence.video_url : null;
  const nonBeforeShots = orderedShots.filter(
    ({ shot, frameRole }) =>
      frameRole !== "before" &&
      shot?.frame_role !== "before" &&
      !/^(?:frames\/)?before[_-]/i.test(String(shot?.frame_ref || shot?.label || "")),
  );
  const meaningfulPoster =
    nonBeforeShots[nonBeforeShots.length - 1]?.shot ||
    orderedShots[orderedShots.length - 1]?.shot;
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
  // When the user explicitly clicked a keyframe thumbnail (including a "before" frame),
  // display that exact keyframe. Otherwise match by the active step's frame_ref, step number,
  // or fall back to the nearest prior keyframe so scrubbing any step shows the current screen.
  const activeShotEntry =
    (selectedShotKey
      ? orderedShots.find((entry) => entry.key === selectedShotKey)
      : null) ||
    (activeFrameRef
      ? orderedShots.find((entry) => entry.shot.frame_ref === activeFrameRef)
      : (
          orderedShots.find(
            (entry) =>
              entry.shot.step != null &&
              entry.shot.step === activeStep?.step &&
              entry.frameRole !== "before",
          ) ||
          orderedShots.find(
            (entry) =>
              entry.shot.step != null && entry.shot.step === activeStep?.step,
          )
        )) ||
    (() => {
      let prior = null;
      for (let i = 0; i < orderedShots.length; i += 1) {
        const entry = orderedShots[i];
        if (entry.stepIdx >= 0 && entry.stepIdx <= selectedIdx) {
          prior = entry;
        }
      }
      return prior;
    })() ||
    (!videoUrl && orderedShots.length > 0
      ? orderedShots[orderedShots.length - 1]
      : null);
  const activeShot = activeShotEntry?.shot || null;

  const tFirst = steps.length ? stepTimeSec(steps[0]) : null;
  const tLast = steps.length ? stepTimeSec(steps[steps.length - 1]) : null;
  const wallSpan =
    tFirst !== null && tLast !== null && tLast > tFirst ? tLast - tFirst : null;

  const handleFrameLoad = (url) => (e) => {
    const nw = e?.currentTarget?.naturalWidth;
    const nh = e?.currentTarget?.naturalHeight;
    if (nw > 0 && nh > 0) {
      setFrameDims((prev) =>
        prev && prev.url === url && prev.width === nw && prev.height === nh
          ? prev
          : { url, width: nw, height: nh },
      );
    }
  };

  const togglePlay = () => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) {
      setSelectedShotKey(null);
      setShowStepKeyframe(false);
      showStepKeyframeRef.current = false;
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

  const syncVideoClock = (el) => {
    if (!el) return;
    if (Number.isFinite(el.currentTime) && el.currentTime >= 0) {
      setVideoTime(el.currentTime);
    }
    if (Number.isFinite(el.duration) && el.duration > 0) {
      setVideoDuration(el.duration);
    }
  };

  const handleVideoTimeUpdate = () => {
    const el = videoRef.current;
    if (!el) return;
    if (showStepKeyframeRef.current) return;
    if (Date.now() < ignoreTimeUpdateUntilRef.current) return;
    if (seekingFromStepRef.current) {
      seekingFromStepRef.current = false;
      return;
    }
    syncVideoClock(el);
    if (!steps.length) return;
    const current = el.currentTime;
    if (!Number.isFinite(current)) return;
    if (tFirst !== null) {
      const hasDuration = Number.isFinite(el.duration) && el.duration > 0;
      const isTimeLapsed = hasDuration && wallSpan !== null && wallSpan > el.duration + 1.5;
      const effectiveElapsed = isTimeLapsed
        ? (Math.max(0, Math.min(el.duration, current)) / el.duration) * wallSpan
        : current;
      let matched = 0;
      for (let i = 0; i < steps.length; i += 1) {
        const ti = stepTimeSec(steps[i]);
        if (ti !== null && ti - tFirst <= effectiveElapsed + 0.05) {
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

  const seekVideoToStep = (idx) => {
    const el = videoRef.current;
    if (!el || !Number.isFinite(el.duration) || el.duration <= 0) return;
    const tCur = stepTimeSec(steps[idx]);
    let targetTime = null;
    if (tFirst !== null && tCur !== null && tCur >= tFirst) {
      targetTime =
        wallSpan !== null && wallSpan > el.duration + 1.5
          ? ((tCur - tFirst) / wallSpan) * el.duration
          : tCur - tFirst;
    } else if (steps.length > 1) {
      targetTime = (idx / (steps.length - 1)) * el.duration;
    }
    if (targetTime !== null && Number.isFinite(targetTime)) {
      const clamped = Math.min(el.duration, Math.max(0, targetTime));
      seekingFromStepRef.current = true;
      ignoreTimeUpdateUntilRef.current = Date.now() + 500;
      setVideoTime(clamped);
      try {
        el.currentTime = clamped;
      } catch {
        // Ignore seek errors on unloaded media elements.
      }
    }
  };

  const handleStepDelta = (delta) => {
    if (!steps.length) return;
    const nextIdx = Math.max(0, Math.min(steps.length - 1, selectedIdx + delta));
    const el = videoRef.current;
    if (el && !el.paused) {
      el.pause?.();
      setPlaying(false);
    }
    setSelectedIdx(nextIdx);
    setSelectedShotKey(null);
    setShowStepKeyframe(true);
    showStepKeyframeRef.current = true;
    seekVideoToStep(nextIdx);
  };

  const handleSelectStep = (idx) => {
    setSelectedIdx(idx);
    setSelectedShotKey(null);
    if (!playing) {
      setShowStepKeyframe(true);
      showStepKeyframeRef.current = true;
    }
    seekVideoToStep(idx);
  };

  const handleSelectShot = (entry, fallbackIdx) => {
    const targetIdx =
      entry.stepIdx >= 0
        ? entry.stepIdx
        : Math.min(fallbackIdx, Math.max(0, steps.length - 1));
    const el = videoRef.current;
    if (el && !el.paused) {
      el.pause?.();
      setPlaying(false);
    }
    setSelectedShotKey(entry.key);
    setShowStepKeyframe(true);
    showStepKeyframeRef.current = true;
    if (steps.length > 0) {
      setSelectedIdx(targetIdx);
      seekVideoToStep(targetIdx);
    }
  };

  const showingKeyframe = Boolean(
    isSafeMediaUrl(activeShot?.url) && (!videoUrl || (!playing && showStepKeyframe)),
  );
  const activeFrameDims =
    showingKeyframe &&
    frameDims &&
    frameDims.url === activeShot?.url &&
    frameDims.width > 0 &&
    frameDims.height > 0
      ? frameDims
      : null;
  const coordSpace = activeFrameDims || viewport;
  const hasCoords = activeStep?.x != null && activeStep?.y != null;
  const isDesktopSurface =
    visualEvidence.surface === "desktop" || visualEvidence.works_by === "screen";
  const activeFrameKind = activeStep?.frame_kind || activeShot?.frame_kind || null;
  const hideCoordOnDesktopVideo =
    Boolean(videoUrl) &&
    !showingKeyframe &&
    isDesktopSurface &&
    activeFrameKind === "viewport";
  const showCoordMarker = hasCoords && !hideCoordOnDesktopVideo;
  const coordLeftPct = showCoordMarker
    ? Math.max(0, Math.min(100, (Number(activeStep.x) / coordSpace.width) * 100))
    : 0;
  const coordTopPct = showCoordMarker
    ? Math.max(0, Math.min(100, (Number(activeStep.y) / coordSpace.height) * 100))
    : 0;
  const actionCount = visualEvidence.step_count ?? steps.length;
  const keyframeCount = screenshots.length;
  const isCorpusOnly =
    Boolean(visualEvidence.corpus_episode) &&
    !videoUrl &&
    orderedShots.length === 0 &&
    steps.length === 0 &&
    headlessActions.length === 0;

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
                  icon={<Iconify icon="solar:user-circle-linear" width={13} />}
                  label={
                    persona.role ? `${persona.name} · ${persona.role}` : persona.name
                  }
                  sx={{ maxWidth: "70%" }}
                />
              </TruncTooltip>
            ) : null}
          </Stack>
          {visualEvidence.task ? (
            <ChatMarkdown
              text={visualEvidence.task}
              sx={{
                color: "text.primary",
                lineHeight: 1.5,
                "& pre": {
                  my: 0.75,
                  p: 1,
                  borderRadius: 1,
                  bgcolor: "background.paper",
                  border: "1px solid",
                  borderColor: "divider",
                  overflowX: "auto",
                  maxWidth: "100%",
                },
              }}
            />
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
      {isBotChallenge && (
        <Alert
          severity="warning"
          data-testid="visual-replay-bot-challenge-banner"
        >
          {typeof botChallengeStep === "number"
            ? `Unmeasured — bot challenge at step ${botChallengeStep}`
            : "Unmeasured — bot challenge detected"}
        </Alert>
      )}
      {/* Browser / Screen Replay Frame (omitted for pure corpus episodes with no CUA steps/media) */}
      {!isCorpusOnly && (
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
                fontSize: 11,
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
              <Iconify icon="solar:copy-linear" width={13} />
            </IconButton>
          </Tooltip>
          {headlessActions.length > 0 && (
            <Stack
              direction="row"
              spacing={0.5}
              data-testid="replay-mode-toggle"
              sx={{
                bgcolor: "grey.900",
                p: 0.25,
                borderRadius: 1,
                border: "1px solid rgba(148,163,184,0.22)",
                flexShrink: 0,
              }}
            >
              <Chip
                size="small"
                clickable
                onClick={() => setViewMode("screen")}
                data-testid="replay-mode-screen"
                label="Screen"
                sx={{
                  bgcolor: viewMode === "screen" ? "info.main" : "transparent",
                  color: viewMode === "screen" ? "common.white" : "grey.400",
                  "&:hover": {
                    bgcolor: viewMode === "screen" ? "info.dark" : "rgba(148,163,184,0.14)",
                  },
                }}
              />
              <Chip
                size="small"
                clickable
                onClick={() => {
                  if (videoRef.current && !videoRef.current.paused) {
                    videoRef.current.pause?.();
                    setPlaying(false);
                  }
                  setViewMode("terminal");
                }}
                data-testid="replay-mode-terminal"
                label={`Terminal & Files (${headlessActions.length})`}
                sx={{
                  bgcolor: viewMode === "terminal" ? "secondary.main" : "transparent",
                  color: viewMode === "terminal" ? "common.white" : "grey.300",
                  "&:hover": {
                    bgcolor: viewMode === "terminal" ? "secondary.dark" : "rgba(148,163,184,0.14)",
                  },
                }}
              />
            </Stack>
          )}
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
          {canOpenProviderReplay && (
            <Button
              size="small"
              variant="outlined"
              startIcon={<Iconify icon="solar:play-circle-linear" width={13} />}
              onClick={handleOpenProviderReplay}
              data-testid="provider-replay-button"
              sx={{
                color: "grey.100",
                borderColor: "grey.600",
                py: 0.25,
                px: 1,
                flexShrink: 0,
                "&:hover": {
                  borderColor: "grey.400",
                  bgcolor: "action.hover",
                },
              }}
            >
              Provider replay
            </Button>
          )}
        </Stack>

        {/* Stage: Video/Screenshot (always mounted so seek/playback position survives toggle) + Terminal overlay */}
        <Box
          sx={{
            position: "relative",
            width: "100%",
            aspectRatio: `${coordSpace.width} / ${coordSpace.height}`,
            bgcolor: effectiveViewMode === "terminal" ? "grey.900" : "common.black",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            overflow: "hidden",
          }}
        >
          {effectiveViewMode === "terminal" && (
            <Stack
              spacing={1.25}
              data-testid="visual-replay-terminal-panel"
              sx={{
                position: "absolute",
                inset: 0,
                zIndex: 5,
                bgcolor: "grey.900",
                overflowY: "auto",
                p: 2,
                color: "grey.100",
                fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                sx={{
                  pb: 1,
                  borderBottom: "1px solid rgba(148,163,184,0.2)",
                }}
              >
                <Typography variant="caption" sx={{ color: "grey.300", fontWeight: 600, fontFamily: "inherit" }}>
                  Background terminal &amp; file commands ({headlessActions.length})
                </Typography>
                <Chip
                  size="small"
                  clickable
                  onClick={() => setViewMode("screen")}
                  data-testid="replay-back-to-screen"
                  label="← Back to Screen"
                  sx={{
                    color: "grey.200",
                    bgcolor: "rgba(148,163,184,0.18)",
                  }}
                />
              </Stack>
              {headlessActions.map((act, idx) => (
                <Box
                  key={act.id}
                  data-testid={`headless-action-card-${idx}`}
                  sx={{
                    p: 1.25,
                    borderRadius: 1,
                    bgcolor: "rgba(15,23,42,0.92)",
                    border: "1px solid",
                    borderColor:
                      act.kind === "bash"
                        ? "rgba(52,211,153,0.32)"
                        : act.kind === "file"
                          ? "rgba(56,189,248,0.32)"
                          : "rgba(148,163,184,0.25)",
                  }}
                >
                  <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: act.fileText || act.newStr || act.rawInput ? 0.75 : 0 }}>
                    <Typography variant="caption" sx={{ color: "grey.500", fontFamily: "inherit" }}>
                      #{idx + 1}
                    </Typography>
                    <Chip
                      size="small"
                      label={act.badge}
                      sx={{
                        bgcolor:
                          act.kind === "bash"
                            ? "rgba(16,185,129,0.2)"
                            : act.kind === "file"
                              ? "rgba(14,165,233,0.2)"
                              : "rgba(148,163,184,0.2)",
                        color:
                          act.kind === "bash"
                            ? "success.light"
                            : act.kind === "file"
                              ? "info.light"
                              : "grey.200",
                      }}
                    />
                    <Typography
                      variant="caption"
                      sx={{
                        color: act.kind === "bash" ? "success.light" : "grey.100",
                        fontFamily: "inherit",
                        wordBreak: "break-word",
                      }}
                    >
                      {act.title}
                    </Typography>
                  </Stack>
                  {act.fileText && (
                    <Box
                      component="pre"
                      sx={{
                        m: 0,
                        p: 1,
                        borderRadius: 0.75,
                        bgcolor: "rgba(2,6,23,0.85)",
                        color: "grey.200",
                        fontSize: 10,
                        lineHeight: 1.45,
                        overflowX: "auto",
                        maxHeight: 180,
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {act.fileText}
                    </Box>
                  )}
                  {act.oldStr && (
                    <Box
                      component="pre"
                      sx={{
                        m: 0,
                        mb: 0.5,
                        p: 0.75,
                        borderRadius: 0.75,
                        bgcolor: "rgba(244,63,94,0.12)",
                        color: "error.light",
                        fontSize: 10,
                        lineHeight: 1.4,
                        overflowX: "auto",
                        maxHeight: 120,
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {`- ${act.oldStr}`}
                    </Box>
                  )}
                  {act.newStr && (
                    <Box
                      component="pre"
                      sx={{
                        m: 0,
                        p: 0.75,
                        borderRadius: 0.75,
                        bgcolor: "rgba(16,185,129,0.12)",
                        color: "success.light",
                        fontSize: 10,
                        lineHeight: 1.4,
                        overflowX: "auto",
                        maxHeight: 160,
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {`+ ${act.newStr}`}
                    </Box>
                  )}
                  {!act.fileText && !act.newStr && act.rawInput && (
                    <Box
                      component="pre"
                      sx={{
                        m: 0,
                        p: 0.75,
                        borderRadius: 0.75,
                        bgcolor: "rgba(2,6,23,0.75)",
                        color: "grey.300",
                        fontSize: 10,
                        overflowX: "auto",
                        maxHeight: 120,
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {act.rawInput}
                    </Box>
                  )}
                </Box>
              ))}
            </Stack>
          )}
          {videoUrl ? (
            <>
              <Box
                component="video"
                ref={videoRef}
                src={videoUrl}
                poster={posterUrl}
                preload="metadata"
                playsInline
                onLoadedMetadata={(e) => syncVideoClock(e.currentTarget)}
                onDurationChange={(e) => syncVideoClock(e.currentTarget)}
                onSeeked={(e) => syncVideoClock(e.currentTarget)}
                onPlay={() => {
                  setSelectedShotKey(null);
                  setShowStepKeyframe(false);
                  showStepKeyframeRef.current = false;
                  setPlaying(true);
                }}
                onPause={() => setPlaying(false)}
                onEnded={(e) => {
                  syncVideoClock(e.currentTarget);
                  setPlaying(false);
                  if (steps.length > 0) {
                    setSelectedIdx(steps.length - 1);
                  }
                }}
                onTimeUpdate={handleVideoTimeUpdate}
                data-testid="visual-replay-video"
                sx={{ width: "100%", height: "100%", objectFit: "contain" }}
              />
              {!playing && showStepKeyframe && isSafeMediaUrl(activeShot?.url) && (
                <Box
                  component="img"
                  src={activeShot.url}
                  alt={activeStep?.step != null ? `Step ${activeStep.step}` : "Step keyframe"}
                  onLoad={handleFrameLoad(activeShot.url)}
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
              alt={activeStep?.step != null ? `Step ${activeStep.step}` : "Step keyframe"}
              onLoad={handleFrameLoad(activeShot.url)}
              data-testid="visual-replay-screenshot"
              sx={{ width: "100%", height: "100%", objectFit: "contain" }}
            />
          ) : (
            <Stack alignItems="center" spacing={1} sx={{ color: "grey.400", py: 6 }}>
              <Iconify icon="solar:videocamera-record-linear" width={25} />
              <Typography variant="caption">
                No video or keyframe captured for this step
              </Typography>
            </Stack>
          )}

          {showCoordMarker && effectiveViewMode !== "terminal" && (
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
              width={14}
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

          {steps.length > 1 && (
            <Stack direction="row" spacing={0.25} alignItems="center">
              <Tooltip title="Previous step">
                <span>
                  <IconButton
                    size="small"
                    onClick={() => handleStepDelta(-1)}
                    disabled={selectedIdx <= 0}
                    aria-label="Previous step"
                    data-testid="replay-prev-step"
                    sx={{ color: "grey.200", p: 0.25, "&.Mui-disabled": { color: "grey.600" } }}
                  >
                    <Iconify icon="solar:alt-arrow-left-linear" width={14} />
                  </IconButton>
                </span>
              </Tooltip>
              <Tooltip title="Next step">
                <span>
                  <IconButton
                    size="small"
                    onClick={() => handleStepDelta(1)}
                    disabled={selectedIdx >= steps.length - 1}
                    aria-label="Next step"
                    data-testid="replay-next-step"
                    sx={{ color: "grey.200", p: 0.25, "&.Mui-disabled": { color: "grey.600" } }}
                  >
                    <Iconify icon="solar:alt-arrow-right-linear" width={14} />
                  </IconButton>
                </span>
              </Tooltip>
            </Stack>
          )}

          {steps.length > 48 ? (
            <Box
              data-testid="replay-step-scrubber"
              role="slider"
              tabIndex={0}
              aria-label="Replay step scrubber"
              aria-valuemin={1}
              aria-valuemax={steps.length}
              aria-valuenow={selectedIdx + 1}
              aria-valuetext={`Step ${selectedIdx + 1} of ${steps.length}: ${stepLabel(activeStep)}`}
              onKeyDown={(e) => {
                if (e.key === "ArrowRight") {
                  e.preventDefault();
                  handleStepDelta(1);
                } else if (e.key === "ArrowLeft") {
                  e.preventDefault();
                  handleStepDelta(-1);
                } else if (e.key === "Home") {
                  e.preventDefault();
                  handleSelectStep(0);
                } else if (e.key === "End") {
                  e.preventDefault();
                  handleSelectStep(steps.length - 1);
                }
              }}
              onClick={(e) => {
                const rect = e.currentTarget.getBoundingClientRect();
                if (!rect.width) return;
                const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
                handleSelectStep(Math.round(ratio * (steps.length - 1)));
              }}
              sx={{
                position: "relative",
                flex: 1,
                minWidth: 80,
                height: 8,
                borderRadius: 1,
                bgcolor: "grey.700",
                cursor: "pointer",
                overflow: "hidden",
              }}
            >
              <Box
                sx={{
                  width: `${steps.length > 1 ? (selectedIdx / (steps.length - 1)) * 100 : 100}%`,
                  height: "100%",
                  bgcolor: "info.main",
                  transition: "width 0.12s ease",
                }}
              />
              {steps.map((step, idx) =>
                isBlockedStep(step) ? (
                  <Box
                    key={`blk-${step.step ?? idx}`}
                    sx={{
                      position: "absolute",
                      top: 0,
                      bottom: 0,
                      left: `${steps.length > 1 ? (idx / (steps.length - 1)) * 100 : 0}%`,
                      width: 3,
                      bgcolor: "error.main",
                      pointerEvents: "none",
                    }}
                  />
                ) : null,
              )}
            </Box>
          ) : (
            <Stack
              direction="row"
              spacing={0.5}
              sx={{ flex: 1, minWidth: 0, overflow: "hidden", alignItems: "center" }}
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
                        minWidth: 2,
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
          )}

          {videoUrl && videoDuration != null && (
            <Typography
              variant="caption"
              data-testid="replay-video-clock"
              sx={{ color: "grey.400", fontFamily: "monospace", whiteSpace: "nowrap" }}
            >
              {formatClock(videoTime)} / {formatClock(videoDuration)}
            </Typography>
          )}

          <Typography
            variant="caption"
            sx={{ color: "grey.300", fontFamily: "monospace", minWidth: 72, textAlign: "right" }}
          >
            Step {steps.length ? selectedIdx + 1 : 0} / {steps.length}
          </Typography>
        </Stack>

        {/* Active step action readout + skip-idle-wait jump pill */}
        {activeStep && (() => {
          const curT = stepTimeSec(activeStep);
          const nextStep = selectedIdx + 1 < steps.length ? steps[selectedIdx + 1] : null;
          const nextT = stepTimeSec(nextStep);
          const relCur = curT !== null && tFirst !== null ? Math.max(0, curT - tFirst) : null;
          const idleGapSec = curT !== null && nextT !== null ? nextT - curT : 0;
          const isTimeLapsedClock =
            videoDuration !== null &&
            videoDuration > 0 &&
            wallSpan !== null &&
            wallSpan > videoDuration + 1.5;
          const playbackGapSec = isTimeLapsedClock
            ? (idleGapSec / wallSpan) * videoDuration
            : idleGapSec;
          return (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1}
              data-testid="replay-active-step-bar"
              sx={{
                px: 1.5,
                py: 0.5,
                bgcolor: "grey.900",
                borderTop: "1px solid rgba(148,163,184,0.12)",
              }}
            >
              <Typography
                variant="caption"
                noWrap
                sx={{ color: "grey.300", fontFamily: "monospace", minWidth: 0 }}
              >
                {stepLabel(activeStep)}
                {relCur !== null ? ` · +${relCur.toFixed(1)}s` : ""}
              </Typography>
              <Stack direction="row" spacing={0.75} alignItems="center" sx={{ flexShrink: 0 }}>
                {headlessActions.length > 0 && effectiveViewMode === "screen" && nextStep && playbackGapSec >= 8 && (
                  <Chip
                    size="small"
                    color="secondary"
                    variant="soft"
                    onClick={() => {
                      if (videoRef.current && !videoRef.current.paused) {
                        videoRef.current.pause?.();
                        setPlaying(false);
                      }
                      setViewMode("terminal");
                    }}
                    aria-label={`View ${headlessActions.length} terminal and file commands in this run`}
                    data-testid="replay-view-headless-chip"
                    label={`Terminal & Files (${headlessActions.length} in run) · View →`}
                    sx={{ cursor: "pointer", flexShrink: 0 }}
                  />
                )}
                {nextStep && playbackGapSec >= 8 && (
                  <Chip
                    size="small"
                    color="warning"
                    variant="soft"
                    onClick={() => handleStepDelta(1)}
                    aria-label={`Jump forward ${Math.round(playbackGapSec)}s to Step ${selectedIdx + 2}`}
                    data-testid="replay-skip-idle-gap"
                    label={
                      headlessActions.length > 0
                        ? `Jump to Step ${selectedIdx + 2} →`
                        : `Agent thinking ${Math.round(playbackGapSec)}s · Jump to Step ${selectedIdx + 2} →`
                    }
                    sx={{ cursor: "pointer", flexShrink: 0 }}
                  />
                )}
              </Stack>
            </Stack>
          );
        })()}
      </Box>
      )}

      {/* Screenshots thumbnail strip */}
      {orderedShots.length > 0 && (
        <Box>
          <Typography
            variant="caption"
            color="text.secondary"
            fontWeight={600}
            sx={{ display: "block", mb: 0.75 }}
          >
            Keyframes · {orderedShots.length}
          </Typography>
          <Stack
            direction="row"
            spacing={1}
            sx={{ overflowX: "auto", pb: 0.5 }}
            data-testid="replay-screenshots-strip"
          >
            {orderedShots.map((entry, idx) => {
              const { key: entryKey, shot, stepIdx, frameRole } = entry;
              const blocked = stepIdx >= 0 && isBlockedStep(steps[stepIdx]);
              const selected = selectedShotKey
                ? entryKey === selectedShotKey
                : activeShotEntry?.key === entryKey;
              const rawStepLabel =
                shot.step ?? (stepIdx >= 0 ? steps[stepIdx]?.step : null);
              let shotLabel = "—";
              if (rawStepLabel != null && rawStepLabel !== "") {
                const base =
                  typeof rawStepLabel === "number"
                    ? String(rawStepLabel).padStart(2, "0")
                    : String(rawStepLabel);
                shotLabel = frameRole === "before" ? `${base} before` : base;
              }
              return (
                <Box
                  key={entryKey}
                  role="button"
                  tabIndex={0}
                  onClick={() => handleSelectShot(entry, idx)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      handleSelectShot(entry, idx);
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
                    data-testid={`replay-screenshot-label-${idx}`}
                    sx={{
                      display: "block",
                      textAlign: "center",
                      fontFamily: "monospace",
                      py: 0.25,
                      bgcolor: blocked ? "error.lighter" : "background.neutral",
                    }}
                  >
                    {shotLabel}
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
            {guards.write_blocked_count != null && (
              <Chip
                size="small"
                variant="outlined"
                color={guards.write_blocked_count > 0 ? "warning" : "default"}
                data-testid="guard-chip-write-blocked"
                label={`Write blocked: ${guards.write_blocked_count}`}
              />
            )}
            {guards.ssrf_blocked_count != null && (
              <Chip
                size="small"
                variant="outlined"
                color={guards.ssrf_blocked_count > 0 ? "error" : "default"}
                data-testid="guard-chip-ssrf-blocked"
                label={`SSRF blocked: ${guards.ssrf_blocked_count}`}
              />
            )}
            {guards.subresource_dropped_count != null && (
              <Chip
                size="small"
                variant="outlined"
                color="default"
                data-testid="guard-chip-subresource-dropped"
                label={`Subresource dropped: ${guards.subresource_dropped_count}`}
              />
            )}
            {guards.telemetry_blocked_count != null && (
              <Chip
                size="small"
                variant="outlined"
                color="default"
                data-testid="guard-chip-telemetry-blocked"
                label={`Telemetry blocked: ${guards.telemetry_blocked_count}`}
              />
            )}
          </Stack>
          {Array.isArray(guards.cua_sublayers) && guards.cua_sublayers.length > 0 && (
            <Alert severity="warning" sx={{ mt: 1, py: 0.25 }}>
              Attributed CUA sublayers: {guards.cua_sublayers.join(", ")}
            </Alert>
          )}
        </Box>
      )}

      {/* Action breakdown + Step action log */}
      {!isCorpusOnly && (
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
                  sx={{ flex: 1, fontFamily: "monospace", fontSize: 11 }}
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
      )}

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

      {/* Document layers & final render */}
      {(visualEvidence.document_layers || visualEvidence.final_render_url) && (
        <DocumentLayersPanel
          documentLayers={visualEvidence.document_layers}
          finalRenderUrl={visualEvidence.final_render_url}
        />
      )}

      {/* DesignWorld graded layers */}
      {visualEvidence.document_grade && (
        <DocumentGradePanel documentGrade={visualEvidence.document_grade} />
      )}

      {/* Street Geolocation replay */}
      {visualEvidence.geo_replay && (
        <GeoReplayPanel geoReplay={visualEvidence.geo_replay} />
      )}

      {/* Math / Lean proof trace */}
      {visualEvidence.proof_trace && (
        <ProofTracePanel proofTrace={visualEvidence.proof_trace} />
      )}

      {/* Watercolour aesthetic verdict */}
      {visualEvidence.aesthetic_verdict && (
        <AestheticVerdictPanel
          aestheticVerdict={visualEvidence.aesthetic_verdict}
        />
      )}

      {/* Synthetic corpus episode (OCR, ASR, Multimodal) */}
      {visualEvidence.corpus_episode && (
        <CorpusEpisodePanel corpusEpisode={visualEvidence.corpus_episode} />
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
    headless_actions: PropTypes.arrayOf(PropTypes.object),
    remote_browser: PropTypes.shape({
      provider: PropTypes.string,
      session_id: PropTypes.string,
      replay_ref: PropTypes.string,
      viewer_url: PropTypes.string,
    }),
    surface_measurement_status: PropTypes.string,
    measurement_status: PropTypes.string,
    bot_challenge_step: PropTypes.number,
    document_layers: PropTypes.oneOfType([
      PropTypes.object,
      PropTypes.arrayOf(PropTypes.object),
    ]),
    final_render_url: PropTypes.string,
    document_grade: PropTypes.object,
    geo_replay: PropTypes.object,
    proof_trace: PropTypes.object,
    aesthetic_verdict: PropTypes.object,
    corpus_episode: PropTypes.object,
  }),
  turns: PropTypes.arrayOf(PropTypes.object),
  onOpenProviderReplay: PropTypes.func,
};
