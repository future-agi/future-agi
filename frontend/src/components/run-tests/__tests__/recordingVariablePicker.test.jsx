import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  getVoiceEvalColumnsForProvider,
  isCombinedOnlyRecordingProvider,
  voiceEvalColumns,
} from "../common";
import CreateSimulationPreviewMode from "src/sections/evals/components/CreateSimulationPreviewMode";

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

describe("provider-aware voice recording variable picker", () => {
  it.each(["bland", "BLAND", "eleven_labs", "elevenlabs", "twilio", "twilio_calls"])(
    "identifies %s as a combined-only recording provider",
    (provider) => {
      expect(isCombinedOnlyRecordingProvider(provider)).toBe(true);
      const fields = getVoiceEvalColumnsForProvider(provider).map(
        (col) => col.field,
      );
      expect(fields).toContain("call.voice_recording");
      expect(fields).toContain("call.transcript");
      expect(fields).not.toContain("call.assistant_recording");
      expect(fields).not.toContain("call.customer_recording");
      expect(fields).not.toContain("call.stereo_recording");
    },
  );

  it.each(["vapi", "retell", "livekit", "", null, undefined])(
    "keeps per-channel recording columns for %s",
    (provider) => {
      expect(isCombinedOnlyRecordingProvider(provider)).toBe(false);
      expect(getVoiceEvalColumnsForProvider(provider)).toBe(voiceEvalColumns);
    },
  );

  it.each(["bland", "eleven_labs", "twilio"])(
    "hides per-channel recording fields in CreateSimulationPreviewMode for %s",
    (provider) => {
      render(
        <CreateSimulationPreviewMode
          previewData={{
            agent_type: "voice",
            agent_definition: { agent_name: "Support", agent_type: "voice", provider },
          }}
          variables={[]}
          initialMapping={{}}
        />,
      );
      expect(screen.getByText("call.voice_recording")).toBeInTheDocument();
      expect(screen.getByText("call.recording_url")).toBeInTheDocument();
      expect(screen.queryByText("call.assistant_recording")).toBeNull();
      expect(screen.queryByText("call.customer_recording")).toBeNull();
      expect(screen.queryByText("call.stereo_recording")).toBeNull();
      expect(screen.queryByText("call.stereo_recording_url")).toBeNull();
    },
  );

  it("keeps per-channel recording fields in CreateSimulationPreviewMode for vapi", () => {
    render(
      <CreateSimulationPreviewMode
        previewData={{
          agent_type: "voice",
          agent_definition: {
            agent_name: "Support",
            agent_type: "voice",
            provider: "vapi",
          },
        }}
        variables={[]}
        initialMapping={{}}
      />,
    );
    expect(screen.getByText("call.voice_recording")).toBeInTheDocument();
    expect(screen.getByText("call.assistant_recording")).toBeInTheDocument();
    expect(screen.getByText("call.customer_recording")).toBeInTheDocument();
    expect(screen.getByText("call.stereo_recording")).toBeInTheDocument();
    expect(screen.getByText("call.stereo_recording_url")).toBeInTheDocument();
  });
});
