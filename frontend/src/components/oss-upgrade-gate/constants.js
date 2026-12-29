// What a gated feature is, and what it needs on this deployment.
//
// The card states facts only: what the feature does and what this deployment
// is missing for it, with no roadmap promise and no setup steps for parts that
// are not here. Behind the card, the five features that have one show the
// team's blurred preview, as the team's wall does.

import errorFeedPreview from "src/assets/oss-gate/error_feed_light.png";
import errorFeedPreviewDark from "src/assets/oss-gate/error_feed_dark.png";
import optimizationPreview from "src/assets/oss-gate/optimization_light.png";
import optimizationPreviewDark from "src/assets/oss-gate/optimization_dark.png";
import falconAIPreview from "src/assets/oss-gate/falcon_ai_light.svg";
import falconAIPreviewDark from "src/assets/oss-gate/falcon_ai_dark.svg";
import instantEvalPreview from "src/assets/oss-gate/instant_eval_light.png";
import instantEvalPreviewDark from "src/assets/oss-gate/instant_eval_dark.png";
import insightsPreview from "src/assets/oss-gate/insights_light.png";
import insightsPreviewDark from "src/assets/oss-gate/insights_dark.png";
import topicsPreview from "src/assets/oss-gate/topics_light.svg";
import topicsPreviewDark from "src/assets/oss-gate/topics_dark.svg";

export const CONTACT_URL = "https://futureagi.com/talk-to-human";
export const DOCS_URL = "https://docs.futureagi.com";

export const LICENSE_CTA = "Manage license";
export const CONTACT_CTA = "Talk to us";
export const UPGRADE_CTA = "Upgrade to EE license key";
export const DOCS_CTA = "Read docs";

export const DEFAULT_EYEBROW = "Enterprise Edition";

