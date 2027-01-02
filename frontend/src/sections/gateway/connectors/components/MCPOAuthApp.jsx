import React, {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { ClosableDialog } from "src/components/custom-dialog";
import { useOrganization } from "src/contexts/OrganizationContext";
import { DetailSection } from "../../components/frame";
import {
  APP_STATUS,
  appDocs,
  READINESS_LABELS,
  READINESS_STATUS,
} from "../catalog-model";
import {
  addRequestBody,
  clientSecretProblem,
  urlVariableProblems,
} from "../connect-request";
import { useMCPOAuthApp, vendorBusy } from "../hooks/useMCPOAuthApp";
import { useReportConnectorDraft } from "../hooks/useConnectorNavigationGuard";
import {
  REGISTER_AND_TURN_ON,
  SAVE_AND_TURN_ON,
  turnOnRefusal,
  waitsForMCPSwitch,
} from "../mcp-turn-on";
import { DisclosureButton } from "./chips";
import { PageLink } from "../../components/frame";

const LOADING = "Loading sign-in setup…";
const LOAD_FAILED = "We couldn't load sign-in setup. Try again.";
const UNKNOWN =
  "We couldn't confirm whether the OAuth app was saved. Check again before saving.";
const NO_REDIRECT =
  "We don't have a redirect URI to show. Check again before creating the OAuth app.";
const DISCOVERY_FAILED =
  "We couldn't find the sign-in settings. Check the server address, or ask whoever runs this deployment to check certificate trust.";
const HOST_MISSING =
  "The vendor didn't report a registration address. Check again or use your organization's own OAuth app.";
const HOST_CHANGED =
  "The vendor's registration address changed. Review the new address before registering.";
const REGISTRATION_OFF =
  "Some vendors can register Future AGI by themselves. That is off on this deployment; your operator can turn it on.";
// Refusals of an automatic registration, the vendor's and this deployment's,
// by the API's code.
const REGISTRATION_REFUSALS = {
  app_registration_off: () => REGISTRATION_OFF,
  oauth_client_unavailable: (vendor) =>
    `${vendor} didn't register Future AGI. It may admit only apps that it has approved. Use your organization's own OAuth app.`,
  redirect_not_accepted: (vendor) =>
    `${vendor} doesn't send people back to this deployment's address, so nobody could finish signing in. Vendors often accept public https addresses only. Ask whoever runs this deployment to give it one.`,
  vendor_busy: (vendor) =>
    `${vendor} isn't answering right now. Try again in a few minutes.`,
};
const MODE_HELP = {
  per_user: "Each person signs in with their own account.",
  shared: "An admin signs in one account for everyone allowed to use this app.",
};
const MODE_LABEL = { per_user: "Per-user accounts", shared: "Shared account" };

const controlsSx = {
  "& .MuiOutlinedInput-root": {
    minHeight: 44,
    "&:not(.Mui-disabled) .MuiOutlinedInput-notchedOutline": {
      borderColor: "border.control",
    },
    "&:not(.Mui-disabled):hover .MuiOutlinedInput-notchedOutline": {
      borderColor: "text.primary",
    },
    "&.Mui-focused:not(.Mui-disabled) .MuiOutlinedInput-notchedOutline": {
      borderColor: "border.focus",
      borderWidth: 2,
    },
  },
  "& .MuiButton-outlined:not(.Mui-disabled)": {
    borderColor: "border.control",
    "&:hover": { borderColor: "text.primary" },
  },
  "& .MuiButtonBase-root.Mui-focusVisible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
  "& .MuiFormControlLabel-root": { minHeight: 44, mr: 0 },
  "& .MuiRadio-root:not(.Mui-checked):not(.Mui-disabled)": {
    color: "border.control",
  },
  "& .MuiButton-root": { minHeight: 44 },
};
const stackSx = {
  display: "flex",
  flexDirection: "column",
  gap: 1.5,
  minWidth: 0,
  overflowWrap: "anywhere",
};

function httpsLink(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password
      ? url.href
      : null;
  } catch {
    return null;
  }
}

