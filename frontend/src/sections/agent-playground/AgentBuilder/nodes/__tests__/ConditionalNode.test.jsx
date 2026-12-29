/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ConditionalNode from "../ConditionalNode";
import { NODE_TYPES } from "../../../utils/constants";

vi.mock("../BaseNode", () => ({
  default: ({ type, data, content }) => (
    <div data-testid="base-node" data-node-type={type}>
      <span>{data.label}</span>
      <div data-testid="node-content">{content}</div>
    </div>
  ),
}));

const theme = createTheme({
  palette: {
    status: {
      success: { bg: "#ecfdf5", fg: "#15803d", border: "#86efac" },
      neutral: { bg: "#f3f4f6", fg: "#4b5563" },
    },
  },
});

function renderConditionalNode(config = {}) {
  return render(
    <ThemeProvider theme={theme}>
      <ConditionalNode
        id="cond-1"
        isConnectable
        selected={false}
        data={{
          label: "route_ticket",
          config,
        }}
      />
    </ThemeProvider>,
  );
}

describe("ConditionalNode", () => {
  it("renders default If and Else branch indicators when unconfigured", () => {
    renderConditionalNode();

    expect(screen.getByTestId("base-node")).toHaveAttribute(
      "data-node-type",
      NODE_TYPES.CONDITIONAL,
    );
    expect(screen.getByText("If")).toBeInTheDocument();
    expect(screen.getByText("0 rules")).toBeInTheDocument();
    expect(screen.getByText("Else")).toBeInTheDocument();
    expect(screen.getByText("Fallback")).toBeInTheDocument();
  });

  it("renders configured branches with rule counts and summarizes overflow branches", () => {
    renderConditionalNode({
      branches: [
        {
          id: "if",
          label: "VIP",
          conditions: [{ left: "{{a.tier}}", operator: "==", right: "vip" }],
        },
        {
          id: "else_if_1",
          label: "Escalated",
          conditions: [
            { left: "{{a.score}}", operator: ">", right: "8" },
            { left: "{{a.urgent}}", operator: "==", right: "true" },
          ],
        },
        {
          id: "else_if_2",
          label: "Standard",
          conditions: [],
        },
        {
          id: "else_if_3",
          label: "Overflow",
          conditions: [],
        },
      ],
    });

    expect(screen.getByText("VIP")).toBeInTheDocument();
    expect(screen.getByText("1 rule")).toBeInTheDocument();
    expect(screen.getByText("Escalated")).toBeInTheDocument();
    expect(screen.getByText("2 rules")).toBeInTheDocument();
    expect(screen.getByText("Standard")).toBeInTheDocument();
    expect(screen.getByText("+1 more branch")).toBeInTheDocument();
    expect(screen.queryByText("Overflow")).not.toBeInTheDocument();
    expect(screen.getByText("Else")).toBeInTheDocument();
  });
});
