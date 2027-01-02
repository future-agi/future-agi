// Package grantclient implements mcp-vendor-credential-v1. Platform secrets
// stay in Django; every fetch is scoped to org, server, vendor and end user.
package grantclient

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

const Path = "/agentcc/mcp/vendors/internal/credential/"
const maxAnswerBytes = 64 << 10

// VendorFutureAGIManaged is the internal vendor identifier for Future AGI
// platform-managed ("Enable instantly") connector keys resolved from Django.
const VendorFutureAGIManaged = "futureagi_managed"

var ErrUnavailable = errors.New("mcp vendor credential service unavailable")

type EndUser struct {
	Source string `json:"source"`
	ID     string `json:"id"`
}
type Request struct {
	OrgID     string  `json:"org_id"`
	ServerID  string  `json:"server_id"`
	Vendor    string  `json:"vendor"`
	AppID     string  `json:"app_id,omitempty"`
	ServerURL string  `json:"server_url,omitempty"`
	EndUser   EndUser `json:"end_user,omitempty"`
	Refresh   *bool   `json:"refresh,omitempty"`
}

// AuthPlacement describes where a platform-managed vendor API key goes on
// requests to a vendor MCP upstream: a header (with optional prefix) or a
// query parameter.
type AuthPlacement struct {
	In     string `json:"in"`
	Name   string `json:"name"`
	Prefix string `json:"prefix,omitempty"`
}

// Grant contains secrets. It must never be logged or placed in evidence.
type Grant struct {
	Vendor            string         `json:"vendor"`
	AppID             string         `json:"app_id,omitempty"`
	AccessToken       string         `json:"access_token,omitempty"`
	ExpiresAt         string         `json:"expires_at,omitempty"`
	ProjectID         string         `json:"project_id,omitempty"`
	Environment       string         `json:"environment,omitempty"`
	AppSlug           string         `json:"app_slug,omitempty"`
	ExternalUserID    string         `json:"external_user_id,omitempty"`
	AccountID         string         `json:"account_id,omitempty"`
	APIKey            string         `json:"api_key,omitempty"`
	Endpoint          string         `json:"endpoint,omitempty"`
	AuthPlacement     *AuthPlacement `json:"auth_placement,omitempty"`
	CredentialVersion int            `json:"credential_version"`
}

// ReasonMicrosoftComingSoon is Microsoft's hold, answered with HTTP 409:
// Django holds the binding's credential back by policy.
const ReasonMicrosoftComingSoon = "microsoft_coming_soon"

// Refusal is Django's typed refusal. Message is Django's sentence for the
// caller on Microsoft's hold, made plain and bounded (mcp.RefusalMessage);
// "" on any other refusal.
type Refusal struct{ Reason, ConnectHint, Message string }

func (r *Refusal) Error() string { return "vendor credential refused: " + r.Reason }

type Source interface {
	Fetch(context.Context, Request) (Grant, error)
}
type Options struct {
	BaseURL, Secret string
	AdminTokens     []string
	Transport       http.RoundTripper
	Timeout         time.Duration
}
type Client struct {
	endpoint, secret string
	http             *http.Client
}

