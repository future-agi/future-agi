import { afterEach, describe, expect, it, vi } from "vitest";

import { endpoints } from "src/utils/axios";
import { getContractedApiMethods } from "src/api/contracts/api-surface";
import {
  assertContractedResponse,
  validateContractedRequestConfig,
  validateContractedResponse,
} from "src/api/contracts/openapi-contract";
import { countWords } from "../whyApi";
import {
  ALERT_EVERY_MINUTES,
  ALERT_KIND,
  ALERT_LABEL,
  CHECKED_EVERY,
  MONITOR_TYPE,
  NAME_MAX,
  REPEAT_POINTS_MAX,
  TOPIC_CHECKED,
  TOPIC_CONDITION,
  alertOnOffer,
  alertPlan,
  monitorFor,
  monitorPayload,
  repeatPoints,
  sameTopicAlert,
  topicAlertPayload,
  topicAlertPlan,
  topicMonitorFor,
} from "../whyAlerts";
import { explanation } from "./whyFixtures";
import sameCondition from "../../../../../../api_contracts/topics/alert-same-condition-cases.json";

const EVAL_ID = "7d9f3c1e-0000-4000-8000-000000000001";

// Alerts' list of the project's evals, as GET /tracer/trace/get_eval_names/
// returns it.
const listed = (over = {}) => ({
  id: EVAL_ID,
  name: "Task completion",
  output_type: "Pass/Fail",
  choices: ["Passed", "Failed"],
  ...over,
});

// The fixture's change: 92 before, -31 at the onset (so 61 after).
const changeOf = (over = {}) => {
  const base = explanation().result.change;
  return { ...base, onset: { ...base.onset, ...over } };
};

const withMetric = (metric, { label = "", result = {} } = {}) => {
  const base = explanation();
  return explanation({
    request: { ...base.request, metric, label },
    result,
  });
};

// The number has gone back since the change, so a repeat can be watched for.
const recovered = (exp) => ({ ...exp, truth_status: "recovered" });

// The same explanation read over days rather than hours.
const daily = (exp) => ({
  ...exp,
  request: {
    ...exp.request,
    window: { ...exp.request.window, bucket: "day" },
  },
});

const scoreEval = (result = {}) =>
  withMetric(
    { type: "eval_metric", id: EVAL_ID, output: "SCORE" },
    { label: "Task completion", result },
  );

const noise = (band, over = {}) => ({
  family: "noise",
  verdict: { kind: "noise", headline: "Not a real change" },
  change: {
    ...explanation().result.change,
    is_noise: true,
    normal_band: band,
  },
  cause_event_id: null,
  ...over,
});

describe("the alert request's contract", () => {
  it("lists the create the drawer makes", () => {
    expect(getContractedApiMethods("/tracer/user-alerts/")).toEqual(
      expect.arrayContaining(["post"]),
    );
  });

  describe("the eval list the menu reads first", () => {
    afterEach(() => {
      vi.unstubAllEnvs();
    });

    it("is read through a path the contract lists", () => {
      expect(endpoints.project.getTraceEvals()).toBe(
        "/tracer/trace/get_eval_names/",
      );
      expect(getContractedApiMethods("/tracer/trace/get_eval_names/")).toEqual(
        expect.arrayContaining(["get"]),
      );
    });

    // With strict response checks on, the axios guard throws on an answer
    // the contract does not describe, and the menu would offer no alert.
    it("answers in the shape the contract describes, under strict checks", () => {
      vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
      const response = {
        config: {
          url: endpoints.project.getTraceEvals(),
          method: "get",
          params: { project_id: "3f1c9a52-0000-4000-8000-0000000000aa" },
        },
        status: 200,
        data: {
          status: true,
          result: [
            listed(),
            listed({
              id: "7d9f3c1e-0000-4000-8000-000000000002",
              name: "Helpfulness",
              output_type: "score",
              choices: null,
            }),
          ],
        },
      };
      // Checked, not skipped.
      const checked = validateContractedResponse(response);
      expect(checked.skipped).toBeUndefined();
      expect(checked.endpoint).toBeDefined();
      expect(() => assertContractedResponse(response)).not.toThrow();
    });
  });

  // Outside production builds the axios contract guard checks each request
  // body against the generated contract before it is sent.
  it.each([
    ["a pass/fail eval", () => recovered(explanation())],
    [
      "a score eval",
      () => scoreEval({ change: changeOf({ direction: "up", delta: 5 }) }),
    ],
  ])("sends a body the contract takes, for %s", (_label, make) => {
    const data = monitorPayload(alertPlan(make()), {
      projectId: "3f1c9a52-0000-4000-8000-0000000000aa",
      organizationId: "3f1c9a52-0000-4000-8000-0000000000bb",
    });
    const result = validateContractedRequestConfig({
      url: "/tracer/user-alerts/",
      method: "post",
      data,
    });
    expect(result).toMatchObject({ ok: true });
    // Checked, not skipped.
    expect(result.skipped).toBeUndefined();
    expect(result.endpoint).toBeDefined();
  });
});

