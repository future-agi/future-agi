import { Stack, Typography } from "@mui/material";
import { T12, T13 } from "../../drawerStyles";
import { StartCard } from "../startBits";
import CardRow from "./CardRow";
import { seededTablesOf } from "./readyWorldText";
import type { ReadyWorld } from "./readyWorld.types";

/** Every table, tool, rule and app of a world. */
export default function WorldDetails({ world }: { world: ReadyWorld }) {
  const tables = seededTablesOf(world);
  return (
    <Stack spacing={2}>
      {tables.length > 0 && (
        <StartCard
          title="Seeded records"
          subtitle="Synthetic. The world never touches production."
        >
          {tables.map(([table, count]) => (
            <CardRow key={table} label={table.replace(/_/g, " ")}>
              {count.toLocaleString()}
            </CardRow>
          ))}
        </StartCard>
      )}
      {world.toolList.length > 0 && (
        <StartCard title="Tools">
          {world.toolList.map((tool) => (
            <CardRow
              key={tool.name}
              label={tool.mutates_state ? "Changes" : "Reads"}
            >
              <Typography
                component="span"
                sx={{ ...T13, fontFamily: "monospace" }}
              >
                {tool.name}
              </Typography>
              {tool.description && (
                <Typography sx={{ ...T12, color: "text.secondary" }}>
                  {tool.description}
                </Typography>
              )}
            </CardRow>
          ))}
        </StartCard>
      )}
      {world.rules.length > 0 && (
        <StartCard title="Rules the agent is graded on">
          {world.rules.map((rule) => (
            <CardRow key={rule.id} label={rule.id.replace(/_/g, " ")}>
              {rule.text}
            </CardRow>
          ))}
        </StartCard>
      )}
      {world.apps.map((app) => (
        <StartCard key={app.capability} title={app.label} subtitle={app.server}>
          <CardRow label="Tools">{app.tools.join(", ")}</CardRow>
          <CardRow label="Records">{app.records.toLocaleString()}</CardRow>
        </StartCard>
      ))}
    </Stack>
  );
}
