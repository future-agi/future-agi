import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  FormControlLabel,
  IconButton,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../components/SideDrawer";
import { QuietTag } from "./LandingBits";
import WorldParity from "./WorldParity";
import {
  BENCH_PRESETS,
  DEFAULT_SUBSET,
  benchmarkOf,
  releaseIdOf,
  splitsOfImport,
  subsetCountOf,
} from "./benchmarkPresets";
import { addCatalogueEntry, subsetLineOf } from "../_mock/catalogue";

/*
  Import a public benchmark as a locked release (T26): choose it, pin a
  version and tasks, check our scores against upstream, then lock. Nothing
  here changes a release that exists; a newer upstream is a new release.
*/
const STEPS = ["Choose", "Version and tasks", "Check against upstream", "Lock"];

const Row = ({ label, children }) => (
  <Stack
    direction="row"
    spacing={2}
    sx={{
      px: 1.5,
      py: 0.875,
      borderTop: "1px solid",
      borderColor: "divider",
      "&:first-of-type": { borderTop: 0 },
    }}
  >
    <Typography
      sx={{
        typography: "s2",
        color: "text.tertiary",
        width: 150,
        flexShrink: 0,
      }}
    >
      {label}
    </Typography>
    <Box sx={{ typography: "s2", color: "text.primary", minWidth: 0 }}>
      {children}
    </Box>
  </Stack>
);
Row.propTypes = { label: PropTypes.node, children: PropTypes.node };

const Table = ({ children }) => (
  <Box
    sx={{ border: "1px solid", borderColor: "divider", borderRadius: "8px" }}
  >
    {children}
  </Box>
);
Table.propTypes = { children: PropTypes.node };

const label = { typography: "s3", fontWeight: 600, mb: 0.5 };
const radioLabel = { "& .MuiFormControlLabel-label": { typography: "s2" } };

