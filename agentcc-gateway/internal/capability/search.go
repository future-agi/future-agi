package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// The search capability: one normalized request, answered by the vendor
// adapters registered under it. Each vendor's tool price card stays the price
// authority; an adapter only maps the request and reads what the vendor
// reported. Registration is by RegisterConfigured, only when tools.enabled is
// set and the operator config carries a capabilities.search entry.
const (
	SearchCapability = "search"
	// SearchEndpointType is the endpoint type search calls are logged under.
	SearchEndpointType = "search"
	// maxSearchResults is the most results one search asks a vendor for.
	maxSearchResults = 20
	// maxSearchBody bounds what a search vendor may return.
	maxSearchBody = 4 << 20
)

// SearchSpec is how search is called. Every adapter branch registers the same
// spec, so they merge cleanly.
var SearchSpec = Spec{Class: ClassStatelessCrossVendor, EndpointType: SearchEndpointType}

// searchAdapters are the real search vendors this gateway has an adapter for,
// by vendor id (the id of the vendor's price card). A vendor is registered
// when capabilities.search.defaults.vendors names it, else all of them.
func searchAdapters() map[string]Adapter {
	return map[string]Adapter{
		"exa":        ExaAdapter{},
		TavilyVendor: TavilyAdapter{Client: http.DefaultClient},
		"brave":      SearchAdapters(nil)["brave"],
	}
}

// ensureSearch registers the search capability unless it is already
// registered, so any number of search registrations share the one Spec.
func ensureSearch(reg *Registry) error {
	if _, ok := reg.Spec(SearchCapability); ok {
		return nil
	}
	return reg.RegisterCapability(SearchCapability, SearchSpec)
}

// registerSearch registers search and its configured vendors' adapters.
func registerSearch(reg *Registry, search config.CapabilityConfig) error {
	adapters := searchAdapters()
	var vendors []string
	if names := pinnedProviders(map[string]interface{}{"provider": search.Defaults["vendors"]}); len(names) > 0 {
		vendors = names
	} else {
		for v := range adapters {
			vendors = append(vendors, v)
		}
	}
	for _, v := range vendors {
		if adapters[v] == nil {
			return fmt.Errorf("capability search has no adapter for vendor %q", v)
		}
	}
	if err := ensureSearch(reg); err != nil {
		return err
	}
	for _, v := range slices.Sorted(slices.Values(vendors)) {
		if err := reg.Register(SearchCapability, v, adapters[v]); err != nil {
			return err
		}
	}
	return nil
}

// SearchInput is the normalized search request (the capability's body).
type SearchInput struct {
	// Query is a string, or an array of strings of which the first is used.
	Query json.RawMessage `json:"query"`
	// MaxResults is how many results to ask for (default 10, at most 20).
	MaxResults int `json:"max_results,omitempty"`
	// SearchDomainFilter restricts results to these domains.
	SearchDomainFilter []string `json:"search_domain_filter,omitempty"`
	// Country is a two-letter ISO country code that biases results.
	Country string `json:"country,omitempty"`
}

// ParseSearchInput reads and checks a normalized search body. A handler runs
// it before capability.Do, so a malformed request is refused before any hold
// or vendor call.
func ParseSearchInput(body json.RawMessage) (SearchInput, string, error) {
	var in SearchInput
	if err := json.Unmarshal(body, &in); err != nil {
		return in, "", fmt.Errorf("search request is not a JSON object: %w", err)
	}
	var q string
	if err := json.Unmarshal(in.Query, &q); err != nil {
		var arr []string
		if json.Unmarshal(in.Query, &arr) != nil || len(arr) == 0 {
			return in, "", fmt.Errorf("query must be a string or an array of strings")
		}
		q = arr[0]
	}
	if strings.TrimSpace(q) == "" {
		return in, "", fmt.Errorf("query is required")
	}
	if in.MaxResults < 0 || in.MaxResults > maxSearchResults {
		return in, "", fmt.Errorf("max_results must be between 1 and %d", maxSearchResults)
	}
	if len(in.SearchDomainFilter) > maxSearchResults {
		return in, "", fmt.Errorf("search_domain_filter must have at most %d entries", maxSearchResults)
	}
	return in, q, nil
}

// ExaAdapter calls Exa's search API (vendor id "exa").
type ExaAdapter struct {
	Client *http.Client
}

// exaPath is where Exa answers a search, under the card's base_url
// (https://api.exa.ai).
const exaPath = "/search"

// Call implements Adapter. The request is mapped to Exa's POST /search
// (https://docs.exa.ai/reference/search): query, numResults, type (from the
// SKU's tier: instant, auto or deep), includeDomains, userLocation. The key
// goes in the x-api-key header, set here at send time and held by no other
// object. The vendor's reported cost is costDollars.total.
func (e ExaAdapter) Call(ctx context.Context, call VendorCall) (VendorResponse, error) {
	if call.Credential.BaseURL == "" {
		return VendorResponse{}, &VendorError{Message: "exa has no base_url"}
	}
	in, query, err := ParseSearchInput(call.Request.Body)
	if err != nil {
		// Nothing is sent. A handler refuses this earlier (ParseSearchInput).
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: err.Error()}
	}
	payload := map[string]any{
		"query":      query,
		"numResults": in.MaxResults,
		"type":       exaType(call.SKU.SKU),
	}
	if in.MaxResults == 0 {
		payload["numResults"] = 10
	}
	if len(in.SearchDomainFilter) > 0 {
		payload["includeDomains"] = in.SearchDomainFilter
	}
	if in.Country != "" {
		payload["userLocation"] = in.Country
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		return VendorResponse{}, &VendorError{Message: err.Error()}
	}
	url := strings.TrimRight(call.Credential.BaseURL, "/") + exaPath
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(raw))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "exa request: bad base_url"}
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-api-key", call.Credential.APIKey)
	client := call.Client
	if client == nil { // called outside the core: still never follow a redirect
		client = e.Client
		if client == nil {
			client = http.DefaultClient
		}
		client = noRedirects(client)
	}
	scrub := newKeyScrubber(call.Credential.APIKey, true)
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return VendorResponse{}, ctx.Err()
		}
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSearchBody))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	if resp.StatusCode/100 != 2 {
		return VendorResponse{}, &VendorError{Status: resp.StatusCode, Message: scrub.text(snippet(body))}
	}
	var reported struct {
		CostDollars struct {
			Total *float64 `json:"total"`
		} `json:"costDollars"`
	}
	if err := json.Unmarshal(body, &reported); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "exa answered non-JSON: " + scrub.text(snippet(body))}
	}
	// Exa reports no units: the request is the unit, priced by the core from
	// the card. The cost is the vendor's report; the card says whether it is
	// used (cost_from_result_meta), else the card's rate is the estimate.
	return VendorResponse{Body: json.RawMessage(body), CostUSD: reported.CostDollars.Total}, nil
}

// exaType is Exa's search type for a SKU: exa.search.<type>.
func exaType(sku string) string {
	switch t := strings.TrimPrefix(sku, "exa.search."); t {
	case "instant", "auto", "deep":
		return t
	}
	return "auto"
}
