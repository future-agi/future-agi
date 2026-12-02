import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Controller, useForm, useFormContext } from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  Collapse,
  Fade,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import FormProvider from "src/components/hook-form";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { useAgentDetail, useAgentVersion } from "src/api/agents/agentDetail";
import AgentVersionSelect from "src/sections/agent-playground/connected/detail/AgentVersionSelect";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import UiOnlyFlag from "../../components/UiOnlyFlag";
import { AgentRow } from "../../buildDrawer/starts/AgentPicker";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { useDebounce } from "src/hooks/use-debounce";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import ConnectSection from "../../buildDrawer/ConnectSection";
import { connectItemsFor } from "../../buildDrawer/buildDrawerCatalog";
import useConnectWays from "../../buildDrawer/useConnectWays";
import {
  ConnectModeContext,
  ConnectNewAgentContext,
  connectTitleFor,
} from "../../buildDrawer/connectNewAgent";
import { FORMS_BY_PANEL } from "../../buildDrawer/forms/formsByPanel";
import HostedForm from "../../buildDrawer/forms/HostedForm";
import LiveKitForm from "../../buildDrawer/forms/LiveKitForm";
import PhoneForm from "../../buildDrawer/forms/PhoneForm";
import {
  BTN_SX,
  PANEL_SX,
  T12,
  T13,
  T14,
} from "../../buildDrawer/drawerStyles";

const TYPE_WORD = { voice: "voice", text: "chat" };
// Hosted, LiveKit and phone use the forms that can finish a connect; the
// build drawer's own ones only build.
const CONNECT_FORMS = {
  ...FORMS_BY_PANEL,
  hosted: HostedForm,
  livekit: LiveKitForm,
  phone: PhoneForm,
};

function Header({ title, subtitle, onBack, onClose }) {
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
      {onBack && (
        <IconButton
          aria-label="Back"
          size="small"
          onClick={onBack}
          sx={{ color: "text.secondary" }}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={18} />
        </IconButton>
      )}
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
  onBack: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};

// Where an agent comes from, how many versions it has and where it's used.
const metaOf = (agent) =>
  [
    agent.source && sourceLabel(agent.source),
    agent.versionCount != null
      ? `${agent.versionCount} version${agent.versionCount === 1 ? "" : "s"}`
      : agent.latestLabel,
    agent.environments?.length &&
      `used in ${agent.environments.map((e) => e.name).join(", ")}`,
  ]
    .filter(Boolean)
    .join(" · ");

// Above this many agents of the type, the list gets a search box.
const SEARCH_FROM = 6;

const skeletonSx = { "& .MuiSkeleton-root": { bgcolor: "divider" } };

