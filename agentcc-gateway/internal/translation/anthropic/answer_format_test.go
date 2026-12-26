package anthropic

import (
	"slices"
	"testing"
)

// The field was not read before. What is no format does not refuse the request
// now; the answer names the field.
func TestAnswerFormatThatIsNoneIsNamed(t *testing.T) {
	for _, value := range []string{`"json"`, `[1]`, `{"type":5}`, `{"type":"json_schema"}`, `{"type":"text"}`, `{}`} {
		for _, field := range []string{`"output_format":` + value, `"output_config":{"format":` + value + `}`} {
			req, drops, err := New().RequestToCanonical([]byte(`{"model":"m","max_tokens":9,"messages":[{"role":"user","content":"hi"}],` + field + `}`))
			if err != nil || req.ResponseFormat != nil || !slices.Contains(drops, "output_format_unsupported") {
				t.Errorf("%s: %v, named %v", field, err, drops)
			}
		}
	}
}
