import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import Section from "../components/Section";

/**
 * Stateful Code Interpreter (Python/JS/Bash) with inline artifact preview + Background Daemons list.
 */
export default function CodeInterpreterPanel({ sandbox }) {
  const [language, setLanguage] = useState("python");
  const [snippet, setSnippet] = useState(
    "import statistics\nlatencies = [78.4, 81.2, 79.8, 86.1]\nprint(f'p50={statistics.median(latencies):.2f}ms')",
  );
  const [cells, setCells] = useState([
    {
      id: "cell_1",
      language: "python",
      stdout: "p50=80.50ms\n",
      artifactTitle: "claim_latency_distribution.svg",
      durationMs: 14.2,
    },
  ]);

  const handleRunCell = () => {
    if (!snippet.trim()) return;
    setCells((prev) => [
      {
        id: `cell_${prev.length + 1}`,
        language,
        stdout: `[${language} kernel ctx_1] Executed ${snippet.split("\n").length} lines -> exit 0`,
        artifactTitle: language === "python" ? "chart_output.png (image/png)" : null,
        durationMs: 11.8,
      },
      ...prev,
    ]);
  };

  if (sandbox?.state === "destroyed") return null;

  return (
    <Section
      title="Stateful code interpreter & daemons"
      caption="Persistent Python, JavaScript, and Bash execution contexts with inline chart/HTML/JSON artifacts and detached daemon tracking."
      testId="sandbox-code-interpreter"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Box sx={{ display: "flex", alignItems: "flex-end", gap: 1, flexWrap: "wrap" }}>
          <TextField
            select
            size="small"
            label="Kernel"
            value={language}
            onChange={(e) => setLanguage(e.target.value)}
            sx={{ minWidth: 140 }}
          >
            <MenuItem value="python">Python 3.12</MenuItem>
            <MenuItem value="javascript">Node 22</MenuItem>
            <MenuItem value="bash">Bash</MenuItem>
          </TextField>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handleRunCell}
            data-testid="code-interpreter-run"
          >
            Run cell
          </Button>
          <Typography typography="s3" color="text.secondary">
            Context ctx_1 · state persisted across calls
          </Typography>
        </Box>

        <TextField
          size="small"
          multiline
          minRows={3}
          value={snippet}
          onChange={(e) => setSnippet(e.target.value)}
          InputProps={{ sx: { fontFamily: "monospace", fontSize: 12, px: 1.5, py: 1 } }}
          inputProps={{ "aria-label": "Code interpreter cell" }}
        />

        {cells.map((cell) => (
          <Box
            key={cell.id}
            sx={{
              p: 1.25,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.default",
              display: "flex",
              flexDirection: "column",
              gap: 0.5,
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
              }}
            >
              <Typography typography="s3" color="text.secondary">
                {cell.language} · {cell.durationMs} ms
              </Typography>
              {cell.artifactTitle && (
                <Typography typography="s3" color="success.main">
                  Artifact: {cell.artifactTitle}
                </Typography>
              )}
            </Box>
            <Box
              component="pre"
              sx={{
                m: 0,
                fontFamily: "monospace",
                fontSize: 12,
                whiteSpace: "pre-wrap",
              }}
            >
              {cell.stdout}
            </Box>
          </Box>
        ))}
      </Box>
    </Section>
  );
}

CodeInterpreterPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
