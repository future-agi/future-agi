// Per-org routing strategies, named the way the gateway's org config names
// them (`tenant.RoutingConfig.Strategy`). Every screen that writes
// `routing.strategy` picks its options from here.
export const ROUTING_STRATEGY_OPTIONS = [
  { value: "round_robin", label: "Round robin" },
  { value: "weighted", label: "Weighted" },
  { value: "least_latency", label: "Least latency" },
  { value: "cost_optimized", label: "Cost optimized" },
];

export const DEFAULT_ROUTING_STRATEGY = "round_robin";

// Said under every failover and circuit breaker control: a request that
// sets a provider lock is sent to that provider alone.
export const PROVIDER_LOCK_FAILOVER_NOTE =
  "For your organization's keys, failover and circuit breakers don't apply to a request that sets a provider lock.";

// Said under the switch of `routing.provider_rules_all_endpoints`.
export const PROVIDER_RULES_REACH_NOTE =
  "Off: the lock and the data policy apply to chat completions and Messages only. On: they apply to every call that reaches a provider, evaluations and prompt runs on your own keys included.";