export default function ImportBenchmarkDrawer({
  open,
  onClose,
  /* Start on version and tasks with this benchmark and pin (an upstream update). */
  start = null,
  nextId,
  onLocked,
}) {
  const [step, setStep] = useState(0);
  const [presetId, setPresetId] = useState("tau");
  const [pin, setPin] = useState("14bf0ef");
  const [dsId, setDsId] = useState("retail");
  const [mode, setMode] = useState("subset");
  const [n, setN] = useState(String(40));
  const [repo, setRepo] = useState("");
  const [done, setDone] = useState(0);
  const [matched, setMatched] = useState(false);
  const [locked, setLocked] = useState(null);

  const preset = BENCH_PRESETS.find((p) => p.id === presetId);
  const ds = preset.datasets.find((d) => d.id === dsId) || preset.datasets[0];
  const count = subsetCountOf(ds, mode, n);

  const choose = (id, nextPin) => {
    const p = BENCH_PRESETS.find((x) => x.id === id);
    setPresetId(id);
    setPin(nextPin || p.pins[0].pin);
    setDsId(p.datasets[0].id);
    setMode(p.datasets[0].total > DEFAULT_SUBSET ? "subset" : "all");
    setN(String(id === "tau" || id === "tau2" ? 40 : DEFAULT_SUBSET));
  };

  useEffect(() => {
    if (!open) return;
    setLocked(null);
    setMatched(false);
    setRepo("");
    if (start?.presetId) {
      choose(start.presetId, start.pin);
      setStep(1);
    } else {
      choose("tau");
      setStep(0);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, start]);

  const benchmark = useMemo(
    () => benchmarkOf(preset, pin, ds, count),
    [preset, pin, ds, count],
  );
  const total = benchmark.parity.total;
  const needsFix = !!benchmark.parity.mismatch && !matched;

  /* The reference run counts through the tasks, then shows the result. */
  useEffect(() => {
    if (step !== 2) return undefined;
    setDone(0);
    setMatched(false);
    const t = setInterval(() => setDone((d) => Math.min(total, d + 1)), 60);
    return () => clearInterval(t);
  }, [step, total, presetId, pin, dsId, count]);
  const checking = step === 2 && done < total;

  const relId = releaseIdOf(preset, pin, ds, count);
  const splits = splitsOfImport(ds, count);
  const testOnly = !ds.train;
  const entryOf = () => ({
    id: nextId,
    name: `${preset.name === "From a GitHub repo" ? "Repo benchmark" : preset.name}${preset.datasets.length > 1 ? ` · ${ds.label}` : ""}`,
    domain: `${preset.name} ${ds.label}`,
    task: `${ds.label} tasks from ${preset.name}, scored by its own grader`,
    templateId: ds.template,
    taskType: preset.id === "terminal" ? "Coding" : "Customer service",
    benchmark,
    release: {
      version: relId,
      status: "ready",
      proved: 5,
      splits,
      testOnly,
      updated: new Date().toISOString().slice(0, 10),
    },
    scoring: `${preset.name}'s own grader, pinned at ${pin}`,
    requests: [],
    actors: [],
    recipe: { model: "gpt-4.1", limitations: [] },
  });

  const lock = () => {
    const entry = addCatalogueEntry(entryOf());
    setLocked(entry);
    onLocked?.(entry);
  };

  const next = () => setStep((s) => Math.min(3, s + 1));
  const back = () => setStep((s) => Math.max(0, s - 1));

  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
      <Box
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m3", fontWeight: 600 }}>
              Import benchmark
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {locked
                ? "Locked"
                : `Step ${step + 1} of 4 · ${STEPS[step]}`}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          {locked ? (
            <Stack spacing={2}>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                Locked and in the Catalogue · copy it to edit
              </Typography>
              <Table>
                <Row label="Release">{locked.release.version}</Row>
                <Row label="Source">Public benchmark · Locked</Row>
              </Table>
              <Stack direction="row" spacing={1}>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  onClick={onClose}
                >
                  Open in Catalogue
                </Button>
              </Stack>
            </Stack>
          ) : (
            <>
              {step === 0 && (
                <Stack spacing={1.5}>
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary" }}
                  >
                    Pick a public benchmark · scored by its own grader
                  </Typography>
                  <Box
                    sx={{
                      display: "grid",
                      gap: 1.5,
                      gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                    }}
                  >
                    {BENCH_PRESETS.map((p) => (
                      <Box
                        key={p.id}
                        role="radio"
                        aria-checked={p.id === presetId}
                        tabIndex={0}
                        onClick={() => choose(p.id)}
                        onKeyDown={(e) =>
                          (e.key === "Enter" || e.key === " ") && choose(p.id)
                        }
                        sx={{
                          p: 1.5,
                          cursor: "pointer",
                          border: "1px solid",
                          borderColor:
                            p.id === presetId ? "text.primary" : "divider",
                          borderRadius: "8px",
                          minWidth: 0,
                        }}
                      >
                        <Stack
                          direction="row"
                          alignItems="center"
                          spacing={1}
                        >
                          <Typography
                            noWrap
                            sx={{
                              typography: "s2_1",
                              fontWeight: 600,
                              flex: 1,
                              minWidth: 0,
                            }}
                          >
                            {p.name}
                          </Typography>
                          {p.needsAccess && <QuietTag>Needs access</QuietTag>}
                        </Stack>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {p.upstream}
                        </Typography>
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {`Licence ${p.licence}`}
                        </Typography>
                      </Box>
                    ))}
                  </Box>
                  {presetId === "repo" && (
                    <Box>
                      <Typography sx={label}>Repository</Typography>
                      <TextField
                        size="small"
                        fullWidth
                        value={repo}
                        onChange={(e) => setRepo(e.target.value)}
                        placeholder="github.com/owner/repo"
                        inputProps={{ "aria-label": "Repository" }}
                      />
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
                      >
                        You need your own access to the repository.
                      </Typography>
                    </Box>
                  )}
                </Stack>
              )}

              {step === 1 && (
                <Stack spacing={2}>
                  <Box>
                    <Typography sx={label}>Pinned revision</Typography>
                    <Select
                      size="small"
                      fullWidth
                      value={pin}
                      onChange={(e) => setPin(e.target.value)}
                      inputProps={{ "aria-label": "Pinned revision" }}
                      sx={{ typography: "s2" }}
                    >
                      {preset.pins.map((p) => (
                        <MenuItem
                          key={p.pin}
                          value={p.pin}
                          sx={{ typography: "s2" }}
                        >
                          {`${p.pin} · ${p.note === "newer" ? "newer upstream version" : p.note === "tested" ? "latest we've tested" : "latest"}`}
                        </MenuItem>
                      ))}
                    </Select>
                    {preset.note && (
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
                      >
                        {preset.note}
                      </Typography>
                    )}
                  </Box>
                  {preset.datasets.length > 1 && (
                    <Box>
                      <Typography sx={label}>Domain</Typography>
                      <Select
                        size="small"
                        fullWidth
                        value={ds.id}
                        onChange={(e) => {
                          const d = preset.datasets.find(
                            (x) => x.id === e.target.value,
                          );
                          setDsId(d.id);
                          if (d.total <= DEFAULT_SUBSET) setMode("all");
                        }}
                        inputProps={{ "aria-label": "Domain" }}
                        sx={{ typography: "s2" }}
                      >
                        {preset.datasets.map((d) => (
                          <MenuItem
                            key={d.id}
                            value={d.id}
                            sx={{ typography: "s2" }}
                          >
                            {`${d.label} · ${d.total} ${d.unit}`}
                          </MenuItem>
                        ))}
                      </Select>
                    </Box>
                  )}
                  <Box>
                    <Typography sx={label}>Tasks</Typography>
                    <RadioGroup
                      value={mode}
                      onChange={(e) => setMode(e.target.value)}
                    >
                      <FormControlLabel
                        value="all"
                        control={<Radio size="small" />}
                        label={`All tasks · ${ds.total}`}
                        sx={radioLabel}
                      />
                      <Stack direction="row" alignItems="center" spacing={1}>
                        <FormControlLabel
                          value="subset"
                          control={<Radio size="small" />}
                          label="Subset"
                          sx={{ ...radioLabel, mr: 0 }}
                        />
                        <TextField
                          size="small"
                          type="number"
                          value={mode === "subset" ? n : ""}
                          disabled={mode !== "subset"}
                          onChange={(e) => setN(e.target.value)}
                          inputProps={{
                            min: 1,
                            max: ds.total,
                            "aria-label": "Subset size",
                          }}
                          sx={{ width: 96 }}
                        />
                        <Typography
                          sx={{ typography: "s2", color: "text.secondary" }}
                        >
                          {`of ${ds.total}`}
                        </Typography>
                      </Stack>
                    </RadioGroup>
                  </Box>
                </Stack>
              )}

              {step === 2 && (
                <Stack spacing={2}>
                  <Typography
                    sx={{ typography: "s2", fontWeight: 600 }}
                    aria-live="polite"
                  >
                    {checking
                      ? `Running the pinned reference agent · ${done} of ${total}`
                      : `${matched ? total : benchmark.parity.matched} of ${total} tasks match`}
                  </Typography>
                  {!checking && (
                    <WorldParity
                      key={`${presetId}-${pin}-${dsId}-${count}`}
                      entry={{ benchmark }}
                      onMatched={() => setMatched(true)}
                    />
                  )}
                </Stack>
              )}

              {step === 3 && (
                <Stack spacing={2}>
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary" }}
                  >
                    Locks tasks, splits and grader.
                  </Typography>
                  <Table>
                    <Row label="Release ID">
                      <Box
                        component="span"
                        sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
                      >
                        {relId}
                      </Box>
                    </Row>
                    <Row label="Source">{`${preset.name} · ${preset.upstream} @ ${pin}`}</Row>
                    <Row label="Tasks">
                      {count < ds.total
                        ? `${subsetLineOf({ benchmark })}`
                        : `All tasks · ${ds.total}`}
                    </Row>
                    <Row label="Splits">
                      {testOnly
                        ? `Test ${splits.test} · Test only · no training`
                        : `Train ${splits.train} · Test ${splits.test}`}
                    </Row>
                    <Row label="Grader">{preset.grader}</Row>
                    <Row label="Repeats">{`${benchmark.parity.repeats} per task`}</Row>
                    <Row label="Licence">{preset.licence}</Row>
                  </Table>
                </Stack>
              )}
            </>
          )}
        </Box>

        {!locked && (
          <Stack
            direction="row"
            justifyContent="space-between"
            sx={{
              pl: 2.5,
              pr: 9,
              py: 1.5,
              borderTop: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={back}
              disabled={step === 0}
            >
              Back
            </Button>
            {step < 3 ? (
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={next}
                disabled={
                  (step === 0 && presetId === "repo" && !repo.trim()) ||
                  (step === 2 && (checking || needsFix))
                }
              >
                Continue
              </Button>
            ) : (
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={lock}
              >
                Lock release
              </Button>
            )}
          </Stack>
        )}
      </Box>
    </SideDrawer>
  );
}
ImportBenchmarkDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  start: PropTypes.shape({ presetId: PropTypes.string, pin: PropTypes.string }),
  nextId: PropTypes.string.isRequired,
  onLocked: PropTypes.func,
};
