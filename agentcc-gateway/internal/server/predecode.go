package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type preDecodeCheck struct {
	beforeRead func(*http.Request) *models.APIError
	afterRead  func(*http.Request, []byte) *models.APIError
}

// preDecodeRefusal builds cheap pre-decode admission checks so keys that are
// already over their body-independent RPM limit or requesting a model outside
// their AllowedModels list are refused before the full JSON body is decoded.
func preDecodeRefusal(engine *pipeline.Engine, keyStore *auth.KeyStore, tenants *tenant.Store) preDecodeCheck {
	if engine == nil || keyStore == nil {
		return preDecodeCheck{}
	}
	rl, _ := engine.Plugin("ratelimit").(*ratelimitplugin.Plugin)

	lookupKey := func(r *http.Request) (*auth.APIKey, string) {
		id, ok := middleware.KeyIdentity(r.Context())
		if !ok || id.KeyID == "" {
			return nil, ""
		}
		return keyStore.Get(id.KeyID), id.OrgID
	}

	return preDecodeCheck{
		beforeRead: func(r *http.Request) *models.APIError {
			if rl == nil {
				return nil
			}
			key, orgID := lookupKey(r)
			if key == nil || len(key.AllowedModels) > 0 {
				// Keys with AllowedModels defer the RPM check until after the
				// top-level model field is inspected so 403 model_not_permitted
				// keeps precedence over 429 rate_limit_exceeded.
				return nil
			}
			if preDecodeCacheActive(engine, tenants, orgID) || preDecodeKeyPolicyActive(engine, tenants, orgID, key) {
				return nil
			}
			return rl.CheckPreDecodeRPM(r.Context(), key)
		},
		afterRead: func(r *http.Request, raw []byte) *models.APIError {
			key, orgID := lookupKey(r)
			if key == nil || len(key.AllowedModels) == 0 {
				return nil
			}
			model, hasModel, validObj := peekTopLevelModel(raw)
			if !validObj {
				// Let the handler decode and return 400 invalid_json.
				return nil
			}
			if hasModel && model != "" && !strings.EqualFold(strings.TrimSpace(model), "auto") {
				if code, reason := eligibility.CheckKeyACL(&eligibility.Input{
					Model: model,
					Key:   eligibility.KeyACL{AllowedModels: strings.Join(key.AllowedModels, ",")},
				}); code != "" {
					return &models.APIError{
						Status:   http.StatusForbidden,
						Type:     models.ErrTypePermission,
						Code:     "model_not_permitted",
						Message:  reason,
						Metadata: map[string]string{"reason": code},
					}
				}
			}
			if rl == nil || preDecodeCacheActive(engine, tenants, orgID) || preDecodeKeyPolicyActive(engine, tenants, orgID, key) {
				return nil
			}
			return rl.CheckPreDecodeRPM(r.Context(), key)
		},
	}
}

func preDecodeCacheActive(engine *pipeline.Engine, tenants *tenant.Store, orgID string) bool {
	if engine == nil || engine.Plugin("cache") == nil {
		return false
	}
	if tenants == nil || orgID == "" {
		return true
	}
	cfg := tenants.Get(orgID)
	return cfg == nil || cfg.Cache == nil || cfg.Cache.Enabled
}

func preDecodeKeyPolicyActive(engine *pipeline.Engine, tenants *tenant.Store, orgID string, key *auth.APIKey) bool {
	if engine == nil || engine.Plugin("guardrails") == nil || tenants == nil || orgID == "" || key == nil || key.ID == "" {
		return false
	}
	cfg := tenants.Get(orgID)
	if cfg == nil || cfg.Guardrails == nil || len(cfg.Guardrails.KeyPolicies) == 0 {
		return false
	}
	for _, pol := range cfg.Guardrails.KeyPolicies {
		if pol == nil || strings.EqualFold(pol.Mode, "monitor") {
			continue
		}
		for _, kid := range pol.KeyIDs {
			if kid == key.ID {
				return true
			}
		}
	}
	return false
}

func writePreDecodeError(w http.ResponseWriter, r *http.Request, apiErr *models.APIError) {
	for k, v := range apiErr.Headers {
		w.Header().Set(k, v)
	}
	if r != nil && (r.URL.Path == "/v1/messages" || r.URL.Path == "/v1/messages/count_tokens") {
		models.SetRetryAfter(w, apiErr)
		writeAnthropicErrorFromError(w, apiErr)
		return
	}
	models.WriteError(w, apiErr)
}