// Where a vendor says how it approves apps, for a vendor that lets people
// sign in only through approved ones; null for any other vendor, and once
// Future AGI is approved there.
function pendingApproval(provider) {
  const approval = provider.auth?.clientApproval;
  return approval?.required === true && !approval.approvedAt
    ? { url: httpsLink(approval.url) }
    : null;
}

function loopback(value) {
  // The hook validates the URI, and the original bytes are used in the field
  // and clipboard rather than converting it to a different Console URL.
  const host = new URL(value).hostname;
  return (
    host === "localhost" ||
    host === "localhost." ||
    host === "[::1]" ||
    host.startsWith("127.")
  );
}

function RedirectField({ uri, vendor }) {
  const [feedback, setFeedback] = useState(null);
  useEffect(() => {
    setFeedback(null);
  }, [uri]);
  if (!uri)
    return (
      <Typography typography="s2">No redirect URI was returned.</Typography>
    );
  return (
    <Box>
      <TextField
        fullWidth
        label="Redirect URI"
        size="small"
        value={uri}
        InputProps={{ readOnly: true }}
        helperText={`Add this exact redirect URI to your OAuth app at ${vendor}.`}
      />
      {loopback(uri) && (
        <Typography typography="s2" color="text.secondary">
          This address only works on your own machine. Outside local testing,
          ask whoever runs this deployment for the right one.
        </Typography>
      )}
      <Button
        variant="outlined"
        size="small"
        aria-label="Copy redirect URI"
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(uri);
            setFeedback("Copied");
          } catch {
            setFeedback("Couldn't copy the redirect URI.");
          }
        }}
      >
        Copy redirect URI
      </Button>
      <Typography component="span" typography="s2" role="status">
        {feedback}
      </Typography>
    </Box>
  );
}
RedirectField.propTypes = {
  uri: PropTypes.string,
  vendor: PropTypes.string.isRequired,
};

function switchNote(mcp) {
  if (mcp.state === "loading") return "Checking whether connectors are on…";
  if (mcp.state === "unread")
    return "If connectors are off for your organization, this also turns them on.";
  if (mcp.state !== "off") return null;
  const extra =
    mcp.saved > 0
      ? ` Turning connectors on also activates the ${mcp.saved} saved ${mcp.saved === 1 ? "server" : "servers"}.`
      : "";
  return `This also turns on connectors for your organization.${extra}`;
}

