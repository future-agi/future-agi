import PropTypes from "prop-types";
import {
  Autocomplete,
  Box,
  Chip,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

export const SYNTHETIC_MODALITIES = [
  "ocr_document",
  "speech_asr",
  "multimodal_vqa",
  "procedural_sim",
];

const SYNTHETIC_MODALITY_SET = new Set(SYNTHETIC_MODALITIES);

export const SYNTHESIS_COUNT_DEFAULT = 100;
export const SYNTHESIS_COUNT_MIN = 1;
export const SYNTHESIS_COUNT_MAX = 2000;

export const SYNTHESIS_DOMAINS = {
  ocr_document: [
    { value: "invoice", label: "Invoice" },
    { value: "receipt", label: "Receipt" },
    { value: "table", label: "Table" },
    { value: "kyc_form", label: "KYC form" },
    { value: "article", label: "Article" },
    { value: "bank_statement", label: "Bank statement" },
    { value: "latex_sheet", label: "LaTeX sheet" },
    { value: "indic_letter", label: "Indic letter" },
  ],
  speech_asr: [
    { value: "clinic_intake", label: "Clinic intake" },
    { value: "pharmacy_refill", label: "Pharmacy refill" },
    { value: "banking_ivr", label: "Banking IVR" },
    { value: "logistics", label: "Logistics" },
    { value: "hinglish_support", label: "Hinglish support" },
  ],
  multimodal_vqa: [
    { value: "charts", label: "Charts" },
    { value: "ui", label: "UI screens" },
    { value: "mixed", label: "Mixed" },
    { value: "design_briefs", label: "Design briefs" },
    { value: "watercolour_briefs", label: "Watercolour briefs" },
  ],
  procedural_sim: [
    { value: "portsim", label: "PortSim" },
    { value: "airops", label: "AirOps" },
    { value: "wordle", label: "Wordle" },
    { value: "cards", label: "Cards" },
  ],
};

export const SYNTHESIS_DIFFICULTIES = [
  { value: "mixed", label: "Mixed" },
  { value: "easy", label: "Easy" },
  { value: "medium", label: "Medium" },
  { value: "hard", label: "Hard" },
];

export const SYNTHESIS_LANGUAGES = [
  { value: "en", label: "English (en)" },
  { value: "hi", label: "Hindi (hi)" },
  { value: "ta", label: "Tamil (ta)" },
  { value: "bn", label: "Bengali (bn)" },
  { value: "kn", label: "Kannada (kn)" },
  { value: "te", label: "Telugu (te)" },
  { value: "gu", label: "Gujarati (gu)" },
  { value: "ml", label: "Malayalam (ml)" },
  { value: "pa", label: "Punjabi (pa)" },
];

export const SYNTHESIS_PERTURB_PROFILES = {
  ocr_document: [
    { value: "clean", label: "Clean" },
    { value: "office_scan", label: "Office scan" },
    { value: "phone_photo", label: "Phone photo" },
    { value: "fax", label: "Fax" },
    { value: "thermal_faded", label: "Thermal faded" },
  ],
  speech_asr: [
    { value: "clean", label: "Clean" },
    { value: "office_mic", label: "Office mic" },
    { value: "telephony_8k", label: "Telephony (8 kHz)" },
    { value: "noisy_cafe", label: "Noisy cafe" },
    { value: "packet_loss", label: "Packet loss" },
  ],
};

export const SYNTHESIS_TTS_PROVIDERS = [
  { value: "auto", label: "Platform default (Vertex / Cartesia)" },
  { value: "vertex", label: "Vertex TTS" },
  { value: "gemini", label: "Gemini TTS" },
  { value: "cartesia", label: "Cartesia" },
];

const ALLOWED_TTS_BACKEND_SET = new Set(
  SYNTHESIS_TTS_PROVIDERS.map((item) => item.value),
);

export function isSyntheticModality(modality) {
  return SYNTHETIC_MODALITY_SET.has(modality);
}

export function isValidSynthesisCount(count) {
  if (count === "" || count === null || count === undefined) return false;
  const num = Number(count);
  return (
    Number.isInteger(num) &&
    num >= SYNTHESIS_COUNT_MIN &&
    num <= SYNTHESIS_COUNT_MAX
  );
}

export function defaultSynthesisFor(modality) {
  const domains = SYNTHESIS_DOMAINS[modality] || [];
  const perturbProfiles = SYNTHESIS_PERTURB_PROFILES[modality] || [];
  const supportsLanguages =
    modality === "ocr_document" || modality === "speech_asr";
  return {
    domain: domains[0]?.value || "",
    count: SYNTHESIS_COUNT_DEFAULT,
    difficulty: "mixed",
    ...(supportsLanguages ? { languages: ["en"] } : {}),
    ...(perturbProfiles.length > 0
      ? { perturb_profile: perturbProfiles[0].value }
      : {}),
    ...(modality === "speech_asr" ? { tts_backend: "auto" } : {}),
  };
}

export function buildSynthesisPayload(modality, state) {
  const defaults = defaultSynthesisFor(modality);
  const merged = { ...defaults, ...(state || {}) };
  const payload = {
    domain: merged.domain,
    count: Number(merged.count),
    difficulty: merged.difficulty || "mixed",
  };
  if (modality === "ocr_document" || modality === "speech_asr") {
    payload.languages =
      Array.isArray(merged.languages) && merged.languages.length > 0
        ? merged.languages
        : ["en"];
    payload.perturb_profile =
      merged.perturb_profile || defaults.perturb_profile;
  }
  if (modality === "speech_asr") {
    payload.tts_backend = ALLOWED_TTS_BACKEND_SET.has(merged.tts_backend)
      ? merged.tts_backend
      : "auto";
  }
  return payload;
}

export default function SynthesisFields({
  modality,
  value,
  onChange,
  disabled = false,
}) {
  if (!isSyntheticModality(modality)) {
    return null;
  }

  const defaults = defaultSynthesisFor(modality);
  const current = { ...defaults, ...(value || {}) };
  const domains = SYNTHESIS_DOMAINS[modality] || [];
  const perturbProfiles = SYNTHESIS_PERTURB_PROFILES[modality] || [];
  const showLanguages =
    modality === "ocr_document" || modality === "speech_asr";
  const showTts = modality === "speech_asr";
  const countInvalid = !isValidSynthesisCount(current.count);

  const selectedLanguages = SYNTHESIS_LANGUAGES.filter((lang) =>
    (Array.isArray(current.languages) ? current.languages : ["en"]).includes(
      lang.value,
    ),
  );

  const update = (patch) => {
    const next = { ...current, ...patch };
    if (modality !== "speech_asr") {
      delete next.tts_backend;
    }
    delete next.allow_training_with_cloud_tts;
    onChange?.(next);
  };

  return (
    <Box
      data-testid="synthesis-fields"
      sx={{
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Stack spacing={1.5}>
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          Synthetic dataset configuration
        </Typography>

        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
          <TextField
            select
            fullWidth
            size="small"
            label="Domain"
            disabled={disabled}
            value={
              domains.some((item) => item.value === current.domain)
                ? current.domain
                : domains[0]?.value || ""
            }
            onChange={(event) => update({ domain: event.target.value })}
            inputProps={{ "data-testid": "synthesis-domain-input" }}
          >
            {domains.map((item) => (
              <MenuItem key={item.value} value={item.value}>
                {item.label}
              </MenuItem>
            ))}
          </TextField>

          <TextField
            fullWidth
            size="small"
            type="number"
            label="Task count"
            disabled={disabled}
            value={current.count}
            error={countInvalid}
            helperText={
              countInvalid
                ? `Enter a whole number between ${SYNTHESIS_COUNT_MIN} and ${SYNTHESIS_COUNT_MAX}.`
                : `Between ${SYNTHESIS_COUNT_MIN} and ${SYNTHESIS_COUNT_MAX} tasks`
            }
            onChange={(event) => {
              const raw = event.target.value;
              update({ count: raw === "" ? "" : Number(raw) });
            }}
            inputProps={{
              min: SYNTHESIS_COUNT_MIN,
              max: SYNTHESIS_COUNT_MAX,
              step: 1,
              "data-testid": "synthesis-count-input",
            }}
          />
        </Stack>

        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
          <TextField
            select
            fullWidth
            size="small"
            label="Difficulty"
            disabled={disabled}
            value={current.difficulty || "mixed"}
            onChange={(event) => update({ difficulty: event.target.value })}
            inputProps={{ "data-testid": "synthesis-difficulty-input" }}
          >
            {SYNTHESIS_DIFFICULTIES.map((item) => (
              <MenuItem key={item.value} value={item.value}>
                {item.label}
              </MenuItem>
            ))}
          </TextField>

          {perturbProfiles.length > 0 && (
            <TextField
              select
              fullWidth
              size="small"
              label="Perturbation profile"
              disabled={disabled}
              value={
                perturbProfiles.some(
                  (item) => item.value === current.perturb_profile,
                )
                  ? current.perturb_profile
                  : perturbProfiles[0].value
              }
              onChange={(event) =>
                update({ perturb_profile: event.target.value })
              }
              inputProps={{ "data-testid": "synthesis-perturb-input" }}
            >
              {perturbProfiles.map((item) => (
                <MenuItem key={item.value} value={item.value}>
                  {item.label}
                </MenuItem>
              ))}
            </TextField>
          )}
        </Stack>

        {showLanguages && (
          <Autocomplete
            multiple
            size="small"
            disableCloseOnSelect
            disabled={disabled}
            options={SYNTHESIS_LANGUAGES}
            value={selectedLanguages}
            onChange={(_event, next) => {
              const codes = next.map((item) => item.value);
              update({ languages: codes.length > 0 ? codes : ["en"] });
            }}
            getOptionLabel={(option) => option.label}
            isOptionEqualToValue={(option, selected) =>
              option.value === selected.value
            }
            renderTags={(tagValue, getTagProps) =>
              tagValue.map((option, index) => {
                const { key, ...tagProps } = getTagProps({ index });
                return (
                  <Chip
                    key={key}
                    size="small"
                    variant="outlined"
                    label={option.value}
                    {...tagProps}
                  />
                );
              })
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label="Languages"
                placeholder="Select languages"
              />
            )}
          />
        )}

        {showTts && (
          <Stack spacing={0.5} data-testid="synthesis-tts-section">
            <TextField
              select
              fullWidth
              size="small"
              label="TTS provider"
              disabled={disabled}
              value={
                SYNTHESIS_TTS_PROVIDERS.some(
                  (item) => item.value === current.tts_backend,
                )
                  ? current.tts_backend
                  : "auto"
              }
              onChange={(event) => update({ tts_backend: event.target.value })}
              inputProps={{ "data-testid": "synthesis-tts-input" }}
            >
              {SYNTHESIS_TTS_PROVIDERS.map((item) => (
                <MenuItem key={item.value} value={item.value}>
                  {item.label}
                </MenuItem>
              ))}
            </TextField>
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="synthesis-tts-policy-note"
            >
              Cloud-TTS corpora default to evaluation-only under provider terms.
            </Typography>
          </Stack>
        )}
      </Stack>
    </Box>
  );
}

SynthesisFields.propTypes = {
  modality: PropTypes.string.isRequired,
  value: PropTypes.shape({
    domain: PropTypes.string,
    count: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    difficulty: PropTypes.string,
    languages: PropTypes.arrayOf(PropTypes.string),
    perturb_profile: PropTypes.string,
    tts_backend: PropTypes.string,
  }),
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};
