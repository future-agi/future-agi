import { describe, expect, it } from "vitest";
import { effectiveUsage } from "../spanUsageRollup";

const span = (observation_span, children = []) => ({
  observation_span,
  children,
});

describe("effectiveUsage", () => {
  it("rolls up usage through tokenless wrappers", () => {
    const call = span({
      prompt_tokens: 300,
      completion_tokens: 50,
      cost: 0.002,
    });
    const wrapper = span({ total_tokens: 0 }, [call]);
    const root = span({ total_tokens: 0, cost: 0 }, [wrapper]);

    expect(effectiveUsage(root)).toEqual({
      prompt: 300,
      completion: 50,
      total: 350,
      cost: 0.002,
      inherited: true,
    });
  });

  it("uses a span's reported usage instead of adding its descendants", () => {
    const call = span({ total_tokens: 100, cost: 0.1 });
    const wrapper = span({ total_tokens: "100", cost: "0.10" }, [call]);
    expect(effectiveUsage(wrapper)).toMatchObject({
      total: 100,
      cost: 0.1,
      inherited: false,
    });
    expect(effectiveUsage(span({}, [wrapper]))).toMatchObject({
      total: 100,
      cost: 0.1,
      inherited: true,
    });
  });

  it("reports no inherited usage when no span used tokens", () => {
    const root = span({ total_tokens: 0 }, [span({ total_tokens: 0 })]);
    expect(effectiveUsage(root)).toMatchObject({ total: 0, inherited: false });
  });

  it("keeps the inherited price unknown if any measured span has no price", () => {
    const root = span({}, [
      span({ total_tokens: 10, cost: 0.5 }),
      span({ total_tokens: 20, cost: null }),
    ]);
    expect(effectiveUsage(root)).toMatchObject({
      total: 30,
      cost: null,
      inherited: true,
    });
  });

  it("retains a known zero as an actual zero", () => {
    const root = span({}, [span({ total_tokens: 10, cost: 0 })]);
    expect(effectiveUsage(root)).toMatchObject({
      total: 10,
      cost: 0,
      inherited: true,
    });
  });
});
