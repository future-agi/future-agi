package modeldb

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"time"
)

const maxRefreshBodyBytes = 32 << 20 // 32 MiB safety cap for LiteLLM JSON snapshots

// RefreshMetadata records the outcome of a runtime ModelDB pricing table refresh.
type RefreshMetadata struct {
	Source      string    `json:"source"`
	Loaded      int       `json:"loaded"`
	Previous    int       `json:"previous"`
	RefreshedAt time.Time `json:"refreshed_at"`
}

// refreshedTable is a runtime-refreshed pricing table with what its rows
// declare: which models are free is not in the models themselves.
type refreshedTable struct {
	models map[string]*ModelInfo
	zero   priceDeclarations
	priced map[string]bool // the ids that the document itself prices
}

var (
	runtimeBase     atomic.Pointer[refreshedTable]
	lastRefreshMeta atomic.Pointer[RefreshMetadata]
)

// BaseModels returns the active base model map: the most recent runtime-refreshed
// pricing table when one has been applied, or BundledModels otherwise.
func BaseModels() map[string]*ModelInfo {
	models, _ := baseTable()
	return models
}

// baseTable is BaseModels with the table's price declarations.
func baseTable() (map[string]*ModelInfo, priceDeclarations) {
	if t := runtimeBase.Load(); t != nil {
		return t.models, t.zero
	}
	return BundledModels, bundledZero
}

// LastRefresh returns metadata for the last successful runtime refresh, or nil
// when the gateway is serving the embedded snapshot.
func LastRefresh() *RefreshMetadata {
	meta := lastRefreshMeta.Load()
	if meta == nil {
		return nil
	}
	cpy := *meta
	return &cpy
}

// ResetRuntimeModels reverts BaseModels() to the embedded BundledModels snapshot.
func ResetRuntimeModels() {
	runtimeBase.Store(nil)
	lastRefreshMeta.Store(nil)
}

// ParseLiteLLMBytes parses a LiteLLM pricing JSON document into a full base
// model table, applying decision and frontier fallbacks without overwriting
// pricing or limits already provided in the document.
func ParseLiteLLMBytes(data []byte) (map[string]*ModelInfo, error) {
	parsed, _, err := parseRefresh(data, nil)
	return parsed, err
}

// parseRefresh is ParseLiteLLMBytes, adding what each row declares to zero
// when zero is not nil. It also answers the ids that the document prices.
func parseRefresh(data []byte, zero priceDeclarations) (map[string]*ModelInfo, map[string]bool, error) {
	if len(strings.TrimSpace(string(data))) == 0 {
		return nil, nil, errors.New("modeldb refresh: empty payload")
	}
	parsed, err := loadLiteLLM(data, false, zero)
	if err != nil {
		return nil, nil, err
	}
	if len(parsed) == 0 {
		return nil, nil, errors.New("modeldb refresh: payload contained zero priced models")
	}
	priced := pricedIDs(parsed)
	addDecisionModels(parsed)
	addFrontierModels(parsed)
	return parsed, priced, nil
}

// ApplyRuntimeLiteLLM validates and atomically installs a new LiteLLM pricing
// table as the active base for BuildModelDB and FrontierCatalog. If parsing
// fails, the currently active table is left untouched.
func ApplyRuntimeLiteLLM(data []byte, source string) (RefreshMetadata, error) {
	zero := make(priceDeclarations)
	parsed, priced, err := parseRefresh(data, zero)
	if err != nil {
		return RefreshMetadata{}, err
	}
	prev := len(BaseModels())
	runtimeBase.Store(&refreshedTable{models: parsed, zero: zero, priced: priced})
	meta := RefreshMetadata{
		Source:      source,
		Loaded:      len(parsed),
		Previous:    prev,
		RefreshedAt: time.Now().UTC(),
	}
	lastRefreshMeta.Store(&meta)
	return meta, nil
}

// RefreshFromFile reads a LiteLLM JSON snapshot from disk and atomically installs it.
func RefreshFromFile(path string) (RefreshMetadata, error) {
	clean := strings.TrimSpace(path)
	if clean == "" {
		return RefreshMetadata{}, errors.New("modeldb refresh: file path is required")
	}
	data, err := os.ReadFile(clean)
	if err != nil {
		return RefreshMetadata{}, fmt.Errorf("modeldb refresh: read file: %w", err)
	}
	return ApplyRuntimeLiteLLM(data, "file:"+clean)
}

