import { useEffect, useMemo, useRef, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  Alert,
  FormControlLabel,
  Link,
  MenuItem,
  Radio,
  RadioGroup,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useChangeVersion } from "src/api/agents/agentDetail";
import {
  useSkillLabels,
  useSkillsList,
  useSkillVersions,
} from "src/api/skills";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import VersionSelect from "src/sections/skills/components/VersionSelect";
import { LABEL_PATTERN } from "src/sections/skills/constants";
import { paths } from "src/routes/paths";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import type { AgentLibrarySkill } from "./agentSkillsUtils";

interface LibrarySkillOption {
  id: string;
  name: string;
  description: string;
  latestVersion: number | null;
  labels?: Array<{ name: string; version: number; versionId?: string }>;
}

interface SkillVersionOption {
  id: string;
  number: number;
}

export interface AttachLibrarySkillDialogProps {
  open: boolean;
  onClose: () => void;
  agentId: string;
  attachedSkills: AgentLibrarySkill[];
  onSaved?: (version: {
    id: string;
    version_number: number;
    is_active?: boolean;
  }) => void;
}

function AttachLibrarySkillForm({
  onClose,
  agentId,
  attachedSkills,
  onSaved,
}: Omit<AttachLibrarySkillDialogProps, "open">) {
  const skillsQuery = useSkillsList({ page: 1, pageSize: 100 });
  const changeVersion = useChangeVersion(agentId);

  const publishedSkills: LibrarySkillOption[] = useMemo(
    () =>
      ((skillsQuery.data?.results || []) as LibrarySkillOption[]).filter(
        (item) => Number(item.latestVersion) > 0,
      ),
    [skillsQuery.data],
  );

  const attachedIds = useMemo(
    () => new Set(attachedSkills.map((item) => item.skillId)),
    [attachedSkills],
  );

  const defaultSkillId = useMemo(() => {
    const unattached = publishedSkills.find(
      (item) => !attachedIds.has(item.id),
    );
    return unattached?.id ?? publishedSkills[0]?.id ?? "";
  }, [publishedSkills, attachedIds]);

  const [skillId, setSkillId] = useState("");
  const [ruleKind, setRuleKind] = useState<"label" | "version">("label");
  const [labelChoice, setLabelChoice] = useState("production");
  const [customLabel, setCustomLabel] = useState("");
  const [pinnedVersionNumber, setPinnedVersionNumber] = useState<number | "">(
    "",
  );
  const [submitError, setSubmitError] = useState("");
  const labelInitSkillRef = useRef<string>("");

  useEffect(() => {
    if (!skillId && defaultSkillId) {
      setSkillId(defaultSkillId);
    }
  }, [skillId, defaultSkillId]);

  const labelsQuery = useSkillLabels(skillId || null);
  const versionsQuery = useSkillVersions(skillId || null, {
    page: 1,
    pageSize: 100,
  });

  const skillLabels = useMemo(
    () => (labelsQuery.data || []) as Array<{ name: string; version: number }>,
    [labelsQuery.data],
  );
  const skillVersions = useMemo(
    () => (versionsQuery.data?.results || []) as SkillVersionOption[],
    [versionsQuery.data],
  );

  useEffect(() => {
    if (!skillId || labelsQuery.isPending) return;
    if (labelInitSkillRef.current === skillId) return;
    labelInitSkillRef.current = skillId;
    if (skillLabels.some((item) => item.name === "production")) {
      setLabelChoice("production");
    } else if (skillLabels.length > 0) {
      setLabelChoice(skillLabels[0].name);
    } else {
      setLabelChoice("__custom");
      setCustomLabel("production");
    }
  }, [skillId, labelsQuery.isPending, skillLabels]);

  useEffect(() => {
    if (!skillId) return;
    if (skillVersions.length > 0 && pinnedVersionNumber === "") {
      setPinnedVersionNumber(skillVersions[0].number);
    }
  }, [skillId, skillVersions, pinnedVersionNumber]);

  const activeLabel =
    labelChoice === "__custom" ? customLabel.trim() : labelChoice.trim();
  const validLabel =
    Boolean(activeLabel) &&
    activeLabel !== "latest" &&
    LABEL_PATTERN.test(activeLabel);

  const selectedVersionObj = useMemo(
    () =>
      skillVersions.find((v) => v.number === Number(pinnedVersionNumber)) ??
      null,
    [skillVersions, pinnedVersionNumber],
  );

  const resolvedLabelVersion = useMemo(
    () =>
      skillLabels.find((item) => item.name === activeLabel)?.version ?? null,
    [skillLabels, activeLabel],
  );

  const previewText = useMemo(() => {
    if (!skillId) return "";
    if (ruleKind === "label") {
      if (!validLabel) return "";
      return resolvedLabelVersion != null
        ? `Follows ${activeLabel} · v${resolvedLabelVersion}`
        : `Follows ${activeLabel}`;
    }
    return selectedVersionObj ? `Pinned · v${selectedVersionObj.number}` : "";
  }, [
    skillId,
    ruleKind,
    validLabel,
    activeLabel,
    resolvedLabelVersion,
    selectedVersionObj,
  ]);

  const isValid =
    Boolean(skillId) &&
    !changeVersion.isPending &&
    (ruleKind === "label" ? validLabel : Boolean(selectedVersionObj?.id));

  const handleSubmit = async () => {
    if (!isValid) return;
    setSubmitError("");
    const selector =
      ruleKind === "label"
        ? { label: activeLabel }
        : { version_id: selectedVersionObj!.id };
    try {
      const response = await changeVersion.mutateAsync({
        kind: "skills",
        attach: [{ skill_id: skillId, selector }],
      });
      const version = response?.version;
      if (response?.up_to_date) {
        enqueueSnackbar("This skill is already attached with the same rule.", {
          variant: "info",
        });
      } else if (version?.version_number != null) {
        enqueueSnackbar(`Saved as v${version.version_number}.`, {
          variant: "success",
        });
      }
      if (version) {
        onSaved?.(version);
      }
      onClose();
    } catch (err) {
      setSubmitError(errorMessage(err) || "Could not attach this skill.");
    }
  };

  return (
    <ModalWrapper
      open
      title="Attach library skill"
      subTitle="Choose a published workspace skill and how this agent tracks its versions. Attaching creates a new agent version without modifying your code."
      modalWidth="560px"
      paperSx={{ maxWidth: "sm" }}
      onClose={() => {
        if (!changeVersion.isPending) onClose();
      }}
      onSubmit={handleSubmit}
      isLoading={changeVersion.isPending}
      isValid={isValid}
      actionBtnTitle="Attach skill"
    >
      <Stack spacing={2} sx={{ minWidth: 0 }}>
        {submitError && <Alert severity="error">{submitError}</Alert>}
        {skillsQuery.isPending && (
          <ContentSkeleton
            variant="rows"
            rows={3}
            label="Loading workspace skills"
          />
        )}
        {skillsQuery.isError && (
          <ErrorState
            title="Could not load workspace skills"
            onRetry={skillsQuery.refetch}
          />
        )}
        {!skillsQuery.isPending &&
          !skillsQuery.isError &&
          publishedSkills.length === 0 && (
            <Alert severity="info">
              No published skills in this workspace yet.{" "}
              <Link component={RouterLink} to={paths.dashboard.skills.root}>
                Open Skills library
              </Link>{" "}
              to create and publish one first.
            </Alert>
          )}
        {!skillsQuery.isPending &&
          !skillsQuery.isError &&
          publishedSkills.length > 0 && (
            <>
              <TextField
                select
                fullWidth
                size="small"
                label="Skill"
                value={skillId}
                disabled={changeVersion.isPending}
                onChange={(event) => {
                  setSkillId(event.target.value);
                  setPinnedVersionNumber("");
                  setSubmitError("");
                }}
              >
                {publishedSkills.map((item) => (
                  <MenuItem key={item.id} value={item.id}>
                    <Stack sx={{ minWidth: 0 }}>
                      <Typography sx={{ typography: "s1" }}>
                        {item.name}
                        {attachedIds.has(item.id) ? " · Attached" : ""}
                      </Typography>
                      {item.description && (
                        <Typography
                          sx={{ typography: "s3", color: "text.secondary" }}
                          noWrap
                        >
                          {item.description}
                        </Typography>
                      )}
                    </Stack>
                  </MenuItem>
                ))}
              </TextField>

              <Stack spacing={1}>
                <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                  Update rule
                </Typography>
                <RadioGroup
                  row
                  aria-label="Update rule"
                  value={ruleKind}
                  onChange={(event) => {
                    setRuleKind(event.target.value as "label" | "version");
                    setSubmitError("");
                  }}
                >
                  <FormControlLabel
                    value="label"
                    control={<Radio size="small" />}
                    label="Follows a label"
                    disabled={changeVersion.isPending}
                  />
                  <FormControlLabel
                    value="version"
                    control={<Radio size="small" />}
                    label="Pinned version"
                    disabled={changeVersion.isPending}
                  />
                </RadioGroup>
              </Stack>

              {ruleKind === "label" ? (
                <Stack spacing={1.5}>
                  <TextField
                    select
                    fullWidth
                    size="small"
                    label="Label"
                    value={labelChoice}
                    disabled={changeVersion.isPending || labelsQuery.isPending}
                    onChange={(event) => {
                      setLabelChoice(event.target.value);
                      setSubmitError("");
                    }}
                    helperText="When this label moves in Skills, this agent version resolves to the new skill version."
                  >
                    {skillLabels.map((item) => (
                      <MenuItem key={item.name} value={item.name}>
                        {item.name} · v{item.version}
                      </MenuItem>
                    ))}
                    <MenuItem value="__custom">Custom label…</MenuItem>
                  </TextField>
                  {labelChoice === "__custom" && (
                    <TextField
                      fullWidth
                      size="small"
                      label="Custom label name"
                      value={customLabel}
                      disabled={changeVersion.isPending}
                      onChange={(event) => {
                        setCustomLabel(event.target.value);
                        setSubmitError("");
                      }}
                      error={Boolean(customLabel) && !validLabel}
                      helperText={
                        Boolean(customLabel) && !validLabel
                          ? "Use lowercase letters, numbers or hyphens. ‘latest’ is reserved."
                          : "Example: production or staging"
                      }
                    />
                  )}
                </Stack>
              ) : (
                <Stack spacing={1}>
                  <VersionSelect
                    skillId={skillId}
                    value={pinnedVersionNumber}
                    onChange={(val: number | string) => {
                      setPinnedVersionNumber(
                        typeof val === "number" ? val : Number(val),
                      );
                      setSubmitError("");
                    }}
                    includeLabels={false}
                    annotate
                    label="Version"
                  />
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    Stays on this exact skill version even when labels move.
                  </Typography>
                </Stack>
              )}

              {previewText && (
                <Alert severity="info">
                  Attachment preview: <strong>{previewText}</strong>
                </Alert>
              )}
            </>
          )}
      </Stack>
    </ModalWrapper>
  );
}

export default function AttachLibrarySkillDialog({
  open,
  ...props
}: AttachLibrarySkillDialogProps) {
  return open ? <AttachLibrarySkillForm {...props} /> : null;
}
