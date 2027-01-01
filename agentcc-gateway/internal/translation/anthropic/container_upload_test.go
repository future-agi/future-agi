package anthropic

import (
	"strings"
	"testing"
)

// A file in an Anthropic account has no form in the chat shape. The translation fails,
// and never gives a turn that has lost the file.
func TestContainerUploadIsNotTranslated(t *testing.T) {
	const (
		upload = `{"type":"container_upload","file_id":"file-abc"}`
		// Its source is a string, which ContentBlock does not decode.
		search = `{"type":"search_result","source":"https://example.invalid","title":"T","content":[{"type":"text","text":"found"}]}`
	)
	for name, turn := range map[string]string{
		"alone":                  `{"role":"user","content":[` + upload + `]}`,
		"beside a text":          `{"role":"user","content":[{"type":"text","text":"analyze"},` + upload + `]}`,
		"beside an image":        `{"role":"user","content":[{"type":"image","source":{"type":"base64","media_type":"image/png","data":"AA=="}},` + upload + `]}`,
		"in an assistant turn":   `{"role":"assistant","content":[{"type":"text","text":"here"},` + upload + `]}`,
		"in a turn of any role":  `{"role":"system","content":[` + upload + `]}`,
		"in a tool result":       `{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":[` + upload + `]}]}`,
		"in a result with texts": `{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":[{"type":"text","text":"here"},` + upload + `]}]}`,
		"after a search result":  `{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":[` + search + `,` + upload + `]}]}`,
		"before a search result": `{"role":"user","content":[{"type":"tool_result","tool_use_id":"t","content":[` + upload + `,` + search + `]}]}`,
	} {
		req, _, err := New().RequestToCanonical([]byte(`{"model":"m","max_tokens":5,"messages":[` + turn + `]}`))
		if err == nil || req != nil || !strings.Contains(err.Error(), "container_upload") || strings.Contains(err.Error(), "file-abc") {
			t.Errorf("%s: %+v, %v, want an error that names the block and not the file", name, req, err)
		}
	}
}
