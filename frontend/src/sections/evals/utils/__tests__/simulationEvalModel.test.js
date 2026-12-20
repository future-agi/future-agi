import { describe, expect, it } from "vitest";

import { resolveSimulationEvalModel } from "../simulationEvalModel";

describe("resolveSimulationEvalModel", () => {
  it("routes turing_flash and turing_small to turing_large when an audio field is mapped", () => {
    const selections = { input: { field: "call.voice_recording" } };
    expect(
      resolveSimulationEvalModel(
        "turing_flash",
        { input: "https://cdn.example/call" },
        selections,
      ),
    ).toBe("turing_large");
    expect(
      resolveSimulationEvalModel(
        "turing_small",
        { input: "https://cdn.example/call" },
        selections,
      ),
    ).toBe("turing_large");
  });

  it("routes turing_flash and turing_small to turing_large for audio URLs or data URIs", () => {
    expect(
      resolveSimulationEvalModel("turing_flash", {
        input: "https://storage.example/recordings/call-1.wav?sig=abc",
      }),
    ).toBe("turing_large");
    expect(
      resolveSimulationEvalModel("turing_small", {
        input: "data:audio/mp3;base64,SUQzAw==",
      }),
    ).toBe("turing_large");
  });

  it("keeps turing_flash, turing_small, and non-Turing models unchanged for text-only inputs", () => {
    expect(
      resolveSimulationEvalModel(
        "turing_flash",
        { input: "hello world" },
        { input: { field: "transcript" } },
      ),
    ).toBe("turing_flash");
    expect(
      resolveSimulationEvalModel(
        "turing_small",
        { input: "hello world" },
        { input: { field: "transcript" } },
      ),
    ).toBe("turing_small");
    expect(
      resolveSimulationEvalModel("gpt-4o", {
        audio_url: "https://storage.example/call.wav",
      }),
    ).toBe("gpt-4o");
    expect(
      resolveSimulationEvalModel("turing_large", {
        audio_url: "https://storage.example/call.wav",
      }),
    ).toBe("turing_large");
  });
});
