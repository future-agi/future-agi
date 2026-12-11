import React from "react";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const licence = vi.hoisted(() => ({ insights: true }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: licence.insights,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

// The real link, so the timeline is tied to the explainer's flag and the
// Insights licence.
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setWhyExplainerOverride } from "src/sections/insights-hub/why/whyExplainerFlag";
import { AskTimeline } from "../index";

const CFG = "cfg-refund";
const QUESTION = {
  configId: CFG,
  question: "Was the refund done?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};

// The timeline's charts stop a window at "now"; pin it after the run.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 15, 18, 30));
});
afterAll(() => vi.useRealTimers());

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  licence.insights = true;
});
afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

const theme = createTheme({ palette: palette("light"), typography });

// 20 sessions a day for a week: 2 say "No" for four days, then 12.
function records() {
  const out = [];
  for (let day = 0; day < 7; day += 1) {
    for (let i = 0; i < 20; i += 1) {
      out.push({
        id: `s-${day}-${i}`,
        unit: "sessions",
        time: new Date(2026, 9, 8 + day, 12, i).toISOString(),
        user_id: `u${i}`,
        end_user_id: `u${i}`,
        facets: { model: "gpt-4o-mini", turns: 1, duration_ms: 1000 },
        answers: {
          [CFG]: {
            answer: i < (day < 4 ? 2 : 12) ? "No" : "Yes",
            confidence: 0.9,
          },
        },
      });
    }
  }
  return out;
}

function renderTimeline() {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <AskTimeline
          records={records()}
          questions={[QUESTION]}
          focus={{ configId: CFG, answer: null }}
          window={[
            new Date(2026, 9, 8).toISOString(),
            new Date(2026, 9, 15).toISOString(),
          ]}
          running={false}
          onFocus={vi.fn()}
          onSelect={vi.fn()}
          onOpen={vi.fn()}
          projectId="p1"
          taskId="t1"
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const why = () => screen.queryByRole("button", { name: "Why did “No” rise?" });

describe("AskTimeline's Why link and the explainer flag", () => {
  it("shows with the explainer on", () => {
    renderTimeline();
    expect(why()).toBeInTheDocument();
  });

  it("is hidden with the explainer off", () => {
    setWhyExplainerOverride(false);
    renderTimeline();
    expect(why()).toBeNull();
  });

  it("is hidden without the Insights licence", () => {
    licence.insights = false;
    renderTimeline();
    expect(why()).toBeNull();
  });
});
