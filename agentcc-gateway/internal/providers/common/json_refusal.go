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
	return saysWhy(body) && !bytes.Contains(bytes.ToLower(body), []byte("api key"))
}

// IsRateLimited reports whether a provider's error answer says in such JSON that it has too
// many requests, as Mistral does: {"object":"error","message":...,"code":"1300"}. The caller
// gets the 429 then, and can wait.
func IsRateLimited(status int, body []byte) bool {
	return status == http.StatusTooManyRequests && saysWhy(body)
}

// saysWhy reports whether body is a JSON object that gives a reason in one of these members.
func saysWhy(body []byte) bool {
	var said struct {
		Detail  json.RawMessage `json:"detail"`
		Message json.RawMessage `json:"message"`
		Error   json.RawMessage `json:"error"`
	}
	if json.Unmarshal(body, &said) != nil {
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
