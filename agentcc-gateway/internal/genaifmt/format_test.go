package genaifmt

import "testing"

// The action is what stands behind the last colon: a model's own name can hold
// colons and slashes.
func TestExtractModelFromPath(t *testing.T) {
	for _, c := range []struct {
		path, model, action string
		wantErr             bool
	}{
		{path: "gemini-3.8-flash:generateContent", model: "gemini-3.8-flash", action: "generateContent"},
		{path: "openai/gpt-oss-20b:free:streamGenerateContent", model: "openai/gpt-oss-20b:free", action: "streamGenerateContent"},
		{path: "us.anthropic.claude-haiku-4-5-20251001-v1:0:countTokens", model: "us.anthropic.claude-haiku-4-5-20251001-v1:0", action: "countTokens"},
		{path: "gemini-3.8-flash", wantErr: true},
		{path: ":generateContent", wantErr: true},
		{path: "openai/gpt-oss-20b:free", wantErr: true},
		{path: "gemini-3.8-flash:generateContent/more", wantErr: true},
	} {
		model, action, err := ExtractModelFromPath(c.path)
		if (err != nil) != c.wantErr || model != c.model || action != c.action {
			t.Errorf("ExtractModelFromPath(%q) = %q, %q, %v; want %q, %q, error %v", c.path, model, action, err, c.model, c.action, c.wantErr)
		}
	}
}
