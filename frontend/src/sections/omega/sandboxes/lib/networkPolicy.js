/**
 * What a sandbox with the network on may reach: every public address, or only
 * the IPv4 addresses a person lists. The server keeps that as the sandbox's
 * network policy (`networkPolicy` of a create or a restore, and
 * GET /workspace/sandboxes/{id}/network-policy).
 */

export const ALL_PUBLIC = "full";
export const ONLY_LISTED = "allowlist";

const MODE_ON_SERVER = {
  [ALL_PUBLIC]: "allow-all-public",
  [ONLY_LISTED]: "allow-list",
};

/** The server takes at most this many ranges for one sandbox. */
const MOST_RANGES = 64;

const OCTET = "(?:25[0-5]|2[0-4]\\d|1\\d{2}|[1-9]?\\d)";
const IPV4 = new RegExp(`^(?:${OCTET}\\.){3}${OCTET}$`);
const PREFIX = /^(?:\d|[12]\d|3[0-2])$/;

const EXAMPLE = "Write it like 1.1.1.1 or 203.0.113.0/24.";

/**
 * The modes the server names in its limits ("This deployment admits these
 * network policy modes: off, allow-list."). Null when it names none: then it
 * keeps no policy for a sandbox, or it does not say.
 */
function namedModes(caps) {
  const reason = caps?.egressAllowList?.reason;
  if (typeof reason !== "string") return null;
  const named = /network policy modes: ([a-z, -]+)\./.exec(reason);
  return named ? named[1].split(",").map((mode) => mode.trim()) : null;
}

/**
 * -> [{ mode, offered, reason, explicit }] for the two choices. `explicit`:
 * the server is known to keep policies, so the choice is sent word for word.
 * Otherwise "every public address" is what it does without one.
 */
export function networkChoices(caps) {
  const named = namedModes(caps);
  if (named !== null) {
    return [ONLY_LISTED, ALL_PUBLIC].map((mode) => {
      const offered = named.includes(MODE_ON_SERVER[mode]);
      return {
        mode,
        offered,
        explicit: true,
        reason: offered
          ? null
          : mode === ALL_PUBLIC
            ? "This deployment doesn't let a sandbox reach every public address. List the ones it needs."
            : "This deployment doesn't let a sandbox reach listed addresses.",
      };
    });
  }
  const none =
    caps?.egressAllowList?.supported === false &&
    typeof caps.egressAllowList.reason === "string";
  return [
    {
      mode: ONLY_LISTED,
      offered: !none,
      explicit: true,
      reason: none
        ? "This deployment can't limit a sandbox to listed addresses."
        : null,
    },
    { mode: ALL_PUBLIC, offered: true, explicit: false, reason: null },
  ];
}

const choiceOf = (caps, mode) =>
  networkChoices(caps).find((choice) => choice.mode === mode);

/** False when the server lets nothing out of any sandbox, whatever is chosen. */
export function reachesAnything(caps) {
  return networkChoices(caps).some((choice) => choice.offered);
}

/** The choice a new form starts with: every public address where that is offered. */
export function firstNetworkMode(caps) {
  return choiceOf(caps, ALL_PUBLIC).offered ? ALL_PUBLIC : ONLY_LISTED;
}

/**
 * The typed list -> { ranges: ["1.1.1.1/32"], error: null }, or an error that
 * names the first part that is not an IPv4 address or range.
 */
export function parseRanges(raw) {
  const parts = (typeof raw === "string" ? raw : "")
    .split(/[\s,;]+/)
    .filter(Boolean);
  if (parts.length === 0) {
    return { ranges: [], error: `List at least one address. ${EXAMPLE}` };
  }
  const ranges = new Set();
  for (const part of parts) {
    const [address, prefix = "32", ...more] = part.split("/");
    if (!IPV4.test(address) || !PREFIX.test(prefix) || more.length > 0) {
      const shown = part.length > 60 ? `${part.slice(0, 60)}…` : part;
      return {
        ranges: [],
        error: `"${shown}" is not an IPv4 address or range. ${EXAMPLE} Names and IPv6 addresses can't be listed.`,
      };
    }
    ranges.add(`${address}/${prefix}`);
  }
  if (ranges.size > MOST_RANGES) {
    return {
      ranges: [],
      error: `At most ${MOST_RANGES} addresses or ranges; this is ${ranges.size}.`,
    };
  }
  return { ranges: [...ranges], error: null };
}

