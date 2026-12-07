import { describe, expect, it, vi } from "vitest";
import { isReplayHeldUrl } from "../replay-route-guard";
import { needsReplayBlock } from "../replay-block";
import {
  reduceTelemetryUrl,
  scrubSamlSpan,
  setTelemetryOwnOrigins,
} from "../saml-telemetry-urls";

vi.mock("@sentry/react", () => ({ getClient: vi.fn() }));

setTelemetryOwnOrigins({
  api: "https://api.owned.invalid",
  pages: ["https://app.owned.invalid"],
});

// Synthetic values only. The guards read the URL as written (the block
// decision reads the resolved href, the hold decision the path, query and
// fragment) and compare it with reduceTelemetryUrl of the same text, so the
// decisions are pinned per entry: each row is the decision made before the
// query value rule changed, and the table must keep giving it.
const token = "c8x-5f2a1b3c";
const signInToken = "sgn-7d41c0e9b2";
const signedFile = encodeURIComponent(
  "https://files.example.test/report.pdf?sv=1&sig=s1g4c9",
);
const ownOrigin = () => window.location.origin;

// [url, Replay held, link blocked]
const DECISIONS = [
  ["/dashboard/develop", false, false],
  ["/auth/jwt/login", false, false],
  ["/dashboard?tab=2", false, false],
  ["/dashboard/search", false, false],
  ["/dashboard/skills", false, false],
  ["/dashboard/skills?tag=search", false, false],
  ["/auth/jwt/login?next=%2Fdashboard", false, false],
  ["/dashboard?file=report%20q3.pdf", false, false],
  [
    `/dashboard?next=${encodeURIComponent(`${window.location.origin}/dashboard/develop`)}`,
    false,
    false,
  ],
  ["/dashboard/skills?search=quarterly%20report", true, true],
  [
    "/dashboard/skills?tag=x&search=https%3A%2F%2Ffiles.example.test%2Fp%3Fsig%3Ds",
    true,
    true,
  ],
  ["/dashboard/skills#section?search=quarterly", true, true],
  [`/dashboard?file=${signedFile}`, true, true],
  [`/dashboard?tab=2&${signedFile}`, true, true],
  [`/dashboard#/viewer/${signedFile}?x=1`, true, true],
  [
    `/dashboard?traceFilter=${encodeURIComponent(JSON.stringify({ u: "https://files.example.test/p?sig=s1g4c9" }))}`,
    true,
    true,
  ],
  [`/shared/${token}`, true, true],
  [`/auth/jwt/login?returnTo=%2Fshared%2F${token}`, true, true],
  [`/dashboard/develop?sso_token=${signInToken}&is_new_user=false`, true, true],
  [`/auth/jwt/login#access_token=${signInToken}&token_type=bearer`, true, true],
];

describe("Replay decisions on the existing URL corpus", () => {
  it.each(DECISIONS)("%s: held %s, blocked %s", (url, held, blocked) => {
    expect(isReplayHeldUrl(url)).toBe(held);
    expect(needsReplayBlock(url)).toBe(blocked);
  });

  it("gives the same block decision for the page origin written out", () => {
    for (const [url, , blocked] of DECISIONS) {
      if (!url.startsWith("/")) continue;
      expect(needsReplayBlock(`${ownOrigin()}${url}`), url).toBe(blocked);
    }
  });

  // The `?file=${signedFile}` row as a request: the URL field is reduced, and
  // the query attribute is replaced as a whole (its two reductions differ).
  it("replaces the query attribute of an encoded URL row as a whole", () => {
    const url = `${ownOrigin()}/dashboard?file=${signedFile}`;
    const { data } = scrubSamlSpan({
      op: "http.client",
      data: { "http.url": url, "http.query": new URL(url).search },
    });
    expect(data["http.url"]).not.toBe(url);
    expect(data["http.url"]).not.toBe("[Filtered protocol URL]");
    expect(data["http.query"]).toBe("[Filtered protocol URL]");
  });
});

// A URL written into a value in each form the rule reads: as it is, without a
// scheme, JSON-escaped, with HTML character references, and percent-encoded.
const NESTED_VALUES = [
  "https://files.example.test/p?token=t1&sig=s1",
  "//files.example.test/p?token=t1&sig=s1",
  "https:\\/\\/files.example.test\\/p?token=t1&sig=s1",
  "https:&#x2F;&#x2F;user:pass@files.example.test&#x2F;p?token=t1&amp;sig=s1",
  encodeURIComponent("https://files.example.test/p?token=t1&sig=s1"),
];

const HELD_URLS = [
  ...NESTED_VALUES.flatMap((value) => [
    `/dashboard?next=${value}`,
    `/dashboard?tab=2&x=${value}`,
    `/dashboard?${value}`,
    `/dashboard#x=${value}`,
  ]),
  `/dashboard?file=${signedFile}`,
  `/dashboard?tab=2&${signedFile}`,
  `/dashboard#/viewer/${signedFile}?x=1`,
];

describe("a held or blocked URL stays held and blocked", () => {
  it.each(HELD_URLS)("%s", (url) => {
    expect(reduceTelemetryUrl(url)).not.toBe(url);
    expect(isReplayHeldUrl(url)).toBe(true);
    expect(needsReplayBlock(url)).toBe(true);
    const absolute = `${ownOrigin()}${url}`;
    expect(reduceTelemetryUrl(absolute)).not.toBe(absolute);
    expect(isReplayHeldUrl(absolute)).toBe(true);
    expect(needsReplayBlock(absolute)).toBe(true);
  });
});

// Ordinary URLs: no sign-in value, no nested URL, no free text name.
const ORDINARY_URLS = [
  "/",
  "/dashboard",
  "/dashboard/develop?tab=2",
  "/dashboard/develop?tab=2#top",
  "/dashboard?a=1&b=2&a=3",
  "/dashboard?q=a+b&r=c%20d",
  "/dashboard?q=a%26b%3Dc",
  "/dashboard?path=%2Fdashboard%2Fdevelop",
  "/dashboard?redirect=%2Fdashboard%3Ftab%3D2",
  "/dashboard?empty=&flag&=value",
  "/dashboard?q=%E2%9C%93&r=%C3%A9",
  "/dashboard/café?q=naïve",
  "/dashboard/%E6%97%A5%E6%9C%AC",
  "/files/a%2Fb/view",
  "/dashboard#section",
  "/dashboard#tab=2&view=list",
  "/dashboard#section?tab=2",
  "/dashboard#/viewer/report%20q3?x=1",
  "/#/dashboard/develop?tab=2",
  "/dashboard?tab=2&raw",
  "#intro",
  "https://app.owned.invalid/dashboard?tab=2#top",
  "https://app.owned.invalid/dashboard/develop",
  `${window.location.origin}/dashboard/develop?tab=2#top`,
];

describe("an ordinary URL is returned as written", () => {
  it.each(ORDINARY_URLS)("%s", (url) => {
    expect(reduceTelemetryUrl(url)).toBe(url);
  });
});
