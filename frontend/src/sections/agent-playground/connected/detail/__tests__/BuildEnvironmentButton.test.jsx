import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import BuildEnvironmentButton from "../BuildEnvironmentButton";

vi.mock("../BuildEnvironmentDialog", () => ({ default: () => null }));

const button = () => screen.getByRole("button", { name: "Build environment" });

describe("BuildEnvironmentButton", () => {
  it("lets an unlinked agent build without a tracing project", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "github", observeProject: null }}
        canEdit
      />,
    );
    expect(button()).toBeEnabled();
  });

  it("disables building when the user cannot edit", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "github", observeProject: null }}
        canEdit={false}
      />,
    );
    expect(button()).toBeDisabled();
  });

  it("lets a phone agent build with no tracing project", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "phone", observeProject: null }}
        canEdit
      />,
    );
    expect(button()).toBeEnabled();
  });

  it("disables building while a newly created agent is still reading", () => {
    render(
      <BuildEnvironmentButton
        agent={{
          id: "a1",
          source: "github",
          observeProject: null,
          initialCheckStep: "reading",
        }}
        canEdit
      />,
    );
    expect(button()).toBeDisabled();
    expect(
      screen.getByLabelText(
        "This agent is still being read. Wait for reading to finish before building an environment.",
      ),
    ).toBeInTheDocument();
  });

  it("disables building while a newly created agent is still checking", () => {
    render(
      <BuildEnvironmentButton
        agent={{
          id: "a1",
          source: "github",
          observeProject: null,
          initialCheckStep: "check",
        }}
        canEdit
      />,
    );
    expect(button()).toBeDisabled();
    expect(
      screen.getByLabelText(
        "This agent is still being checked. Wait for the check to finish before building an environment.",
      ),
    ).toBeInTheDocument();
  });
});
