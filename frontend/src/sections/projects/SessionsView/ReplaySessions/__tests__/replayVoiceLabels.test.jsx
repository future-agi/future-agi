import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import Header from "../Header";
import { isVoiceReplay } from "../common";
import { useReplaySessionsStore } from "../store";

describe("isVoiceReplay", () => {
  it("reads the API's snake_case agent_type", () => {
    expect(isVoiceReplay({ suggestions: { agent_type: "voice" } })).toBe(true);
    expect(isVoiceReplay({ suggestions: { agent_type: "text" } })).toBe(false);
    expect(isVoiceReplay(null)).toBe(false);
    expect(isVoiceReplay({ suggestions: { agentType: "voice" } })).toBe(false);
  });
});

describe("Replay drawer header", () => {
  afterEach(() => {
    useReplaySessionsStore.setState({ createdReplay: null });
  });

  it("labels a voice replay as calls", () => {
    useReplaySessionsStore.setState({
      createdReplay: { suggestions: { agent_type: "voice" } },
    });
    render(<Header onClose={() => {}} />);
    expect(screen.getByText("Replay Calls")).toBeInTheDocument();
    expect(
      screen.getByText("Replay calls to debug your voice agent"),
    ).toBeInTheDocument();
  });

  it("keeps sessions wording for a text replay", () => {
    useReplaySessionsStore.setState({
      createdReplay: { suggestions: { agent_type: "text" } },
    });
    render(<Header onClose={() => {}} />);
    expect(screen.getByText("Replay Sessions")).toBeInTheDocument();
  });
});
