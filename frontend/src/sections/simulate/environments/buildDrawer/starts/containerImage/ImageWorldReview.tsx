import type { ReactNode } from "react";
import { Box, MenuItem, Select, Stack, Typography } from "@mui/material";
import { PII_ACTION_OPTIONS } from "src/api/simulate-environments/containerImageWorlds";
import { T12 } from "../../drawerStyles";
import { MONO } from "../../forms/bits/mono";
import { LooksRightToggle, WhatWeDidntReadCard } from "../containerImageBits";
import { QuietTag, StartCard } from "../startBits";
import {
  type ImageWorld,
  REVIEW_LABELS,
  type ReviewSection,
  personalDataAction,
  personalDataKey,
} from "./imageWorldRules";

const rowSx = (index: number) => ({
  px: 2,
  py: 1,
  borderTop: index ? "1px solid" : "none",
  borderColor: "divider",
});

const NAME_SX = {
  ...T12,
  fontFamily: MONO,
  fontWeight: 600,
  minWidth: 0,
  overflowWrap: "anywhere",
};

function NoneDetected({ children }: { children: ReactNode }) {
  return (
    <Typography sx={{ ...T12, color: "text.secondary", px: 2, py: 1.5 }}>
      {children}
    </Typography>
  );
}

function SuppliedTagAnd({
  supplied,
  children,
}: {
  supplied: boolean;
  children: ReactNode;
}) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      {supplied && <QuietTag>Supplied</QuietTag>}
      {children}
    </Stack>
  );
}

interface CardProps {
  world: ImageWorld;
  toggle: ReactNode;
}

function TablesCard({ world, toggle }: CardProps) {
  const supplied = world.artifact_sources?.tables === "supplied";
  return (
    <StartCard
      title={`2. Tables (${world.tables.length})`}
      subtitle={
        supplied
          ? "Supplied schema (not found in image). Generated data fills these."
          : "The schema we read. Generated data fills these."
      }
      action={<SuppliedTagAnd supplied={supplied}>{toggle}</SuppliedTagAnd>}
    >
      {world.tables.length === 0 ? (
        <NoneDetected>No tables detected.</NoneDetected>
      ) : (
        <Box>
          {world.tables.map((table, index) => {
            const columns = Array.isArray(table.columns)
              ? table.columns.length
              : Number(table.column_count ?? 0);
            const rows = Number(table.row_count ?? 0);
            return (
              <Stack
                key={table.name}
                direction={{ xs: "column", sm: "row" }}
                alignItems={{ sm: "baseline" }}
                justifyContent="space-between"
                spacing={{ xs: 0.25, sm: 1.5 }}
                sx={rowSx(index)}
              >
                <Typography
                  sx={{ ...NAME_SX, width: { sm: 220 }, flexShrink: 0 }}
                >
                  {table.name}
                </Typography>
                <Typography
                  sx={{
                    ...T12,
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                    flex: 1,
                  }}
                >
                  {`${columns} ${columns === 1 ? "column" : "columns"} · ${rows.toLocaleString()} ${rows === 1 ? "row" : "rows"} counted (not read)`}
                </Typography>
              </Stack>
            );
          })}
        </Box>
      )}
    </StartCard>
  );
}

function ToolsCard({ world, toggle }: CardProps) {
  const supplied = world.artifact_sources?.tools === "supplied";
  return (
    <StartCard
      title={`3. Tools (${world.tools.length})`}
      subtitle={
        supplied
          ? "Supplied specification (not found in image). What the API does when the agent calls it."
          : "What the API does to the world when the agent calls it."
      }
      action={<SuppliedTagAnd supplied={supplied}>{toggle}</SuppliedTagAnd>}
    >
      {world.tools.length === 0 ? (
        <NoneDetected>No tools detected.</NoneDetected>
      ) : (
        <Box>
          {world.tools.map((tool, index) => (
            <Stack
              key={tool.name || tool.label || index}
              direction={{ xs: "column", sm: "row" }}
              alignItems={{ sm: "baseline" }}
              spacing={{ xs: 0.5, sm: 1.5 }}
              sx={rowSx(index)}
            >
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.75}
                flexWrap="wrap"
                sx={{ width: { sm: 220 }, flexShrink: 0, minWidth: 0 }}
              >
                <Typography
                  sx={{
                    ...T12,
                    fontWeight: 600,
                    fontFamily: MONO,
                    overflowWrap: "anywhere",
                  }}
                >
                  {tool.name || tool.label}
                </Typography>
                <QuietTag>{tool.mutates_state ? "Writes" : "Reads"}</QuietTag>
              </Stack>
              <Typography sx={{ ...T12, color: "text.secondary", flex: 1 }}>
                {tool.effect ||
                  tool.description ||
                  (tool.mutates_state
                    ? "Writes to the world"
                    : "Reads from the world")}
              </Typography>
            </Stack>
          ))}
        </Box>
      )}
    </StartCard>
  );
}

