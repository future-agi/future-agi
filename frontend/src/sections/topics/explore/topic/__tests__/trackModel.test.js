import { describe, expect, it } from "vitest";
import {
  trackForm,
  trackKinds,
  trackPlan,
  trackValid,
  trackWarning,
  trackedAlerts,
} from "../trackModel";
import sameCondition from "../../../../../../../api_contracts/topics/alert-same-condition-cases.json";

const scope = {
  projectId: "p1",
  topicId: "t1",
  lens: "want",
  measure: "resolution_rate",
};

describe("the Track drawer's form", () => {
  // topic.js:665-667: a topic already under its goal is watched for a
  // further drop and for its way back, never "below the goal".
  it("watches a topic below its goal for a further drop and its recovery", () => {
    const form = trackForm({ now: 0.62, goal: 0.88 });
    expect(form).toMatchObject({
      useDrop: true,
      drop: 57,
      useUp: true,
      up: 88,
      useGrow: true,
      grow: 50,
    });
    expect(trackWarning(form, 0.62)).toBeNull();
  });

  it("watches a healthy topic for a drop below its goal", () => {
    const form = trackForm({ now: 0.92, goal: 0.88 });
    expect(form).toMatchObject({ useDrop: true, drop: 88, useUp: false });
  });

  it("watches a topic doing well under a goal ahead of today for a drop only", () => {
    const well = trackForm({ now: 0.85, goal: 0.9, behind: false });
    expect(well).toMatchObject({ useDrop: true, drop: 80, useUp: false });
    expect(trackWarning(well, 0.85)).toBeNull();
    const poor = trackForm({ now: 0.85, goal: 0.9, behind: true });
    expect(poor).toMatchObject({ useDrop: true, drop: 80, useUp: true });
  });

  it("without a goal, starts under the rate now, never at it", () => {
    const form = trackForm({ now: 0.61 });
    expect(form.drop).toBe(56);
    expect(trackWarning(form, 0.61)).toBeNull();
  });

  it("opens with the topic's own alerts when it has some", () => {
    const existing = trackedAlerts(
      [
        {
          id: "a1",
          kind: "measure_below",
          measure: "resolution_rate",
          threshold: 0.5,
          send_to: { emails: ["ops@example.com"], slack: false },
        },
        { id: "a2", kind: "volume_jump", threshold: 80 },
        // Another measure's alert is not this drawer's.
        { id: "a3", kind: "measure_above", measure: "cost_per_session" },
      ],
      "resolution_rate",
    );
    expect(existing.drop.id).toBe("a1");
    expect(existing.grow.id).toBe("a2");
    expect(existing.up).toBeNull();
    const form = trackForm({ now: 0.6, goal: 0.9, existing, email: "me@x.io" });
    expect(form).toMatchObject({
      useDrop: true,
      drop: 50,
      useUp: false,
      useGrow: true,
      grow: 80,
      email: "ops@example.com",
    });
  });

  it("flips its conditions on a rate where lower is better", () => {
    expect(trackKinds(false)).toEqual({
      drop: "measure_above",
      up: "measure_below",
      grow: "volume_jump",
    });
    const form = trackForm({ now: 0.3, goal: 0.2, higherIsBetter: false });
    expect(form).toMatchObject({ drop: 35, useUp: true, up: 20 });
  });

  // The backend's save_alert test reads the same cases. The drawer reads
  // one topic's list, so project-wide alerts never reach it, and it manages
  // only the measure_below and measure_above conditions.
  const slots = { measure_below: "drop", measure_above: "up" };
  it.each(
    sameCondition.cases
      .filter((c) => c.saved.topic && slots[c.save.kind])
      .map((c) => [c.name, c]),
  )(
    "treats a saved alert as the one a save changes as the backend does: %s",
    (_name, { saved, save, updates }) => {
      const alert = {
        id: "saved",
        lens: saved.lens,
        kind: saved.kind,
        measure: saved.measure,
      };
      const existing = trackedAlerts([alert], save.measure);
      expect(existing[slots[save.kind]]).toBe(updates ? alert : null);
    },
  );
});

describe("what the Track drawer warns", () => {
  it("says that a line is crossed already", () => {
    const form = trackForm({ now: 0.62, goal: 0.88 });
    expect(trackWarning({ ...form, drop: 95 }, 0.62)).toBe(
      "It is past this line already: 62% now",
    );
    expect(trackWarning({ ...form, drop: 20 }, 0.3, false)).toBe(
      "It is past this line already: 30% now",
    );
  });

  it("asks for a condition when none is picked", () => {
    const form = { useDrop: false, useUp: false, useGrow: false };
    expect(trackWarning(form, 0.6)).toBe("Pick at least one condition.");
    expect(trackValid(form)).toBe(false);
  });

  it("refuses a line outside 1-100% and growth of nothing", () => {
    const form = trackForm({ now: 0.62, goal: 0.88 });
    expect(trackValid(form)).toBe(true);
    expect(trackValid({ ...form, drop: 0 })).toBe(false);
    expect(trackValid({ ...form, up: 120 })).toBe(false);
    expect(trackValid({ ...form, grow: 0 })).toBe(false);
    expect(trackValid({ ...form, useGrow: false, grow: 0 })).toBe(true);
  });
});

describe("what a save sends", () => {
  it("creates one alert per condition, each with its own unit", () => {
    const form = trackForm({ now: 0.62, goal: 0.88 });
    const { saves, removes } = trackPlan(
      form,
      {},
      { ...scope, send: { emails: ["me@x.io"] } },
    );
    expect(removes).toEqual([]);
    expect(saves.map((call) => call.body.kind)).toEqual([
      "measure_below",
      "measure_above",
      "volume_jump",
    ]);
    expect(saves[0].body).toEqual({
      project_id: "p1",
      topic_id: "t1",
      lens: "want",
      kind: "measure_below",
      measure: "resolution_rate",
      threshold: 0.57,
      emails: ["me@x.io"],
    });
    // Growth is a percent a day, and watches no measure.
    expect(saves[2].body.threshold).toBe(50);
    expect(saves[2].body.measure).toBeUndefined();
  });

  it("changes the alerts it has, adds the new one and removes the dropped one", () => {
    const existing = {
      drop: { id: "a1" },
      up: { id: "a2" },
      grow: null,
    };
    const form = {
      useDrop: true,
      drop: 70,
      useUp: false,
      up: 88,
      useGrow: true,
      grow: 40,
    };
    const { saves, removes } = trackPlan(form, existing, {
      ...scope,
      send: { emails: ["ops@example.com"] },
    });
    expect(saves[0]).toEqual({
      alertId: "a1",
      body: {
        project_id: "p1",
        threshold: 0.7,
        is_mute: false,
        emails: ["ops@example.com"],
      },
    });
    expect(saves[1].alertId).toBeUndefined();
    expect(saves[1].body.kind).toBe("volume_jump");
    expect(removes).toEqual(["a2"]);
  });
});
