import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SectionCard from "../../components/SectionCard";
import { Label } from "./ContractPart";
import ContractListCard from "./ContractListCard";
import ContractEditDialog from "./ContractEditDialog";
import WorkersCard from "./WorkersCard";
import useContractEdits from "./useContractEdits";
import { CONTRACT_COPY, CONTRACT_LISTS_COPY } from "./contract.constants";

const EC = CONTRACT_COPY.endConditions;
const KIND = { rule: "rule", useCase: "use_case", objective: "objective" };

function durationLabel(seconds) {
  if (seconds >= 60 && seconds % 60 === 0) {
    const minutes = seconds / 60;
    return `${minutes} ${minutes === 1 ? "minute" : "minutes"}`;
  }
  return `${seconds} ${seconds === 1 ? "second" : "seconds"}`;
}

function realEpisode(env) {
  const ec = env?.endConditions;
  if (!ec) return null;
  const cutOff = [
    ec.max_turns != null && {
      when: EC.turns(ec.max_turns),
      note: EC.turnsNote,
    },
    ec.max_duration_seconds != null && {
      when: durationLabel(ec.max_duration_seconds),
      note: EC.durationNote,
    },
  ].filter(Boolean);
  const reasonRows = (reasons) =>
    (reasons || []).map((reason) => ({ when: reason, note: "" }));
  return {
    ends: reasonRows(ec.terminate_reasons ?? ec.ended_reasons),
    cutOff: [...reasonRows(ec.truncate_reasons), ...cutOff],
    seed: ec.seed
      ? {
          title: EC.seedTitle,
          note: EC.seedNote(ec.seed.value, ec.seed.controls || []),
        }
      : null,
    clock: {
      mode: EC.clockMode[ec.clock] || ec.clock || "-",
      note: EC.clockNote[ec.clock] || EC.clockNoteDefault,
    },
  };
}

export default function RlContractPanel({
  env,
  backed = false,
  locked = false,
  chat = null,
  scenarios = [],
  coverageReady = true,
  onGo,
}) {
  const edits = useContractEdits({ env, chat, locked });
  const [editing, setEditing] = useState(null);
  const episode = realEpisode(env);
  const rules = (env?.rules || []).map(String).filter(Boolean);
  const useCases = (env?.useCases || []).map(String).filter(Boolean);

  const showActions = edits.editable;
  const { blockedReason } = edits;
  const coverageOf = (text) => {
    const subGoal = (env?.ruleDetails || []).find(
      (detail) => detail?.text === text,
    )?.sub_goal;
    if (!subGoal) return { subGoals: 0, scenarios: 0 };
    return {
      subGoals: 1,
      scenarios: scenarios.filter((row) =>
        (row?.subTasks || []).some((task) => task.id === subGoal),
      ).length,
    };
  };
  const open = (target, op) => (index, text) => {
    edits.reset();
    setEditing({ target, op, index, text: text ?? "" });
  };

  // `key` is the row's text as the API sent it; `handEdit` sends only the keys the kind and op take.
  const confirm = (next) => {
    const { target, op, text } = editing;
    edits.submit(
      { kind: KIND[target], op, key: text, text: next },
      { onSuccess: () => setEditing(null) },
    );
  };

  return (
    <Box sx={{ p: 2 }}>
      {env?.contractReady && (
        <ContractListCard
          list={CONTRACT_LISTS_COPY.objective}
          items={[env?.objective || ""]}
          showActions={showActions}
          blockedReason={blockedReason}
          onEdit={open("objective", "edit")}
          sx={{ mb: 2 }}
        />
      )}

      {(rules.length > 0 || showActions) && (
        <ContractListCard
          list={CONTRACT_LISTS_COPY.rules}
          items={rules}
          coverageOf={coverageReady ? coverageOf : undefined}
          onGo={onGo}
          showActions={showActions}
          blockedReason={blockedReason}
          onAdd={() => open("rule", "add")()}
          onEdit={open("rule", "edit")}
          onRemove={open("rule", "remove")}
          sx={{ mb: 2 }}
        />
      )}

      {(useCases.length > 0 || showActions) && (
        <ContractListCard
          list={CONTRACT_LISTS_COPY.useCases}
          items={useCases}
          showActions={showActions}
          blockedReason={blockedReason}
          onAdd={() => open("useCase", "add")()}
          onEdit={open("useCase", "edit")}
          onRemove={open("useCase", "remove")}
          sx={{ mb: 2 }}
        />
      )}

      {env?.workers?.length > 0 && (
        <WorkersCard workers={env.workers} sx={{ mb: 2 }} />
      )}

      <SectionCard roomy title={EC.title} subtitle={EC.subtitle} sx={{ mb: 2 }}>
        {!episode ? (
          <Box sx={{ px: 2.5, py: 1.75 }}>
            <Typography sx={{ typography: "s1", fontWeight: 500 }}>
              {EC.notAuthored}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {backed ? EC.notAuthoredBuilt : EC.notAuthoredUnbuilt}
            </Typography>
          </Box>
        ) : (
          <>
            <Box
              sx={{
                display: "grid",
                gap: "1px",
                gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" },
                bgcolor: "action.selected",
              }}
            >
              <EndingColumn
                label={EC.endsLabel}
                blurb={EC.endsBlurb}
                rows={episode.ends}
                none={EC.endsNone}
              />
              <EndingColumn
                label={EC.cutLabel}
                blurb={EC.cutBlurb}
                rows={episode.cutOff}
                none={EC.cutNone}
              />
            </Box>
            <FooterRow
              icon="solar:clock-circle-linear"
              title={EC.timeLabel(episode.clock.mode)}
              note={episode.clock.note}
            />
            {episode.seed && (
              <FooterRow
                icon="solar:dice-linear"
                title={episode.seed.title}
                note={episode.seed.note}
              />
            )}
          </>
        )}
      </SectionCard>

      {editing && (
        <ContractEditDialog
          edit={editing}
          onClose={() => setEditing(null)}
          onConfirm={confirm}
          pending={edits.pending}
          error={edits.error}
        />
      )}
    </Box>
  );
}

