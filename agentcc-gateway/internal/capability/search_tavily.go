package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
)

// The search capability's Tavily vendor. Vendor docs:
// https://docs.tavily.com/documentation/api-reference/endpoint/search
const (
	// TavilyVendor is Tavily's vendor id, as its price card names it.
	TavilyVendor = "tavily"
	// tavilyDefaultBaseURL is the card's fixed https host, used when the
	// operator entry sets no base_url.
	tavilyDefaultBaseURL = "https://api.tavily.com"
	tavilySearchPath     = "/search"
	// maxTavilyBody bounds what Tavily may return.
	maxTavilyBody = 4 << 20
)

// TavilyAdapter calls Tavily's search API: POST <base_url>/search with the
// key as a Bearer token.
type TavilyAdapter struct {
	// Client is used only when the call carries none (outside the core); it
	// never follows a redirect either way.
	Client *http.Client
}

// Call implements Adapter. The key is read from the credential here, at send
// time, and set on the outgoing request only.
func (a TavilyAdapter) Call(ctx context.Context, call VendorCall) (VendorResponse, error) {
	payload, err := tavilyPayload(call)
	if err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: err.Error()}
	}
	base := call.Credential.BaseURL
	if base == "" {
		base = tavilyDefaultBaseURL
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(base, "/")+tavilySearchPath, bytes.NewReader(payload))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "invalid tavily endpoint"}
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+call.Credential.APIKey)
	client := call.Client
	if client == nil {
		c := a.Client
		if c == nil {
			c = http.DefaultClient
		}
		client = noRedirects(c)
	}
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return VendorResponse{}, ctx.Err()
		}
		// The transport error can quote the URL; the key is never in it, but
		// keep the message to the failure class.
		return VendorResponse{}, &VendorError{Message: "tavily request failed"}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxTavilyBody))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "tavily response unreadable"}
	}
	if resp.StatusCode/100 != 2 {
		return VendorResponse{}, &VendorError{Status: resp.StatusCode, Message: snippet(raw)}
	}
	if !json.Valid(raw) {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "tavily answered non-JSON"}
	}
	// Tavily reports no dollar cost; its usage.credits is not a SKU unit
	// count. The core prices the call from the card (rate card).
	return VendorResponse{Body: json.RawMessage(raw)}, nil
}

// tavilyPayload maps the normalized search input (the same one every search
// vendor receives) to Tavily's request: query, max_results, the domain filter
// as include_domains, and search_depth from the SKU's tier. Raw vendor-shaped
// fields in the body are not forwarded.
func tavilyPayload(call VendorCall) ([]byte, error) {
	var in searchInput
	if err := json.Unmarshal(call.Request.Body, &in); err != nil {
		return nil, fmt.Errorf("search request must be a JSON object")
	}
	query, err := in.QueryString()
	if err != nil || strings.TrimSpace(query) == "" {
		return nil, fmt.Errorf("search request needs a non-empty query")
	}
	depth := "basic"
	if strings.HasSuffix(call.SKU.SKU, ".advanced") {
		depth = "advanced"
	}
	out := map[string]any{"query": query, "search_depth": depth}
	if in.MaxResults > 0 {
		out["max_results"] = min(in.MaxResults, maxSearchResults)
	}
	if len(in.SearchDomainFilter) > 0 {
		out["include_domains"] = in.SearchDomainFilter
	}
	return json.Marshal(out)
}
