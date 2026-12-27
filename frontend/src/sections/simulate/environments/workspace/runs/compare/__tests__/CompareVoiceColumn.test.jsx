import { describe, expect, it, vi } from "vitest";
import { Table, TableBody, TableRow } from "@mui/material";
import { render, screen } from "src/utils/test-utils";

import CompareVoiceColumn from "../CompareVoiceColumn";
import { CompareStatusCell } from "../compareCells";

// A harness-errored call: the lifecycle completed, the outcome is Error.
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useCallExecutionV3Detail: () => ({
    data: {
      id: "call-1",
      call_type: "voice",
      status: "completed",
      outcome: "error",
      transcript: [],
    },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/components/VoiceDetailDrawerV2/CallAnalyticsView", () => ({
  default: () => null,
}));

vi.mock("src/components/VoiceDetailDrawerV2/VoiceLeftPanel", () => ({
  default: () => null,
}));

describe("CompareVoiceColumn call state", () => {
  it("shows the outcome and no lifecycle Status chip", () => {
    render(<CompareVoiceColumn callId="call-1" />);

    expect(screen.queryByText(/^Status :/)).toBeNull();
    expect(screen.queryByText(/completed/i)).toBeNull();
    expect(screen.getByText("Outcome :")).toHaveTextContent("Outcome :Error");
  });

  it("names the same outcome as the compare grid cell for that call", () => {
    const { unmount } = render(<CompareVoiceColumn callId="call-1" />);
    const columnLabel = screen
      .getByText("Outcome :")
      .textContent.replace("Outcome :", "");
    unmount();

    render(
      <Table>
        <TableBody>
          <TableRow>
            <CompareStatusCell
              task={{ id: "call-1", status: "error", outcomeReason: null }}
            />
          </TableRow>
        </TableBody>
      </Table>,
    );
    expect(screen.getByText(columnLabel)).toBeInTheDocument();
    expect(columnLabel).toBe("Error");
  });
});
