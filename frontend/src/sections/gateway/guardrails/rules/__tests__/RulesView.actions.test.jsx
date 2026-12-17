import React, { forwardRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import {
  DEMO_FEEDBACK_SUMMARY,
  DEMO_GUARDRAILS,
  DEMO_OVERVIEW,
  DEMO_RULE_STATS,
  MockAgGrid,
  renderPage,
} from "../../__tests__/helpers";
import RulesView from "../RulesView";

const { get, post, snack } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: snack }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));

let guardrails;

function answer(url) {
  if (url.endsWith("/gateways/gw-1/config/")) {
    return Promise.resolve({
      data: {
        result: {
          guardrail_pipeline: {
            enabled: true,
            fail_open: false,
            mode: "sequential",
          },
        },
      },
    });
  }
  if (url.includes("org-configs/active")) {
    return Promise.resolve({ data: { result: { guardrails } } });
  }
  if (url.includes("guardrail-rules")) {
    return Promise.resolve({ data: { result: DEMO_RULE_STATS } });
  }
  if (url.includes("guardrail-overview")) {
    return Promise.resolve({ data: { result: DEMO_OVERVIEW } });
  }
  if (url.includes("guardrail-feedback/summary")) {
    return Promise.resolve({ data: { result: DEMO_FEEDBACK_SUMMARY } });
  }
  return Promise.reject(new Error(`unexpected GET ${url}`));
}

const renderRules = () => renderPage(<RulesView gatewayId="gw-1" />);
const row = (id) => screen.findByTestId(`row-${id}`);

const customCheck = (name, threshold) => ({
  mode: "sync",
  name,
  stage: "pre",
  action: "block",
  config: {},
  enabled: true,
  threshold,
});

describe("Guardrails rules: words, names and thresholds", () => {
  beforeEach(() => {
    guardrails = structuredClone(DEMO_GUARDRAILS);
    get.mockReset();
    post.mockReset();
    snack.mockReset();
    get.mockImplementation(answer);
  });

  it("labels the pipeline setting in sentence case", async () => {
    renderRules();
    const mode = await screen.findByRole("group", {
      name: "Fail-open and run mode",
    });
    expect(within(mode).getByText("Mode and fail open")).toBeInTheDocument();
    expect(within(mode).queryByText(/Fail Open/)).toBeNull();
    // The gateway's own default is detail: it is in the ⓘ's tooltip.
    await userEvent.hover(
      within(mode).getByRole("button", {
        name: "How this gateway runs its own checks",
      }),
    );
    expect(
      await screen.findByText(/Your organization's mode and fail open/),
    ).toBeInTheDocument();
  });

  it("names a custom check in words, not by its id", async () => {
    guardrails.rules.push(customCheck("secrets-detection", 0.5));
    renderRules();
    const custom = await row("secrets-detection");
    expect(within(custom).getByText("Secrets detection")).toBeInTheDocument();
    expect(within(custom).queryByText("secrets-detection")).toBeNull();
  });

  it.each([
    ["My_Check", "My check"],
    ["PII-v2", "PII v2"],
    ["customPII_scan", "Custom PII scan"],
  ])(
    "names a custom check stored as %s in words (%s), keeping acronyms",
    async (id, words) => {
      guardrails.rules.push(customCheck(id, 0.5));
      renderRules();
      const custom = await row(id);
      expect(within(custom).getByText(words)).toBeInTheDocument();
      expect(within(custom).queryByText(id)).toBeNull();
    },
  );

  it("keeps the rule list free of per-row Copy reference buttons", async () => {
    renderRules();
    await row("pii-detection");
    expect(screen.queryAllByRole("button", { name: "Copy reference" })).toEqual(
      [],
    );
  });

  it("offers the rule's reference once, in its drawer", async () => {
    const user = userEvent.setup();
    // After setup, which installs its own clipboard.
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    renderRules();
    await user.click(await row("pii-detection"));
    const drawer = await screen.findByRole("dialog", { name: "PII detection" });
    const copy = within(drawer).getAllByRole("button", {
      name: "Copy reference",
    });
    expect(copy).toHaveLength(1);
    await user.click(copy[0]);
    expect(writeText).toHaveBeenCalledWith("pii-detection");
  });

  it("reads a zero threshold as any score instead of 0.00", async () => {
    guardrails.rules.push(customCheck("toxicity", 0));
    renderRules();
    const custom = await row("toxicity");
    expect(within(custom).queryByText("0.00")).toBeNull();
    expect(within(custom).getByText("Any score")).toBeInTheDocument();
  });
});
