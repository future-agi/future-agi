import React, { useCallback, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints, sentToWaitlistRecently } from "src/utils/axios";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";
import { useAuthContext } from "src/auth/hooks";
import { usePostLoginPath } from "src/hooks/useDeploymentMode";
import { WAITLIST_LAUNCH_URL } from "src/config-global";
import {
  buildPostText,
  gatedHomePath,
  isOrgSetupPending,
  isWaitlistGated,
  orgSetupPath,
  parsePostUrl,
  profilingStepIndex,
  xIntentUrl,
} from "src/auth/waitlist";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert as SgAlert,
  Button as SgButton,
  Field,
  Head,
  LinkBtn,
  Wait,
} from "src/sections/auth/signal/parts";

const WAITLIST_STATUS_KEY = ["waitlist-status"];
const FOCUS_THROTTLE_MS = 5000;

const BODY =
  "So many teams have signed up since launch that we're letting people in a few at a time, so everyone gets a smooth start. We'll open Future AGI to everyone very soon. Until then, we'll email you the moment your spot is ready.";
const SHARE_HEADING = "Want to get started sooner? Share what you're building";
const LOVE_LINE =
  "We love seeing what people build. Share your post and our team will look at your spot first.";
const BAD_LINK =
  "Hmm, that link doesn't look like a post on X. Try copying it again. It looks like x.com/yourname/status/123…";
// TODO: copy is a draft with no mock.
const THROTTLED =
  "You've shared a few links already. Try again in a little while.";
const SUBMIT_FAILED = "We couldn't share your link. Try again.";
// Only this reject reason shows "post not found"; others show the default state.
const POST_UNAVAILABLE = "post_unavailable";

const STACK = { display: "flex", flexDirection: "column", gap: 10 };
const CARD_HEADING = { margin: 0, fontSize: 14, lineHeight: "20px" };

const stripScheme = (url) => String(url).replace(/^https?:\/\//, "");
const isHttps = (url) => typeof url === "string" && url.startsWith("https://");

function XIcon({ size = 14 }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231 5.45-6.231Zm-1.161 17.52h1.833L7.084 4.126H5.117L17.083 19.77Z" />
    </svg>
  );
}

XIcon.propTypes = { size: PropTypes.number };

const viewFor = (status, pasteOpen) => {
  if (status?.status === "priority_review") return "fast_tracked";
  if (status?.status !== "waitlisted") return null;
  if (pasteOpen) return "paste";
  return status.rejection_reason === POST_UNAVAILABLE
    ? "post_not_found"
    : "default";
};

