package common

import (
	"bytes"
	"encoding/json"
	"net/http"
	"slices"
)

// IsRefusedRequest reports whether a provider's error answer refuses the request itself,
// in JSON that is not OpenAI's error object: {"detail": ...} of FastAPI servers,
// {"message": ...} of older vLLM servers, or {"error": "..."}. The caller gets the
// provider's status then, not a 502, which clients send again. Another body can come
// from a proxy on the way to the provider, and one about the API key is not the
// caller's mistake.
func IsRefusedRequest(status int, body []byte) bool {
	if status != http.StatusBadRequest && status != http.StatusRequestEntityTooLarge && status != http.StatusUnprocessableEntity {
		return false
	}
	var said struct {
		Detail  json.RawMessage `json:"detail"`
		Message json.RawMessage `json:"message"`
		Error   json.RawMessage `json:"error"`
	}
	if json.Unmarshal(body, &said) != nil || bytes.Contains(bytes.ToLower(body), []byte("api key")) {
		return false
	}
	return slices.ContainsFunc([]json.RawMessage{said.Detail, said.Message, said.Error}, func(why json.RawMessage) bool {
		switch string(bytes.TrimSpace(why)) {
		case "", "null", `""`, "{}", "[]":
			return false
		}
		return true
	})
}