function PersonalDataCard({
  world,
  toggle,
  disabled,
  onAction,
}: CardProps & {
  disabled: boolean;
  onAction: (columnKey: string, action: string) => void;
}) {
  const count = world.personal_data.length;
  return (
    <StartCard
      title={`4. Personal data (${count} ${count === 1 ? "column" : "columns"})`}
      subtitle="None of the image's own values reach the world."
      action={toggle}
    >
      {count === 0 ? (
        <NoneDetected>No personal data columns detected.</NoneDetected>
      ) : (
        <Box>
          {world.personal_data.map((column, index) => {
            const columnKey = personalDataKey(column);
            const kind = column.kind
              ? String(column.kind).replace(/_/g, " ")
              : "";
            return (
              <Stack
                key={columnKey}
                direction={{ xs: "column", sm: "row" }}
                alignItems={{ sm: "center" }}
                spacing={1.25}
                sx={rowSx(index)}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ flex: 1, minWidth: 0 }}
                >
                  <Typography sx={NAME_SX}>{columnKey}</Typography>
                  {kind && <QuietTag>{kind}</QuietTag>}
                </Stack>
                <Select
                  size="small"
                  value={personalDataAction(column)}
                  disabled={disabled}
                  inputProps={{ "aria-label": `Action for ${columnKey}` }}
                  onChange={(event) => onAction(columnKey, event.target.value)}
                  sx={{
                    width: { xs: "100%", sm: 230 },
                    flexShrink: 0,
                    "& .MuiSelect-select": {
                      py: 0.5,
                      px: 1,
                      minHeight: "unset",
                      ...T12,
                    },
                  }}
                >
                  {PII_ACTION_OPTIONS.map((option) => (
                    <MenuItem key={option.id} value={option.id} sx={T12}>
                      {option.label}
                    </MenuItem>
                  ))}
                </Select>
              </Stack>
            );
          })}
        </Box>
      )}
    </StartCard>
  );
}

function RelationshipsCard({ world, toggle }: CardProps) {
  return (
    <StartCard
      title={`5. Relationships (${world.relationships.length})`}
      subtitle="Generated data keeps these, so every reference resolves."
      action={toggle}
    >
      {world.relationships.length === 0 ? (
        <NoneDetected>No foreign key relationships detected.</NoneDetected>
      ) : (
        <Box>
          {world.relationships.map((link, index) => {
            const from = `${link.from_table}.${link.from_column}`;
            const to = `${link.to_table}.${link.to_column}`;
            return (
              <Box key={`${from}->${to}`} sx={rowSx(index)}>
                <Typography sx={{ ...T12, fontFamily: MONO }}>
                  {`${from} → ${to}`}
                </Typography>
              </Box>
            );
          })}
        </Box>
      )}
    </StartCard>
  );
}

/** What was read from the image, each part to be ticked before a build. */
export default function ImageWorldReview({
  world,
  disabled,
  savingSection,
  onReview,
  onPersonalDataAction,
}: {
  world: ImageWorld;
  disabled: boolean;
  savingSection: string | null;
  onReview: (section: ReviewSection, approved: boolean) => void;
  onPersonalDataAction: (columnKey: string, action: string) => void;
}) {
  const toggleFor = (section: ReviewSection) => (
    <LooksRightToggle
      sectionLabel={REVIEW_LABELS[section]}
      checked={Boolean(world.reviews[section])}
      disabled={disabled}
      loading={savingSection === section}
      onChange={(approved: boolean) => onReview(section, approved)}
    />
  );
  return (
    <>
      <TablesCard world={world} toggle={toggleFor("tables")} />
      <ToolsCard world={world} toggle={toggleFor("tools")} />
      <PersonalDataCard
        world={world}
        toggle={toggleFor("personal_data")}
        disabled={disabled}
        onAction={onPersonalDataAction}
      />
      <RelationshipsCard world={world} toggle={toggleFor("relationships")} />
      <WhatWeDidntReadCard items={world.not_read} />
    </>
  );
}
