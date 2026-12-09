import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";

const state = vi.hoisted(() => ({ project: null }));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: state.project }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    project: { updateProject: "/tracer/project/update_project_name/" },
  },
}));
vi.mock("react-router", () => ({ useNavigate: () => vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/hook-form", () => ({ RHFSlider: () => null }));
vi.mock("./DeleteProject", () => ({ default: () => null }));

import ConfigureProject from "./ConfigureProject";
import { previewCustomPiiRules } from "./customPiiRules";

const theme = createTheme({ palette: palette("light") });
const EMPLOYEE_RULE = {
  name: "employee_id",
  regex: "\\bEMP-[0-9]{6}\\b",
  replacement: "<EMPLOYEE_ID>",
};

function renderSettings(module = "observe") {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <ConfigureProject
          open
          id="test-project"
          module={module}
          onClose={vi.fn()}
          refreshGrid={vi.fn()}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  axios.post.mockResolvedValue({ data: { status: true } });
  state.project = {
    id: "test-project",
    name: "Test project",
    sampling_rate: 0,
    pii_redaction_enabled: true,
    pii_redaction_mode: "mask_pii",
    pii_custom_rules: [EMPLOYEE_RULE],
  };
});

describe("previewCustomPiiRules", () => {
  it("applies rules in order with literal replacements and Go anchors", () => {
    const rules = [
      EMPLOYEE_RULE,
      {
        name: "ticket",
        regex: "(?i)ticket#\\d{4,8}\\b",
        replacement: "[T:$1]",
      },
      { name: "code", regex: "code=[A-Z]{3}\\z", replacement: "code=<CODE>" },
    ];
    expect(
      previewCustomPiiRules("EMP-123456 Ticket#98765 code=ABC", rules),
    ).toEqual({
      text: "<EMPLOYEE_ID> [T:$1] code=<CODE>",
      invalid: [],
    });
  });

  it("reports rules the preview cannot evaluate instead of throwing", () => {
    const rules = [
      EMPLOYEE_RULE,
      { name: "broken", regex: "(", replacement: "<X>" },
    ];
    expect(previewCustomPiiRules("EMP-123456", rules)).toEqual({
      text: "<EMPLOYEE_ID>",
      invalid: ["broken"],
    });
  });
});

describe("ConfigureProject custom PII rules", () => {
  it("renders saved rules and a live preview on sample text", async () => {
    renderSettings();
    const section = await screen.findByRole("group", {
      name: "Custom masking rules",
    });
    expect(
      within(section).getByRole("textbox", { name: "Rule 1 name" }),
    ).toHaveValue("employee_id");
    expect(
      within(section).getByRole("textbox", { name: "Rule 1 pattern" }),
    ).toHaveValue("\\bEMP-[0-9]{6}\\b");
    expect(
      within(section).getByRole("textbox", { name: "Rule 1 replacement" }),
    ).toHaveValue("<EMPLOYEE_ID>");
    fireEvent.change(
      within(section).getByRole("textbox", { name: "Sample text" }),
      {
        target: { value: "ticket for EMP-123456" },
      },
    );
    // The preview is debounced while typing.
    await waitFor(() =>
      expect(
        within(section).getByTestId("custom-pii-preview"),
      ).toHaveTextContent("ticket for <EMPLOYEE_ID>"),
    );
  });

  it("adds a rule, sends all rules with the privacy update, and caps the list at 20", async () => {
    renderSettings();
    const section = await screen.findByRole("group", {
      name: "Custom masking rules",
    });
    fireEvent.click(within(section).getByRole("button", { name: "Add rule" }));
    fireEvent.change(
      within(section).getByRole("textbox", { name: "Rule 2 name" }),
      { target: { value: "ticket" } },
    );
    fireEvent.change(
      within(section).getByRole("textbox", { name: "Rule 2 pattern" }),
      {
        target: { value: "TICKET-[0-9]+" },
      },
    );
    fireEvent.change(
      within(section).getByRole("textbox", { name: "Rule 2 replacement" }),
      {
        target: { value: "<TICKET>" },
      },
    );
    const update = screen.getByRole("button", { name: "update-project" });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        endpoints.project.updateProject,
        expect.objectContaining({
          pii_custom_rules: [
            EMPLOYEE_RULE,
            { name: "ticket", regex: "TICKET-[0-9]+", replacement: "<TICKET>" },
          ],
        }),
      ),
    );
  });

  it("disables adding rules at the 20-rule limit", async () => {
    state.project.pii_custom_rules = Array.from({ length: 20 }, (_, i) => ({
      name: `rule ${i}`,
      regex: `x${i}`,
      replacement: "<X>",
    }));
    renderSettings();
    const section = await screen.findByRole("group", {
      name: "Custom masking rules",
    });
    expect(
      within(section).getByRole("button", { name: "Add rule" }),
    ).toBeDisabled();
  });

  it("removes a rule and sends the empty list so the server clears it", async () => {
    renderSettings();
    const section = await screen.findByRole("group", {
      name: "Custom masking rules",
    });
    fireEvent.click(
      within(section).getByRole("button", { name: "Remove rule 1" }),
    );
    const update = screen.getByRole("button", { name: "update-project" });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        endpoints.project.updateProject,
        expect.objectContaining({ pii_custom_rules: [] }),
      ),
    );
  });

  it("blocks saving a rule with an empty pattern", async () => {
    renderSettings();
    const section = await screen.findByRole("group", {
      name: "Custom masking rules",
    });
    fireEvent.change(
      within(section).getByRole("textbox", { name: "Rule 1 pattern" }),
      { target: { value: "" } },
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "update-project" }),
      ).toBeDisabled(),
    );
  });

  it("hides custom rules when inputs and outputs are hidden entirely", async () => {
    state.project.pii_redaction_mode = "hide_io";
    renderSettings();
    await screen.findByRole("checkbox", { name: "Redact PII in new traces" });
    expect(
      screen.queryByRole("group", { name: "Custom masking rules" }),
    ).not.toBeInTheDocument();
  });
});