// RefreshFromURL fetches a LiteLLM JSON snapshot over HTTPS and atomically installs it.
// When client is nil, an SSRF-hardened default HTTP client is used (HTTPS only,
// rejecting loopback, link-local, and private network addresses).
func RefreshFromURL(ctx context.Context, rawURL string, client *http.Client) (RefreshMetadata, error) {
	data, err := FetchLiteLLMFromURL(ctx, rawURL, client)
	if err != nil {
		return RefreshMetadata{}, err
	}
	return ApplyRuntimeLiteLLM(data, "url:"+rawURL)
}

// FetchLiteLLMFromURL downloads raw LiteLLM JSON bytes from rawURL.
func FetchLiteLLMFromURL(ctx context.Context, rawURL string, client *http.Client) ([]byte, error) {
	trimmed := strings.TrimSpace(rawURL)
	if trimmed == "" {
		return nil, errors.New("modeldb refresh: url is required")
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Host == "" {
		return nil, fmt.Errorf("modeldb refresh: invalid url %q", rawURL)
	}
	if client == nil {
		if !strings.EqualFold(u.Scheme, "https") {
			return nil, fmt.Errorf("modeldb refresh: url must use https (got %q)", u.Scheme)
		}
		if err := ensurePublicHost(ctx, u.Hostname()); err != nil {
			return nil, err
		}
		client = safeRefreshHTTPClient()
	} else if !strings.EqualFold(u.Scheme, "https") && !strings.EqualFold(u.Scheme, "http") {
		return nil, fmt.Errorf("modeldb refresh: unsupported url scheme %q", u.Scheme)
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, trimmed, nil)
	if err != nil {
		return nil, fmt.Errorf("modeldb refresh: build request: %w", err)
	}
	req.Header.Set("Accept", "application/json")

	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("modeldb refresh: fetch failed: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("modeldb refresh: upstream returned HTTP %d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxRefreshBodyBytes+1))
	if err != nil {
		return nil, fmt.Errorf("modeldb refresh: read body: %w", err)
	}
	if len(data) > maxRefreshBodyBytes {
		return nil, fmt.Errorf("modeldb refresh: payload exceeds %d bytes", maxRefreshBodyBytes)
	}
	return data, nil
}

func safeRefreshHTTPClient() *http.Client {
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			host, _, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			if err := ensurePublicHost(ctx, host); err != nil {
				return nil, err
			}
			return dialer.DialContext(ctx, network, addr)
		},
	}
	return &http.Client{
		Timeout:   30 * time.Second,
		Transport: transport,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) >= 5 {
				return errors.New("modeldb refresh: too many redirects")
			}
			if !strings.EqualFold(req.URL.Scheme, "https") {
				return errors.New("modeldb refresh: redirect to non-https url rejected")
			}
			return ensurePublicHost(req.Context(), req.URL.Hostname())
		},
	}
}

func ensurePublicHost(ctx context.Context, host string) error {
	h := strings.TrimSpace(strings.ToLower(host))
	if h == "" || h == "localhost" || strings.HasSuffix(h, ".localhost") || strings.HasSuffix(h, ".local") || strings.HasSuffix(h, ".internal") {
		return fmt.Errorf("modeldb refresh: host %q is not a public endpoint", host)
	}
	if ip := net.ParseIP(h); ip != nil {
		if !isPublicIP(ip) {
			return fmt.Errorf("modeldb refresh: ip %s is not public", ip)
		}
		return nil
	}
	addrs, err := net.DefaultResolver.LookupIPAddr(ctx, h)
	if err != nil {
		return fmt.Errorf("modeldb refresh: resolve host %q: %w", host, err)
	}
	if len(addrs) == 0 {
		return fmt.Errorf("modeldb refresh: host %q resolved to no addresses", host)
	}
	for _, a := range addrs {
		if !isPublicIP(a.IP) {
			return fmt.Errorf("modeldb refresh: host %q resolved to non-public ip %s", host, a.IP)
		}
	}
	return nil
}

func isPublicIP(ip net.IP) bool {
	if ip == nil {
		return false
	}
	if ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsMulticast() || ip.IsUnspecified() {
		return false
	}
	// Block CGNAT 100.64.0.0/10
	if ip4 := ip.To4(); ip4 != nil {
		if ip4[0] == 100 && ip4[1] >= 64 && ip4[1] <= 127 {
			return false
		}
	}
	return true
}
