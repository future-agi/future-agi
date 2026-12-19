package connectortriggers

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const (
	// PollTargetsPath is Django's internal feed enumerating active poll-delivery
	// connector trigger targets across organizations.
	PollTargetsPath = "/agentcc/internal/mcp/connector-triggers/poll-targets/"

	// UpstreamTokenPath is Django's internal just-in-time OAuth access token
	// endpoint (mcp-upstream-token-v1).
	UpstreamTokenPath = "/agentcc/internal/mcp/upstream-token/"

	// InternalSecretHeader carries the dedicated gateway-to-Django secret
	// (AGENTCC_MCP_DJANGO_SECRET), which must never equal any admin token.
	InternalSecretHeader = "X-Agentcc-MCP-Internal"

	defaultPollControlPlaneTimeout = 5 * time.Second
	maxPollControlPlaneTimeout     = 15 * time.Second
	maxPollTargetsResponseBytes    = 2 << 20
	maxTokenResponseBytes          = 64 << 10
	maxPollTargetsCount            = 10000
	maxPollIntervalSeconds         = 86400
	maxControlPlaneIDChars         = 64
	maxControlPlaneEndUserChars    = 128
)

var (
	_ PollControlPlane = (*HTTPPollControlPlane)(nil)
	_ PollTargetSource = (*HTTPPollControlPlane)(nil)
	_ GmailTokenSource = (*HTTPPollControlPlane)(nil)
)

// HTTPPollControlPlaneOptions configures HTTPPollControlPlane.
type HTTPPollControlPlaneOptions struct {
	// BaseURL is the Django control plane base URL (mcp.django.base_url).
	BaseURL string
	// Secret is the dedicated internal channel secret (mcp.django.internal_token_secret).
	Secret string
	// AdminTokens are the gateway and control-plane admin tokens; Secret must
	// differ from every non-empty admin token.
	AdminTokens []string
	// PollTargetsPath optionally overrides PollTargetsPath.
	PollTargetsPath string
	// TokenPath optionally overrides UpstreamTokenPath.
	TokenPath string
	// Timeout bounds each control-plane HTTP call (default 5s, max 15s).
	Timeout time.Duration
	// Transport optionally overrides the HTTP transport.
	Transport http.RoundTripper
	// Now optionally overrides the clock for Retry-After parsing in tests.
	Now func() time.Time
}

// HTTPPollControlPlane is the production PollControlPlane client backed by
// Django's internal MCP channel. It never follows redirects, enforces bounded
// timeouts and body sizes, validates strict org/connection tenancy, and never
// logs or echoes internal secrets or OAuth access tokens.
type HTTPPollControlPlane struct {
	pollTargetsURL string
	tokenURL       string
	secret         string
	http           *http.Client
	nowFn          func() time.Time
}

// NewHTTPPollControlPlane validates opts and constructs a production PollControlPlane.
func NewHTTPPollControlPlane(opts HTTPPollControlPlaneOptions) (*HTTPPollControlPlane, error) {
	rawBase := strings.TrimRight(strings.TrimSpace(opts.BaseURL), "/")
	u, err := url.Parse(rawBase)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("poll control plane base URL must be an absolute http(s) URL with a host and no credentials, query, or fragment")
	}
	secret := strings.TrimSpace(opts.Secret)
	if secret == "" {
		return nil, errors.New("poll control plane internal secret is required")
	}
	for _, admin := range opts.AdminTokens {
		if admin != "" && subtle.ConstantTimeCompare([]byte(admin), []byte(secret)) == 1 {
			return nil, errors.New("poll control plane internal secret must not match an admin token")
		}
	}

	targetsPath := strings.TrimSpace(opts.PollTargetsPath)
	if targetsPath == "" {
		targetsPath = PollTargetsPath
	} else if !strings.HasPrefix(targetsPath, "/") || strings.ContainsAny(targetsPath, "\r\n\x00") {
		return nil, errors.New("poll control plane targets path must be a relative path starting with /")
	}
	tokenPath := strings.TrimSpace(opts.TokenPath)
	if tokenPath == "" {
		tokenPath = UpstreamTokenPath
	} else if !strings.HasPrefix(tokenPath, "/") || strings.ContainsAny(tokenPath, "\r\n\x00") {
		return nil, errors.New("poll control plane token path must be a relative path starting with /")
	}

	timeout := opts.Timeout
	if timeout <= 0 {
		timeout = defaultPollControlPlaneTimeout
	}
	if timeout > maxPollControlPlaneTimeout {
		timeout = maxPollControlPlaneTimeout
	}

	rt := opts.Transport
	if rt == nil {
		if dt, ok := http.DefaultTransport.(*http.Transport); ok {
			rt = dt.Clone()
		} else {
			rt = http.DefaultTransport
		}
	}

	return &HTTPPollControlPlane{
		pollTargetsURL: u.String() + targetsPath,
		tokenURL:       u.String() + tokenPath,
		secret:         secret,
		http: &http.Client{
			Transport: rt,
			Timeout:   timeout,
			// Never follow redirects: a redirect could carry the internal secret
			// to an untrusted host.
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		nowFn: opts.Now,
	}, nil
}

