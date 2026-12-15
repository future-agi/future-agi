package capability

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
)

// The Jina Reader adapter for the fetch capability.
//
// Vendor API: GET <base_url>/<target url>, Authorization: Bearer <key>,
// Accept: application/json, X-Return-Format: markdown | html.
// https://jina.ai/reader/
// The answer is {"code", "status", "data": {"title", "description", "url",
// "content", "usage": {"tokens"}}}.
const (
	JinaVendor     = "jina"
	maxJinaBody    = 4 << 20
	jinaFormatHdr  = "X-Return-Format"
	jinaDefaultFmt = "markdown"
)

// JinaAdapter calls Jina Reader.
//
// The fetch request body is {"url": "https://...", "format"?: "markdown" |
// "html"}. Only these fields are mapped. Reader reports tokens, not the
// card's request unit, and no dollar cost, so the core prices one request
// at the card.
type JinaAdapter struct {
	Client *http.Client
}

// Call implements Adapter. The key is read from the credential here, at send
// time, and goes only into the Authorization header.
func (j JinaAdapter) Call(ctx context.Context, call VendorCall) (VendorResponse, error) {
	scrub := newKeyScrubber(call.Credential.APIKey, true)
	if call.Credential.BaseURL == "" {
		return VendorResponse{}, &VendorError{Message: "jina has no base_url"}
	}
	// The core bounds units only for a managed candidate; Jina's card is
	// byok_only, so the card's per-call cap is enforced here, before any call.
	if bound := maxUnits(call.SKU); call.Request.Units > bound {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "units exceed the card's per-call maximum"}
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
		format = jinaDefaultFmt
	case "markdown", "html":
	default:
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "format must be markdown or html"}
	}
	endpoint := strings.TrimRight(call.Credential.BaseURL, "/") + "/" + in.URL
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadRequest, Message: "url not usable"}
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set(jinaFormatHdr, format)
	req.Header.Set("Authorization", "Bearer "+call.Credential.APIKey)
	client := call.Client
	if client == nil { // outside the core: still never follow a redirect
		client = noRedirects(j.Client)
	}
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return VendorResponse{}, ctx.Err()
		}
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxJinaBody))
	if err != nil {
		return VendorResponse{}, &VendorError{Message: scrub.text(err.Error())}
	}
	if resp.StatusCode/100 != 2 {
		return VendorResponse{}, &VendorError{Status: resp.StatusCode, Message: scrub.text(snippet(raw))}
	}
	return jinaResponse(raw, format, scrub)
}

func jinaResponse(raw []byte, format string, scrub keyScrubber) (VendorResponse, error) {
	var v struct {
		Code int `json:"code"`
		Data struct {
			Title       string `json:"title"`
			Description string `json:"description"`
			URL         string `json:"url"`
			Content     string `json:"content"`
		} `json:"data"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "jina answered non-JSON: " + scrub.text(snippet(raw))}
	}
	if v.Code >= 400 {
		return VendorResponse{}, &VendorError{Status: v.Code, Message: "jina reported failure: " + scrub.text(snippet(raw))}
	}
	out := map[string]any{
		"provider":    JinaVendor,
		"url":         v.Data.URL,
		"title":       v.Data.Title,
		"description": v.Data.Description,
	}
	out[format] = v.Data.Content
	body, err := json.Marshal(out)
	if err != nil {
		return VendorResponse{}, &VendorError{Status: http.StatusBadGateway, Message: "jina answer not encodable"}
	}
	return VendorResponse{Body: body}, nil
}
