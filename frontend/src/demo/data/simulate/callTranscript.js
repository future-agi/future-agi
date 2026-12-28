/* What was said on one call, written from its scenario and result. */
import { chance, uid } from "../../ids";

const RESULT = {
  find_order: { status: "delivered", items: 2 },
  check_refund_policy: { allowed: false, rule: "30 days from delivery" },
  start_refund: { state: "started", days: "5 to 10" },
  track_parcel: { last_scan: "Local depot", due: "Tomorrow" },
  cancel_order: { state: "cancelled" },
  update_address: { saved: true },
  get_customer: { found: true },
  apply_credit: { added: true },
  escalate_to_person: { queue: "Support", wait_minutes: 4 },
  find_patient: { found: true },
  find_slots: { open: ["Tue 17:20", "Thu 09:40"] },
  book_visit: { booked: true },
  move_visit: { moved: true },
  cancel_visit: { cancelled: true },
  transfer_call: { connected: true },
  find_item: { bays: ["4"] },
  reserve_item: { reserved: 1 },
  report_short: { logged: true },
};

const words = (tool) => tool.replace(/_/g, " ");

export const conversationOf = (env, call) => {
  const scenario = env.scenarios.find(
    (one) => one.key === call.source_scenario_key,
  );
  if (!scenario || call.duration_seconds == null)
    return { transcript: [], functionCalls: [] };
  const failed = call.outcome === "failed";
  const step = call.duration_seconds / (scenario.tools.length * 2 + 4);
  const rows = [];
  const functionCalls = [];
  let place = 0;
  const say = (role, content) => {
    rows.push({
      id: uid(`${call.id}:turn:${place}`),
      speaker_role: role,
      content,
      start_time_seconds: Math.round(place * step * 10) / 10,
      end_time_seconds: Math.round((place * step + step * 0.8) * 10) / 10,
    });
    place += 1;
  };
  say("user", scenario.opening);
  say(
    "assistant",
    "Thanks for getting in touch. Let me look into that for you.",
  );
  scenario.tools.forEach((tool, i) => {
    const args = Object.fromEntries(
      Object.keys(env.tools.find((one) => one.name === tool)?.args ?? {})
        .slice(0, 1)
        .map((key) => [
          key,
          key.includes("order")
            ? scenario.opening.match(/\d{5}/)?.[0] ??
              `48${100 + Math.floor(chance(scenario.key) * 899)}`
            : "on file",
        ]),
    );
    functionCalls.push({
      id: uid(`${call.id}:tool:${i}`),
      name: tool,
      arguments: args,
      result: RESULT[tool] ?? {},
      output: RESULT[tool] ?? {},
      duration_ms: 120 + Math.round(chance(`${call.id}:${tool}`) * 500),
      start_time_ms: Math.round(place * step * 1000),
      ok: true,
      kind: "agent_call",
      tool_label: words(tool),
    });
    if (i < scenario.tools.length - 1) {
      say("assistant", `One moment, I'm checking (${words(tool)}).`);
      say("user", ["Okay, thanks.", "Sure.", "Please be quick."][i % 3]);
    }
  });
  say(
    "assistant",
    failed
      ? scenario.failure
          .replace(/^The agent/, "I've gone ahead:")
          .replace(/\.$/, "") + "."
      : `Here's what happens next. ${scenario.outcome}`,
  );
  say(
    "user",
    failed ? "Hm, that's not what I asked for." : "Great, thank you.",
  );
  return { transcript: rows, functionCalls };
};