func (c *HTTPPollControlPlane) now() time.Time {
	if c != nil && c.nowFn != nil {
		return c.nowFn().UTC()
	}
	return time.Now().UTC()
}

func (c *HTTPPollControlPlane) doJSON(ctx context.Context, method, endpoint string, body []byte, maxBytes int64) (int, http.Header, []byte, error) {
	var bodyReader io.Reader
	if body != nil {
		bodyReader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, endpoint, bodyReader)
	if err != nil {
		return 0, nil, nil, err
	}
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	req.Header.Set(InternalSecretHeader, c.secret)

	resp, err := c.http.Do(req)
	if err != nil {
		return 0, nil, nil, err
	}
	defer resp.Body.Close()

	raw, readErr := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	return resp.StatusCode, resp.Header, raw, readErr
}

type pollTargetsWireResponse struct {
	Targets *[]pollTargetWire `json:"targets"`
}

type pollTargetWire struct {
	OrgID               string            `json:"org_id"`
	Account             string            `json:"account"`
	ConnectorID         string            `json:"connector_id"`
	ProviderID          string            `json:"provider_id"`
	EndpointID          string            `json:"endpoint_id"`
	KeyEpoch            string            `json:"key_epoch"`
	Event               string            `json:"event"`
	Delivery            string            `json:"delivery"`
	CursorKey           string            `json:"cursor_key,omitempty"`
	PollIntervalSeconds int               `json:"poll_interval_seconds,omitempty"`
	Metadata            map[string]string `json:"metadata,omitempty"`
}

// PollTargets fetches the current list of active poll-delivery connector trigger
// targets from Django's internal poll-targets feed.
func (c *HTTPPollControlPlane) PollTargets(ctx context.Context) ([]PollTarget, error) {
	if c == nil || c.http == nil {
		return nil, &PollError{Code: "poll_targets_unavailable", Retryable: false}
	}
	status, hdrs, raw, err := c.doJSON(ctx, http.MethodGet, c.pollTargetsURL, nil, maxPollTargetsResponseBytes)
	if err != nil {
		if status > 0 {
			return nil, &PollError{Code: "poll_targets_read_error", StatusCode: status, Retryable: true}
		}
		return nil, &PollError{Code: "poll_targets_transport_error", Retryable: true}
	}
	if len(raw) > maxPollTargetsResponseBytes {
		return nil, &PollError{Code: "poll_targets_response_too_large", StatusCode: status, Retryable: false}
	}

	switch {
	case status == http.StatusOK:
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		return nil, &PollError{Code: "poll_targets_unauthorized", StatusCode: status, Retryable: false}
	case status == http.StatusNotFound:
		return nil, &PollError{Code: "poll_targets_not_found", StatusCode: status, Retryable: false}
	case status == http.StatusTooManyRequests:
		return nil, &PollError{
			Code:       "poll_targets_rate_limited",
			StatusCode: status,
			Retryable:  true,
			RetryAfter: parseRetryAfter(hdrs.Get("Retry-After"), c.now()),
		}
	case status >= 500 && status <= 599:
		return nil, &PollError{
			Code:       "poll_targets_unavailable",
			StatusCode: status,
			Retryable:  true,
			RetryAfter: parseRetryAfter(hdrs.Get("Retry-After"), c.now()),
		}
	default:
		return nil, &PollError{Code: "poll_targets_upstream_error", StatusCode: status, Retryable: false}
	}

	var parsed pollTargetsWireResponse
	if err := decodeTrigger(raw, &parsed); err != nil || parsed.Targets == nil {
		return nil, &PollError{Code: "poll_targets_invalid_json", StatusCode: status, Retryable: false}
	}
	wireTargets := *parsed.Targets
	if len(wireTargets) > maxPollTargetsCount {
		return nil, &PollError{Code: "poll_targets_response_too_large", StatusCode: status, Retryable: false}
	}

	out := make([]PollTarget, 0, len(wireTargets))
	for _, wt := range wireTargets {
		target, ok := convertPollTarget(wt)
		if !ok {
			slog.Warn("connector triggers: skipping invalid poll target from control plane",
				"org_id", safeLogID(wt.OrgID),
				"connector_id", safeLogID(wt.ConnectorID),
				"provider_id", safeLogID(wt.ProviderID),
			)
			continue
		}
		out = append(out, target)
	}
	return out, nil
}

