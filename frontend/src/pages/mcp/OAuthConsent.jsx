import React, { useState, useEffect, useRef, useCallback } from "react";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import { Alert, Button, Head, Ic, Wait } from "src/sections/auth/signal/parts";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import axios from "src/utils/axios";
import { endpoints } from "src/utils/axios";
import { safeOAuthRedirectUrl } from "src/utils/oauth-redirect";

// ---------------------------------------------------------------------------

const apiErrorMessage = (payload, fallback) => {
  const nestedError = payload?.error;
  return (
    payload?.detail ||
    payload?.message ||
    (typeof nestedError === "string" ? nestedError : nestedError?.message) ||
    payload?.result ||
    fallback
  );
};

export default function OAuthConsent() {
  const [searchParams] = useSearchParams();

  // New MCP SDK OAuth flow uses request_id; legacy flow uses client_id + redirect_uri
  const requestId = searchParams.get("request_id");
  const clientId = searchParams.get("client_id");
  const redirectUri = searchParams.get("redirect_uri");
  const responseType = searchParams.get("response_type");
  const scope = searchParams.get("scope") || "";
  const state = searchParams.get("state") || "";
  const codeChallenge = searchParams.get("code_challenge") || "";
  const codeChallengeMethod = searchParams.get("code_challenge_method") || "";

  const isNewFlow = !!requestId;

  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const [consentData, setConsentData] = useState(null);
  const [selectedGroups, setSelectedGroups] = useState({});

  // Fetch consent screen data
  useEffect(() => {
    if (isNewFlow) {
      // New MCP SDK flow: fetch approval info using request_id
      const fetchApproveInfo = async () => {
        try {
          const response = await axios.get(
            `${endpoints.mcp.oauth.approveInfo}?request_id=${encodeURIComponent(requestId)}`,
          );
          if (response.data?.status) {
            const result = response.data.result;
            setConsentData(result);
            const initial = {};
            (result.available_groups || []).forEach((group) => {
              initial[group.slug] = group.checked;
            });
            setSelectedGroups(initial);
          } else {
            setError(
              apiErrorMessage(
                response.data,
                "Failed to load authorization data.",
              ),
            );
          }
        } catch (err) {
          const message = apiErrorMessage(
            err?.response?.data,
            err?.message || "Failed to load authorization data.",
          );
          setError(message);
        } finally {
          setLoading(false);
        }
      };

      fetchApproveInfo();
      return;
    }

    // Legacy flow: validate params and fetch from authorize endpoint
    if (!clientId || !redirectUri) {
      setError("Missing required parameters (client_id, redirect_uri).");
      setLoading(false);
      return;
    }

    if (responseType !== "code") {
      setError("Unsupported response_type. Must be 'code'.");
      setLoading(false);
      return;
    }

    const fetchConsentData = async () => {
      try {
        const params = new URLSearchParams({
          client_id: clientId,
          redirect_uri: redirectUri,
          response_type: responseType,
          scope,
          state,
        });
        if (codeChallenge) {
          params.set("code_challenge", codeChallenge);
        }
        if (codeChallengeMethod) {
          params.set("code_challenge_method", codeChallengeMethod);
        }
        const response = await axios.get(
          `${endpoints.mcp.oauth.authorize}?${params.toString()}`,
        );
        if (response.data?.status) {
          const result = response.data.result;
          setConsentData(result);
          // Initialize checkbox state from server response
          const initial = {};
          (result.available_groups || []).forEach((group) => {
            initial[group.slug] = group.checked;
          });
          setSelectedGroups(initial);
        } else {
          setError(
            apiErrorMessage(
              response.data,
              "Failed to load authorization data.",
            ),
          );
        }
      } catch (err) {
        const message = apiErrorMessage(
          err?.response?.data,
          err?.message || "Failed to load authorization data.",
        );
        setError(message);
      } finally {
        setLoading(false);
      }
    };

    fetchConsentData();
  }, [
    isNewFlow,
    requestId,
    clientId,
    redirectUri,
    responseType,
    scope,
    state,
    codeChallenge,
    codeChallengeMethod,
  ]);

  // The permission list scrolls inside the card, and many systems hide
  // scrollbars until someone scrolls. While part of the list is still below,
  // a fade and a short line over its bottom edge say so.
  const scrollRef = useRef(null);
  const [moreBelow, setMoreBelow] = useState(false);

  const updateMoreBelow = useCallback(() => {
    const list = scrollRef.current;
    setMoreBelow(
      Boolean(list) &&
        list.scrollHeight - list.scrollTop - list.clientHeight > 1,
    );
  }, []);

  // Measure again once the list is on screen and whenever the list or its
  // content resizes (a window resize, or text reflowing once fonts load).
  useEffect(() => {
    updateMoreBelow();
    const list = scrollRef.current;
    if (!list) return undefined;
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", updateMoreBelow);
      return () => window.removeEventListener("resize", updateMoreBelow);
    }
    const observer = new ResizeObserver(updateMoreBelow);
    observer.observe(list);
    Array.from(list.children).forEach((child) => observer.observe(child));
    return () => observer.disconnect();
  }, [updateMoreBelow, loading, error, consentData]);

  const handleToggleGroup = (slug) => {
    setSelectedGroups((prev) => ({ ...prev, [slug]: !prev[slug] }));
  };

  const handleConsent = async (approved) => {
    setSubmitting(true);
    try {
      const groups = approved
        ? Object.entries(selectedGroups)
            .filter(([, checked]) => checked)
            .map(([slug]) => slug)
        : [];

      let response;
      if (isNewFlow) {
        // New MCP SDK flow: POST to approve endpoint with request_id
        response = await axios.post(endpoints.mcp.oauth.approve, {
          request_id: requestId,
          approved,
          selected_groups: groups,
        });
      } else {
        // Legacy flow
        const consentBody = {
          client_id: clientId,
          redirect_uri: redirectUri,
          state,
          approved,
          selected_groups: groups,
        };
        if (codeChallenge) {
          consentBody.code_challenge = codeChallenge;
        }
        if (codeChallengeMethod) {
          consentBody.code_challenge_method = codeChallengeMethod;
        }
        response = await axios.post(endpoints.mcp.oauth.consent, consentBody);
      }

      const redirectUrl = response.data?.result?.redirect_url;
      if (response.data?.status && redirectUrl) {
        // Only https, loopback http, or a known app scheme; never
        // javascript:, data: or vbscript:.
        const safeUrl = safeOAuthRedirectUrl(redirectUrl);
        if (safeUrl) {
          window.location.href = safeUrl.href;
        } else {
          setError("The application's redirect address is not allowed.");
          setSubmitting(false);
        }
      } else {
        setError("Unexpected response from server.");
        setSubmitting(false);
      }
    } catch (err) {
      setError(
        apiErrorMessage(
          err?.response?.data,
          err?.message || "Authorization failed.",
        ),
      );
      setSubmitting(false);
    }
  };

  // Render
  const selectedCount = Object.values(selectedGroups).filter(Boolean).length;
  const totalCount = consentData?.available_groups?.length || 0;

  const stepKey = loading ? "loading" : error ? "error" : "consent";

  return (
    <AuthSignalLayout mode="login" stepKey={stepKey}>
      {loading && <Wait title="Loading authorization details..." />}

      {!loading && error && (
        <>
          <Alert>{error}</Alert>
          <p className="sg-sub sg-center">
            Please close this window and try again.
          </p>
        </>
      )}

      {!loading && !error && consentData && (
        // The card limits its height and the list scrolls inside it, so the
        // header and the Deny/Authorize footer always stay on screen.
        <div
          data-testid="mcp-consent-card"
          style={{
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
            maxHeight: "90dvh",
          }}
        >
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              minHeight: 0,
              gap: 16,
            }}
          >
            <div style={{ flexShrink: 0 }}>
              <Head
                center
                title="Authorize MCP Connection"
                sub={
                  <>
                    <b className="sg-em">{consentData.client_name}</b> wants to
                    access your Future AGI account
                  </>
                }
              />
            </div>
            <div
              data-testid="mcp-consent-scroll"
              ref={scrollRef}
              onScroll={updateMoreBelow}
              className="sg-scroll"
              style={{ overflow: "auto", minHeight: 0 }}
            >
              {isNewFlow ? (
                // In this flow the editor's tool list comes from the person's
                // MCP Server settings, not from a choice made here, so the
                // page only says where that list is set. The approval still
                // sends the groups the server pre-selected (see handleConsent).
                <p
                  className="sg-sub sg-center"
                  data-testid="mcp-consent-tools-note"
                >
                  This editor gets the tool groups that are switched on for you
                  in{" "}
                  <RouterLink
                    className="sg-link"
                    to={paths.dashboard.settings.mcpServer}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {"Settings > MCP Server"}
                  </RouterLink>
                  .
                </p>
              ) : (
                <div className="sg-field">
                  <div className="sg-label">
                    <span>
                      Permissions ({selectedCount} of {totalCount})
                    </span>
                  </div>
                  <div className="sg-opts">
                    {(consentData.available_groups || []).map((group) => (
                      <label
                        key={group.slug}
                        className={`sg-opt goal ${selectedGroups[group.slug] ? "on" : ""}`}
                      >
                        <input
                          type="checkbox"
                          checked={!!selectedGroups[group.slug]}
                          onChange={() => handleToggleGroup(group.slug)}
                        />
                        <span className="sg-box">{Ic.tick(9)}</span>
                        <div>
                          <b>{group.name}</b>
                          <span className="d">{group.description}</span>
                        </div>
                      </label>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {/* Over the list's bottom edge while more of it is below. It takes
                no room and lets clicks through, so nothing moves when it goes.
                Screen readers already get the whole list and its count. */}
            {!isNewFlow && moreBelow && (
              <div style={{ position: "relative", height: 0, flexShrink: 0 }}>
                <div
                  data-testid="mcp-consent-more"
                  aria-hidden="true"
                  className="sg-help"
                  style={{
                    position: "absolute",
                    left: 0,
                    right: 0,
                    bottom: 0,
                    zIndex: 1,
                    height: 56,
                    display: "flex",
                    alignItems: "flex-end",
                    justifyContent: "center",
                    gap: 4,
                    paddingBottom: 8,
                    pointerEvents: "none",
                    background:
                      "linear-gradient(to bottom, transparent, rgba(10, 10, 11, 0.95) 65%)",
                  }}
                >
                  More permissions below
                  <Iconify icon="solar:alt-arrow-down-linear" width={13} />
                </div>
              </div>
            )}

            <div
              data-testid="mcp-consent-actions"
              className="sg-grid2"
              style={{ flexShrink: 0 }}
            >
              <Button
                variant="secondary"
                onClick={() => handleConsent(false)}
                disabled={submitting}
              >
                Deny
              </Button>
              <Button
                onClick={() => handleConsent(true)}
                busy={submitting}
                disabled={selectedCount === 0}
              >
                Authorize
              </Button>
            </div>
          </div>
        </div>
      )}
    </AuthSignalLayout>
  );
}
