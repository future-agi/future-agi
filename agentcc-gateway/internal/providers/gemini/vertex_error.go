package gemini

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/url"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// minVertexSecretLen matches models.minSecretLen so trivial short strings do
// not cause unrelated upstream errors to be withheld.
const minVertexSecretLen = 8

// parseError turns an upstream error response into an *models.APIError. When
// the request carried a Vertex bearer credential (such as a per-request OAuth
// access token or a configured Authorization header), any 401/403 upstream
// error — determined from effectiveGeminiErrorStatus so mid-stream
// UNAUTHENTICATED/PERMISSION_DENIED events are included — and any other error
// whose body echoes the sent credential is withheld and replaced with a
// gateway-owned rejection carrying only the mapped status, type, code and fixed
// message. Nothing from the body reaches the caller or any log sink.
func (p *Provider) parseError(status int, body []byte, sentSecret string) *models.APIError {
	effectiveStatus := effectiveGeminiErrorStatus(status, body)
	withholdAuthStatus := p.vertexAI && strings.TrimSpace(sentSecret) != "" &&
		(effectiveStatus == http.StatusUnauthorized || effectiveStatus == http.StatusForbidden)
	if withholdAuthStatus || errorBodyEchoesSecret(body, sentSecret) {
		slog.Warn("gemini: upstream error body withheld",
			"provider", p.id,
			"upstream_status", status,
		)
		return models.UpstreamRejection(effectiveStatus)
	}
	return parseGeminiError(status, body)
}

// effectiveGeminiErrorStatus maps a Gemini/Vertex error status when present in
// either an error object or a single-element error array, falling back to the
// HTTP status otherwise.
func effectiveGeminiErrorStatus(status int, body []byte) int {
	var errResp geminiErrorResponse
	if json.Unmarshal(body, &errResp) == nil && errResp.Error.Status != "" {
		return mapGeminiStatus(errResp.Error.Status)
	}
	var errList []geminiErrorResponse
	if json.Unmarshal(body, &errList) == nil && len(errList) > 0 && errList[0].Error.Status != "" {
		return mapGeminiStatus(errList[0].Error.Status)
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
