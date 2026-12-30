package middleware

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestIsGenAIPathRecognizesOnlySupportedModelActions(t *testing.T) {
	tests := []struct {
		path string
		want bool
	}{
		{"/v1beta/models/gemini-2.0-flash:generateContent", true},
		{"/v1beta/models/openai/gpt-oss-20b:free:streamGenerateContent", true},
		{"/v1/models/gemini-2.0-flash:generateContent", true},
		{"/v1alpha/models/gemini-2.0-flash:countTokens", true},
		{"/v1/models/openrouter/x:free", false},
		{"/v1/models/gemini-2.0-flash", false},
		{"/v1/models/gemini-2.0-flash:unknownAction", false},
		{"/v1/chat/completions", false},
		{"//v1/models/gemini-2.0-flash:generateContent", true},
		{"/./v1/models/gemini-2.0-flash:generateContent", true},
	}
	for _, tc := range tests {
		t.Run(tc.path, func(t *testing.T) {
			if got := isGenAIPath(tc.path); got != tc.want {
				t.Fatalf("isGenAIPath(%q) = %v, want %v", tc.path, got, tc.want)
			}
		})
	}
}

func TestIsGenAIRequestRequiresPostForVersionedRoots(t *testing.T) {
	tests := []struct {
		method string
		path   string
		want   bool
	}{
		{http.MethodPost, "/v1/models/gemini-2.0-flash:generateContent", true},
		{http.MethodGet, "/v1/models/gemini-2.0-flash:generateContent", false},
		{http.MethodPost, "/v1/models/openrouter/x:free", false},
		{http.MethodPost, "/v1beta/models/gemini-2.0-flash:generateContent", true},
		{http.MethodGet, "/v1beta/models/gemini-2.0-flash:generateContent", true},
	}
	for _, tc := range tests {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			if got := isGenAIRequest(req); got != tc.want {
				t.Fatalf("isGenAIRequest(%s %s) = %v, want %v", tc.method, tc.path, got, tc.want)
			}
		})
	}
}