// peekTopLevelModel extracts the top-level JSON string field "model" from raw
// without allocating structs, maps, or slices for any other field in the body.
// It scans the top-level object to its closing brace so duplicate keys match
// encoding/json's last-wins behavior and malformed JSON returns validObj=false
// so the handler's standard invalid_json error runs instead.
func peekTopLevelModel(raw []byte) (string, bool, bool) {
	pos := skipJSONWS(raw, 0)
	if pos >= len(raw) || raw[pos] != '{' {
		return "", false, false
	}
	pos = skipJSONWS(raw, pos+1)
	if pos >= len(raw) {
		return "", false, false
	}
	if raw[pos] == '}' {
		return "", false, skipJSONWS(raw, pos+1) == len(raw)
	}

	var (
		foundModel string
		found      bool
	)
	for {
		if pos >= len(raw) || raw[pos] != '"' {
			return "", false, false
		}
		keyEnd, ok := scanJSONString(raw, pos)
		if !ok {
			return "", false, false
		}
		keySlice := raw[pos:keyEnd]
		isModelKey := false
		if bytes.Equal(keySlice, []byte(`"model"`)) {
			isModelKey = true
		} else if bytes.IndexByte(keySlice, '\\') >= 0 {
			var k string
			if json.Unmarshal(keySlice, &k) == nil && k == "model" {
				isModelKey = true
			}
		}

		pos = skipJSONWS(raw, keyEnd)
		if pos >= len(raw) || raw[pos] != ':' {
			return "", false, false
		}
		pos = skipJSONWS(raw, pos+1)
		if pos >= len(raw) {
			return "", false, false
		}

		if isModelKey && raw[pos] == '"' {
			valEnd, ok := scanJSONString(raw, pos)
			if !ok {
				return "", false, false
			}
			var m string
			if json.Unmarshal(raw[pos:valEnd], &m) != nil {
				return "", false, false
			}
			foundModel = m
			found = true
			pos = valEnd
		} else {
			if isModelKey {
				// Any non-string "model" value (e.g. 0, {}, [], true, null)
				// fails standard Go struct decoding with 400 invalid_json even
				// if a later duplicate "model" key is a string; bail out so
				// the handler returns 400 rather than 403 model_not_permitted.
				return "", false, false
			}
			nextPos, ok := skipJSONValue(raw, pos)
			if !ok {
				return "", false, false
			}
			pos = nextPos
		}

		pos = skipJSONWS(raw, pos)
		if pos >= len(raw) {
			return "", false, false
		}
		switch raw[pos] {
		case ',':
			pos = skipJSONWS(raw, pos+1)
			continue
		case '}':
			if skipJSONWS(raw, pos+1) != len(raw) {
				return "", false, false
			}
			return foundModel, found, true
		default:
			return "", false, false
		}
	}
}

func skipJSONWS(b []byte, pos int) int {
	for pos < len(b) {
		switch b[pos] {
		case ' ', '\t', '\r', '\n':
			pos++
		default:
			return pos
		}
	}
	return pos
}

func scanJSONString(b []byte, pos int) (int, bool) {
	if pos >= len(b) || b[pos] != '"' {
		return pos, false
	}
	pos++
	for pos < len(b) {
		c := b[pos]
		if c == '"' {
			return pos + 1, true
		}
		if c == '\\' {
			pos += 2
			continue
		}
		if c < 0x20 {
			return pos, false
		}
		pos++
	}
	return pos, false
}

func skipJSONValue(b []byte, pos int) (int, bool) {
	if pos >= len(b) {
		return pos, false
	}
	switch b[pos] {
	case '"':
		return scanJSONString(b, pos)
	case '{', '[':
		depth := 0
		for pos < len(b) {
			switch b[pos] {
			case '"':
				nextPos, ok := scanJSONString(b, pos)
				if !ok {
					return pos, false
				}
				pos = nextPos
				continue
			case '{', '[':
				depth++
			case '}', ']':
				depth--
				if depth == 0 {
					return pos + 1, true
				}
			}
			pos++
		}
		return pos, false
	default:
		start := pos
		for pos < len(b) {
			switch b[pos] {
			case ' ', '\t', '\r', '\n', ',', '}', ']':
				if pos == start {
					return pos, false
				}
				return pos, true
			default:
				pos++
			}
		}
		return pos, pos > start
	}
}