export const FEATURES = {
  errorFeed: {
    name: "Error Feed",
    description:
      "Error Feed groups the errors in your traces into issues you can triage, assign and resolve.",
    image: errorFeedPreview,
    imageDark: errorFeedPreviewDark,
  },
  knowledgeBase: {
    name: "Knowledge Base",
    description:
      "Knowledge Base stores your documents so agents can retrieve grounded answers from them.",
  },
  optimization: {
    name: "Optimization",
    description:
      "Optimization runs your prompts against your evals and keeps the best-scoring variant.",
    image: optimizationPreview,
    imageDark: optimizationPreviewDark,
  },
  falconAI: {
    name: "Chat",
    description:
      "Chat is an assistant that answers questions about your evals, datasets and traces in plain language.",
    image: falconAIPreview,
    imageDark: falconAIPreviewDark,
  },
  instantEval: {
    name: "Instant eval",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Instant eval",
    description:
      "Ask AI a question in plain English and get an answer for a sample or every trace, session or user in view; the first answers come in seconds.",
    steps: [
      "Talk to us about an Enterprise license that includes Instant eval.",
      "Pick a view in Observe and ask AI a yes/no or category question.",
      "Answers land on a timeline as they come in, with what stands out.",
    ],
    kept: "Your past runs are kept and open again with a valid license.",
    footnote:
      "AI evaluators come with every edition, open source included: add one from Evals with your own TypeSafe key.",
    docsUrl: "https://docs.futureagi.com/docs/observe/features/instant-eval",
    image: instantEvalPreview,
    imageDark: instantEvalPreviewDark,
    // The preview is an example run, not this workspace's data: it is blurred
    // as a whole element.
    blurFrom: 0,
    blur: 16,
    // Shown as an Observe tab (/observe/:id/ask), whose body has no side
    // padding: the gate keeps the toolbar's 16 px gutters itself.
    observeTab: true,
  },
  insights: {
    name: "Insights",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Insights",
    description:
      "Reports that sort your traces, sessions or users into categories, with the numbers behind each and what sets them apart.",
    steps: [
      "Talk to us about an Enterprise license that includes Insights.",
      "Choose what to learn (usage, failures, experience) and which data to read.",
      "Get categories, findings and examples, and run the report again as your traffic changes.",
    ],
    kept: "Your past reports are kept and open again with a valid license.",
    docsUrl: "https://docs.futureagi.com/docs/observe/features/insights",
    image: insightsPreview,
    imageDark: insightsPreviewDark,
    blurFrom: 0,
    blur: 16,
    // Shown as an Observe tab (/observe/:id/insights), as Instant eval.
    observeTab: true,
  },
  topics: {
    name: "Topics",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Topics",
    description:
      "Topics reads every session by itself and groups them: what users want, where your AI falls short, and how each one ends.",
    steps: [
      "Talk to us about an Enterprise license that includes Topics.",
      "Turn Topics on for a project after a preview on a sample of its sessions.",
      "Watch what users want and where your AI falls short as new sessions arrive.",
    ],
    kept: "Your topics and edits are kept and open again with a valid license.",
    docsUrl: "https://docs.futureagi.com",
    image: topicsPreview,
    imageDark: topicsPreviewDark,
    blurFrom: 0,
    blur: 16,
  },
  usageSummary: {
    name: "Usage summary",
    description: "Usage summary shows your usage, spend and credits.",
  },
  pricing: {
    name: "Plans & pricing",
    description: "Plans & pricing lists the plans you can move to.",
  },
  billing: {
    name: "Billing",
    description: "Billing holds your payment methods and invoices.",
  },
  fixMyAgent: {
    name: "Epoch",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Epoch",
    description:
      "Automated recursive agent self-improvement: turn failing runs and Error Feed issues into verified candidate fixes and pull requests.",
    image: optimizationPreview,
    imageDark: optimizationPreviewDark,
    steps: [
      "Talk to us about an Enterprise license that includes Epoch.",
      "Pick a simulation environment or Error Feed issue and launch an Epoch.",
      "Review verified diffs and ship the winning candidate.",
    ],
    kept: "Your past epochs and candidates are kept and open again with a valid license.",
    docsUrl: "https://docs.futureagi.com",
    blurFrom: 0,
    blur: 16,
  },
  dataMasking: {
    name: "Privacy & Data Masking",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Privacy & Data Masking",
    description:
      "Automatically redact PII and sensitive custom patterns from AI Gateway request and response logs.",
    steps: [
      "Talk to us about an Enterprise license that includes Data Masking.",
      "Choose full PII redaction or define custom regex patterns in Gateway Settings.",
      "Sensitive fields are masked automatically before logs are stored.",
    ],
    kept: "Your saved masking configuration is kept and reactivates with a valid license.",
    docsUrl: "https://docs.futureagi.com",
  },
  protect: {
    name: "Protect Guardrails",
    eyebrow: "Enterprise feature",
    title: "Upgrade to use Protect Guardrails",
    description:
      "Real-time Future AGI Protect models for toxicity, prompt injection, and policy enforcement on every AI Gateway request.",
    steps: [
      "Talk to us about an Enterprise license that includes Protect.",
      "Select Protect templates in Gateway Guardrails and choose block or warn mode.",
      "Unsafe inputs and outputs are intercepted before reaching your users.",
    ],
    kept: "Your Protect guardrail rules are kept and reactivate with a valid license.",
    docsUrl: "https://docs.futureagi.com",
  },
};

