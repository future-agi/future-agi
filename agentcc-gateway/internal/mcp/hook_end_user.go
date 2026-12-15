package mcp

import (
	"context"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/mcp/vendors/enduser"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const hookResolveEndUser = "resolveEndUser"
const hookAdmitEndUser = "admitEndUser"
const CodeEndUserIdentityRequired = "end_user_identity_required"

// HeaderEndUser names the org end user a call acts for.
const HeaderEndUser = "X-Agentcc-End-User"

type endUserContextKey struct{}
type EndUserIdentity = enduser.Identity

// VendorIdentityPolicy is optional. Without it only authenticated member
// identities are accepted. Django checks its authoritative binding again.
type VendorIdentityPolicy interface{ AllowAsserted(*CallContext) bool }

func EndUserOf(cc *CallContext) (EndUserIdentity, bool) {
	identity, ok := cc.Context().Value(endUserContextKey{}).(EndUserIdentity)
	return identity, ok
}

func vendorCredential(cc *CallContext) *tenant.MCPServerCredential {
	if cc.OrgConfig == nil || cc.OrgConfig.MCP == nil {
		return nil
	}
	sc := cc.OrgConfig.MCP.Servers[cc.Upstream.ServerID]
	if sc == nil || sc.Credential == nil || sc.Credential.Mode != "vendor_end_user" {
		return nil
	}
	return sc.Credential
}

// resolveEndUser binds a vendor call to a principal, never to the key's
// creator. No dependency is installed by default. The pool/URL/cache integration
// remains gated until the accepted lifetime and invalidation implementation lands.
func resolveEndUser(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookResolveEndUser)
	if d := admitEndUserHeader(cc); d != nil {
		return d
	}
	if vendorCredential(cc) == nil {
		return nil
	}
	deps := s.Deps()
	if _, off := deps.VendorCredentials.(noVendorCredentials); off || deps.VendorCredentials == nil {
		return CredentialUnavailable()
	}
	allow := false
	if policy, ok := deps.VendorCredentials.(VendorIdentityPolicy); ok {
		allow = policy.AllowAsserted(cc)
	}
	identity, err := enduser.Resolve(enduser.Principal{Kind: string(cc.Principal.Kind), OrgID: cc.Principal.OrgID, UserID: cc.Principal.UserID}, cc.Agent.EndUser, enduser.Policy{AllowAsserted: allow})
	if err != nil {
		return &Denial{Type: "auth_required", Code: err.Error(), Message: "An authorized end-user identity is required for this connector."}
	}
	cc.ctx = context.WithValue(cc.Context(), endUserContextKey{}, identity)
	cc.SetEvidence("io.futureagi/end_user", map[string]string{"hash": identity.Hash, "source": identity.Source})
	// A legacy shared pool must never execute this mode, even when an adapter
	// is injected. Stage 2 makes vendor servers explicitly per-end-user.
	pool := TenantPoolOf(cc)
	if pool == nil {
		return CredentialUnavailable()
	}
	ps, ok := pool.Server(cc.Upstream.ServerID)
	if !ok || !ps.PerUser {
		return CredentialUnavailable()
	}
	// Even a test-injected per-user pool cannot fall through step 13's legacy
	// resolver. Stage 2 removes this barrier together with vendor dispatch and
	// the accepted grant-lifetime fence, never as an independent flag flip.
	return CredentialUnavailable()
}

// admitEndUser is the header judgement alone, for the chains that resolve a
// credential without a vendor end-user identity (resources/read, prompts/get):
// the header is refused or admitted exactly as on tools/call, so it is never
// ignored and the credential step acts for the end user it names.
func admitEndUser(_ *Server, cc *CallContext) *Denial {
	observeHook(cc, hookAdmitEndUser)
	return admitEndUserHeader(cc)
}

// credKeyOf is the identity a per_user server's upstream client is cached and
// asked for under: the end user's own ("eu:" + id, a form no person's id has)
// when the call acts for an end user, else the verified person. Never the key's
// owner for an end user: that client carries the owner's account.
func credKeyOf(cc *CallContext) string {
	if cc.EndUser != "" {
		return endUserCredKeyPrefix + cc.EndUser
	}
	return cc.Principal.UserID
}

const endUserCredKeyPrefix = "eu:"

// admitEndUserHeader judges X-Agentcc-End-User: from a key without the
// end_users permission (or any other caller) it is refused, never ignored;
// with the permission its value must have an end user's shape. An admitted
// value is cc.EndUser, which the credential step acts for.
func admitEndUserHeader(cc *CallContext) *Denial {
	if cc.EndUserHeader == "" {
		return nil
	}
	if cc.Principal.Kind != PrincipalKey || !cc.Principal.EndUsers {
		return &Denial{Type: models.ErrTypePermission, Code: CodeEndUserIdentityRequired, HTTPStatus: http.StatusForbidden,
			Message:  "This key may not act for an end user: X-Agentcc-End-User needs a key with the end_users permission.",
			Metadata: map[string]any{"reason": "end_users_permission_required"}}
	}
	if !enduser.ValidID(cc.EndUserHeader) {
		return &Denial{Type: models.ErrTypeInvalidRequest, Code: CodeEndUserIdentityRequired, HTTPStatus: http.StatusBadRequest,
			Message:  "X-Agentcc-End-User must be 1-128 characters of letters, digits and . _ : @ -.",
			Metadata: map[string]any{"reason": "invalid_end_user"}}
	}
	cc.EndUser = cc.EndUserHeader
	return nil
}