func convertPollTarget(wt pollTargetWire) (PollTarget, bool) {
	if !strings.EqualFold(strings.TrimSpace(wt.Delivery), "poll") {
		return PollTarget{}, false
	}
	if !validID(wt.OrgID) || !validID(wt.Account) || !validID(wt.ConnectorID) ||
		!validID(wt.ProviderID) || !validID(wt.EndpointID) || !validID(wt.KeyEpoch) || !validID(wt.Event) {
		return PollTarget{}, false
	}
	if wt.CursorKey != "" && !validID(wt.CursorKey) {
		return PollTarget{}, false
	}
	if wt.PollIntervalSeconds < 0 {
		return PollTarget{}, false
	}
	intervalSecs := wt.PollIntervalSeconds
	if intervalSecs > maxPollIntervalSeconds {
		intervalSecs = maxPollIntervalSeconds
	}

	var meta map[string]string
	if len(wt.Metadata) > 0 {
		meta = make(map[string]string, len(wt.Metadata))
		for k, v := range wt.Metadata {
			if !validID(k) || strings.ContainsAny(v, "\r\n\x00") {
				return PollTarget{}, false
			}
			// Reject cross-tenant metadata spoofing.
			if k == "org_id" && strings.TrimSpace(v) != "" && strings.TrimSpace(v) != wt.OrgID {
				return PollTarget{}, false
			}
			meta[k] = v
		}
	}

	return PollTarget{
		Endpoint: Endpoint{
			Org:         wt.OrgID,
			Account:     wt.Account,
			ConnectorID: wt.ConnectorID,
			ProviderID:  wt.ProviderID,
			ID:          wt.EndpointID,
			KeyEpoch:    wt.KeyEpoch,
			Event:       wt.Event,
		},
		Delivery:     "poll",
		CursorKey:    wt.CursorKey,
		PollInterval: time.Duration(intervalSecs) * time.Second,
		Metadata:     meta,
	}, true
}

func safeLogID(s string) string {
	s = strings.TrimSpace(s)
	if len(s) > 64 {
		s = s[:64]
	}
	if strings.ContainsAny(s, "\r\n\x00") {
		return "<invalid>"
	}
	return s
}

type sharedUpstreamTokenRequest struct {
	OrgID    string `json:"org_id"`
	ServerID string `json:"server_id"`
	Scope    string `json:"scope"`
}

type userUpstreamTokenRequest struct {
	OrgID    string `json:"org_id"`
	UserID   string `json:"user_id"`
	ServerID string `json:"server_id"`
}

type endUserUpstreamTokenRequest struct {
	OrgID    string `json:"org_id"`
	EndUser  string `json:"end_user"`
	ServerID string `json:"server_id"`
}

type upstreamTokenWireResponse struct {
	AccessToken       string `json:"access_token"`
	TokenType         string `json:"token_type"`
	ExpiresAt         string `json:"expires_at"`
	CredentialVersion int    `json:"credential_version"`
	Error             string `json:"error"`
	ConnectHint       string `json:"connect_hint"`
	Message           string `json:"message"`
}

func buildGmailTokenRequest(target PollTarget) ([]byte, error) {
	orgID := target.Endpoint.Org
	if !validID(orgID) || len(orgID) > maxControlPlaneIDChars {
		return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
	}

	var meta map[string]string
	if target.Metadata != nil {
		meta = target.Metadata
		if metaOrg := strings.TrimSpace(meta["org_id"]); metaOrg != "" && metaOrg != orgID {
			return nil, &PollError{Code: "gmail_token_tenant_mismatch", Retryable: false}
		}
	}

	serverID := strings.TrimSpace(meta["server_id"])
	if serverID == "" {
		serverID = strings.TrimSpace(target.Endpoint.ConnectorID)
	}
	if !validID(serverID) || len(serverID) > maxControlPlaneIDChars {
		return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
	}

	scope := strings.TrimSpace(meta["scope"])
	userID := strings.TrimSpace(meta["user_id"])
	endUser := strings.TrimSpace(meta["end_user"])

	if userID != "" && endUser != "" {
		return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
	}

	var reqBody any
	switch scope {
	case "":
		switch {
		case endUser != "":
			if !validID(endUser) || len(endUser) > maxControlPlaneEndUserChars {
				return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
			}
			reqBody = endUserUpstreamTokenRequest{OrgID: orgID, EndUser: endUser, ServerID: serverID}
		case userID != "":
			if !validID(userID) || len(userID) > maxControlPlaneIDChars {
				return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
			}
			reqBody = userUpstreamTokenRequest{OrgID: orgID, UserID: userID, ServerID: serverID}
		default:
			reqBody = sharedUpstreamTokenRequest{OrgID: orgID, ServerID: serverID, Scope: "shared"}
		}
	case "shared":
		if userID != "" || endUser != "" {
			return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
		}
		reqBody = sharedUpstreamTokenRequest{OrgID: orgID, ServerID: serverID, Scope: "shared"}
	case "user":
		if !validID(userID) || len(userID) > maxControlPlaneIDChars || endUser != "" {
			return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
		}
		reqBody = userUpstreamTokenRequest{OrgID: orgID, UserID: userID, ServerID: serverID}
	case "end_user":
		if !validID(endUser) || len(endUser) > maxControlPlaneEndUserChars || userID != "" {
			return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
		}
		reqBody = endUserUpstreamTokenRequest{OrgID: orgID, EndUser: endUser, ServerID: serverID}
	default:
		return nil, &PollError{Code: "gmail_token_target_invalid", Retryable: false}
	}

	raw, err := json.Marshal(reqBody)
	if err != nil {
		return nil, &PollError{Code: "gmail_token_request_encode_error", Retryable: false}
	}
	return raw, nil
}

