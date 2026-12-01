import PropTypes from "prop-types";
import { useCallback, useEffect, useRef, useState } from "react";
import { Controller, useForm, useFormContext } from "react-hook-form";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import FormProvider from "src/components/hook-form";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import { useAgentDetail, useAgentVersion } from "src/api/agents/agentDetail";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { useDebounce } from "src/hooks/use-debounce";
import AgentVersionSelect from "src/sections/agent-playground/connected/detail/AgentVersionSelect";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import { CONNECT_AGENT_PATH } from "src/sections/agent-playground/agentsTabs";
import SideDrawer from "../../components/SideDrawer";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import UiOnlyFlag from "../../components/UiOnlyFlag";
import { AgentRow } from "../../buildDrawer/starts/AgentPicker";
import {
  BTN_SX,
  PANEL_SX,
  T12,
  T13,
  T14,
} from "../../buildDrawer/drawerStyles";

const TYPE_WORD = { voice: "voice", text: "chat" };

function Header({ title, subtitle, onClose }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 2.5,
        py: 1.75,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Box flex={1} minWidth={0}>
        <Stack direction="row" alignItems="center" spacing={1}>
          <Typography noWrap sx={{ ...T14, fontWeight: 600 }}>
            {title}
          </Typography>
          <UiOnlyFlag feature="connectAgent" />
        </Stack>
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          {subtitle}
        </Typography>
      </Box>
      <IconButton
        aria-label="Close"
        size="small"
        onClick={onClose}
        sx={{ color: "text.secondary" }}
      >
        <Iconify icon="solar:close-linear" width={18} />
      </IconButton>
    </Stack>
  );
}
Header.propTypes = {
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string,
  onClose: PropTypes.func.isRequired,
};

// Where an agent comes from, how many versions it has and where it's used.
const metaOf = (agent) =>
  [
    agent.source && sourceLabel(agent.source),
    agent.versionCount != null &&
      `${agent.versionCount} version${agent.versionCount === 1 ? "" : "s"}`,
    agent.environments?.length &&
      `used in ${agent.environments.map((e) => e.name).join(", ")}`,
  ]
    .filter(Boolean)
    .join(" · ");

// Above this many agents of the type, the list gets a search box.
const SEARCH_FROM = 6;
// How many agents of the type the list shows; search finds the rest.
const PAGE_SIZE = 25;

const skeletonSx = { "& .MuiSkeleton-root": { bgcolor: "divider" } };

// The version to test: the agent's versions a page at a time, the one in
// production picked first.
function VersionField({ agent }) {
  const { control, getValues, setValue } = useFormContext();
  const detail = useAgentDetail(agent.id);
  const activeVersionId = detail.data?.activeVersionId;
  useEffect(() => {
    if (activeVersionId && !getValues("versionId"))
      setValue("versionId", activeVersionId);
  }, [activeVersionId, getValues, setValue]);
  return (
    <Stack spacing={0.75} alignItems="flex-start">
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        Version to test
      </Typography>
      {detail.isError ? (
        <Typography sx={{ ...T12, color: "error.main" }}>
          Couldn&apos;t load this agent&apos;s versions.
        </Typography>
      ) : (
        <Controller
          name="versionId"
          control={control}
          render={({ field }) => (
            <AgentVersionSelect
              agentId={agent.id}
              value={field.value}
              onChange={field.onChange}
            />
          )}
        />
      )}
    </Stack>
  );
}
VersionField.propTypes = { agent: PropTypes.object.isRequired };

/* First a way to connect a new agent, on the Agents page's own connect flow,
   then the agents already connected to pick from, with the version to test.
   Mounted only while the drawer is open, so the list loads then. The server
   filters by type and searches by name. */
