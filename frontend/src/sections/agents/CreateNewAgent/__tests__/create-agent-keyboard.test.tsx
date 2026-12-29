import type { ComponentProps, ComponentType } from "react";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import AddHeadersSection from "../AddHeadersSection";
import AgentBasicInfoStepRightSection from "../AgentBasicInfoStep/AgentBasicInfoStepRightSection";
import LanguageMultiSelect from "../AgentBasicInfoStep/LanguageMultiSelect";
import StepsTracker from "../StepsTracker";

const LANGUAGES = [
  { id: "en", label: "English" },
  { id: "fr", label: "French" },
  { id: "de", label: "German" },
];

const LanguageSelect = LanguageMultiSelect as ComponentType<
  Partial<ComponentProps<typeof LanguageMultiSelect>>
>;

function LanguageForm() {
  const { control, watch } = useForm({
    defaultValues: { languages: ["en", "fr"] },
  });
  return (
    <>
      <LanguageSelect
        control={control}
        fieldName="languages"
        label="Select language"
        options={LANGUAGES}
      />
      <output>{watch("languages").join(",")}</output>
    </>
  );
}

function HeadersForm() {
  const { control } = useForm({
    defaultValues: {
      headers: [
        { key: "X-One", value: "1" },
        { key: "X-Two", value: "2" },
      ],
    },
  });
  return <AddHeadersSection control={control} />;
}

const button = (name: string | RegExp) => screen.getByRole("button", { name });

describe("creating an agent from the keyboard", () => {
  it("opens the current step and finished ones, and no other", async () => {
    const onStepChange = vi.fn();
    render(
      <StepsTracker
        currentStep={1}
        validatedSteps={[true, false, false]}
        onStepChange={onStepChange}
      />,
    );
    const [first, current, last] = screen.getAllByRole("button");

    await userEvent.tab();
    expect(first).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await userEvent.tab();
    expect(current).toHaveFocus();
    expect(current).toHaveAttribute("aria-current", "step");
    await userEvent.keyboard(" ");

    expect(onStepChange.mock.calls).toEqual([[0], [1]]);
    expect(last).toBeDisabled();
  });

  it("plays the video from its thumbnail", async () => {
    render(<AgentBasicInfoStepRightSection />);

    await userEvent.tab();
    expect(button("Play the agent definition video")).toHaveFocus();
    await userEvent.keyboard("{Enter}");

    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "How to create agent definition",
    );
  });

  it("removes a chosen language without opening the list", async () => {
    render(<LanguageForm />);

    button("Remove English").focus();
    await userEvent.keyboard("{Enter}");

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent(/^fr$/),
    );
    expect(screen.queryByPlaceholderText("Search")).toBeNull();
  });

  it("finds and picks a language in the list", async () => {
    render(<LanguageForm />);
    screen.getByRole("combobox").focus();
    await userEvent.keyboard("{ArrowDown}");

    await userEvent.type(
      await screen.findByRole("textbox", { name: "Search languages" }),
      "germ",
    );
    expect(screen.queryByRole("checkbox", { name: "French" })).toBeNull();
    screen.getByRole("checkbox", { name: "German" }).focus();
    await userEvent.keyboard(" ");

    await waitFor(() =>
      expect(document.querySelector("output")).toHaveTextContent("en,fr,de"),
    );
  });

  it("names which header each remove button removes", async () => {
    render(<HeadersForm />);

    await userEvent.click(button("Remove header 1"));

    expect(screen.queryByDisplayValue("X-One")).toBeNull();
    expect(screen.getByDisplayValue("X-Two")).toBeInTheDocument();
  });
});