describe("monitorFor", () => {
  it("watches a pass/fail eval's Passed share and a score eval's mean", () => {
    expect(monitorFor(explanation())).toMatchObject({
      type: MONITOR_TYPE.EVAL,
      metric: EVAL_ID,
      output: "PASS_FAIL",
      choice: "Passed",
      unit: "%",
      name: "Task completion",
      worseUp: false,
    });
    expect(monitorFor(scoreEval())).toMatchObject({
      type: MONITOR_TYPE.EVAL,
      metric: EVAL_ID,
      output: "SCORE",
      choice: null,
    });
  });

  it("reads the output type whatever its spelling", () => {
    for (const output of ["PASS_FAIL", "pass_fail", "Pass/Fail"]) {
      expect(
        monitorFor(withMetric({ type: "eval_metric", id: EVAL_ID, output }))
          ?.choice,
      ).toBe("Passed");
    }
  });

  it.each([
    ["error rate", { type: "system_metric", id: "error_rate" }],
    ["cost", { type: "system_metric", id: "cost" }],
    ["span count", { type: "system_metric", id: "span_count" }],
    ["p95 latency", { type: "system_metric", id: "latency_p95" }],
    ["p50 latency", { type: "system_metric", id: "latency_p50" }],
    [
      "an eval with choices",
      { type: "eval_metric", id: EVAL_ID, output: "CHOICES" },
    ],
    ["an eval of unknown output", { type: "eval_metric", id: EVAL_ID }],
    ["an eval with no id", { type: "eval_metric", id: "", output: "SCORE" }],
  ])("has no alert type for %s", (_label, metric) => {
    expect(monitorFor(withMetric(metric))).toBeNull();
  });
});

