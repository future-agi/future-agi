package gemini

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// minVertexSecretLen matches models.minSecretLen so trivial short strings do
// not cause unrelated upstream errors to be withheld.
const minVertexSecretLen = 8

// Media routes can return multi-megabyte errors. Only inspect a bounded
// envelope and never present a partially inspected diagnostic.
const maxVertexErrorInspectionBytes = 64 * 1024

func vertexRefusalStatus(status int) bool {
	return status == http.StatusUnauthorized || status == http.StatusForbidden
}

// parseError turns an upstream error response into an *models.APIError. When
// the request carried a Vertex bearer credential (such as a per-request OAuth
// access token or a configured Authorization header), either an HTTP or a
// mapped 401/403 calls for a gateway-owned message. The mapped status still
// determines the public error code, including for mid-stream events.
func (p *Provider) withheldVertexError(status int, body []byte, sentSecret string) *models.APIError {
	if strings.TrimSpace(sentSecret) == "" {
		return nil
	}
	oversized := p.vertexAI && len(body) > maxVertexErrorInspectionBytes
	if oversized {
		body = body[:maxVertexErrorInspectionBytes]
	}
	effectiveStatus := effectiveGeminiErrorStatus(status, body)
	withholdAuthStatus := p.vertexAI && (vertexRefusalStatus(status) || vertexRefusalStatus(effectiveStatus))
	if oversized || withholdAuthStatus || errorBodyEchoesSecret(body, sentSecret) {
		slog.Warn("gemini: upstream error body withheld",
			"provider", p.id,
			"upstream_status", status,
		)
		return models.UpstreamRejection(effectiveStatus)
	}
	return nil
}

func (p *Provider) parseError(status int, body []byte, sentSecret string) *models.APIError {
	if withheld := p.withheldVertexError(status, body, sentSecret); withheld != nil {
		return withheld
	}
	if strings.TrimSpace(sentSecret) == "" {
		return parseGeminiError(status, body, p.apiKey)
	}
	return parseGeminiError(status, body, p.apiKey, sentSecret)
}

// effectiveGeminiErrorStatus maps a Gemini/Vertex error status when present in
// either an error object or the first error in an array. Unavailable or
// incomplete envelopes retain the HTTP status for a withheld rejection.
func effectiveGeminiErrorStatus(status int, body []byte) int {
	// Only decode the status. Other fields may be large or provider-specific.
	type statusEnvelope struct {
		Error struct {
			Status string `json:"status"`
		} `json:"error"`
	}
	body = bytes.TrimSpace(body)
	if len(body) > 0 && body[0] == '[' {
		var first [1]statusEnvelope
		if json.Unmarshal(body, &first) == nil && first[0].Error.Status != "" {
			return mapGeminiStatus(first[0].Error.Status)
		}
		return status
	}
	var errResp statusEnvelope
	if json.Unmarshal(body, &errResp) == nil && errResp.Error.Status != "" {
		return mapGeminiStatus(errResp.Error.Status)
	}
	return status
}

// errorBodyEchoesSecret reports whether rawBody contains secret in its raw,
// JSON-escaped, slash-escaped, URL-encoded, or JSON-decoded forms. Checking
// rawBody before parseGeminiError runs ensures a token crossing the 500-byte
// fallback excerpt cut is caught whole before any prefix can survive.
func errorBodyEchoesSecret(rawBody []byte, secret string) bool {
	if len(rawBody) == 0 {
		return false
	}
	forms := vertexSecretForms(secret)
	if len(forms) == 0 {
		return false
	}
	for _, form := range forms {
		if bytes.Contains(rawBody, []byte(form)) {
			return true
		}
	}
	return jsonContainsSecret(rawBody, forms)
}

func vertexSecretForms(secret string) []string {
	secret = strings.TrimSpace(secret)
	if len(secret) < minVertexSecretLen {
		return nil
	}
	forms := []string{secret}
	add := func(candidate string) {
		if candidate == "" || slices.Contains(forms, candidate) {
			return
		}
		forms = append(forms, candidate)
	}
	if escaped, err := json.Marshal(secret); err == nil && len(escaped) >= 2 {
		add(string(escaped[1 : len(escaped)-1]))
	}
	if strings.Contains(secret, "/") {
		add(strings.ReplaceAll(secret, "/", `\/`))
	}
	add(url.QueryEscape(secret))
	add(url.PathEscape(secret))
	return forms
}

// jsonContainsSecret walks decoded JSON strings and keys iteratively so
// arbitrary \uXXXX or \/ escapes inside error objects, arrays, or details
// fields are matched without risking deep recursion.
func jsonContainsSecret(raw []byte, forms []string) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || (trimmed[0] != '{' && trimmed[0] != '[' && trimmed[0] != '"') {
		return false
	}
	var root any
	if err := json.Unmarshal(trimmed, &root); err != nil {
		return false
	}
	stack := []any{root}
	for len(stack) > 0 {
		curr := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		switch v := curr.(type) {
		case string:
			for _, form := range forms {
				if strings.Contains(v, form) {
					return true
				}
			}
		case map[string]any:
			for k, val := range v {
				for _, form := range forms {
					if strings.Contains(k, form) {
						return true
					}
				}
				stack = append(stack, val)
			}
		case []any:
			stack = append(stack, v...)
		}
	}
	return false
}

// vertexNativeStreamFilter wraps a native GenAI SSE body when the request
// carried a Vertex bearer credential. Any mid-stream error event that is a
// Vertex 401/403 refusal, oversized, or echoes the sent credential is replaced
// with a fixed gateway-owned error event so neither the caller nor server logs
// can see the echoed credential or upstream diagnostic.
type vertexNativeStreamFilter struct {
	p          *Provider
	req        *http.Request
	sentSecret string
	src        io.ReadCloser
	events     *streaming.EventReader
	buf        []byte
	err        error
}

func (p *Provider) filterNativeStream(req *http.Request, body io.ReadCloser, sentSecret string) io.ReadCloser {
	if strings.TrimSpace(sentSecret) == "" {
		return body
	}
	return &vertexNativeStreamFilter{
		p:          p,
		req:        req,
		sentSecret: sentSecret,
		src:        body,
		events:     streaming.NewEventReader(body),
	}
}

func (f *vertexNativeStreamFilter) Read(b []byte) (int, error) {
	for len(f.buf) == 0 {
		if f.err != nil {
			return 0, f.err
		}
		ev, err := f.events.Next()
		if len(ev.Raw) > 0 {
			data := bytes.TrimSpace(ev.Data())
			if bytes.HasPrefix(data, []byte(`{"error"`)) {
				if withheld := f.p.withheldVertexError(http.StatusBadGateway, data, f.sentSecret); withheld != nil {
					if withheld.Status == http.StatusUnauthorized && f.p.tokenProvider != nil {
						f.p.tokenProvider.Invalidate(sentToken(f.req))
					}
					f.buf = genaifmt.StreamErrorEvent(models.ErrUpstreamProvider(0, "upstream reported an error in the stream"))
				} else {
					f.buf = ev.Raw
				}
			} else {
				f.buf = ev.Raw
			}
		}
		if err != nil {
			f.err = err
		}
	}
	n := copy(b, f.buf)
	f.buf = f.buf[n:]
	if len(f.buf) == 0 && f.err != nil {
		return n, f.err
	}
	return n, nil
}

func (f *vertexNativeStreamFilter) Close() error {
	return f.src.Close()
}
