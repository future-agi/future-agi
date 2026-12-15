package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

const (
	defaultSearchResults = 5
	maxSearchReply       = 4 << 20
	searchTimeout        = 20 * time.Second
)

// searchInput is the normalized search request an adapter receives as
// Request.Body: models.SearchRequest's fields plus a depth and safe search.
type searchInput struct {
	models.SearchRequest
	Depth      string `json:"depth,omitempty"` // fast, standard (default) or deep
	SafeSearch *bool  `json:"safe_search,omitempty"`
}

// search is the request an adapter's vendor spec builds from the input.
type searchOut struct {
	method string
	query  url.Values // sent as the query string (GET) or empty
	body   any        // sent as the JSON body (POST)
	header map[string]string
}

// searchVendor is one vendor's mapping. endpoint is the fixed https URL the
// key is sent to; build and parse are the two directions.
type searchVendor struct {
	name     string
	endpoint string
	build    func(in searchInput, query string, n int, key string) searchOut
	parse    func(raw []byte) ([]models.SearchResult, *float64, error)
}

var searchVendors = []searchVendor{braveVendor}

func siteTerms(query string, domains []string) string {
	if len(domains) == 0 {
		return query
	}
	parts := make([]string, len(domains))
	for i, d := range domains {
		parts[i] = "site:" + d
	}
	return query + " (" + strings.Join(parts, " OR ") + ")"
}

var braveVendor = searchVendor{
	name: "brave", endpoint: "https://api.search.brave.com/res/v1/web/search",
	build: func(in searchInput, q string, n int, key string) searchOut {
		v := url.Values{"q": {siteTerms(q, in.SearchDomainFilter)}, "count": {strconv.Itoa(n)}}
		if in.Country != "" {
			v.Set("country", strings.ToUpper(in.Country))
		}
		if in.SafeSearch != nil {
			v.Set("safesearch", map[bool]string{true: "strict", false: "off"}[*in.SafeSearch])
		}
		return searchOut{method: http.MethodGet, query: v, header: map[string]string{"X-Subscription-Token": key, "Accept": "application/json"}}
	},
	parse: func(raw []byte) ([]models.SearchResult, *float64, error) {
		var r struct {
			Web struct {
				Results []struct {
					Title       string `json:"title"`
					URL         string `json:"url"`
					Description string `json:"description"`
					Age         string `json:"age"`
				} `json:"results"`
			} `json:"web"`
		}
		if err := json.Unmarshal(raw, &r); err != nil {
			return nil, nil, err
		}
		out := make([]models.SearchResult, 0, len(r.Web.Results))
		for _, x := range r.Web.Results {
			out = append(out, models.SearchResult{Title: x.Title, URL: x.URL, Snippet: x.Description, Date: x.Age})
		}
		return out, nil, nil
	},
}

func clip(s string, n int) string {
	if r := []rune(s); len(r) > n {
		return string(r[:n])
	}
	return s
}

// searchAdapter calls one search vendor. The endpoint is the vendor's fixed
// https URL: the credential's base_url is never used, so neither an org nor a
// caller steers where the key goes. The client follows no redirect.
type searchAdapter struct {
	vendor   searchVendor
	endpoint string
	client   *http.Client
}

// SearchEndpoints is each search vendor's fixed https endpoint.
func SearchEndpoints() map[string]string {
	out := map[string]string{}
	for _, v := range searchVendors {
		out[v.name] = v.endpoint
	}
	return out
}

// guardedSearchClient dials public addresses only (netguard), never follows a
// redirect, and bounds one call.
func guardedSearchClient() *http.Client {
	return noFollow(&http.Client{Timeout: searchTimeout, Transport: &http.Transport{
		DialContext:         netguard.DialContext(net.Dialer{Timeout: 5 * time.Second}, false),
		TLSHandshakeTimeout: 5 * time.Second, MaxIdleConnsPerHost: 4}})
}

// noFollow is client with redirects off: a vendor's 3xx is its answer.
func noFollow(client *http.Client) *http.Client {
	cp := *client
	cp.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &cp
}

// SearchAdapters is the production adapter of each search vendor; a nil
// client takes the guarded public-only one.
func SearchAdapters(client *http.Client) map[string]Adapter {
	if client == nil {
		client = guardedSearchClient()
	} else {
		client = noFollow(client)
	}
	out := map[string]Adapter{}
	for _, v := range searchVendors {
		out[v.name] = searchAdapter{vendor: v, endpoint: v.endpoint, client: client}
	}
	return out
}

// NewSearchAdapterAt is vendor's adapter at endpoint, for a fake vendor.
func NewSearchAdapterAt(vendor, endpoint string, client *http.Client) (Adapter, error) {
	for _, v := range searchVendors {
		if v.name == vendor {
			if client == nil {
				client = http.DefaultClient
			}
			// The fake's base URL takes the vendor's real path.
			path := ""
			if u, err := url.Parse(v.endpoint); err == nil {
				path = u.Path
			}
			return searchAdapter{vendor: v, endpoint: strings.TrimRight(endpoint, "/") + path, client: noFollow(client)}, nil
		}
	}
	return nil, fmt.Errorf("no search vendor %q", vendor)
}

// Call implements Adapter.
func (a searchAdapter) Call(ctx context.Context, call VendorCall) (VendorResponse, error) {
	var in searchInput
	if err := json.Unmarshal(call.Request.Body, &in); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "the search request is not valid JSON"}
	}
	query, err := in.QueryString()
	if err != nil || strings.TrimSpace(query) == "" {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "the search request has no query"}
	}
	n := in.MaxResults
	if n <= 0 {
		n = defaultSearchResults
	}
	n = min(n, maxSearchResults)

	out := a.vendor.build(in, query, n, call.Credential.APIKey)
	target := a.endpoint
	if len(out.query) > 0 {
		target += "?" + out.query.Encode()
	}
	var body io.Reader
	if out.body != nil {
		raw, _ := json.Marshal(out.body)
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, out.method, target, body)
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "the vendor request could not be built"}
	}
	for k, v := range out.header {
		req.Header.Set(k, v)
	}
	resp, err := a.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return VendorResponse{}, ctx.Err()
		}
		// The error of a failed request names its URL, and SerpApi's key is in
		// the URL: say only that the call failed.
		return VendorResponse{}, &VendorError{Message: "the vendor could not be reached"}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxSearchReply))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "the vendor's answer could not be read"}
	}
	if resp.StatusCode/100 != 2 {
		// Status only: the body may echo the query, the key or a decoy.
		return VendorResponse{}, &VendorError{Status: resp.StatusCode, Message: "the vendor answered " + strconv.Itoa(resp.StatusCode)}
	}
	results, cost, err := a.vendor.parse(raw)
	if err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "the vendor's answer was not understood"}
	}
	queryJSON, _ := json.Marshal(query)
	reply, _ := json.Marshal(models.SearchResponse{Object: "search", SearchProvider: a.vendor.name, Query: queryJSON, Results: results})
	return VendorResponse{Body: reply, CostUSD: cost}, nil
}
