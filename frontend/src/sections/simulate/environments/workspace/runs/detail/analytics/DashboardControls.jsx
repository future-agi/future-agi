import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";

export function printDashboard(element, title) {
  if (!element) return;
  const frame = document.createElement("iframe");
  frame.title = "Analytics PDF export";
  frame.style.cssText =
    "position:fixed;left:-10000px;top:0;width:1200px;height:900px;border:0";
  document.body.appendChild(frame);
  const doc = frame.contentDocument;
  document.querySelectorAll('style, link[rel="stylesheet"]').forEach((node) => {
    const copy = node.cloneNode(true);
    if (node.tagName === "STYLE") {
      try {
        copy.textContent = [...node.sheet.cssRules]
          .map((rule) => rule.cssText)
          .join("\n");
      } catch {
        /* Inline text remains available when CSS rules cannot be read. */
      }
    }
    doc.head.appendChild(copy);
  });
  // The export reads like the page it came from: same surface and text colour.
  const page = getComputedStyle(document.body);
  const style = doc.createElement("style");
  style.textContent = `@page { size: A3 portrait; margin: 10mm; } body { margin: 0; padding: 16px; background: ${page.backgroundColor}; color: ${page.color}; font-family: Arial,sans-serif; -webkit-print-color-adjust: exact; print-color-adjust: exact; } .analytics-no-print { display: none !important; } section { break-inside: avoid; }`;
  doc.head.appendChild(style);
  const heading = doc.createElement("h1");
  heading.textContent = title;
  doc.title = title;
  doc.body.appendChild(heading);
  doc.body.appendChild(element.cloneNode(true));
  const cleanup = () => frame.remove();
  frame.contentWindow.addEventListener("afterprint", cleanup, { once: true });
  Promise.resolve(doc.fonts?.ready)
    .then(() => {
      frame.contentWindow.focus();
      frame.contentWindow.print();
    })
    .catch(cleanup);
}

// One row above the dashboard: view controls (children) on the left, as on
// the Test runs toolbar; Export PDF on the right.
export default function DashboardControls({ onPrint, children = null }) {
  return (
    <Stack
      direction="row"
      justifyContent="space-between"
      alignItems="center"
      spacing={1}
      className="analytics-no-print"
      sx={{ mb: 2 }}
    >
      <Box>{children}</Box>
      <Button variant="outlined" size="small" onClick={onPrint}>
        Export PDF
      </Button>
    </Stack>
  );
}
DashboardControls.propTypes = {
  onPrint: PropTypes.func.isRequired,
  children: PropTypes.node,
};
