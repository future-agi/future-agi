import { describe, it, expect, vi } from "vitest";
import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import CodeEnvValues from "../forms/CodeEnvValues";
import { envValuesNote } from "../../panels/preflightCopy";

const mockUploadSecretFile = vi.fn();

vi.mock("src/api/simulate-environments/environments", () => ({
  useUploadSecretFile: () => ({
    mutate: mockUploadSecretFile,
    isPending: false,
    error: null,
  }),
}));

const renderEnv = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <CodeEnvValues
        names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
        requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
        values={{}}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
};

describe("CodeEnvValues", () => {
  it("marks required env values with * instead of a lock icon and sorts required rows first", () => {
    const { container } = renderEnv();

    const rows = screen.getAllByTestId(/^env-row-/);
    expect(rows.map((el) => el.getAttribute("data-testid"))).toEqual([
      "env-row-OPENAI_API_KEY",
      "env-row-ANTHROPIC_API_KEY",
      "env-row-LOG_LEVEL",
    ]);

    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-ANTHROPIC_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-LOG_LEVEL")).queryByTestId(
        "required-mark",
      ),
    ).toBeNull();

    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveAttribute("aria-hidden", "true");
    expect(screen.getByLabelText("OPENAI_API_KEY")).toHaveAttribute(
      "aria-required",
      "true",
    );
    expect(screen.getByLabelText("LOG_LEVEL")).toHaveAttribute(
      "aria-required",
      "false",
    );

    // No lock icon; secret inputs remain password-masked.
    expect(
      container.querySelector('[data-icon*="lock"], [icon*="lock"]'),
    ).toBeNull();
    expect(screen.queryByText(/A secret:/)).toBeNull();
    expect(screen.getByTestId("env-value-OPENAI_API_KEY")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByTestId("env-value-LOG_LEVEL")).toHaveAttribute(
      "type",
      "text",
    );
  });

  it("shows required count when required names are provided and updates as filled", () => {
    const { rerender } = renderEnv({ values: {} });
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "0 of 2 required set",
    );

    rerender(
      <CodeEnvValues
        names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
        requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
        values={{ OPENAI_API_KEY: "sk-1", LOG_LEVEL: "debug" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "1 of 2 required set",
    );
  });

  it("includes required names even when absent from names and allows filling them", () => {
    const onValues = vi.fn();
    renderEnv({
      names: ["LOG_LEVEL"],
      requiredNames: ["OPENAI_API_KEY"],
      onValues,
    });

    const input = screen.getByTestId("env-value-OPENAI_API_KEY");
    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "sk-test" } });
    expect(onValues).toHaveBeenCalledWith({ OPENAI_API_KEY: "sk-test" });
  });

  it("lists missing required keys live and clears the summary once all required keys are set", () => {
    const { rerender } = renderEnv({ values: {} });
    expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
      "Missing required: OPENAI_API_KEY, ANTHROPIC_API_KEY",
    );

    rerender(
      <CodeEnvValues
        names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
        requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
        values={{ OPENAI_API_KEY: "sk-1" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );
    expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
      "Missing required: ANTHROPIC_API_KEY",
    );

    rerender(
      <CodeEnvValues
        names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
        requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
        values={{ OPENAI_API_KEY: "sk-1", ANTHROPIC_API_KEY: "ak-1" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("env-missing-summary")).toBeNull();
  });

  it("shows inline missing and rejected errors on specific rows", () => {
    renderEnv({
      values: { OPENAI_API_KEY: "sk-bad" },
      missingNames: ["ANTHROPIC_API_KEY"],
      rejectedNames: ["OPENAI_API_KEY"],
    });

    expect(screen.getByTestId("env-value-ANTHROPIC_API_KEY")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(screen.getByTestId("env-error-ANTHROPIC_API_KEY")).toHaveTextContent(
      "Missing required value. Add it before continuing.",
    );

    expect(screen.getByTestId("env-value-OPENAI_API_KEY")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(screen.getByTestId("env-error-OPENAI_API_KEY")).toHaveTextContent(
      "The provider rejected this value. Paste a new one.",
    );
  });

  it("accepts .env.dev uploads without restricting file extension and rejects binary files", async () => {
    const onValues = vi.fn();
    const onExtra = vi.fn();
    renderEnv({ onValues, onExtra });

    const input = screen.getByTestId("env-file-input");
    expect(input).not.toHaveAttribute("accept");

    const envDev = new File(
      ["ANTHROPIC_API_KEY=sk-ant-dev\nanthropic_key=sk-lower\n"],
      ".env.dev",
      { type: "" },
    );
    envDev.text = async () =>
      "ANTHROPIC_API_KEY=sk-ant-dev\nanthropic_key=sk-lower\n";
    fireEvent.change(input, { target: { files: [envDev] } });

    expect(await screen.findByText("Filled 2 values.")).toBeInTheDocument();
    expect(onValues).toHaveBeenCalledWith({
      ANTHROPIC_API_KEY: "sk-ant-dev",
      anthropic_key: "sk-lower",
    });
    expect(onExtra).toHaveBeenCalledWith(["anthropic_key"]);

    const binFile = new File(["\u0000binary"], "image.png", {
      type: "image/png",
    });
    binFile.text = async () => "\u0000binary";
    fireEvent.change(input, { target: { files: [binFile] } });

    expect(
      await screen.findByText("Choose a plain text .env file."),
    ).toBeInTheDocument();
  });

  it("renders credential file upload without egress and flags missing credential file until uploaded", () => {
    mockUploadSecretFile.mockReset();
    const onSecretFiles = vi.fn();
    const { rerender } = renderEnv({
      secretFiles: [],
      onSecretFiles,
      credentialFileMissing: true,
    });

    expect(
      screen.getByRole("button", { name: /Upload credential file/ }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/Additional egress domains/)).toBeNull();
    expect(screen.getByTestId("credential-file-error")).toHaveTextContent(
      "Missing required credential file",
    );

    const jsonFile = new File(['{"type":"service_account"}'], "vertex.json", {
      type: "application/json",
    });
    mockUploadSecretFile.mockImplementation((_arg, { onSuccess }) =>
      onSuccess({
        name: "vertex.json",
        size: 26,
        environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        secret_ref: {
          manager: "platform-vault",
          key: "harness-google-adc-1",
          version: "1",
          purpose: "target_provider",
        },
      }),
    );
    fireEvent.change(screen.getByTestId("credential-file-input"), {
      target: { files: [jsonFile] },
    });

    expect(mockUploadSecretFile).toHaveBeenCalledTimes(1);
    expect(onSecretFiles).toHaveBeenCalledTimes(1);
    const nextFiles = onSecretFiles.mock.calls[0][0]([]);
    expect(nextFiles).toEqual([
      {
        name: "vertex.json",
        size: 26,
        environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        secret_ref: {
          manager: "platform-vault",
          key: "harness-google-adc-1",
          version: "1",
          purpose: "target_provider",
        },
      },
    ]);

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={client}>
        <CodeEnvValues
          names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
          requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
          values={{}}
          onValues={vi.fn()}
          extra={[]}
          onExtra={vi.fn()}
          secretFiles={nextFiles}
          onSecretFiles={onSecretFiles}
          credentialFileMissing={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("credential-file-error")).toBeNull();
    expect(screen.getByTestId("credential-file-row")).toHaveTextContent(
      "vertex.json",
    );
  });

  it("says the keys were found in the code and how to add others", () => {
    renderEnv({ onSecretFiles: vi.fn(), secretFiles: [] });

    expect(screen.getByTestId("env-scan-note")).toHaveTextContent(
      envValuesNote({ found: true, withCredentialFile: true }),
    );
    expect(screen.getByTestId("env-scan-note")).toHaveTextContent(
      "We found these keys in your agent's code. If your agent needs other keys to run, add them with Paste .env, Upload .env, Upload credential file or Add a value.",
    );
  });

  it("says no keys were found when the scan names none", () => {
    renderEnv({ names: [], requiredNames: [] });

    expect(screen.getByTestId("env-scan-note")).toHaveTextContent(
      "We didn't find any keys in your agent's code. If your agent needs keys to run, add them with Paste .env, Upload .env or Add a value.",
    );
  });

  describe("at least one of a group", () => {
    const GROUP = {
      names: ["OPENAI_API_KEY", "ANTHROPIC_API_KEY"],
      label: "OPENAI_API_KEY or ANTHROPIC_API_KEY",
    };

    const Typed = (props) => {
      const [values, setValues] = useState({});
      return (
        <CodeEnvValues
          names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
          requiredNames={[]}
          values={values}
          onValues={setValues}
          extra={[]}
          onExtra={vi.fn()}
          {...props}
        />
      );
    };

    const renderTyped = (props = {}) =>
      render(
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <Typed {...props} />
        </QueryClientProvider>,
      );

    it("marks every field of an unmet group with the group's choice", () => {
      renderTyped({ choiceGroups: [GROUP] });

      GROUP.names.forEach((name) => {
        expect(screen.getByTestId(`env-error-${name}`)).toHaveTextContent(
          "One of OPENAI_API_KEY or ANTHROPIC_API_KEY is needed.",
        );
        expect(screen.getByTestId(`env-value-${name}`)).toHaveAttribute(
          "aria-invalid",
          "true",
        );
      });
      expect(screen.queryByTestId("env-error-LOG_LEVEL")).toBeNull();
      expect(screen.getByTestId("env-value-LOG_LEVEL")).toHaveAttribute(
        "aria-invalid",
        "false",
      );
    });

    it("clears both fields once one of them is filled", () => {
      renderTyped({ choiceGroups: [GROUP] });

      fireEvent.change(screen.getByTestId("env-value-ANTHROPIC_API_KEY"), {
        target: { value: "ak-1" },
      });

      GROUP.names.forEach((name) => {
        expect(screen.queryByTestId(`env-error-${name}`)).toBeNull();
        expect(screen.getByTestId(`env-value-${name}`)).toHaveAttribute(
          "aria-invalid",
          "false",
        );
      });
    });

    it("keeps a blank-only value counting as unmet", () => {
      renderTyped({ choiceGroups: [GROUP] });

      fireEvent.change(screen.getByTestId("env-value-OPENAI_API_KEY"), {
        target: { value: "   " },
      });

      expect(
        screen.getByTestId("env-error-ANTHROPIC_API_KEY"),
      ).toHaveTextContent(
        "One of OPENAI_API_KEY or ANTHROPIC_API_KEY is needed.",
      );
    });

    it("says rejected, not the choice, on a group field the provider rejected", () => {
      renderTyped({
        choiceGroups: [GROUP],
        rejectedNames: ["OPENAI_API_KEY"],
      });

      expect(screen.getByTestId("env-error-OPENAI_API_KEY")).toHaveTextContent(
        "The provider rejected this value. Paste a new one.",
      );
      expect(
        screen.getByTestId("env-error-ANTHROPIC_API_KEY"),
      ).toHaveTextContent(
        "One of OPENAI_API_KEY or ANTHROPIC_API_KEY is needed.",
      );
    });

    it("shows no choice error without a group", () => {
      renderTyped();

      expect(screen.queryByTestId("env-error-OPENAI_API_KEY")).toBeNull();
      expect(screen.queryByTestId("env-error-ANTHROPIC_API_KEY")).toBeNull();
    });

    it("marks a scan group before preflight without the plain required mark", () => {
      renderTyped({ requiredChoices: [GROUP.names] });

      GROUP.names.forEach((name) => {
        expect(screen.getByTestId(`env-choice-${name}`)).toHaveTextContent(
          "One of OPENAI_API_KEY or ANTHROPIC_API_KEY is needed.",
        );
        expect(
          within(screen.getByTestId(`env-row-${name}`)).queryByTestId(
            "required-mark",
          ),
        ).toBeNull();
        expect(screen.queryByTestId(`env-error-${name}`)).toBeNull();
        expect(screen.getByTestId(`env-value-${name}`)).toHaveAttribute(
          "aria-invalid",
          "false",
        );
      });
      expect(screen.queryByTestId("env-choice-LOG_LEVEL")).toBeNull();
    });

    it("counts a group as one requirement and names it in the summary", () => {
      renderTyped({
        requiredNames: ["LOG_LEVEL"],
        requiredChoices: [GROUP.names],
      });

      expect(screen.getByTestId("env-required-count")).toHaveTextContent(
        "0 of 2 required set",
      );
      expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
        "Missing required: LOG_LEVEL, OPENAI_API_KEY or ANTHROPIC_API_KEY",
      );
      expect(screen.getByTestId("env-missing-summary")).toHaveAttribute(
        "role",
        "status",
      );

      fireEvent.change(screen.getByTestId("env-value-ANTHROPIC_API_KEY"), {
        target: { value: "ak-1" },
      });

      expect(screen.getByTestId("env-required-count")).toHaveTextContent(
        "1 of 2 required set",
      );
      expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
        "Missing required: LOG_LEVEL",
      );
      expect(screen.getByTestId("env-missing-summary")).not.toHaveTextContent(
        "ANTHROPIC_API_KEY",
      );
    });

    it("adds a row for a group name the scan did not list", () => {
      renderTyped({
        names: ["LOG_LEVEL"],
        requiredChoices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
      });

      const rows = screen.getAllByTestId(/^env-row-/);
      expect(rows.map((el) => el.getAttribute("data-testid"))).toEqual([
        "env-row-AGENTCC_API_KEY",
        "env-row-OPENAI_API_KEY",
        "env-row-LOG_LEVEL",
      ]);
    });

    it("merges the preflight's group with the scan's into one requirement", () => {
      renderTyped({
        requiredChoices: [GROUP.names],
        choiceGroups: [GROUP],
      });

      expect(screen.getByTestId("env-required-count")).toHaveTextContent(
        "0 of 1 required set",
      );
      expect(screen.getByTestId("env-error-OPENAI_API_KEY")).toHaveTextContent(
        "One of OPENAI_API_KEY or ANTHROPIC_API_KEY is needed.",
      );
      expect(screen.queryByTestId("env-choice-OPENAI_API_KEY")).toBeNull();
      expect(screen.getByTestId("env-missing-summary")).toHaveAttribute(
        "role",
        "alert",
      );
    });
  });
});
