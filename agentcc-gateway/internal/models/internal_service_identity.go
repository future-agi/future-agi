package models

// InternalServiceIdentity is the result of the dedicated listener's digest,
// org and billing-mode checks. Only that authentication path sets it; neither
// metadata nor a caller's JSON can grant it. WorkspaceID is syntax-validated
// only: tenant configuration has no workspace ownership registry.
type InternalServiceIdentity struct {
	OrgID       string
	WorkspaceID string
}

// RequestOrigin is a gateway-owned dimension, not a caller-provided label.
// Ordinary requests omit it even if their metadata or stored key names it.
func (rc *RequestContext) RequestOrigin() string {
	if rc.InternalService != nil {
		return "fa_internal_service"
	}
	return ""
}
