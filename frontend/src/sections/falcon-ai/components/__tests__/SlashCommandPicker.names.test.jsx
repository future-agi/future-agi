import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import useFalconStore from "../../store/useFalconStore";
import SlashCommandPicker from "../SlashCommandPicker";

vi.mock("src/components/iconify", () => ({ default: () => null }));

it("shows the name of a skill whose command does not spell it", () => {
  useFalconStore.getState().setSkills([
    {
      id: "1",
      name: "Analyze Cluster",
      slug: "cluster-rca",
      description: "Find the shared cause",
    },
    {
      id: "2",
      name: "Analyze Costs",
      slug: "analyze-costs",
      description: "Find what is expensive",
    },
  ]);
  // Found by the name that the skill has everywhere else.
  render(<SlashCommandPicker inputText="/analyze" onSelect={vi.fn()} />);
  expect(screen.getByText("/cluster-rca")).toBeInTheDocument();
  expect(
    screen.getByText("Analyze Cluster: Find the shared cause"),
  ).toBeInTheDocument();
  expect(screen.getByText("Find what is expensive")).toBeInTheDocument();
});
