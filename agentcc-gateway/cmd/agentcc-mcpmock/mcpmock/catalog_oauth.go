package mcpmock

import (
	"errors"
	"net/http"
	"net/url"
	"slices"
	"strings"
)

func distinctRegistrationAuthority(cfg Config) (string, error) {
	reg, regErr := url.Parse(cfg.RegistrationURL)
	resource, resourceErr := url.Parse(cfg.PublicURL)
	if cfg.Auth != "oauth" || regErr != nil || resourceErr != nil || resource.Hostname() == "" || resource.Scheme != "https" || resource.User != nil ||
		resource.EscapedPath() != "" || resource.RawQuery != "" || resource.ForceQuery || resource.Fragment != "" ||
		reg.Scheme != "https" || reg.Hostname() == "" || strings.EqualFold(reg.Hostname(), resource.Hostname()) ||
		reg.User != nil || reg.EscapedPath() != "/register" || reg.RawQuery != "" || reg.ForceQuery || reg.Fragment != "" {
		return "", errors.New("distinct mock registration requires OAuth and an HTTPS /register URL on a different host")
	}
	return reg.Host, nil
}

func (m *Mock) registrationURL() string {
	if m.cfg.RegistrationURL != "" {
		return m.cfg.RegistrationURL
	}
	return m.cfg.PublicURL + "/register"
}

type oauthRequest struct {
	Method    string `json:"method"`
	Path      string `json:"path"`
	Authority string `json:"authority"`
}

type oauthRequestCount struct {
	oauthRequest
	Count int `json:"count"`
}

// observeOAuthRequest is attached only to exact, configured fixture paths.
// Keep bounded counters of the phase and authority, never query/body/headers.
// This counts attempts (including a POST to the wrong registration host) at
// the HTTP handler, so a rejected TLS handshake does not leave a receipt.
func (m *Mock) observeOAuthRequest(handler http.HandlerFunc) http.HandlerFunc {
	if m.registrationAuthority == "" {
		return handler
	}
	return func(w http.ResponseWriter, r *http.Request) {
		authority := "other"
		switch {
		case strings.EqualFold(r.Host, m.registrationAuthority):
			authority = m.registrationAuthority
		case strings.EqualFold(r.Host, strings.TrimPrefix(m.cfg.PublicURL, "https://")):
			authority = strings.TrimPrefix(m.cfg.PublicURL, "https://")
		}
		// GET patterns also match HEAD; distinguish it from a discovery GET.
		key := oauthRequest{r.Method, r.URL.Path, authority}
		m.oauth.mu.Lock()
		if m.oauth.requests == nil {
			m.oauth.requests = map[oauthRequest]int{}
		}
		m.oauth.requests[key]++
		m.oauth.mu.Unlock()
		handler(w, r)
	}
}

func (m *Mock) oauthRequestCounts(w http.ResponseWriter, _ *http.Request) {
	o := m.oauth
	o.mu.Lock()
	counts := make([]oauthRequestCount, 0, len(o.requests))
	for key, count := range o.requests {
		counts = append(counts, oauthRequestCount{key, count})
	}
	o.mu.Unlock()
	slices.SortFunc(counts, func(a, b oauthRequestCount) int {
		return strings.Compare(a.Path+" "+a.Authority+" "+a.Method, b.Path+" "+b.Authority+" "+b.Method)
	})
	_ = writeJSON(w, http.StatusOK, counts)
}
