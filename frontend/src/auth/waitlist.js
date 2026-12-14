import { paths } from "src/routes/paths";

const GATED = new Set(["waitlisted", "priority_review"]);
export const BUILD_STEP = 3; // ?step=3. 0 role, 1 goals, 2 team stay as they are.
export const ORG_SETUP_STEP = 2;
// "goals" is reachable: a gated user's role step saves {role} on Continue.
const STEP_FOR = { role: 0, goals: 1, building: BUILD_STEP }; // "done" → waitlist

export const isWaitlistGated = (user) => GATED.has(user?.waitlist_status);
// Server-driven org setup hand-off. Never true while gated.
export const isOrgSetupPending = (user) =>
  user?.org_setup_pending === true && !isWaitlistGated(user);
export const orgSetupPath = () =>
  `${paths.auth.jwt.setup_org}?step=${ORG_SETUP_STEP}`;
// undefined when done or unknown
export const profilingStepIndex = (user) => STEP_FOR[user?.profiling_step];
// paths are read lazily: guard tests mock `paths` with only a few keys.
export const gatedHomePath = (user) => {
  const step = profilingStepIndex(user);
  return step === undefined
    ? paths.auth.jwt.waitlist
    : `${paths.auth.jwt.setup_org}?step=${step}`;
};
export const isGatedAllowedPath = (pathname) =>
  pathname === paths.auth.jwt.setup_org || pathname === paths.auth.jwt.waitlist;
export const isWaitlistedError = (e) =>
  e?.code === "waitlisted" && (e?.statusCode ?? e?.response?.status) === 403;

// Post link: a literal copy of the backend `_POST_RE` + fullmatch; keep in sync.
// Lowercase hosts only, no `i` flag, id 1-20 digits, query string allowed, no fragment.
export const POST_URL_RE =
  /^https:\/\/(x\.com|twitter\.com)\/([A-Za-z0-9_]{1,15})\/status\/([0-9]{1,20})\/?(?:\?[^\s#]*)?$/;
export const parsePostUrl = (raw) => {
  const m = String(raw ?? "")
    .trim()
    .match(POST_URL_RE);
  if (!m || /^0+$/.test(m[3])) return null; // backend rejects id 0 after int()
  return { handle: m[2], id: m[3] };
};
export const buildPostText = (building, launchUrl) =>
  `${String(building ?? "").trim()}\nBuilding it with @FutureAGI_ ${launchUrl}`;
export const xIntentUrl = (text) =>
  `https://x.com/intent/post?text=${encodeURIComponent(text)}`;