function PickAgent({ modality, picked, onPick }) {
  const word = TYPE_WORD[modality];
  const reduce = usePrefersReducedMotion();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const [query, setQuery] = useState("");
  const search = useDebounce(query.trim(), 300);
  const { data, isLoading } = useConnectedAgents({
    page: 0,
    pageSize: PAGE_SIZE,
    search,
    filters: { agent_type: [modality] },
  });
  const agents = data?.items ?? [];
  const total = data?.total ?? 0;
  // The new agent comes back here, picked, once it's saved.
  const connectNew = () =>
    navigate(
      `${CONNECT_AGENT_PATH}?${new URLSearchParams({ returnTo: pathname })}`,
    );
  return (
    <Stack spacing={2.5}>
      <Box>
        <Typography sx={{ ...T13, fontWeight: 600 }}>
          {`Connect a new ${word} agent`}
        </Typography>
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25, mb: 1 }}>
          From wherever it runs. Once it&apos;s saved, you come back here with
          it connected.
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={connectNew}
          startIcon={<Iconify icon="solar:link-circle-linear" width={16} />}
          sx={BTN_SX}
        >
          {`Connect a ${word} agent`}
        </Button>
      </Box>
      <Box sx={{ pt: 2, borderTop: "1px solid", borderColor: "divider" }}>
        <Typography sx={{ ...T13, fontWeight: 600, mb: 0.75 }}>
          Or pick one you&apos;ve connected
        </Typography>
        {(query || total > SEARCH_FROM) && (
          <FormSearchField
            size="small"
            placeholder={`Search ${word} agents`}
            searchQuery={query}
            onChange={(event) => setQuery(event.target.value)}
            sx={{ mb: 1, width: "100%" }}
          />
        )}
        {isLoading ? (
          <Box sx={{ ...PANEL_SX, ...skeletonSx }}>
            {[0, 1, 2].map((i) => (
              <Stack
                key={i}
                spacing={0.5}
                sx={{
                  px: 1.5,
                  py: 1,
                  borderTop: i ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <Skeleton width="40%" height={16} />
                <Skeleton width="65%" height={14} />
              </Stack>
            ))}
          </Box>
        ) : agents.length ? (
          <Box
            role="radiogroup"
            aria-label={`Connected ${word} agents`}
            sx={PANEL_SX}
          >
            {agents.map((a, i) => (
              <AgentRow
                key={a.id}
                agent={a}
                divider={i > 0}
                selected={a.id === picked?.id}
                onClick={() => onPick(a)}
                meta={metaOf(a)}
              />
            ))}
          </Box>
        ) : (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {query ? "No agents match." : `No ${word} agents connected yet.`}
          </Typography>
        )}
        {total > agents.length && (
          <Typography sx={{ ...T12, color: "text.secondary", mt: 1 }}>
            {`Showing ${agents.length} of ${total}. Search to find the rest.`}
          </Typography>
        )}
        <Collapse in={!!picked} timeout={reduce ? 0 : "auto"} unmountOnExit>
          {picked && (
            <Box sx={{ pt: 2 }}>
              <VersionField key={picked.id} agent={picked} />
            </Box>
          )}
        </Collapse>
      </Box>
    </Stack>
  );
}
PickAgent.propTypes = {
  modality: PropTypes.oneOf(["voice", "text"]).isRequired,
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
};

// The form's values for a pick kept from before, or an empty pick.
const formFrom = (current) => ({
  agent: current
    ? { id: current.agentId, name: current.name, source: current.source }
    : null,
  versionId: current?.versionId || "",
});

/**
 * Connect agent on an environment built from a design: connect a new agent on
 * the Agents page (it comes back connected), or pick a connected one and the
 * version to test. Picking isn't sent anywhere yet.
 */
