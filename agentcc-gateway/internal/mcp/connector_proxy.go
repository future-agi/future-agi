package mcp

import (
	"context"
	"net/http"
)

// requestLimiter is a RateLimiter that also limits requests sent outside MCP.
type requestLimiter interface {
	AdmitRequest(ctx context.Context, p Principal, read func() *Denial) (done func(sent bool), d *Denial)
}

// ConnectorProxyCredential reuses the MCP identity, tenant and personal vault
// path. Shared accounts never stand in for a caller's own connected account.
// declared must accept the catalog_ref before any credential is read. What it returns
// reads the credential when its Admit is called: a call over the limit asks nothing of
// the platform.
func (s *Server) ConnectorProxyCredential(r *http.Request, id string, declared func(string) bool) (*AuthOverride, *Denial) {
	refuse := func(status int, code string) (*AuthOverride, *Denial) {
		return nil, &Denial{HTTPStatus: status, Code: code}
	}
	if s == nil || s.keyAuth == nil || s.Tenancy() == nil {
		return refuse(401, "proxy_unauthorized")
	}
	caller, failure := s.resolveCaller(r)
	if failure != nil && failure.code == AuthStoreUnavailable {
		return refuse(http.StatusServiceUnavailable, AuthStoreUnavailable)
	}
	if failure != nil || caller == nil || caller.anonymous || caller.principal.OrgID == "" || caller.principal.UserID == "" || (caller.principal.Kind != PrincipalKey && caller.principal.Kind != PrincipalOAuth) {
		return refuse(401, "proxy_unauthorized")
	}
	cc := &CallContext{ctx: r.Context(), req: r, Principal: caller.principal, Upstream: UpstreamRef{ServerID: id}}
	if resolveTenant(s, cc) != nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || !cc.OrgConfig.MCP.Enabled {
		return refuse(409, "connector_not_connected")
	}
	cfg, exists := cc.OrgConfig.MCPServer(id)
	pool := TenantPoolOf(cc)
	ps, present := pool.Server(id)
	if !exists || !present || !cfg.Enabled || pool.OrgID() != cc.Principal.OrgID {
		return refuse(409, "connector_not_connected")
	}
	if declared == nil || !declared(cfg.CatalogRef) {
		return refuse(404, "proxy_not_available")
	}
	if !ps.PerUser || cfg.CredentialMode != "per_user" {
		return refuse(409, "connector_not_connected")
	}
	gate, ok := pool.(ClientAdmissionPool)
	if !ok {
		return refuse(409, "connector_not_connected")
	}
	admission := func() error {
		if d := gate.ClientAdmission(id); d != nil {
			return d
		}
		return nil
	}
	if admission() != nil {
		return refuse(409, "connector_not_connected")
	}
	access := &AuthOverride{TenantID: caller.principal.OrgID}
	credential := func() (*AuthOverride, *Denial) {
		auth, denial := s.Deps().CredentialResolver.Resolve(cc)
		if denial != nil || auth == nil || len(auth.Header) == 0 {
			return refuse(409, "connector_not_connected")
		}
		pinned, check := *auth, auth.Check
		pinned.TenantID = access.TenantID
		pinned.Header = auth.Header.Clone()
		pinned.Check = func(ctx context.Context) error {
			if err := admission(); err != nil {
				return err
			}
			if check != nil {
				if err := check(ctx); err != nil {
					return err
				}
			}
			return admission()
		}
		return &pinned, nil
	}
	limits, limited := s.Deps().RateLimiter.(requestLimiter)
	access.Admit = func(ctx context.Context) (admitted *AuthOverride, done func(bool), d *Denial) {
		if refuse := s.Deps().SpendPause; refuse != nil {
			// A context of its own: requests of this access run beside each other.
			pauseCC := &CallContext{ctx: ctx, req: cc.req, Principal: cc.Principal, OrgConfig: cc.OrgConfig, Upstream: cc.Upstream}
			if refusal := refuse(pauseCC); refusal != nil {
				return nil, func(bool) {}, refusal
			}
		}
		read := func() (d *Denial) {
			admitted, d = credential()
			return d
		}
		if limited {
			done, d = limits.AdmitRequest(ctx, caller.principal, read)
		} else {
			done, d = func(bool) {}, read()
		}
		return admitted, done, d
	}
	return access, nil
}
