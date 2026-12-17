package alerting

// Status classes a rule filter may name (TH-15429). A request's class is set
// only when it failed: a provider's own error (or a provider that answered
// badly or not at all) is "provider", whatever its status; any other 4xx is
// "4xx" and anything else is "5xx".
const (
	StatusClassClient   = "4xx"
	StatusClassServer   = "5xx"
	StatusClassProvider = "provider"
)

// Request is what a rule filter reads from one request.
type Request struct {
	// KeyID and KeyName are the gateway key the request was served with:
	// KeyID is its gateway key id (auth_key_id), the id the platform stores
	// as AgentccAPIKey.gateway_key_id and logs as auth_key_id, so a filter's
	// key id means the same key here and in webhook and email filters.
	KeyID   string
	KeyName string
	// Metadata is the request's metadata, x-agentcc-metadata included.
	Metadata map[string]string
	// StatusClass is "", 4xx, 5xx or provider (see the StatusClass* names).
	StatusClass string
}

// Filter narrows the requests a rule counts. An empty part matches every
// request; a request must match each part that is set. Within a part any one
// value matches. Matching is exact and case-sensitive.
type Filter struct {
	// APIKeys holds gateway key ids, as the console's picker stores them. A
	// key name also matches, so a filter saved by name before keeps working,
	// but a name is not unique in an org and stops matching on a rename.
	APIKeys []string `json:"api_keys,omitempty"`
	// Metadata maps a metadata key (application, service, featureId) to the
	// values that match.
	Metadata map[string][]string `json:"metadata,omitempty"`
	// StatusClasses holds 4xx, 5xx or provider. A request that did not fail
	// has no class, so it does not match a filter that names one.
	StatusClasses []string `json:"status_classes,omitempty"`
}

// Empty reports whether the filter matches every request.
func (f *Filter) Empty() bool {
	return f == nil || (len(f.APIKeys) == 0 && len(f.Metadata) == 0 && len(f.StatusClasses) == 0)
}

// Matches reports whether req passes the filter.
func (f *Filter) Matches(req Request) bool {
	if f.Empty() {
		return true
	}
	if len(f.APIKeys) > 0 {
		if !contains(f.APIKeys, req.KeyID) && !contains(f.APIKeys, req.KeyName) {
			return false
		}
	}
	for key, values := range f.Metadata {
		if len(values) == 0 {
			continue
		}
		if !contains(values, req.Metadata[key]) {
			return false
		}
	}
	if len(f.StatusClasses) > 0 && !contains(f.StatusClasses, req.StatusClass) {
		return false
	}
	return true
}

func contains(values []string, v string) bool {
	if v == "" {
		return false
	}
	for _, candidate := range values {
		if candidate == v {
			return true
		}
	}
	return false
}
