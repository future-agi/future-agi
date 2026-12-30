package tdbwriter

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
)

// validateTransportURL validates the TrajectDB HTTP(S) URL without echoing it
// (it may hold credentials) in any error message. It reports whether the URL
// reaches an external host over plain http, which is worth a warning.
func validateTransportURL(rawURL string) (externalHTTP bool, err error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return false, errors.New("tdbwriter: URL cannot be parsed (not shown: it may hold a password)")
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return false, errors.New("tdbwriter: URL scheme must be http or https")
	}
	host := u.Hostname()
	if host == "" {
		return false, errors.New("tdbwriter: URL host is required")
	}
	if u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return false, errors.New("tdbwriter: URL must not carry credentials or a query; set api_key or api_key_file (FI_TRAJECTDB_API_KEY, FI_TRAJECTDB_API_KEY_FILE)")
	}
	return scheme == "http" && !isLocalOrClusterHost(host), nil
}

// isLocalOrClusterHost reports whether host names a loopback, private-network,
// single-label service (e.g. Docker Compose), or cluster-local DNS address.
func isLocalOrClusterHost(host string) bool {
	h := strings.TrimSuffix(strings.ToLower(strings.TrimSpace(host)), ".")
	if h == "" {
		return false
	}
	if ip := net.ParseIP(h); ip != nil {
		return ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast()
	}
	if h == "localhost" || strings.HasSuffix(h, ".localhost") {
		return true
	}
	if !strings.Contains(h, ".") {
		return true
	}
	for _, suffix := range []string{".svc", ".svc.cluster.local", ".local", ".internal"} {
		if strings.HasSuffix(h, suffix) {
			return true
		}
	}
	return false
}

// buildHTTPTransport clones http.DefaultTransport (preserving proxy and pool
// defaults), enforces TLS 1.2+ with full certificate/hostname verification,
// and appends any private CA bundle from caCertFile. When caCertFile is empty
// and http.DefaultTransport is a custom non-*http.Transport RoundTripper (such
// as a test double), it is preserved as-is.
func buildHTTPTransport(caCertFile string) (http.RoundTripper, error) {
	var tr *http.Transport
	if base, ok := http.DefaultTransport.(*http.Transport); ok {
		tr = base.Clone()
	} else if caCertFile == "" && http.DefaultTransport != nil {
		return http.DefaultTransport, nil
	} else {
		tr = &http.Transport{}
	}
	var tlsCfg *tls.Config
	if tr.TLSClientConfig != nil {
		tlsCfg = tr.TLSClientConfig.Clone()
	} else {
		tlsCfg = &tls.Config{}
	}
	if tlsCfg.MinVersion < tls.VersionTLS12 {
		tlsCfg.MinVersion = tls.VersionTLS12
	}
	if caCertFile != "" {
		pemBytes, err := os.ReadFile(caCertFile)
		if err != nil {
			return nil, fmt.Errorf("tdbwriter: read ca_cert_file: %w", err)
		}
		pool, err := x509.SystemCertPool()
		if err != nil || pool == nil {
			pool = x509.NewCertPool()
		}
		if !pool.AppendCertsFromPEM(pemBytes) {
			return nil, errors.New("tdbwriter: ca_cert_file contains no valid PEM certificates")
		}
		tlsCfg.RootCAs = pool
	}
	tr.TLSClientConfig = tlsCfg
	return tr, nil
}