export default function ConnectAgentDrawer({
  open,
  env,
  current = null,
  incomingAgentId = null,
  onOpenIncoming,
  onClose,
  onPick,
}) {
  const modality =
    (env?.agentType || env?.surface) === "voice" ? "voice" : "text";
  const word = TYPE_WORD[modality];
  const methods = useForm({ defaultValues: formFrom(current) });
  const { watch, getValues, reset } = methods;
  // An agent just connected on the Agents page: connected straight away when
  // it's this environment's type with a version saved, otherwise the drawer
  // opens on it and says why. Handled once per agent.
  const incoming = useAgentDetail(incomingAgentId);
  const incomingVersion = useAgentVersion(
    incoming.data?.id ?? null,
    incoming.data?.activeVersionId ?? null,
  );
  const handled = useRef(null);
  const pending = useRef(null);
  const [notice, setNotice] = useState("");
  useEffect(() => {
    const a = incoming.data;
    if (!a || handled.current === a.id) return;
    const sameType = !a.agentType || a.agentType === modality;
    if (sameType && a.activeVersionId && incomingVersion.isLoading) return;
    handled.current = a.id;
    if (sameType && incomingVersion.data) {
      onPick({
        agentId: a.id,
        name: a.name,
        versionId: a.activeVersionId,
        versionLabel: incomingVersion.data.label,
        source: a.source ?? null,
      });
      return;
    }
    if (sameType)
      pending.current = {
        agent: { id: a.id, name: a.name, source: a.source },
        versionId: "",
      };
    setNotice(
      sameType
        ? `${a.name} has no version saved yet. Pick its version once it has one.`
        : `${a.name} is a ${TYPE_WORD[a.agentType] || a.agentType} agent; this environment tests a ${word} agent.`,
    );
    onOpenIncoming?.();
  }, [
    incoming.data,
    incomingVersion.data,
    incomingVersion.isLoading,
    modality,
    word,
    onPick,
    onOpenIncoming,
  ]);
  // Opening starts from the pick already made, or the agent that just came back.
  useEffect(() => {
    if (!open) return;
    reset(pending.current || formFrom(current));
    pending.current = null;
  }, [open, current, reset]);
  const picked = watch("agent");
  const versionId = watch("versionId");
  const version = useAgentVersion(picked?.id ?? null, versionId || null);
  const setPicked = useCallback(
    (agent) => {
      if (getValues("agent")?.id === agent.id) return;
      reset({ agent, versionId: "" });
    },
    [getValues, reset],
  );
  const ready = !!picked && !!versionId && !!version.data && !version.isError;
  const submit = () =>
    onPick({
      agentId: picked.id,
      name: picked.name,
      versionId,
      versionLabel: version.data.label,
      source: picked.source ?? null,
    });

  return (
    <SideDrawer open={open} onClose={onClose} width={560} hideClose>
      <Stack sx={{ height: "100%", minHeight: 0 }}>
        <Header
          title="Connect your agent"
          subtitle={`This is a ${word} environment, so it tests a ${word} agent.`}
          onClose={onClose}
        />
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          {notice && (
            <Typography sx={{ ...T12, color: "text.secondary", mb: 2 }}>
              {notice}
            </Typography>
          )}
          {/* Enter in the search box must not submit the page. */}
          <FormProvider
            methods={methods}
            onSubmit={(event) => event.preventDefault()}
          >
            <PickAgent modality={modality} picked={picked} onPick={setPicked} />
          </FormProvider>
        </Box>
        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Button size="small" color="inherit" onClick={onClose} sx={BTN_SX}>
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!ready}
            onClick={submit}
            sx={BTN_SX}
          >
            {picked ? `Use ${picked.name} here` : "Pick an agent"}
          </Button>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}
ConnectAgentDrawer.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.shape({
    agentType: PropTypes.string,
    surface: PropTypes.string,
  }),
  // The pick made before, so Change opens on it.
  current: PropTypes.object,
  // An agent just connected on the Agents page.
  incomingAgentId: PropTypes.string,
  // Asks the page to open the drawer when that agent can't be used as is.
  onOpenIncoming: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  // ({ agentId, name, versionId, versionLabel, source }) the pick.
  onPick: PropTypes.func.isRequired,
};
