import React, { useState, useEffect } from "react";
import { useSearchParams } from "react-router-dom";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import { Alert, Button, Head, Ic, Wait } from "src/sections/auth/signal/parts";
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
  }, [isNewFlow, requestId, clientId, redirectUri, responseType, scope, state]);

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
        response = await axios.post(endpoints.mcp.oauth.consent, {
          client_id: clientId,
          redirect_uri: redirectUri,
          state,
          approved,
          selected_groups: groups,
        });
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
        <>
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
          <div className="sg-field">
            <div className="sg-label">
              <span>
                Permissions ({selectedCount} of {totalCount})
              </span>
            </div>
            <div className="sg-opts sg-scroll">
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
          <p className="sg-help sg-center">
            You can revoke access anytime in Settings.
          </p>
          <div className="sg-grid2">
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
        </>
      )}
    </AuthSignalLayout>
  );
}