/** -> { fieldName: message } for the network part of the create form. */
export function networkErrors(form, caps) {
  if (form.network !== "full") return {};
  const choice = choiceOf(caps, form.networkPolicyMode);
  if (!choice?.offered) {
    return {
      networkPolicyMode: choice?.reason || "Choose what the sandbox may reach.",
    };
  }
  if (form.networkPolicyMode !== ONLY_LISTED) return {};
  const { error } = parseRanges(form.networkAllowlistCidrs);
  return error ? { networkAllowlistCidrs: error } : {};
}

/** The part of the create body that says what the sandbox may reach. */
export function networkPolicyBody(form, caps) {
  if (form.network !== "full") return {};
  if (form.networkPolicyMode === ONLY_LISTED) {
    const { ranges } = parseRanges(form.networkAllowlistCidrs);
    return {
      networkPolicy: {
        mode: MODE_ON_SERVER[ONLY_LISTED],
        allow: ranges.map((cidr) => ({ cidr })),
      },
    };
  }
  return choiceOf(caps, ALL_PUBLIC).explicit
    ? { networkPolicy: { mode: MODE_ON_SERVER[ALL_PUBLIC] } }
    : {};
}

/** The same choice in the line above the button. */
export function networkSummary(form) {
  if (form.network !== "full") return "network off";
  if (form.networkPolicyMode !== ONLY_LISTED) return "all public addresses";
  const count = parseRanges(form.networkAllowlistCidrs).ranges.length;
  if (count === 0) return "only listed addresses";
  return `only ${count} listed ${count === 1 ? "address" : "addresses"}`;
}

function ruleText({ cidr, protocol, ports }) {
  const address = cidr.replace(/\/32$/, "");
  if (!protocol || protocol === "all") return address;
  const where = ports?.length > 0 ? ` ${ports.join(", ")}` : "";
  return `${address} (${protocol.toUpperCase()}${where})`;
}

const rulesText = (rules) => rules.map(ruleText).join(", ");

/** What the policy the server keeps for a sandbox lets out, in one line. */
export function policyText(policy) {
  const { mode, allow = [], deny = [] } = policy?.desired ?? {};
  const except = deny.length > 0 ? `, except ${rulesText(deny)}` : "";
  if (mode === MODE_ON_SERVER[ALL_PUBLIC]) {
    return `All public addresses${except}`;
  }
  if (mode === MODE_ON_SERVER[ONLY_LISTED] && allow.length > 0) {
    return `Only ${rulesText(allow)}${except}`;
  }
  if (mode === MODE_ON_SERVER[ONLY_LISTED] || mode === "off") {
    return "On, but no address is allowed";
  }
  return null;
}

/** The same policy, for a new sandbox made from this one: it begins at revision zero. */
export function carriedPolicy(policy) {
  const { mode, allow, deny } = policy?.desired ?? {};
  if (!mode) return {};
  return {
    networkPolicy: {
      mode,
      ...(allow?.length > 0 ? { allow } : {}),
      ...(deny?.length > 0 ? { deny } : {}),
    },
  };
}

/** Why the server did not take the choice, in words of the form; null when the refusal is about something else. */
export function networkRefusalText(error) {
  const detail = error?.detail ?? {};
  switch (error?.reason ?? detail.reason) {
    case "network_policy_exceeds_ceiling":
      return detail.mode === MODE_ON_SERVER[ALL_PUBLIC]
        ? "This deployment doesn't let a sandbox reach every public address, so nothing was made. List the addresses it needs."
        : "This deployment doesn't let a sandbox reach these addresses, so nothing was made.";
    case "network_policy_unenforceable":
      return "This deployment can't limit a sandbox to listed addresses, so nothing was made.";
    default:
      return null;
  }
}
