import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useForm } from "react-hook-form";
import { expect, it } from "vitest";
import { render } from "src/utils/test-utils";
import AgentConfigurationStepRightSection from "../AgentConfigurationStepRightSection";

function RightSection() {
  const { control, getValues } = useForm({ defaultValues: { provider: "" } });
  return (
    <AgentConfigurationStepRightSection
      control={control}
      getValues={getValues}
    />
  );
}

it("plays the video from its thumbnail with the keyboard", async () => {
  render(<RightSection />);

  await userEvent.tab();
  expect(
    screen.getByRole("button", { name: "Play the agent definition video" }),
  ).toHaveFocus();
  await userEvent.keyboard("{Enter}");

  expect(await screen.findByRole("dialog")).toHaveTextContent(
    "How to create Agent Definition?",
  );
});