describe("alertPlan and its payload", () => {
  const payloadOf = (exp, options = {}) =>
    monitorPayload(alertPlan(exp), { projectId: "p1", ...options });

  it("alerts on a repeat of a drop in a pass/fail eval, below the level after", () => {
    const plan = alertPlan(recovered(explanation()));
    expect(plan).toMatchObject({
      kind: ALERT_KIND.REPEAT,
      label: "Alert on repeat",
      operator: "less_than",
      value: 61,
      threshold: 0.61,
      name: "Task completion below 61%",
      every: "hour",
      frequency: 60,
    });
    expect(payloadOf(recovered(explanation()))).toEqual({
      name: "Task completion below 61%",
      project: "p1",
      metric_type: "evaluation_metrics",
      metric: EVAL_ID,
      threshold_metric_value: "Passed",
      threshold_type: "static",
      threshold_operator: "less_than",
      critical_threshold_value: 0.61,
      alert_frequency: ALERT_EVERY_MINUTES.hour,
      filters: {},
    });
  });

  // An alert checks the interval before each check; an explanation read by
  // the day groups by UTC calendar day, which no alert's interval matches.
  it("offers no alert for an explanation read by the day", () => {
    expect(alertPlan(daily(recovered(explanation())))).toBeNull();
    expect(
      alertPlan(daily(explanation({ result: noise({ lo: 88, hi: 95 }) }))),
    ).toBeNull();
  });

  it.each([
    ["a bucket an alert cannot check", "week"],
    ["no bucket", undefined],
  ])("offers no alert for %s", (_label, bucket) => {
    const exp = recovered(explanation());
    expect(
      alertPlan({
        ...exp,
        request: { ...exp.request, window: { ...exp.request.window, bucket } },
      }),
    ).toBeNull();
  });

  it("alerts if a rise in a score eval is reversed, below the level before", () => {
    const exp = scoreEval({ change: changeOf({ direction: "up", delta: 5 }) });
    expect(alertPlan(exp)).toMatchObject({
      kind: ALERT_KIND.REVERSED,
      label: "Alert if reversed",
      value: 92,
    });
    const body = payloadOf(exp);
    expect(body).toEqual({
      name: "Task completion below 92%",
      project: "p1",
      metric_type: "evaluation_metrics",
      metric: EVAL_ID,
      threshold_type: "static",
      threshold_operator: "less_than",
      critical_threshold_value: 0.92,
      alert_frequency: ALERT_EVERY_MINUTES.hour,
      filters: {},
    });
    // A score eval's alert watches its mean, never a label's share.
    expect(body).not.toHaveProperty("threshold_metric_value");
  });

  it("alerts when an eval leaves its normal range on the low side", () => {
    const exp = explanation({ result: noise({ lo: 88.2, hi: 95.1 }) });
    expect(alertPlan(exp)).toMatchObject({
      kind: ALERT_KIND.OUTSIDE,
      label: "Alert outside range",
      operator: "less_than",
      value: 88,
      threshold: 0.88,
      name: "Task completion below 88%",
    });
  });

  it("reads the normal range from the odds when the change point saved none", () => {
    const exp = explanation({
      result: noise(
        { lo: null, hi: null, method: "none" },
        { odds: { p: 0.4, bucket: "1 in 2", lo: 70, hi: 95, inside: true } },
      ),
    });
    expect(alertPlan(exp)).toMatchObject({
      kind: ALERT_KIND.OUTSIDE,
      value: 70,
      threshold: 0.7,
    });
  });

  // Alerts watches latency only as span response time, the hour's average.
  // In this hour 2 calls in 20 take 5 s: the p95 the explanation reads is
  // far above the range's 1,240 ms edge while the average stays under it, so
  // an average alert at that edge would never fire.
  it("offers no alert for p95 latency, which no alert type reads", () => {
    const calls = [...Array(18).fill(400), 5000, 5000];
    const sorted = [...calls].sort((a, b) => a - b);
    const p95 = sorted[Math.ceil(0.95 * sorted.length) - 1];
    const mean = calls.reduce((sum, ms) => sum + ms, 0) / calls.length;
    expect(p95).toBeGreaterThan(1240);
    expect(mean).toBeLessThan(1240);
    const exp = withMetric(
      { type: "system_metric", id: "latency_p95" },
      { result: noise({ lo: 800, hi: 1240 }) },
    );
    expect(alertPlan(exp)).toBeNull();
    expect(alertPlan(recovered(exp))).toBeNull();
  });

  it("keeps one decimal for a share under 10%, in the name and the threshold", () => {
    const exp = explanation({
      truth_status: "recovered",
      result: {
        change: {
          ...explanation().result.change,
          segments: [{ ...explanation().result.change.segments[0], mean: 9 }],
          onset: { ...changeOf().onset, delta: -4.44 },
        },
      },
    });
    expect(alertPlan(exp)).toMatchObject({
      value: 4.6,
      threshold: 0.046,
      name: "Task completion below 4.6%",
    });
  });

  it("keeps a score above 100, which has no cap, but not a pass rate", () => {
    const high = (make) =>
      make({
        family: "noise",
        verdict: { kind: "noise" },
        change: {
          ...explanation().result.change,
          is_noise: true,
          normal_band: { lo: 120, hi: 140 },
        },
      });
    expect(alertPlan(high(scoreEval))).toMatchObject({
      value: 120,
      threshold: 1.2,
    });
    expect(alertPlan(high((result) => explanation({ result })))).toBeNull();
  });

  it("sends no Slack address: the alert's channels are set in Alerts", () => {
    expect(payloadOf(recovered(explanation()))).not.toHaveProperty(
      "slack_webhook_url",
    );
  });

  it.each([
    [
      "error rate",
      () =>
        withMetric(
          { type: "system_metric", id: "error_rate" },
          { result: { change: changeOf({ direction: "up", delta: 4 }) } },
        ),
    ],
    [
      "a rise in cost that has not recovered",
      () =>
        withMetric(
          { type: "system_metric", id: "cost" },
          { result: { change: changeOf({ direction: "up", delta: 4 }) } },
        ),
    ],
    [
      "span count",
      () => withMetric({ type: "system_metric", id: "span_count" }),
    ],
    [
      "p95 latency outside its normal range",
      () =>
        withMetric(
          { type: "system_metric", id: "latency_p95" },
          { result: noise({ lo: 800, hi: 1240 }) },
        ),
    ],
    [
      "normal ups and downs with no normal range",
      () => explanation({ result: noise({ lo: null, hi: null }) }),
    ],
    [
      "a range whose low edge is below zero",
      () => explanation({ result: noise({ lo: -3, hi: 40 }) }),
    ],
    ["no verdict", () => explanation({ result: { verdict: null } })],
    [
      "an explanation of part of the project",
      () =>
        explanation({
          truth_status: "recovered",
          request: {
            ...explanation().request,
            scope: { filters: [{ column_id: "topic" }] },
          },
        }),
    ],
    ["a change for the worse that has not recovered", () => explanation()],
    [
      "a change in how the number is measured",
      () =>
        explanation({
          truth_status: "recovered",
          result: { family: "measurement" },
        }),
    ],
    [
      "a change not yet explained",
      () =>
        explanation({
          truth_status: "recovered",
          result: { verdict: { kind: "unknown" } },
        }),
    ],
  ])("offers no alert for %s", (_label, make) => {
    expect(alertPlan(make())).toBeNull();
  });

  it("treats an empty scope as the whole project", () => {
    expect(
      alertPlan(
        explanation({
          truth_status: "recovered",
          request: { ...explanation().request, scope: { filters: [] } },
        }),
      )?.kind,
    ).toBe(ALERT_KIND.REPEAT);
  });

  it("keeps every label within three words and the fixture's name within eight", () => {
    for (const label of Object.values(ALERT_LABEL)) {
      expect(countWords(label)).toBeLessThanOrEqual(3);
    }
    for (const line of Object.values(CHECKED_EVERY)) {
      expect(countWords(line)).toBeLessThanOrEqual(8);
    }
    expect(
      countWords(alertPlan(recovered(explanation())).name),
    ).toBeLessThanOrEqual(8);
  });

  // Alerts keeps names of up to 255 characters; a longer one is refused.
  const named = (label) =>
    recovered(
      withMetric(
        { type: "eval_metric", id: EVAL_ID, output: "pass_fail" },
        { label },
      ),
    );

  it("fits a longest eval name into a name Alerts keeps, condition intact", () => {
    const label = "E".repeat(255);
    const { name } = payloadOf(named(label));
    expect(Array.from(name)).toHaveLength(NAME_MAX);
    expect(name.endsWith("… below 61%")).toBe(true);
    expect(label.startsWith(name.slice(0, name.indexOf("…")))).toBe(true);
  });

  it("cuts a long many-word eval name without losing the condition", () => {
    const words = [];
    for (let index = 0; index < 40; index += 1) words.push(`grounded${index}`);
    const label = words.join(" ");
    expect(label.length).toBeGreaterThan(NAME_MAX);
    const { name } = payloadOf(named(label));
    expect(Array.from(name).length).toBeLessThanOrEqual(NAME_MAX);
    expect(name.endsWith("… below 61%")).toBe(true);
    const head = name.slice(0, name.indexOf("…"));
    expect(head).not.toMatch(/\s$/);
    // The start of the eval's name, as the alert names it.
    expect(`G${label.slice(1)}`.startsWith(head)).toBe(true);
  });

  it("keeps a many-word eval name that fits whole", () => {
    const label = "answer stays grounded in the retrieved refund policy";
    expect(payloadOf(named(label)).name).toBe(
      "Answer stays grounded in the retrieved refund policy below 61%",
    );
  });
});

