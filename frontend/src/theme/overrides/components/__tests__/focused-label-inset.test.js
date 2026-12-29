import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { customShadows } from "src/theme/custom-shadows";
import { textField } from "../textfield";

// The DS label sits above the field, flush with the text above it. A focused
// label used to gain 5 px of side padding, so the label jumped right the moment
// a field took focus.
describe.each(["light", "dark"])("focused field label in %s", (mode) => {
  it("keeps no side padding", () => {
    const theme = createTheme({
      palette: palette(mode),
      customShadows: customShadows(mode),
    });
    const rule =
      textField(theme).MuiInputLabel.styleOverrides.outlined[
        "&&&.MuiInputLabel-shrink.Mui-focused"
      ];
    expect(rule.padding).toBe(0);
    expect(rule.backgroundColor).toBe("transparent");
  });
});