func New(o Options) (*Client, error) {
	u, err := url.Parse(strings.TrimRight(o.BaseURL, "/"))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || o.Secret == "" {
		return nil, ErrUnavailable
	}
	for _, admin := range o.AdminTokens {
		if admin != "" && subtle.ConstantTimeCompare([]byte(admin), []byte(o.Secret)) == 1 {
			return nil, ErrUnavailable
		}
	}
	if o.Timeout <= 0 || o.Timeout > 5*time.Second {
		o.Timeout = 5 * time.Second
	}
	transport := o.Transport
	if transport == nil {
		transport = http.DefaultTransport.(*http.Transport).Clone()
	}
	return &Client{endpoint: u.String() + Path, secret: o.Secret, http: &http.Client{Transport: transport, Timeout: o.Timeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}
func (c *Client) Fetch(ctx context.Context, request Request) (Grant, error) {
	if request.Vendor == VendorFutureAGIManaged {
		appID := request.AppID
		if appID == "" {
			appID = request.ServerID
		}
		if request.OrgID == "" || request.ServerID == "" || appID == "" {
			return Grant{}, ErrUnavailable
		}
		request.AppID = appID
	} else if request.OrgID == "" || request.ServerID == "" || request.EndUser.ID == "" || (request.EndUser.Source != "member" && request.EndUser.Source != "asserted") || (request.Vendor != "pipedream" && request.Vendor != "composio") {
		return Grant{}, ErrUnavailable
	}
	raw, err := json.Marshal(request)
	if err != nil {
		return Grant{}, ErrUnavailable
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.endpoint, bytes.NewReader(raw))
	if err != nil {
		return Grant{}, ErrUnavailable
	}
	req.Header.Set("X-Agentcc-MCP-Internal", c.secret)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	res, err := c.http.Do(req)
	if err != nil {
		return Grant{}, ErrUnavailable
	}
	defer res.Body.Close()
	raw, err = io.ReadAll(io.LimitReader(res.Body, maxAnswerBytes+1))
	if err == nil && res.StatusCode == http.StatusConflict && len(raw) <= maxAnswerBytes {
		return Grant{}, held(raw)
	}
	if err != nil || len(raw) > maxAnswerBytes {
		return Grant{}, ErrUnavailable
	}
	// The control plane answers a managed connector whose platform vendor key
	// is missing with HTTP 503 {"error":"vendor_key_not_configured"}. That is a
	// definite refusal the caller can show, not a transient outage.
	if res.StatusCode == http.StatusServiceUnavailable {
		var errAns struct {
			Error string `json:"error"`
		}
		if json.Unmarshal(raw, &errAns) == nil && errAns.Error == "vendor_key_not_configured" {
			return Grant{}, &Refusal{Reason: errAns.Error}
		}
		return Grant{}, ErrUnavailable
	}
	if res.StatusCode != http.StatusOK {
		return Grant{}, ErrUnavailable
	}
	var answer struct {
		Grant
		Error       string `json:"error"`
		ConnectHint string `json:"connect_hint"`
	}
	if json.Unmarshal(raw, &answer) != nil {
		return Grant{}, ErrUnavailable
	}
	if answer.Error != "" {
		switch answer.Error {
		case "no_credential", "not_connected", "needs_reauth", "revoked", "expired", "identity_refused", "vendor_key_not_configured":
			return Grant{}, &Refusal{Reason: answer.Error, ConnectHint: answer.ConnectHint}
		}
		return Grant{}, ErrUnavailable
	}
	if answer.Vendor == VendorFutureAGIManaged {
		if request.Vendor != VendorFutureAGIManaged || !safeValue(answer.APIKey) || answer.AccessToken != "" {
			return Grant{}, ErrUnavailable
		}
		if !validAuthPlacement(answer.AuthPlacement) {
			return Grant{}, ErrUnavailable
		}
		if request.ServerURL != "" && answer.Endpoint != "" && answer.Endpoint != request.ServerURL {
			return Grant{}, ErrUnavailable
		}
		return answer.Grant, nil
	}
	if answer.Vendor != request.Vendor || answer.CredentialVersion < 1 {
		return Grant{}, ErrUnavailable
	}
	if answer.Vendor == "pipedream" {
		expiry, err := time.Parse(time.RFC3339, answer.ExpiresAt)
		if err != nil || !expiry.After(time.Now()) || !safeValue(answer.AccessToken) || !safeValue(answer.ProjectID) || !safeValue(answer.AppSlug) || !safeValue(answer.ExternalUserID) || (answer.Environment != "development" && answer.Environment != "production") || (answer.AccountID != "" && !safeValue(answer.AccountID)) || answer.APIKey != "" || answer.Endpoint != "" {
			return Grant{}, ErrUnavailable
		}
	} else {
		if !safeValue(answer.APIKey) || !safeValue(answer.Endpoint) || answer.AccessToken != "" {
			return Grant{}, ErrUnavailable
		}
		if answer.ExpiresAt != "" {
			expiry, err := time.Parse(time.RFC3339, answer.ExpiresAt)
			if err != nil || !expiry.After(time.Now()) {
				return Grant{}, ErrUnavailable
			}
		}
	}
	return answer.Grant, nil
}

// ManagedAuth implements mcp.ManagedVendorCredentials: fetches the Future AGI
// platform-managed vendor key for appID on each request via Django's internal
// vendor credential channel. Fails closed if the key is unconfigured or the
// control plane is unreachable.
func (c *Client) ManagedAuth(orgID, serverID, appID string) mcp.HeaderSource {
	return c.ManagedAuthForURL(orgID, serverID, appID, "")
}

// ManagedAuthForURL pins the fetched managed vendor key to serverURL: sends
// server_url to Django and fails closed if the granted canonical endpoint
// differs from serverURL.
func (c *Client) ManagedAuthForURL(orgID, serverID, appID, serverURL string) mcp.HeaderSource {
	return c.ManagedAuthWithPlacement(orgID, serverID, appID, serverURL, "", "", "")
}

// ManagedAuthWithPlacement pins the managed vendor key to serverURL and sets a
// catalog-derived fallback AuthPlacement used when Django omits auth_placement
// (for example during rolling upgrades). Passing an invalid placement fails
// closed on use rather than falling back to Authorization: Bearer.
func (c *Client) ManagedAuthWithPlacement(orgID, serverID, appID, serverURL, in, name, prefix string) mcp.HeaderSource {
	src := managedHeaderSource{
		client:    c,
		orgID:     orgID,
		serverID:  serverID,
		appID:     appID,
		serverURL: serverURL,
	}
	if in != "" || name != "" || prefix != "" {
		p := &AuthPlacement{In: in, Name: name, Prefix: prefix}
		if !validAuthPlacement(p) {
			src.invalidPlacement = true
		} else {
			src.defaultPlacement = p
		}
	}
	return src
}

type managedHeaderSource struct {
	client           *Client
	orgID            string
	serverID         string
	appID            string
	serverURL        string
	defaultPlacement *AuthPlacement
	invalidPlacement bool
}

var (
	_ mcp.HeaderSource          = managedHeaderSource{}
	_ mcp.RequestTemplateSource = managedHeaderSource{}
	_ mcp.SensitiveHeaderSource = managedHeaderSource{}
)

func (s managedHeaderSource) fetchGrant(ctx context.Context) (Grant, AuthPlacement, error) {
	if s.invalidPlacement {
		return Grant{}, AuthPlacement{}, ErrUnavailable
	}
	grant, err := s.client.Fetch(ctx, Request{
		OrgID:     s.orgID,
		ServerID:  s.serverID,
		Vendor:    VendorFutureAGIManaged,
		AppID:     s.appID,
		ServerURL: s.serverURL,
	})
	if err != nil {
		return Grant{}, AuthPlacement{}, err
	}
	if s.serverURL != "" && grant.Endpoint != "" && grant.Endpoint != s.serverURL {
		return Grant{}, AuthPlacement{}, ErrUnavailable
	}
	placement := AuthPlacement{
		In:     string(credtemplate.InHeader),
		Name:   "Authorization",
		Prefix: "Bearer ",
	}
	if grant.AuthPlacement != nil {
		placement = *grant.AuthPlacement
	} else if s.defaultPlacement != nil {
		placement = *s.defaultPlacement
	}
	return grant, placement, nil
}

func (s managedHeaderSource) Header(ctx context.Context) (http.Header, error) {
	grant, placement, err := s.fetchGrant(ctx)
	if err != nil {
		return nil, err
	}
	if placement.In != string(credtemplate.InHeader) {
		return nil, ErrUnavailable
	}
	return http.Header{http.CanonicalHeaderKey(placement.Name): {placement.Prefix + grant.APIKey}}, nil
}

func (s managedHeaderSource) Template(ctx context.Context, rawURL string) (*credtemplate.Template, error) {
	grant, placement, err := s.fetchGrant(ctx)
	if err != nil {
		return nil, err
	}
	pinURL := grant.Endpoint
	if pinURL == "" {
		pinURL = s.serverURL
	}
	if pinURL == "" {
		pinURL = rawURL
	}
	tpl, err := credtemplate.Compile(pinURL, credtemplate.Part{
		In:     credtemplate.In(placement.In),
		Name:   placement.Name,
		Prefix: placement.Prefix,
		Value:  grant.APIKey,
	})
	if err != nil {
		return nil, ErrUnavailable
	}
	return tpl, nil
}

func (s managedHeaderSource) SensitiveHeaders() []string {
	if s.defaultPlacement != nil && s.defaultPlacement.In == string(credtemplate.InHeader) && s.defaultPlacement.Name != "" {
		return []string{http.CanonicalHeaderKey(s.defaultPlacement.Name)}
	}
	return nil
}

func validAuthPlacement(p *AuthPlacement) bool {
	if p == nil {
		return true
	}
	if p.In != string(credtemplate.InHeader) && p.In != string(credtemplate.InQuery) {
		return false
	}
	if p.In == string(credtemplate.InQuery) && p.Prefix != "" {
		return false
	}
	_, err := credtemplate.Compile("https://example.invalid/mcp", credtemplate.Part{
		In:     credtemplate.In(p.In),
		Name:   p.Name,
		Prefix: p.Prefix,
		Value:  "x",
	})
	return err == nil
}
func safeValue(value string) bool { return value != "" && !strings.ContainsAny(value, "\r\n\x00") }

// held reads an HTTP 409 answer. Microsoft's hold (error
// microsoft_coming_soon) is a Refusal carrying only its message for the
// caller, no connect hint and no other field; any other 409 is
// ErrUnavailable.
func held(raw []byte) error {
	var answer struct {
		Error   string `json:"error"`
		Message string `json:"message"`
	}
	if json.Unmarshal(raw, &answer) != nil || answer.Error != ReasonMicrosoftComingSoon {
		return ErrUnavailable
	}
	return &Refusal{Reason: ReasonMicrosoftComingSoon, Message: mcp.RefusalMessage(answer.Message)}
}