// Alerts' daily cost reads the project's spend over the last 24 hours, every
// hour: a day's cost itself, or an hour's cost averaged over those 24 hours.
describe("cost alerts", () => {
  const cost = (result) =>
    withMetric({ type: "system_metric", id: "cost" }, { result });
  const COST_PAYLOAD = {
    project: "p1",
    metric_type: MONITOR_TYPE.COST,
    threshold_type: "static",
    threshold_operator: "greater_than",
    alert_frequency: ALERT_EVERY_MINUTES.hour,
    filters: {},
  };

  it("watches a day's cost leaving its normal range, on the last 24 hours", () => {
    const plan = alertPlan(daily(cost(noise({ lo: 300, hi: 544.56 }))));
    expect(plan).toMatchObject({
      kind: ALERT_KIND.OUTSIDE,
      label: "Alert outside range",
      operator: "greater_than",
      value: 544.56,
      threshold: 544.56,
      name: "Cost above $544.56 a day",
      checked: TOPIC_CHECKED,
      every: "day",
      frequency: 60,
    });
    expect(plan.monitor.type).toBe(MONITOR_TYPE.COST);
    const body = monitorPayload(plan, { projectId: "p1" });
    expect(body).toEqual({
      ...COST_PAYLOAD,
      name: "Cost above $544.56 a day",
      critical_threshold_value: 544.56,
    });
    // Daily cost takes no metric and no label to watch.
    expect(body).not.toHaveProperty("metric");
    expect(body).not.toHaveProperty("threshold_metric_value");
  });

  // An hour's normal range is the spread of single hours. On a saved
  // project's 14 days of hourly cost (range top $22.69), no 24 hours spent
  // more than $303, far under 24 × $22.69, so a day's alert at that edge
  // would never fire.
  it("offers no range alert for hourly cost, which no day's spend reads", () => {
    expect(alertPlan(cost(noise({ lo: -20.34, hi: 22.69 })))).toBeNull();
  });

  it("watches a fall in cost for going back above the level before", () => {
    // The fixture's level before is 92; cost falling is a change for the
    // better.
    const plan = alertPlan(
      cost({ change: changeOf({ direction: "down", delta: -10 }) }),
    );
    expect(plan).toMatchObject({
      kind: ALERT_KIND.REVERSED,
      label: "Alert if reversed",
      operator: "greater_than",
      value: 92,
      threshold: 2208,
      name: "Cost averaging above $92 an hour",
      checked: TOPIC_CHECKED,
    });
  });

  it("watches a rise in cost that has recovered for a repeat, above the level after", () => {
    const plan = alertPlan(
      recovered(cost({ change: changeOf({ direction: "up", delta: 4 }) })),
    );
    expect(plan).toMatchObject({
      kind: ALERT_KIND.REPEAT,
      label: "Alert on repeat",
      value: 96,
      threshold: 2304,
    });
  });

  it("writes a cost under a dollar to a tenth of a cent", () => {
    const plan = alertPlan(daily(cost(noise({ lo: 0.01, hi: 0.0421 }))));
    expect(plan).toMatchObject({
      value: 0.042,
      threshold: 0.042,
      name: "Cost above $0.042 a day",
    });
  });

  it.each([
    [
      "cost inside filters",
      () => {
        const exp = daily(cost(noise({ lo: 1, hi: 22.69 })));
        return {
          ...exp,
          request: {
            ...exp.request,
            scope: {
              filters: [{ key: "service_name", op: "eq", value: "agent" }],
            },
          },
        };
      },
    ],
    [
      "a normal range topping out at no cost",
      () => daily(cost(noise({ lo: 0, hi: 0 }))),
    ],
    [
      "a bucket no daily cost reads",
      () => {
        const exp = cost(noise({ lo: 1, hi: 22.69 }));
        return {
          ...exp,
          request: {
            ...exp.request,
            window: { ...exp.request.window, bucket: "week" },
          },
        };
      },
    ],
    [
      "a change not yet explained",
      () => recovered(cost({ verdict: { kind: "unknown" } })),
    ],
  ])("offers no cost alert for %s", (_label, make) => {
    expect(alertPlan(make())).toBeNull();
  });
});