function FooterRow({ icon, title, note }) {
  return (
    <Stack
      direction="row"
      spacing={1.75}
      alignItems="flex-start"
      sx={{ px: 2.5, py: 1.75, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Iconify
        icon={icon}
        width={14}
        sx={{ color: "text.tertiary", flexShrink: 0, mt: "1px" }}
      />
      <Box minWidth={0}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {note}
        </Typography>
      </Box>
    </Stack>
  );
}

FooterRow.propTypes = {
  icon: PropTypes.string.isRequired,
  title: PropTypes.string.isRequired,
  note: PropTypes.string.isRequired,
};

function EndingColumn({ label, blurb, rows, none }) {
  return (
    <Box sx={{ p: 2.5, bgcolor: "background.paper" }}>
      <Label>{label}</Label>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1.25 }}>
        {blurb}
      </Typography>
      {rows.length === 0 ? (
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {none}
        </Typography>
      ) : (
        <Stack spacing={1}>
          {rows.map((row) => (
            <Box key={row.when}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {row.when}
              </Typography>
              {row.note && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {row.note}
                </Typography>
              )}
            </Box>
          ))}
        </Stack>
      )}
    </Box>
  );
}

EndingColumn.propTypes = {
  label: PropTypes.string.isRequired,
  blurb: PropTypes.string.isRequired,
  rows: PropTypes.arrayOf(
    PropTypes.shape({ when: PropTypes.string, note: PropTypes.string }),
  ).isRequired,
  none: PropTypes.string.isRequired,
};

RlContractPanel.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    contractReady: PropTypes.bool,
    objective: PropTypes.string,
    rules: PropTypes.arrayOf(PropTypes.string),
    useCases: PropTypes.arrayOf(PropTypes.string),
    ruleDetails: PropTypes.arrayOf(PropTypes.object),
    useCaseDetails: PropTypes.arrayOf(PropTypes.object),
    subGoals: PropTypes.arrayOf(PropTypes.object),
    workers: PropTypes.arrayOf(PropTypes.object),
    endConditions: PropTypes.shape({
      max_turns: PropTypes.number,
      max_duration_seconds: PropTypes.number,
      clock: PropTypes.string,
      ended_reasons: PropTypes.arrayOf(PropTypes.string),
      terminate_reasons: PropTypes.arrayOf(PropTypes.string),
      truncate_reasons: PropTypes.arrayOf(PropTypes.string),
      seed: PropTypes.shape({
        value: PropTypes.string,
        controls: PropTypes.arrayOf(PropTypes.string),
      }),
    }),
  }).isRequired,
  backed: PropTypes.bool,
  locked: PropTypes.bool,
  scenarios: PropTypes.arrayOf(PropTypes.object),
  coverageReady: PropTypes.bool,
  onGo: PropTypes.func,
  chat: PropTypes.shape({
    send: PropTypes.func,
    busy: PropTypes.bool,
    live: PropTypes.bool,
  }),
};
