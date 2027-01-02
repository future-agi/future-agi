import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import Section from "src/components/section";
import { useCanManageDeployments } from "src/sections/omega/code/manageRole";

import DeployIcon from "../components/DeployIcon";
import { deleteFailureOf } from "../lib/holdState";
import {
  ASK_AN_ADMIN,
  DELETE_CONSEQUENCE,
  manageActions,
} from "./manage/manageActions";
import ManageDialog from "./manage/ManageDialog";

const CARDS = [
  {
    title: "Pause or restart",
    testId: "settings-run",
    text: "Pause shuts the agent down until you start it again, and keeps its settings, revisions and stored runs. Restart starts the same revision afresh.",
    // Nobody knows what is left of it.
    textAfterDelete:
      "Pause shuts the agent down until you start it again. Restart starts the same revision afresh.",
    kinds: ["pause", "start", "resume", "restart"],
  },
  {
    title: "Access token",
    testId: "settings-token",
    text: "Programs send it with every call. It is shown only once, when it is made. If it is lost, or somebody else has seen it, make a new one.",
    kinds: ["token"],
  },
  {
    title: "Delete",
    testId: "settings-delete",
    text: DELETE_CONSEQUENCE,
    kinds: ["delete"],
  },
];

/** One action, and why it cannot be used now (also the button's description). */
function Action({ action, allowed, onOpen }) {
  const reasonId = useId();
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        gap: 0.5,
      }}
    >
      <Button
        size="small"
        variant="outlined"
        color={action.danger ? "error" : "inherit"}
        disabled={!allowed || Boolean(action.reason)}
        aria-describedby={action.reason ? reasonId : undefined}
        onClick={() => onOpen(action.kind)}
        startIcon={<DeployIcon name={action.icon} size={15} />}
        data-testid={`action-${action.kind}`}
      >
        {action.label}
      </Button>
      {allowed && action.reason && (
        <Typography id={reasonId} typography="s3" color="text.secondary">
          {action.reason}
        </Typography>
      )}
    </Box>
  );
}

Action.propTypes = {
  action: PropTypes.object.isRequired,
  allowed: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
};

/** Settings tab: what an owner or admin can do with the whole deployment. */
export default function SettingsTab({ deployment, onDeleted }) {
  const canManage = useCanManageDeployments();
  const [kind, setKind] = useState(null);
  const actions = manageActions(deployment);
  return (
    <Box
      data-testid="settings-manage"
      sx={{ display: "flex", flexDirection: "column", gap: 2, mt: 2.5 }}
    >
      {!canManage && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="manage-role-note"
        >
          {ASK_AN_ADMIN}
        </Typography>
      )}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "repeat(3, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        {CARDS.map((card) => (
          <Section
            key={card.testId}
            variant="panel"
            title={card.title}
            data-testid={card.testId}
          >
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
              <Typography typography="s2" color="text.secondary">
                {(deleteFailureOf(deployment) && card.textAfterDelete) ||
                  card.text}
              </Typography>
              <Box
                sx={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "flex-start",
                  gap: 1,
                }}
              >
                {actions
                  .filter((action) => card.kinds.includes(action.kind))
                  .map((action) => (
                    <Action
                      key={action.kind}
                      action={action}
                      allowed={canManage}
                      onOpen={setKind}
                    />
                  ))}
              </Box>
            </Box>
          </Section>
        ))}
      </Box>
      <ManageDialog
        kind={kind}
        deployment={deployment}
        onClose={() => setKind(null)}
        onDeleted={onDeleted}
      />
    </Box>
  );
}

SettingsTab.propTypes = {
  deployment: PropTypes.object.isRequired,
  onDeleted: PropTypes.func,
};