describe("alertOnOffer", () => {
  const passFail = () => alertPlan(recovered(explanation()));
  const score = () =>
    alertPlan(scoreEval({ change: changeOf({ direction: "up", delta: 5 }) }));

  it("offers a pass-rate alert when the eval's labels include Passed", () => {
    expect(alertOnOffer(passFail(), [listed()])).toMatchObject({
      kind: ALERT_KIND.REPEAT,
      monitor: { choice: "Passed" },
    });
  });

  it.each([
    ["labels without Passed", { choices: ["Pass", "Fail"] }],
    ["no labels", { choices: [] }],
    ["labels that are not a list", { choices: null }],
    ["another output on Alerts' list", { output_type: "choices" }],
  ])("offers no pass-rate alert for an eval with %s", (_label, over) => {
    expect(alertOnOffer(passFail(), [listed(over)])).toBeNull();
  });

  it("offers a score alert only when Alerts lists the eval as a score", () => {
    expect(
      alertOnOffer(score(), [listed({ output_type: "score", choices: null })]),
    ).toMatchObject({ kind: ALERT_KIND.REVERSED, monitor: { choice: null } });
    // Alerts lists only the outputs it reads, so an eval whose saved output
    // it does not read is missing from the list.
    expect(alertOnOffer(score(), [])).toBeNull();
    expect(
      alertOnOffer(score(), [listed({ output_type: "Pass/Fail" })]),
    ).toBeNull();
  });

  it("offers nothing for another eval, or before the list is read", () => {
    expect(
      alertOnOffer(passFail(), [
        listed({ id: "7d9f3c1e-0000-4000-8000-000000000002" }),
      ]),
    ).toBeNull();
    expect(alertOnOffer(passFail(), undefined)).toBeNull();
    expect(alertOnOffer(null, [listed()])).toBeNull();
  });

  it("matches the eval's id whatever its case", () => {
    expect(
      alertOnOffer(passFail(), [listed({ id: EVAL_ID.toUpperCase() })]),
    ).not.toBeNull();
  });
});

