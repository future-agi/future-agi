import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { Row } from "../LaunchLimits";

// One step of the test theme's spacing.
const STEP = "0.25rem";
const rowOf = (label) => screen.getByText(label).parentElement;

describe("Row", () => {
  it("keeps the launch form's spacing unless a form asks for even rows", () => {
    render(
      <div>
        <Row k="First">One</Row>
        <Row k="Second">Two</Row>
        <Row k="Centred" center>
          Three
        </Row>
      </div>,
    );
    expect(rowOf("First")).toHaveStyle({
      paddingTop: "0rem",
      paddingBottom: STEP,
      minHeight: "38px",
      alignItems: "flex-start",
    });
    expect(rowOf("Second")).toHaveStyle({
      paddingTop: STEP,
      paddingBottom: STEP,
      minHeight: "38px",
      alignItems: "flex-start",
    });
    expect(rowOf("Centred")).toHaveStyle({ alignItems: "center" });
  });
});
