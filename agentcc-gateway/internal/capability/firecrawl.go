package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
)

// The fetch capability and its Firecrawl adapter.
//
// Vendor API: POST <base_url>/v2/scrape, Authorization: Bearer <key>.
// https://docs.firecrawl.dev/api-reference/endpoint/scrape
// The answer is {"success": bool, "data": {"markdown", "html", "links",
// "metadata": {"title", "sourceURL", "statusCode", "creditsUsed", ...}}}.
const (
	FirecrawlVendor = "firecrawl"

	firecrawlPath    = "/v2/scrape"
	maxFirecrawlBody = 4 << 20
)

// FirecrawlAdapter calls Firecrawl's scrape API.
//
// The fetch request body is {"url": "https://...", "format"?: "markdown" |
// "html" | "links", "only_main_content"?: bool}. Only these fields are
// mapped: nothing else reaches the vendor, so a caller cannot switch on a
// priced vendor feature.
type FirecrawlAdapter struct {
	Client *http.Client
}

// Call implements Adapter. The key is read from the credential here, at send
// time, and goes only into the Authorization header.
func (f FirecrawlAdapter) Call(ctx context.Context, call VendorCall) (VendorResponse, error) {
	scrub := newKeyScrubber(call.Credential.APIKey, true)
	if call.Credential.BaseURL == "" {
		return VendorResponse{}, &VendorError{Message: "firecrawl has no base_url"}
	}
	var in fetchRequest
	if err := json.Unmarshal(call.Request.Body, &in); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "fetch body must be a JSON object"}
	}
	if err := validFetchURL(in.URL); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: err.Error()}
	}
	format := in.Format
	switch format {
	case "":
		format = "markdown"
	case "markdown", "html", "links":
	default:
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "format must be markdown, html or links"}
	}
	out := map[string]any{"url": in.URL, "formats": []string{format}}
	if in.OnlyMainContent != nil {
		out["onlyMainContent"] = *in.OnlyMainContent
	}
	payload, err := json.Marshal(out)
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "firecrawl request not encodable"}
	}
	endpoint := strings.TrimRight(call.Credential.BaseURL, "/") + firecrawlPath
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: "firecrawl request not buildable"}
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+call.Credential.APIKey)
	client := call.Client
	if client == nil { // outside the core: still never follow a redirect
		client = noRedirects(f.Client)
	}
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return VendorResponse{}, ctx.Err()
		}
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxFirecrawlBody))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	if resp.StatusCode/100 != 2 {
		return VendorResponse{}, &VendorError{Status: resp.StatusCode, Message: scrub.text(snippet(raw))}
	}
	return firecrawlResponse(call.SKU.SKU, raw, scrub)
}

// firecrawlResponse normalizes Firecrawl's answer. The vendor reports pages
// as metadata.creditsUsed and no dollar cost, so the core prices the reported
// units at the card's rate.
func firecrawlResponse(sku string, raw []byte, scrub keyScrubber) (VendorResponse, error) {
	var v struct {
		Success bool   `json:"success"`
		Error   string `json:"error"`
		Data    struct {
			Markdown string   `json:"markdown"`
			HTML     string   `json:"html"`
			Links    []string `json:"links"`
			Metadata struct {
				Title       string   `json:"title"`
				SourceURL   string   `json:"sourceURL"`
				StatusCode  int      `json:"statusCode"`
				CreditsUsed *float64 `json:"creditsUsed"`
			} `json:"metadata"`
		} `json:"data"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "firecrawl answered non-JSON: " + scrub.text(snippet(raw))}
	}
	if !v.Success {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "firecrawl reported failure: " + scrub.text(snippet([]byte(v.Error)))}
	}
	body, err := json.Marshal(map[string]any{
		"provider":    FirecrawlVendor,
		"url":         v.Data.Metadata.SourceURL,
		"title":       v.Data.Metadata.Title,
		"status_code": v.Data.Metadata.StatusCode,
		"markdown":    v.Data.Markdown,
		"html":        v.Data.HTML,
		"links":       v.Data.Links,
	})
	if err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "firecrawl answer not encodable"}
	}
	out := VendorResponse{Body: body}
	if c := v.Data.Metadata.CreditsUsed; c != nil && *c > 0 {
		out.Units = []Unit{{SKU: sku, Count: *c}}
	}
	return out, nil
}