function RegistrationReview({ review, vendor, mcp, onCancel, onConfirm }) {
  const titleId = useId();
  const descriptionId = useId();
  return (
    <ClosableDialog
      open={Boolean(review)}
      onClose={onCancel}
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
      fullWidth
      PaperProps={{
        sx: {
          ...controlsSx,
          bgcolor: "background.overlay",
          color: "text.primary",
          backgroundImage: "none",
          m: 2,
          width: "calc(100% - 32px)",
          maxWidth: 520,
        },
      }}
    >
      <DialogTitle id={titleId} sx={{ pl: 2, pr: 8, overflowWrap: "anywhere" }}>
        Review automatic registration
      </DialogTitle>
      <DialogContent sx={{ px: 2, ...stackSx }}>
        <Box component="dl" sx={{ m: 0, ...stackSx }}>
          <Box>
            <Typography component="dt" typography="s2" color="text.secondary">
              Vendor
            </Typography>
            <Typography component="dd" typography="s1" sx={{ m: 0 }}>
              {vendor}
            </Typography>
          </Box>
          <Box>
            <Typography component="dt" typography="s2" color="text.secondary">
              Registration host
            </Typography>
            <Typography component="dd" typography="s1" sx={{ m: 0 }}>
              {review?.host}
            </Typography>
          </Box>
        </Box>
        <Typography id={descriptionId} typography="s2">
          Future AGI will register as an OAuth app with this vendor and save the
          setup for your organization.
          {switchNote(mcp) && <> {switchNote(mcp)}</>}
        </Typography>
      </DialogContent>
      <DialogActions
        disableSpacing
        sx={{
          p: 2,
          gap: 1,
          flexDirection: { xs: "column-reverse", sm: "row" },
          alignItems: { xs: "stretch", sm: "center" },
        }}
      >
        <Button variant="outlined" onClick={onCancel} autoFocus>
          Cancel
        </Button>
        <Button
          variant="contained"
          color="primary"
          disabled={!review || waitsForMCPSwitch(mcp)}
          onClick={() => onConfirm(review)}
        >
          {mcp.state === "off" ? REGISTER_AND_TURN_ON : "Register"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
const switchProp = PropTypes.shape({
  state: PropTypes.oneOf(["loading", "unread", "off", "on"]).isRequired,
  saved: PropTypes.number,
});
RegistrationReview.propTypes = {
  review: PropTypes.shape({ host: PropTypes.string.isRequired }),
  vendor: PropTypes.string.isRequired,
  mcp: switchProp.isRequired,
  onCancel: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};

// Drafts, discovery responses and immediate receipts belong to exactly this
// mounted setup editor. A provider, app, org or role change destroys them.
export default function MCPOAuthApp(props) {
  const { currentOrganizationId } = useOrganization();
  const { app, provider, canManage, setup } = props;
  const key = JSON.stringify([
    currentOrganizationId,
    app.id,
    provider.id,
    canManage,
  ]);
  return setup ? (
    <OAuthSetup key={key} {...props} />
  ) : (
    <StandaloneSetup key={key} {...props} />
  );
}

function StandaloneSetup(props) {
  const { app, provider } = props;
  const setup = useMCPOAuthApp(app.id, { providerId: provider.id });
  return <OAuthSetup {...props} setup={setup} />;
}

function OAuthSetup({
  app,
  provider,
  canManage,
  mcp,
  setup,
  showAcknowledgedHost = true,
  viewerStatus = READINESS_STATUS.UNCHECKED,
  showProviderHelp = true,
  onDirtyChange,
  removalHelp,
  startAction,
  focusOnOpen = false,
}) {
  const { data, writeState, syncState } = setup;
  const vendor = app.vendor?.name || app.name;
  const perUserOffered = provider.account_modes.includes("user");
  const sharedOffered = provider.account_modes.includes("agent");
  const initialMode = perUserOffered ? "per_user" : "shared";
  const [mode, setMode] = useState(initialMode);
  const [registration, setRegistration] = useState("manual");
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [values, setValues] = useState({});
  const [discovery, setDiscovery] = useState(null);
  const [review, setReview] = useState(null);
  const [checking, setChecking] = useState(null);
  const [advanced, setAdvanced] = useState(false);
  const [notice, setNotice] = useState(null);
  const [receipt, setReceipt] = useState(null);
  const [syncChecked, setSyncChecked] = useState(false);
  const [checkingSetup, setCheckingSetup] = useState(false);
  const [focus, setFocus] = useState(null);
  const regionRef = useRef(null);
  useEffect(() => {
    if (focusOnOpen) regionRef.current?.focus();
  }, [focusOnOpen]);
  const clientIdRef = useRef(null);
  const noticeRef = useRef(null);
  const receiptRef = useRef(null);
  const syncRef = useRef(null);
  const live = useRef(false);
  const activeTarget = useRef(null);
  const run = useRef(null);
  const activeReview = useRef(null);
  const saving = useRef(false);
  const advancedId = useId();
  const registrationLabelId = useId();
  const registrationGuideId = useId();
  const modeLabelId = useId();
  const modeGuideId = useId();
  const saveGuideId = useId();
  const switchId = useId();
  const waiting = waitsForMCPSwitch(mcp);
  const turnsOn = mcp.state === "off";
  const isReading = setup.isFetching || setup.isPending;
  const configured = data?.configured === true;
  const ownAppOnly = data?.registration === "manual" && !configured;
  const noDcr = discovery?.dcr_supported === false;
  const automaticUnavailable = ownAppOnly || noDcr;
  const automatic = !automaticUnavailable && registration === "dcr";
  const hasDraft =
    mode !== initialMode ||
    automatic ||
    clientId !== "" ||
    secret !== "" ||
    Object.values(values).some(Boolean);
  useReportConnectorDraft(onDirtyChange, canManage && !configured && hasDraft);

  const variables = provider.url_variables || [];
  const url = provider.url_template.replace(/\{([^}]+)\}/g, (match, name) => {
    const value =
      values[name] ||
      variables.find((variable) => variable.name === name)?.default;
    return value
      ? encodeURIComponent(value).replace(
          /[!'()*]/g,
          (character) =>
            `%${character.charCodeAt(0).toString(16).toUpperCase()}`,
        )
      : match;
  });
  const target = {
    provider: provider.id,
    discovery_url: url,
    url_variables: addRequestBody(provider, values).url_variables,
  };
  const currentDraft =
    canManage && setup.isSuccess && !isReading && !configured;
  const editable =
    currentDraft && !setup.forbidden && !writeState && !checkingSetup;
  const binding = JSON.stringify([
    target,
    mode,
    mcp.state,
    mcp.saved,
    currentDraft,
  ]);
  const [problemVariable] = Object.keys(urlVariableProblems(provider, values));
  const variableProblem =
    problemVariable &&
    (values[problemVariable]
      ? `Check the value for ${problemVariable} before continuing.`
      : `Enter ${problemVariable} to continue.`);
  const missingRedirect = !automatic && !data?.redirect_uri;
  const manualProblem = automatic
    ? null
    : !clientId.trim()
      ? "Enter the Client ID to save."
      : !secret
        ? "Enter the client secret to save."
        : clientSecretProblem(secret);
  const problem = manualProblem || variableProblem;
  const reviewed =
    editable && automatic && !waiting && review?.binding === binding
      ? review
      : null;
  const isSaving = writeState === "saving";

  const cancelReview = () => {
    activeReview.current = null;
    setReview(null);
  };
  useLayoutEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);
  useLayoutEffect(() => {
    // A different binding is a different review even if it later changes back.
    activeTarget.current = binding;
    run.current = null;
    activeReview.current = null;
    setReview(null);
    setChecking(null);
    setDiscovery(null);
  }, [binding]);
  useEffect(() => {
    if (!focus) return;
    const node = {
      notice: noticeRef,
      client: clientIdRef,
      receipt: syncState ? syncRef : receiptRef,
      sync: syncState ? syncRef : receiptRef,
    }[focus].current;
    if (!node) return;
    node.scrollIntoView?.({ block: "nearest" });
    node.focus({ preventScroll: true });
    setFocus(null);
  }, [focus, configured, notice, syncState, isReading, writeState]);

  const check = async (kind) => {
    if (
      !editable ||
      problemVariable ||
      run.current ||
      activeReview.current ||
      (kind === "review" && (!automatic || waiting))
    )
      return;
    const attempt = {};
    run.current = attempt;
    const current = () =>
      live.current &&
      run.current === attempt &&
      activeTarget.current === binding;
    setChecking(kind);
    setNotice(null);
    setDiscovery(null);
    try {
      const result = await setup.discover(target);
      if (!current()) return;
      if (result.dcr_supported && !result.registration_host) {
        setNotice({ text: HOST_MISSING });
        setFocus("notice");
        return;
      }
      setDiscovery(result);
      if (!result.dcr_supported) {
        setRegistration("manual");
        if (kind === "review") setFocus("client");
      } else if (kind === "review") {
        const next = { binding, host: result.registration_host };
        activeReview.current = next;
        setReview(next);
      }
    } catch (error) {
      if (!current()) return;
      const busy = vendorBusy(error);
      if (!busy) setAdvanced(true);
      setNotice({
        text: busy
          ? REGISTRATION_REFUSALS.vendor_busy(vendor)
          : DISCOVERY_FAILED,
      });
      setFocus("notice");
    } finally {
      if (current()) {
        run.current = null;
        setChecking(null);
      }
    }
  };

  const save = async (confirmation = null) => {
    if (
      !editable ||
      activeTarget.current !== binding ||
      waiting ||
      problem ||
      saving.current ||
      run.current
    )
      return;
    if (automatic) {
      if (!reviewed || confirmation !== activeReview.current) return;
    } else if (missingRedirect || confirmation) return;
    saving.current = true;
    const body = {
      ...target,
      mode,
      ...(confirmation
        ? {
            registration: "dcr",
            confirm_registration: true,
            registration_host: confirmation.host,
          }
        : {
            registration: "manual",
            client_id: clientId,
            client_secret: secret,
          }),
    };
    setNotice(null);
    setSecret("");
    cancelReview();
    try {
      const { outcome } = await setup.save(body, mcp);
      if (!live.current) return;
      if (outcome === "configured") {
        setClientId("");
        setAdvanced(false);
        setReceipt(confirmation ? { host: confirmation.host } : null);
        setFocus("receipt");
      } else if (outcome === "unknown") {
        setFocus("notice");
      } else if (outcome === "registration_host_changed") {
        setDiscovery(null);
        setNotice({ text: HOST_CHANGED });
        setFocus("notice");
      } else if (outcome === "discovery_failed") {
        setNotice({ title: "OAuth app not saved.", text: DISCOVERY_FAILED });
        setFocus("notice");
      } else if (Object.hasOwn(REGISTRATION_REFUSALS, outcome)) {
        setNotice({
          title: "OAuth app not saved.",
          text: REGISTRATION_REFUSALS[outcome](vendor),
        });
        setFocus("notice");
      } else if (outcome !== "busy") {
        const authority = turnOnRefusal({ code: outcome });
        const text =
          authority ||
          (outcome === "forbidden"
            ? `An admin must set up ${app.name} sign-in for your organization first.`
            : outcome === "manual_client_unavailable"
              ? "This vendor doesn't accept this type of OAuth app. Check the vendor's setup instructions."
              : outcome === "dcr_unavailable"
                ? `${vendor} doesn't offer automatic registration for this connector. Use your organization's own OAuth app.`
                : "Check the OAuth app details and enter the client secret again.");
        if (outcome === "dcr_unavailable") {
          setRegistration("manual");
          setDiscovery({ dcr_supported: false });
        }
        setNotice({
          text,
          title:
            authority || outcome === "forbidden"
              ? null
              : "OAuth app not saved.",
        });
        setFocus("notice");
      }
    } finally {
      saving.current = false;
    }
  };

  const checkSetup = async (checkStart = false) => {
    setCheckingSetup(true);
    setReceipt(null);
    try {
      const complete = await setup.checkAgain();
      if (complete && checkStart) {
        await setup.refreshStartFacts();
        if (live.current) setSyncChecked(true);
      }
      if (live.current && complete) setFocus(checkStart ? "sync" : "receipt");
    } finally {
      if (live.current) setCheckingSetup(false);
    }
  };
  const redirectUri = data?.redirect_uri;
  const appDoc = appDocs(app);
  const docs = appDoc && !appDoc.endpoint ? appDoc.url : null;
  const helpUrl = httpsLink(provider.credential?.help_url);
  const createApp =
    canManage && !configured && !automatic && helpUrl !== docs ? helpUrl : null;
  const help = showProviderHelp ? provider.credential?.help : null;
  const approval = pendingApproval(provider);
  const switchDisclosure = !automatic ? switchNote(mcp) : null;
  const saveDescription = [switchDisclosure && switchId, problem && saveGuideId]
    .filter(Boolean)
    .join(" ");
  const shared = data?.mode === "shared";
  const syncNotice =
    syncState === "waiting"
      ? "We're waiting for the gateway to confirm this setup before you can sign in."
      : "The gateway didn't confirm the last save. We can't tell whether it has confirmed the current setup.";
  const host =
    showAcknowledgedHost && data?.source === "write" ? receipt?.host : null;
  const registered =
    data?.registration === "dcr"
      ? `Registered Future AGI with ${vendor}${host ? ` at ${host}` : ""}.`
      : data?.registration === "manual"
        ? `Set up with your organization's own ${vendor} OAuth app.`
        : null;
  const toggleAdvanced = (
    <Box>
      <DisclosureButton
        open={advanced}
        controls={advancedId}
        onToggle={() => setAdvanced((open) => !open)}
      >
        Advanced
      </DisclosureButton>
      {!configured && !advanced && !ownAppOnly && (
        <Typography typography="s3" color="text.secondary">
          Discovery URL and Test discovery
        </Typography>
      )}
    </Box>
  );

  if (!canManage && !configured && !isReading && !setup.isError && !writeState)
    return null;
  const setupReading = !isSaving && (isReading || checkingSetup);
  const authority = setup.forbidden && {
    text:
      turnOnRefusal({ code: setup.forbidden }) ||
      `An admin must set up ${app.name} sign-in for your organization first.`,
  };
  const visibleNotice =
    writeState === "unknown" ? { text: UNKNOWN } : notice || authority;
  return (
    <DetailSection
      title={configured && !writeState ? "Sign-in setup" : "Set up sign-in"}
    >
      <Box
        component="section"
        aria-label="OAuth app setup"
        ref={regionRef}
        tabIndex={-1}
        sx={{ ...stackSx, ...controlsSx, bgcolor: "background.overlay" }}
      >
        {visibleNotice && (
          <Alert severity={writeState === "unknown" ? "warning" : "error"}>
            {visibleNotice.title && (
              <AlertTitle>{visibleNotice.title}</AlertTitle>
            )}
            <Box ref={noticeRef} tabIndex={-1}>
              {visibleNotice.text}
            </Box>
          </Alert>
        )}
        {setupReading ? (
          <Typography typography="s2" role="status">
            {LOADING}
          </Typography>
        ) : writeState === "unknown" ? (
          <>
            {setup.isError && (
              <Typography typography="s2">{LOAD_FAILED}</Typography>
            )}
            <Button variant="outlined" onClick={() => checkSetup()}>
              Check again
            </Button>
          </>
        ) : setup.isError && !isSaving ? (
          <Alert
            severity="error"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => checkSetup()}
              >
                Try again
              </Button>
            }
          >
            {LOAD_FAILED}
          </Alert>
        ) : configured && !isSaving ? (
          <>
            <Box sx={stackSx}>
              <Typography
                component="h4"
                typography="s1"
                fontWeight="fontWeightMedium"
                ref={syncState ? undefined : receiptRef}
                tabIndex={-1}
              >
                Organization setup: <span>OAuth app configured</span>
              </Typography>
              <Typography typography="s2">
                {shared ? "Organization's shared sign-in" : "Your sign-in"}:{" "}
                {viewerStatus === APP_STATUS.CONNECTED
                  ? "Connected"
                  : READINESS_LABELS[viewerStatus] ||
                    READINESS_LABELS[READINESS_STATUS.UNCHECKED]}
              </Typography>
            </Box>
            {syncState && (
              <>
                <Alert severity="warning">
                  <Box ref={syncRef} tabIndex={-1}>
                    {syncNotice}
                  </Box>
                </Alert>
                {syncChecked && syncState === "unresolved" ? (
                  <Typography typography="s2">
                    Gateway confirmation is not available here.
                  </Typography>
                ) : (
                  <Button variant="outlined" onClick={() => checkSetup(true)}>
                    Check again
                  </Button>
                )}
              </>
            )}
            {startAction}
            {host && <Typography typography="s2">{registered}</Typography>}
            {help && (
              <Typography typography="s2" color="text.secondary">
                {help}
              </Typography>
            )}
            {canManage && toggleAdvanced}
            {canManage && advanced && (
              <Box id={advancedId} sx={stackSx}>
                {!host && registered && (
                  <Typography typography="s2" color="text.secondary">
                    {registered}
                  </Typography>
                )}
                {MODE_LABEL[data.mode] && (
                  <Typography typography="s2" color="text.secondary">
                    {MODE_LABEL[data.mode]}
                  </Typography>
                )}
                <RedirectField uri={redirectUri} vendor={vendor} />
                {canManage && removalHelp && (
                  <Typography typography="s2" color="text.secondary">
                    {removalHelp}
                  </Typography>
                )}
              </Box>
            )}
          </>
        ) : (
          canManage &&
          !setup.forbidden && (
            <>
              {approval && (
                <Alert severity="info">
                  {vendor} lets people sign in only through apps that it has
                  approved. Setting up sign-in here doesn&apos;t ask for that
                  approval.{" "}
                  {approval.url && (
                    <PageLink color="text.link" href={approval.url}>
                      How {vendor} approves apps
                    </PageLink>
                  )}
                </Alert>
              )}
              <Box component="section" aria-labelledby={registrationLabelId}>
                <Typography
                  component="h4"
                  id={registrationLabelId}
                  typography="s2"
                  fontWeight="fontWeightMedium"
                >
                  Client registration
                </Typography>
                {ownAppOnly ? (
                  <Typography typography="s2">
                    Use your organization&apos;s own OAuth app
                  </Typography>
                ) : (
                  <RadioGroup
                    aria-labelledby={registrationLabelId}
                    aria-describedby={registrationGuideId}
                    value={automatic ? "dcr" : "manual"}
                    onChange={(event) => {
                      run.current = null;
                      setChecking(null);
                      setDiscovery(null);
                      setNotice(null);
                      setRegistration(event.target.value);
                      setSecret("");
                    }}
                  >
                    <FormControlLabel
                      value="manual"
                      control={<Radio size="small" />}
                      label="Use your organization's own OAuth app"
                      disabled={isSaving}
                    />
                    <FormControlLabel
                      value="dcr"
                      control={<Radio size="small" />}
                      label={`Register Future AGI with ${vendor} automatically`}
                      disabled={isSaving || noDcr}
                    />
                  </RadioGroup>
                )}
                <Typography
                  typography="s2"
                  color="text.secondary"
                  id={registrationGuideId}
                >
                  {automatic
                    ? `Check whether ${vendor} supports automatic registration. Nothing is registered until you confirm.`
                    : noDcr
                      ? `${vendor} doesn't offer automatic registration for this connector. Use your organization's own OAuth app.`
                      : `Use the Client ID and client secret from the OAuth app your organization creates with ${vendor}.`}
                </Typography>
                {ownAppOnly && data.app_registration_off && (
                  <Typography typography="s2" color="text.secondary">
                    {REGISTRATION_OFF}
                  </Typography>
                )}
              </Box>
              {help && (
                <Typography typography="s2" color="text.secondary">
                  {help}
                </Typography>
              )}
              {(docs || createApp) && (
                <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1.5 }}>
                  {createApp && (
                    <PageLink color="text.link" href={createApp}>
                      Create your {vendor} OAuth app
                    </PageLink>
                  )}
                  {docs && (
                    <PageLink color="text.link" href={docs}>
                      Open {app.name} docs
                    </PageLink>
                  )}
                </Box>
              )}
              {!automatic &&
                (missingRedirect ? (
                  <Typography typography="s2">{NO_REDIRECT}</Typography>
                ) : (
                  <>
                    <Typography typography="s2" color="text.secondary">
                      In {vendor}, create an OAuth app for your organization.
                      Add the redirect URI below to that app. Then paste its
                      Client ID and client secret here.
                    </Typography>
                    <RedirectField uri={redirectUri} vendor={vendor} />
                    <TextField
                      label="Client ID"
                      size="small"
                      inputRef={clientIdRef}
                      value={clientId}
                      onChange={(event) => setClientId(event.target.value)}
                      disabled={isSaving}
                      autoComplete="off"
                      helperText={`Paste the Client ID from your ${vendor} OAuth app.`}
                    />
                    <TextField
                      label="Client secret"
                      size="small"
                      type="password"
                      value={secret}
                      onChange={(event) => setSecret(event.target.value)}
                      disabled={isSaving}
                      autoComplete="new-password"
                      helperText="Paste the client secret from that app. We won't show it after you save."
                    />
                  </>
                ))}
              <Box component="section" aria-labelledby={modeLabelId}>
                <Typography
                  component="h4"
                  id={modeLabelId}
                  typography="s2"
                  fontWeight="fontWeightMedium"
                >
                  Account mode
                </Typography>
                {perUserOffered && sharedOffered ? (
                  <RadioGroup
                    aria-labelledby={modeLabelId}
                    aria-describedby={modeGuideId}
                    value={mode}
                    onChange={(event) => {
                      setMode(event.target.value);
                      setSecret("");
                      setNotice(null);
                    }}
                  >
                    <FormControlLabel
                      value="per_user"
                      control={<Radio size="small" />}
                      label={MODE_LABEL.per_user}
                      disabled={isSaving}
                    />
                    <FormControlLabel
                      value="shared"
                      control={<Radio size="small" />}
                      label={MODE_LABEL.shared}
                      disabled={isSaving}
                    />
                  </RadioGroup>
                ) : (
                  <Typography typography="s2">
                    {MODE_LABEL[initialMode]}
                  </Typography>
                )}
                <Typography
                  id={modeGuideId}
                  typography="s2"
                  color="text.secondary"
                >
                  {MODE_HELP[mode]}
                </Typography>
                {mode === "per_user" && (
                  <Typography typography="s2" color="text.secondary">
                    Account sign-in hasn&apos;t been checked on this deployment.
                  </Typography>
                )}
              </Box>
              {variables.map((variable) => (
                <TextField
                  key={variable.name}
                  label={variable.name}
                  helperText={variable.description}
                  size="small"
                  value={values[variable.name] ?? ""}
                  placeholder={variable.default || ""}
                  disabled={isSaving}
                  onChange={(event) => {
                    setValues({
                      ...values,
                      [variable.name]: event.target.value,
                    });
                    setNotice(null);
                    setSecret("");
                  }}
                />
              ))}
              {toggleAdvanced}
              {advanced && (
                <Box id={advancedId} sx={stackSx}>
                  <TextField
                    label="Discovery URL"
                    size="small"
                    value={url}
                    InputProps={{ readOnly: true }}
                    helperText="We check this server address to find where you sign in and whether automatic registration is available."
                  />
                  {!ownAppOnly && (
                    <Box>
                      <Button
                        variant="outlined"
                        disabled={
                          !editable ||
                          Boolean(problemVariable || checking || reviewed)
                        }
                        onClick={() => check("test")}
                      >
                        {checking === "test"
                          ? "Checking discovery…"
                          : "Test discovery"}
                      </Button>
                      <Typography typography="s2" color="text.secondary">
                        This checks the sign-in settings. It doesn&apos;t
                        register anything or save changes.
                      </Typography>
                    </Box>
                  )}
                  {discovery && !reviewed && (
                    <Typography typography="s2" role="status">
                      {discovery.dcr_supported
                        ? "We found the sign-in settings. Automatic registration is available."
                        : "We found the sign-in settings. This app uses your organization's own OAuth app."}
                    </Typography>
                  )}
                </Box>
              )}
              <Box
                sx={{
                  ...stackSx,
                  display: reviewed ? "none" : "flex",
                  position: "sticky",
                  bottom: 0,
                  zIndex: 1,
                  bgcolor: "background.overlay",
                  py: 1,
                  pb: "max(8px, env(safe-area-inset-bottom))",
                  "@media (max-height: 480px)": { position: "static" },
                }}
              >
                {!missingRedirect && switchDisclosure && (
                  <Typography
                    id={switchId}
                    typography="s2"
                    color="text.secondary"
                  >
                    {switchDisclosure}
                  </Typography>
                )}
                {!missingRedirect && problem && !isSaving && (
                  <Typography
                    id={saveGuideId}
                    typography="s2"
                    color="text.secondary"
                  >
                    {problem}
                  </Typography>
                )}
                {missingRedirect ? (
                  <Button
                    variant="contained"
                    color="primary"
                    onClick={() => checkSetup()}
                  >
                    Check again
                  </Button>
                ) : (
                  <Button
                    variant="contained"
                    color="primary"
                    aria-describedby={saveDescription || undefined}
                    disabled={
                      !editable ||
                      waiting ||
                      Boolean(problem || checking || reviewed)
                    }
                    onClick={() => (automatic ? check("review") : save())}
                  >
                    {isSaving
                      ? automatic
                        ? "Registering…"
                        : "Saving OAuth app…"
                      : automatic
                        ? checking === "review"
                          ? "Checking discovery…"
                          : "Review registration"
                        : turnsOn
                          ? SAVE_AND_TURN_ON
                          : "Save OAuth app"}
                  </Button>
                )}
              </Box>
            </>
          )
        )}
      </Box>
      <RegistrationReview
        review={reviewed}
        vendor={vendor}
        mcp={mcp}
        onCancel={cancelReview}
        onConfirm={save}
      />
    </DetailSection>
  );
}
const setupProps = {
  app: PropTypes.object.isRequired,
  provider: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  mcp: switchProp.isRequired,
  setup: PropTypes.object,
  showAcknowledgedHost: PropTypes.bool,
  viewerStatus: PropTypes.string,
  showProviderHelp: PropTypes.bool,
  onDirtyChange: PropTypes.func,
  removalHelp: PropTypes.string,
  startAction: PropTypes.node,
  focusOnOpen: PropTypes.bool,
};
MCPOAuthApp.propTypes = setupProps;
StandaloneSetup.propTypes = setupProps;
OAuthSetup.propTypes = setupProps;