describe("topic alerts", () => {
  const TOPIC_ID = "5b1e7c2a-0000-4000-8000-0000000000a1";
  const PROJECT_ID = "3f1c9a52-0000-4000-8000-0000000000aa";
  // The fixture's window ends Dec 2; its change began Nov 24 at 22:00.
  const NOW = Date.parse("2026-12-02T00:00:00Z");
  const topicMetric = (over = {}) => ({
    type: "topic_measure",
    id: "resolution_rate",
    topic_id: TOPIC_ID,
    lens: "want",
    name: "Refund status",
    unit: "sessions",
    higher_is_better: true,
    measure_label: "Resolution rate",
    ...over,
  });
  const topic = ({ metric = {}, result = {}, ...rest } = {}) => {
    const base = explanation();
    return explanation({
      ...rest,
      request: {
        ...base.request,
        metric: topicMetric(metric),
        label: "Refund status · Resolution rate",
        window: { ...base.request.window, bucket: "day" },
      },
      result,
    });
  };
  // A change of `delta` from `before`, in percent.
  const moved = (before, delta) => {
    const base = explanation().result.change;
    return {
      ...base,
      onset: { ...base.onset, delta, direction: delta < 0 ? "down" : "up" },
      segments: [{ ...base.segments[0], mean: before }, base.segments[1]],
    };
  };

  it("watches a live topic's rate, named by its measure and topic", () => {
    expect(topicMonitorFor(topic())).toEqual({
      type: MONITOR_TYPE.TOPIC,
      topicId: TOPIC_ID,
      lens: "want",
      measure: "resolution_rate",
      higherIsBetter: true,
      name: "Resolution rate on Refund status",
    });
  });

  it.each([
    ["a report's sample", { metric: { run_id: "r1" } }],
    [
      "a measure whose better side is unknown",
      { metric: { higher_is_better: null } },
    ],
    [
      "a measure not read in percent",
      { result: { series: { unit: "USD", points: [] } } },
    ],
  ])("watches nothing for %s", (_label, over) => {
    expect(topicMonitorFor(topic(over))).toBeNull();
  });

  it("watches nothing for a topic asked inside filters", () => {
    const exp = topic();
    exp.request.scope = { filters: [{ column_id: "channel" }] };
    expect(topicMonitorFor(exp)).toBeNull();
    exp.request.scope = { filter_count: 2 };
    expect(topicMonitorFor(exp)).toBeNull();
  });

  it("watches no topic that is no longer in the project", () => {
    expect(topicMonitorFor({ ...topic(), topic_gone: true })).toBeNull();
  });

  it("watches a repeat of a drop as a drop of half as many points, at most 10", () => {
    expect(repeatPoints(-31)).toBe(REPEAT_POINTS_MAX);
    expect(repeatPoints(-6)).toBe(3);
    expect(repeatPoints(-1)).toBe(1);
    expect(repeatPoints(null)).toBeNull();
    const plan = alertPlan(topic(), { now: NOW });
    expect(plan).toMatchObject({
      kind: ALERT_KIND.REPEAT,
      label: "Alert on repeat",
      condition: TOPIC_CONDITION.DROP,
      value: 10,
      threshold: 0.1,
      name: "Resolution rate on Refund status drops 10+ points",
      checked: TOPIC_CHECKED,
    });
    const small = topic({ result: { change: moved(92, -6) } });
    expect(topicAlertPlan(small, { now: NOW })).toMatchObject({
      name: "Resolution rate on Refund status drops 3+ points",
      threshold: 0.03,
    });
  });

  // The drop alert compares the last 24 hours with the 7 days before
  // yesterday: a day after the change those days still hold the drop.
  it("offers no drop alert that would read this drop at once, unless it recovered", () => {
    const soon = Date.parse("2026-11-26T00:00:00Z");
    expect(topicAlertPlan(topic(), { now: soon })).toBeNull();
    const recovered = topic({ truth_status: "recovered" });
    expect(topicAlertPlan(recovered, { now: soon })).toMatchObject({
      condition: TOPIC_CONDITION.DROP,
    });
  });

  it("watches a rise where lower is better for crossing halfway past it again", () => {
    const rose = topic({
      metric: {
        id: "escalation_rate",
        higher_is_better: false,
        measure_label: "Escalation rate",
      },
      result: { change: moved(10, 15) },
    });
    expect(topicAlertPlan(rose, { now: NOW })).toMatchObject({
      kind: ALERT_KIND.REPEAT,
      condition: TOPIC_CONDITION.ABOVE,
      value: 17,
      threshold: 0.17,
      name: "Escalation rate on Refund status above 17%",
    });
  });

  it("watches normal ups and downs for leaving the range on the bad side", () => {
    const result = noise({ lo: 85.2, hi: 95 });
    expect(topicAlertPlan(topic({ result }), { now: NOW })).toMatchObject({
      kind: ALERT_KIND.OUTSIDE,
      label: "Alert outside range",
      condition: TOPIC_CONDITION.BELOW,
      threshold: 0.85,
      name: "Resolution rate on Refund status below 85%",
    });
    const lowerBetter = topic({ metric: { higher_is_better: false }, result });
    expect(topicAlertPlan(lowerBetter, { now: NOW })).toMatchObject({
      condition: TOPIC_CONDITION.ABOVE,
      threshold: 0.95,
    });
  });

  it("watches a change for the better for going back past the level before", () => {
    const better = topic({ result: { change: moved(80, 8) } });
    expect(topicAlertPlan(better, { now: NOW })).toMatchObject({
      kind: ALERT_KIND.REVERSED,
      label: "Alert if reversed",
      condition: TOPIC_CONDITION.BELOW,
      name: "Resolution rate on Refund status below 80%",
    });
  });

  it("offers none for a change in how it is measured, or none explained", () => {
    const measured = topic({ result: { family: "measurement" } });
    expect(topicAlertPlan(measured, { now: NOW })).toBeNull();
    const unknown = topic({ result: { verdict: { kind: "unknown" } } });
    expect(topicAlertPlan(unknown, { now: NOW })).toBeNull();
  });

  it("sends the body Topics' alert create takes", () => {
    const plan = alertPlan(topic(), { now: NOW });
    const data = topicAlertPayload(plan, {
      projectId: PROJECT_ID,
      emails: ["ana@example.com"],
    });
    expect(data).toEqual({
      project_id: PROJECT_ID,
      topic_id: TOPIC_ID,
      lens: "want",
      kind: "measure_drop_points",
      measure: "resolution_rate",
      threshold: 0.1,
      name: "Resolution rate on Refund status drops 10+ points",
      emails: ["ana@example.com"],
    });
    const checked = validateContractedRequestConfig({
      url: "/tracer/topics/alerts/",
      method: "post",
      data,
    });
    expect(checked).toMatchObject({ ok: true });
    expect(checked.skipped).toBeUndefined();
    // An alert already watching this keeps where it sends.
    const kept = topicAlertPayload(plan, { projectId: PROJECT_ID });
    expect(kept).not.toHaveProperty("emails");
  });

  it("finds the topic's alert already watching the same condition", () => {
    const plan = alertPlan(topic(), { now: NOW });
    const mine = {
      id: "a1",
      name: "Topic · Refund status · resolution rate drops 5 points",
      topic_id: TOPIC_ID.toUpperCase(),
      lens: "want",
      kind: "measure_drop_points",
      measure: "resolution_rate",
    };
    const other = { ...mine, id: "a2", kind: "measure_below" };
    expect(sameTopicAlert(plan, [other, mine])).toBe(mine);
    expect(sameTopicAlert(plan, [other])).toBeNull();
    expect(sameTopicAlert(plan, undefined)).toBeNull();
  });

  it("treats the same condition on another measure as a new alert", () => {
    const plan = alertPlan(topic(), { now: NOW });
    const elsewhere = {
      id: "a3",
      name: "Topic · Refund status · satisfied share drops 5 points",
      topic_id: TOPIC_ID,
      lens: "want",
      kind: "measure_drop_points",
      measure: "satisfied_share",
    };
    expect(sameTopicAlert(plan, [elsewhere])).toBeNull();
  });

  // The backend's save_alert test reads the same cases.
  it.each(sameCondition.cases.map((c) => [c.name, c]))(
    "updates the saved alert as the backend does: %s",
    (_name, { saved, save, updates }) => {
      const alert = {
        id: "saved",
        topic_id: saved.topic ? TOPIC_ID : null,
        lens: saved.lens,
        kind: saved.kind,
        measure: saved.measure,
      };
      const plan = {
        monitor: {
          type: MONITOR_TYPE.TOPIC,
          topicId: TOPIC_ID,
          lens: save.lens,
          measure: save.measure,
        },
        condition: save.kind,
      };
      expect(sameTopicAlert(plan, [alert])).toBe(updates ? alert : null);
    },
  );
});
