import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { Table, TableBody, TableRow } from "@mui/material";

import {
  mapCallRow,
  taskFromCallDetail,
} from "src/api/simulate-environments/runCalls";
import CallHeadline from "../CallHeadline";
import { TraceCell } from "../trace/traceRowCells";
import {
  VOICE_ONLY_COLUMNS,
  formatBackgroundNoise,
} from "../trace/traceTable.constants";

describe("call background noise", () => {
  it("forwards background noise fields in mapCallRow and taskFromCallDetail", () => {
    const noisy = mapCallRow({
      id: "call-1",
      scenario_name: "Refund request",
      background_noise: "cafe",
      background_noise_label: "Cafe",
      background_noise_on: true,
    });
    expect(noisy.backgroundNoise).toBe("cafe");
    expect(noisy.backgroundNoiseLabel).toBe("Cafe");
    expect(noisy.backgroundNoiseOn).toBe(true);

    const quiet = taskFromCallDetail({
      id: "call-2",
      scenario_name: "Balance check",
      background_noise: "quiet line",
      background_noise_label: "Quiet line",
      background_noise_on: false,
    });
    expect(quiet.backgroundNoise).toBe("quiet line");
    expect(quiet.backgroundNoiseLabel).toBe("Quiet line");
    expect(quiet.backgroundNoiseOn).toBe(false);

    const unset = mapCallRow({ id: "call-3", scenario_name: "Text chat" });
    expect(unset.backgroundNoise).toBeNull();
    expect(unset.backgroundNoiseLabel).toBeNull();
    expect(unset.backgroundNoiseOn).toBeNull();
  });

  it("formats background noise state cleanly", () => {
    expect(
      formatBackgroundNoise({
        backgroundNoise: "street",
        backgroundNoiseLabel: "Street",
        backgroundNoiseOn: true,
      }),
    ).toEqual({
      used: true,
      label: "Street",
      headline: "Background noise: Street",
    });

    expect(
      formatBackgroundNoise({
        backgroundNoise: "quiet line",
        backgroundNoiseLabel: "Quiet line",
        backgroundNoiseOn: false,
      }),
    ).toEqual({
      used: false,
      label: "Quiet line",
      headline: "Background noise: Quiet line",
    });

    expect(
      formatBackgroundNoise({
        backgroundNoise: null,
        backgroundNoiseLabel: null,
        backgroundNoiseOn: null,
      }),
    ).toBeNull();

    expect(VOICE_ONLY_COLUMNS.has("backgroundNoise")).toBe(true);
  });

  it("shows background noise in CallHeadline when present and omits it when unset", () => {
    const { rerender } = render(
      <CallHeadline
        task={{
          status: "passed",
          sourceScenario: "Refund request",
          persona: "Maya",
          backgroundNoise: "cafe",
          backgroundNoiseLabel: "Cafe",
          backgroundNoiseOn: true,
        }}
      />,
    );
    expect(screen.getByText(/Background noise: Cafe/)).toBeInTheDocument();

    rerender(
      <CallHeadline
        task={{
          status: "passed",
          sourceScenario: "Refund request",
          persona: "Maya",
          backgroundNoise: "quiet line",
          backgroundNoiseLabel: "Quiet line",
          backgroundNoiseOn: false,
        }}
      />,
    );
    expect(screen.getByText(/Background noise: Quiet line/)).toBeInTheDocument();

    rerender(
      <CallHeadline
        task={{
          status: "passed",
          sourceScenario: "Text chat",
          persona: "Maya",
          backgroundNoise: null,
          backgroundNoiseLabel: null,
          backgroundNoiseOn: null,
        }}
      />,
    );
    expect(screen.queryByText(/Background noise:/)).toBeNull();
  });

  it("renders the Background noise cell for noisy, quiet, and unset calls", () => {
    const renderCell = (task) =>
      render(
        <Table>
          <TableBody>
            <TableRow>
              <TraceCell columnKey="backgroundNoise" task={task} />
            </TableRow>
          </TableBody>
        </Table>,
      );

    const { unmount: u1 } = renderCell({
      backgroundNoise: "cafe",
      backgroundNoiseLabel: "Cafe",
      backgroundNoiseOn: true,
    });
    expect(screen.getByText("Cafe")).toBeInTheDocument();
    u1();

    const { unmount: u2 } = renderCell({
      backgroundNoise: "quiet line",
      backgroundNoiseLabel: "Quiet line",
      backgroundNoiseOn: false,
    });
    expect(screen.getByText("Quiet line")).toBeInTheDocument();
    u2();

    renderCell({
      backgroundNoise: null,
      backgroundNoiseLabel: null,
      backgroundNoiseOn: null,
    });
    expect(screen.getByText("-")).toBeInTheDocument();
  });
});