// What the feature needs, per denial reason from /api/capabilities/
// (tfc/licensing/types.py DenialReason). `toLicense` sends the primary button
// to Settings > License instead of the contact page.
export const REASONS = {
  EE_CODE_UNAVAILABLE: {
    note: "This deployment is running an image built without the EE package, so a license key alone will not enable this. Contact your administrator.",
    needs:
      "Needs the Enterprise Edition image and a license key. This deployment runs the open-source image, so a license key alone will not enable it. Contact your administrator.",
    label: CONTACT_CTA,
  },
  LICENSE_MISSING: {
    needs:
      "Needs an Enterprise license key. None is installed on this deployment.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  LICENSE_FEATURE_MISSING: {
    note: "Your Enterprise license is active but doesn't include this feature.",
    needs:
      "Needs a license that includes this feature. The installed license does not.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  LICENSE_EXPIRED: {
    note: "Your license has expired — renew it to restore access.",
    needs: "Needs a current license. The installed license has expired.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  LICENSE_TRIAL_EXPIRED: {
    note: "Your trial has ended — add a license key to restore access.",
    needs: "Needs a license key. The trial has ended.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  LICENSE_INVALID: {
    note: "Your license key could not be validated.",
    needs:
      "Needs a valid license key. The installed key could not be validated.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  FEATURE_NOT_IN_GRACE: {
    note: "This feature is not available during your license's grace period.",
    needs:
      "Needs a current license. This feature is not available during the license's grace period.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  LICENSE_VERSION_UNSUPPORTED: {
    note: "Your license does not cover this version.",
    needs:
      "Needs a license that covers this version. The installed license does not.",
    label: LICENSE_CTA,
    toLicense: true,
  },
  PLAN_FEATURE_MISSING: {
    note: "Your plan doesn't include this feature.",
    eyebrow: "Plan",
    needs:
      "Needs a plan that includes this feature. Your current plan does not.",
    label: CONTACT_CTA,
  },
  RESOLVER_UNAVAILABLE: {
    note: "Feature access could not be resolved on this deployment. Contact your administrator.",
    eyebrow: "Access",
    needs:
      "Feature access could not be checked on this deployment. Contact your administrator.",
    label: CONTACT_CTA,
  },
  FEATURE_UNKNOWN: {
    note: "This server does not recognise the feature — it may be running an older version.",
    eyebrow: "Access",
    needs:
      "This server does not recognise the feature. It may be running an older version.",
    label: CONTACT_CTA,
  },
};

const NEW_KEY_STEP =
  "Set the new key as EE_LICENSE_KEY on this deployment and restart it.";

// How a feature that sets `name` is unlocked, by why it is locked: the card's
// title, the steps that come before the feature's own and the button. Someone
// who already holds a license is told how to change it, not to buy one.
export const UNLOCK = {
  LICENSE_FEATURE_MISSING: {
    title: (name) => `Add ${name} to your license`,
    steps: (name) => [
      `Ask us to add ${name} to your Enterprise license.`,
      NEW_KEY_STEP,
    ],
    label: CONTACT_CTA,
  },
  LICENSE_EXPIRED: {
    title: (name) => `Renew your license to use ${name}`,
    steps: () => ["Talk to us to renew your Enterprise license.", NEW_KEY_STEP],
    kept: true,
    label: CONTACT_CTA,
  },
  LICENSE_TRIAL_EXPIRED: {
    title: (name) => `Get a license to keep using ${name}`,
    steps: (name) => [
      `Talk to us about an Enterprise license that includes ${name}.`,
      "Set the key as EE_LICENSE_KEY on this deployment and restart it.",
    ],
    kept: true,
    label: CONTACT_CTA,
  },
  LICENSE_INVALID: {
    title: (name) => `Fix your license to use ${name}`,
    steps: () => [
      "Check that EE_LICENSE_KEY on this deployment holds the whole key, exactly as we sent it, then restart it.",
      "If it still can't be validated, talk to us for a new key.",
    ],
    kept: true,
    label: CONTACT_CTA,
  },
  PLAN_FEATURE_MISSING: {
    // Cloud: no plan is named here, so the card claims no edition.
    eyebrow: null,
    title: (name) => `Upgrade your plan to use ${name}`,
    steps: (name) => [`Talk to us about a plan that includes ${name}.`],
    label: CONTACT_CTA,
  },
};

export const DEFAULT_REASON = {
  needs: "Needs an Enterprise license.",
  label: CONTACT_CTA,
};