export default function WaitlistView() {
  const { user, logout, refreshUser } = useAuthContext();
  const router = useRouter();
  const postLoginPath = usePostLoginPath();
  const queryClient = useQueryClient();

  const gated = isWaitlistGated(user);
  // A 403 `waitlisted` just sent the tab here but user-info says not gated:
  // the status read (same gate as the 403) decides, not user-info.
  const [sentBy403] = useState(sentToWaitlistRecently);
  const serverHeld =
    sentBy403 && Boolean(user) && !gated && !isOrgSetupPending(user);
  const onWaitlistStep =
    (gated && profilingStepIndex(user) === undefined) || serverHeld;

  const {
    data: status,
    error: statusError,
    isPending,
    isFetching,
    refetch,
  } = useQuery({
    queryKey: WAITLIST_STATUS_KEY,
    queryFn: () => axios.get(endpoints.auth.waitlistStatus),
    select: (d) => d?.data?.result,
    enabled: onWaitlistStep,
    // Focus refetches are throttled by the listener below.
    refetchOnWindowFocus: false,
    staleTime: 0,
    retry: false,
    meta: { errorHandled: true },
  });
  const notFound = statusError?.statusCode === 404;
  const heldHere =
    serverHeld && ((isPending && !statusError) || viewFor(status) !== null);

  // Leave the screen when the server no longer keeps the user here. A null
  // user means logout is in progress; the footer navigates to login itself.
  const resynced = useRef(false);
  useEffect(() => {
    if (!user) return;
    if (gated) {
      if (profilingStepIndex(user) !== undefined) {
        router.replace(gatedHomePath(user));
        return;
      }
      // Status and user-info disagree for a moment: re-read user-info once.
      if ((status?.status === "granted" || notFound) && !resynced.current) {
        resynced.current = true;
        refreshUser?.().catch(() => {});
      }
      return;
    }
    if (heldHere) return;
    if (isOrgSetupPending(user)) {
      router.replace(orgSetupPath());
      return;
    }
    router.replace(postLoginPath);
  }, [
    user,
    gated,
    heldHere,
    status?.status,
    notFound,
    router,
    postLoginPath,
    refreshUser,
  ]);

  // Pick up a grant when the user comes back to the tab.
  const lastSync = useRef(0);
  useEffect(() => {
    if (!gated && !serverHeld) return undefined;
    const sync = () => {
      if (document.visibilityState === "hidden") return;
      const now = Date.now();
      if (now - lastSync.current < FOCUS_THROTTLE_MS) return;
      lastSync.current = now;
      refreshUser?.().catch(() => {});
      if (onWaitlistStep) refetch();
    };
    window.addEventListener("focus", sync);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.removeEventListener("focus", sync);
      document.removeEventListener("visibilitychange", sync);
    };
  }, [gated, serverHeld, onWaitlistStep, refreshUser, refetch]);

  const [pasteOpen, setPasteOpen] = useState(false);
  const [link, setLink] = useState("");
  const [fieldError, setFieldError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const view = viewFor(status, pasteOpen);

  useEffect(() => {
    if (view) trackEvent(Events.waitlistViewed, { state: view });
  }, [view]);

  const submit = useMutation({
    mutationFn: (url) => axios.post(endpoints.auth.waitlistPost, { url }),
    meta: { errorHandled: true },
    onSuccess: (res) => {
      trackEvent(Events.waitlistPostSubmitted, {
        resubmission: Boolean(status?.rejection_reason),
      });
      if (res?.data?.result) {
        queryClient.setQueryData(WAITLIST_STATUS_KEY, res);
      } else {
        refetch();
      }
      setPasteOpen(false);
      setLink("");
    },
    onError: async (err) => {
      const urlError = err?.details?.url?.[0];
      if (err?.statusCode === 429) {
        setFieldError(THROTTLED);
        return;
      }
      if (err?.code === "waitlist_post_not_allowed") {
        refreshUser?.().catch(() => {});
        const fresh = await refetch();
        if (fresh?.data?.status === "waitlisted" && urlError) {
          setFieldError(urlError);
        }
        return;
      }
      // Never err.message: the envelope prefixes it with the field name.
      if (err?.statusCode === 400 && typeof urlError === "string") {
        setFieldError(urlError);
        return;
      }
      setSubmitError(SUBMIT_FAILED);
    },
  });

  const onShare = (event) => {
    event.preventDefault();
    setFieldError("");
    setSubmitError("");
    const raw = link.trim();
    if (!parsePostUrl(raw)) {
      setFieldError(BAD_LINK);
      return;
    }
    submit.mutate(raw);
  };

  const openPaste = () => {
    setFieldError("");
    setSubmitError("");
    setPasteOpen(true);
  };

  const onLogout = useCallback(async () => {
    try {
      await logout();
    } catch {
      // logout() clears the local session before it rethrows.
    } finally {
      window.location.href = paths.auth.jwt.login;
    }
  }, [logout]);

  const [retrying, setRetrying] = useState(false);
  const handleRetry = useCallback(async () => {
    setRetrying(true);
    try {
      await refetch();
    } finally {
      setRetrying(false);
    }
  }, [refetch]);

  const renderBody = () => {
    if (!user || !onWaitlistStep || (isPending && !statusError && !retrying)) {
      return <Wait title="Loading" />;
    }
    if ((statusError || retrying) && !notFound) {
      return (
        <>
          <SgAlert>We couldn&apos;t load your spot on the list.</SgAlert>
          <SgButton
            variant="secondary"
            className="sg-touch"
            busy={retrying || isFetching}
            busyLabel="Retrying…"
            onClick={handleRetry}
          >
            Retry
          </SgButton>
        </>
      );
    }
    if (!view) return <Wait title="Loading" />;

    const email = user.email || "";
    const name = user.name || email.split("@")[0] || "You";
    const building = status.building || "";
    const intentHref = xIntentUrl(buildPostText(building, WAITLIST_LAUNCH_URL));
    const preview = buildPostText(building, stripScheme(WAITLIST_LAUNCH_URL));

    const pill =
      view === "fast_tracked" ? (
        <span className="sg-badge ok">Fast-tracked</span>
      ) : (
        <span className="sg-badge neu">Early access</span>
      );

    const postOnX = (
      <a
        className="sg-btn primary sg-touch"
        href={intentHref}
        target="_blank"
        rel="noopener noreferrer"
        onClick={() => {
          trackEvent(Events.waitlistPostClicked, { state: view });
          openPaste();
        }}
      >
        <XIcon />
        Post on X
      </a>
    );

    let main;
    if (view === "fast_tracked") {
      main = (
        <>
          <Head
            title="Thanks for sharing! You're on the fast track."
            sub={
              <>
                Our team will look at your post within a day. We&apos;ll email
                you at <b>{email}</b> as soon as your workspace is ready.
              </>
            }
          />
          <div className="sg-wl-card">
            <h2 className="sg-em" style={CARD_HEADING}>
              Your post
            </h2>
            {isHttps(status.post_url) && (
              <a
                className="sg-link"
                style={{ overflowWrap: "anywhere", minWidth: 0 }}
                href={status.post_url}
                target="_blank"
                rel="noopener noreferrer"
              >
                <XIcon />
                {stripScheme(status.post_url)}
              </a>
            )}
            <div className="sg-foot">
              Tip: keep your post public so our team can see it.
            </div>
          </div>
        </>
      );
    } else if (view === "post_not_found") {
      main = (
        <>
          <Head
            title="We couldn't find your post."
            sub="It may have been deleted or set to private."
          />
          <div className="sg-wl-card">
            <div className="sg-sub">
              No worries, your spot on the list is safe. We&apos;ll email you as
              soon as it&apos;s ready.
            </div>
            <SgButton className="sg-touch" onClick={openPaste}>
              Share a new link
            </SgButton>
            <div className="sg-foot">{LOVE_LINE}</div>
          </div>
        </>
      );
    } else {
      main = (
        <>
          <Head
            title="Thanks for signing up — you're on the early-access list!"
            sub={BODY}
          />
          <div className="sg-wl-card">
            <h2 className="sg-em" style={CARD_HEADING}>
              {SHARE_HEADING}
            </h2>
            {view === "paste" ? (
              <form onSubmit={onShare} noValidate style={STACK}>
                <Field
                  label="Posted? Paste the link to your post"
                  type="url"
                  inputMode="url"
                  autoComplete="off"
                  placeholder="https://x.com/yourhandle/status/…"
                  value={link}
                  onChange={(e) => setLink(e.target.value)}
                  error={
                    fieldError ? <span role="alert">{fieldError}</span> : null
                  }
                />
                {submitError && <SgAlert>{submitError}</SgAlert>}
                <SgButton
                  type="submit"
                  className="sg-touch"
                  busy={submit.isPending}
                  busyLabel="Sharing…"
                >
                  Share my post with the team
                </SgButton>
                <div className="sg-row">
                  <span className="sg-muted">
                    Haven&apos;t posted yet?{" "}
                    <LinkBtn onClick={() => setPasteOpen(false)}>
                      Post on X
                    </LinkBtn>
                  </span>
                </div>
              </form>
            ) : (
              <>
                <div className="sg-org">
                  <span className="sg-av" aria-hidden="true">
                    {name.charAt(0).toUpperCase()}
                  </span>
                  <span>
                    <b>{name}</b>
                    <span>@yourhandle</span>
                  </span>
                </div>
                <div className="sg-post" data-testid="waitlist-post-preview">
                  {preview}
                </div>
                <div className="sg-foot">
                  You can edit it on X before posting.
                </div>
                {postOnX}
                <div className="sg-row">
                  <span className="sg-muted">
                    Already posted?{" "}
                    <LinkBtn onClick={openPaste}>Paste your link</LinkBtn>
                  </span>
                </div>
                <div className="sg-foot">{LOVE_LINE}</div>
              </>
            )}
          </div>
        </>
      );
    }

    return (
      <>
        <div>{pill}</div>
        {main}
        <div className="sg-note">
          {isHttps(status.call_url) && (
            <div>
              Have questions?{" "}
              <a
                className="sg-link"
                href={status.call_url}
                target="_blank"
                rel="noopener noreferrer"
                onClick={() =>
                  trackEvent(Events.waitlistCallClicked, { state: view })
                }
              >
                Book a 15-min chat with our team.
              </a>
            </div>
          )}
          <div className="sg-row">
            <span>{email}</span>
            <LinkBtn onClick={onLogout}>Log out</LinkBtn>
          </div>
        </div>
      </>
    );
  };

  return (
    <AuthSignalLayout mode="signup" stepKey={view || "loading"}>
      {renderBody()}
    </AuthSignalLayout>
  );
}