func sanitizeTokenRefusalCode(code string) string {
	switch strings.TrimSpace(code) {
	case "no_credential", "needs_reauth", "revoked", "expired", "unavailable", "microsoft_coming_soon":
		return strings.TrimSpace(code)
	default:
		return "unknown"
	}
}

// GmailAccessToken fetches a short-lived OAuth2 bearer access token for target
// from Django's internal upstream-token endpoint (mcp-upstream-token-v1).
// Tokens are never persisted, logged, or echoed in errors.
func (c *HTTPPollControlPlane) GmailAccessToken(ctx context.Context, target PollTarget) (string, error) {
	if c == nil || c.http == nil {
		return "", &PollError{Code: "gmail_token_unavailable", Retryable: false}
	}
	reqBytes, err := buildGmailTokenRequest(target)
	if err != nil {
		return "", err
	}

	status, hdrs, raw, err := c.doJSON(ctx, http.MethodPost, c.tokenURL, reqBytes, maxTokenResponseBytes)
	if err != nil {
		if status > 0 {
			return "", &PollError{Code: "gmail_token_read_error", StatusCode: status, Retryable: true}
		}
		return "", &PollError{Code: "gmail_token_transport_error", Retryable: true}
	}
	if len(raw) > maxTokenResponseBytes {
		return "", &PollError{Code: "gmail_token_response_too_large", StatusCode: status, Retryable: false}
	}

	switch {
	case status == http.StatusOK:
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		return "", &PollError{Code: "gmail_token_unauthorized", StatusCode: status, Retryable: false}
	case status == http.StatusNotFound:
		return "", &PollError{Code: "gmail_token_not_found", StatusCode: status, Retryable: false}
	case status == http.StatusConflict:
		return "", &PollError{Code: "gmail_token_held", StatusCode: status, Retryable: false}
	case status == http.StatusTooManyRequests:
		return "", &PollError{
			Code:       "gmail_token_rate_limited",
			StatusCode: status,
			Retryable:  true,
			RetryAfter: parseRetryAfter(hdrs.Get("Retry-After"), c.now()),
		}
	case status >= 500 && status <= 599:
		return "", &PollError{
			Code:       "gmail_token_unavailable",
			StatusCode: status,
			Retryable:  true,
			RetryAfter: parseRetryAfter(hdrs.Get("Retry-After"), c.now()),
		}
	default:
		return "", &PollError{Code: "gmail_token_upstream_error", StatusCode: status, Retryable: false}
	}

	var ans upstreamTokenWireResponse
	if err := decodeTrigger(raw, &ans); err != nil {
		return "", &PollError{Code: "gmail_token_invalid_json", StatusCode: status, Retryable: false}
	}
	if ans.Error != "" {
		safe := sanitizeTokenRefusalCode(ans.Error)
		return "", &PollError{
			Code:       "gmail_token_refused_" + safe,
			StatusCode: status,
			Retryable:  safe == "unavailable",
		}
	}
	token := ans.AccessToken
	if token == "" || strings.TrimSpace(token) != token || strings.ContainsAny(token, "\r\n\x00") {
		return "", &PollError{Code: "gmail_token_invalid_response", StatusCode: status, Retryable: false}
	}
	if !strings.EqualFold(strings.TrimSpace(ans.TokenType), "Bearer") {
		return "", &PollError{Code: "gmail_token_invalid_response", StatusCode: status, Retryable: false}
	}
	if strings.TrimSpace(ans.ExpiresAt) != "" {
		if _, err := time.Parse(time.RFC3339, strings.TrimSpace(ans.ExpiresAt)); err != nil {
			return "", &PollError{Code: "gmail_token_invalid_response", StatusCode: status, Retryable: false}
		}
	}
	return token, nil
}
