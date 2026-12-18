package anthropicfmt

import "testing"

func TestExtractUsage(t *testing.T) {
	tests := []struct {
		name                          string
		body                          string
		wantIn, wantOut, wantCachedIn int
	}{
		{"no caching", `{"usage":{"input_tokens":10,"output_tokens":5}}`, 10, 5, 0},
		{"prompt caching", `{"usage":{"input_tokens":10,"cache_creation_input_tokens":100,"cache_read_input_tokens":900,"output_tokens":5}}`, 1010, 5, 900},
		{"malformed body", `not json`, 0, 0, 0},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			usage := ExtractUsage([]byte(tt.body))
			in, out, cached := usage.PromptTokens, usage.CompletionTokens, usage.PromptDetails.CachedTokens
			if in != tt.wantIn || out != tt.wantOut || cached != tt.wantCachedIn {
				t.Errorf("ExtractUsage = %d/%d/%d, want %d/%d/%d", in, out, cached, tt.wantIn, tt.wantOut, tt.wantCachedIn)
			}
		})
	}
}