// The version to test: the agent's versions a page at a time, the one in
// production picked first. A sample agent has no versions.
function VersionField({ agent }) {
  const { control, getValues, setValue } = useFormContext();
  const detail = useAgentDetail(agent.sample ? null : agent.id);
  const activeVersionId = detail.data?.activeVersionId;
  useEffect(() => {
    if (activeVersionId && !getValues("versionId"))
      setValue("versionId", activeVersionId);
  }, [activeVersionId, getValues, setValue]);
  if (agent.sample)
    return (
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        {`Version to test: ${agent.latestLabel || "latest"}`}
      </Typography>
    );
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

// How many agents of the type the list shows; search finds the rest.
const PAGE_SIZE = 25;

/* First a way to connect a new agent of the environment's type, then the ones
   already connected to pick from, with the version to test. Mounted only
   while the drawer is open, so the list loads then. The server filters by type
   and searches by name. */
function PickAgent({ modality, samples, picked, onPick, onConnectNew }) {
  const word = TYPE_WORD[modality];
  const reduce = usePrefersReducedMotion();
  const [query, setQuery] = useState("");
  const search = useDebounce(query.trim(), 300);
  const { data, isLoading } = useConnectedAgents({
    page: 0,
    pageSize: PAGE_SIZE,
    search,
    filters: { agent_type: [modality] },
  });
  const listed = data?.items ?? [];
  const total = data?.total ?? 0;
  // Agents connected here are in this browser only, so they're matched here.
  const local = samples.filter(
    (s) => !search || s.name.toLowerCase().includes(search.toLowerCase()),
  );
  const agents = [
    ...local,
    ...listed.filter((a) => !local.some((s) => s.id === a.id)),
  ];
  const shown = agents;
  return (
    <Stack spacing={2.5}>
      <Box>
        <Typography sx={{ ...T13, fontWeight: 600 }}>
          {`Connect a new ${word} agent`}
        </Typography>
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25, mb: 1 }}>
          From a repository, an endpoint, a framework or a hosted platform,
          wherever it runs.
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onConnectNew}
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
        ) : shown.length ? (
          <Box
            role="radiogroup"
            aria-label={`Connected ${word} agents`}
            sx={PANEL_SX}
          >
            {shown.map((a, i) => (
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
        {total > listed.length && (
          <Typography sx={{ ...T12, color: "text.secondary", mt: 1 }}>
            {`Showing ${listed.length} of ${total}. Search to find the rest.`}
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
  samples: PropTypes.array.isRequired,
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
  onConnectNew: PropTypes.func.isRequired,
};

// The form's values for a pick kept from before, or an empty pick.
const formFrom = (current) => ({
  agent: current
    ? {
        id: current.agentId,
        name: current.name,
        source: current.source,
        sample: current.sample,
        latestLabel: current.versionLabel,
      }
    : null,
  versionId: current?.versionId || "",
});

/**
 * Connect agent on an environment built from a design: connect a new agent of
 * its type in a second drawer offering only the ways that bring one, or pick a
 * connected one and the version to test. A new agent is connected straight
 * away, as a sample agent as in Build environment; nothing is sent anywhere yet.
 */
export default function ConnectAgentDrawer({
  open,
  env,
  current = null,
  onClose,
  onPick,
}) {
  const reduce = usePrefersReducedMotion();
  const modality =
    (env?.agentType || env?.surface) === "voice" ? "voice" : "text";
  const word = TYPE_WORD[modality];
  // The same ways as Build environment: no code ones while agent reading is off.
  const ways = useConnectWays();
  const [samples, setSamples] = useState([]);
  const methods = useForm({ defaultValues: formFrom(current) });
  const { watch, getValues, reset } = methods;
  // Opening again starts from the pick already made.
  useEffect(() => {
    if (open) reset(formFrom(current));
  }, [open, current, reset]);
  const picked = watch("agent");
  const versionId = watch("versionId");
  const version = useAgentVersion(
    picked && !picked.sample ? picked.id : null,
    versionId || null,
  );
  const setPicked = useCallback(
    (agent) => {
      if (getValues("agent")?.id === agent.id) return;
      reset({ agent, versionId: "" });
    },
    [getValues, reset],
  );
  const ready =
    !!picked &&
    (picked.sample || (!!versionId && !!version.data && !version.isError));
  const submit = () =>
    onPick({
      agentId: picked.id,
      name: picked.name,
      versionId: picked.sample ? null : versionId,
      versionLabel: picked.sample ? picked.latestLabel : version.data.label,
      source: picked.source ?? null,
      sample: Boolean(picked.sample),
    });
  // { onConnected, item? } while the second drawer is open.
  const [connecting, setConnecting] = useState(null);

  const requestConnect = useCallback(
    ({ onConnected }) => setConnecting({ onConnected }),
    [],
  );
  const connectApi = useMemo(
    () => ({ requestConnect, samples }),
    [requestConnect, samples],
  );
  const connectMode = useMemo(
    () =>
      connecting?.item && {
        item: connecting.item,
        modality,
        sample: true,
        // A new agent is the one to test: it's connected straight away.
        onConnected: (agent) => {
          setSamples((s) => [agent, ...s]);
          enqueueSnackbar(
            `UI only: ${agent.name} is connected as a sample agent.`,
            { variant: "info" },
          );
          connecting.onConnected?.(agent);
          setConnecting(null);
          onPick({
            agentId: agent.id,
            name: agent.name,
            versionId: null,
            versionLabel: agent.latestLabel,
            source: agent.source ?? null,
            sample: true,
          });
        },
      },
    [connecting, modality, onPick],
  );
  const Form = connecting?.item && CONNECT_FORMS[connecting.item.setup.panel];

  return (
    <ConnectNewAgentContext.Provider value={connectApi}>
      {/* One drawer at a time: the picker gives way while a new agent is
          connected, and comes back with it picked. */}
      <SideDrawer
        open={open && !connecting}
        onClose={onClose}
        width={560}
        hideClose
      >
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Header
            title="Connect your agent"
            subtitle={`This is a ${word} environment, so it tests a ${word} agent.`}
            onClose={onClose}
          />
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
            {/* Enter in the search box must not submit the page. */}
            <FormProvider
              methods={methods}
              onSubmit={(event) => event.preventDefault()}
            >
              <PickAgent
                modality={modality}
                samples={samples}
                picked={picked}
                onPick={setPicked}
                onConnectNew={() => setConnecting({})}
              />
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
      <SideDrawer
        open={!!connecting}
        onClose={() => setConnecting(null)}
        width={760}
        hideClose
      >
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Header
            title={connecting?.item?.name || connectTitleFor(modality)}
            subtitle={`This is a ${word} environment, so only ${word} connections are shown.`}
            onBack={
              connecting?.item
                ? () => setConnecting((c) => ({ ...c, item: null }))
                : () => setConnecting(null)
            }
            onClose={() => setConnecting(null)}
          />
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 3, pt: 2.5 }}>
            <Fade
              key={connecting?.item?.id || "ways"}
              in
              appear
              timeout={reduce ? 0 : undefined}
            >
              <Box>
                {Form ? (
                  <ConnectModeContext.Provider value={connectMode}>
                    <Form item={connecting.item} onBusyChange={() => {}} />
                  </ConnectModeContext.Provider>
                ) : (
                  <Box sx={{ pb: 4 }}>
                    <ConnectSection
                      items={connectItemsFor(modality, ways.items)}
                      availabilityNote={ways.note}
                      head={false}
                      onPick={(item) => setConnecting((c) => ({ ...c, item }))}
                    />
                  </Box>
                )}
              </Box>
            </Fade>
          </Box>
        </Stack>
      </SideDrawer>
    </ConnectNewAgentContext.Provider>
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
  onClose: PropTypes.func.isRequired,
  // ({ agentId, name, versionId, versionLabel, source, sample }) the pick.
  onPick: PropTypes.func.isRequired,
};
