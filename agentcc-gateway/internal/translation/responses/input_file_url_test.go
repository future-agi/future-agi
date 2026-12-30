package responses

import (
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The link stays in the file part, where the guardrails and the adapters read it.
func TestInputFileURLStaysInTheFilePart(t *testing.T) {
	for name, tc := range map[string]struct{ role, part, want string }{
		"file_url": {
			"user", `{"type":"input_file","file_url":" https://files.test/a.pdf","filename":"a.pdf"}`,
			`{"file":{"file_url":"https://files.test/a.pdf","filename":"a.pdf"},"type":"file"}`,
		},
		"file_data": {
			"user", `{"type":"input_file","file_data":"data:application/pdf;base64,AAAA","filename":"a.pdf"}`,
			`{"file":{"file_data":"data:application/pdf;base64,AAAA","filename":"a.pdf"},"type":"file"}`,
		},
		"file_data in the instructions": {
			"developer", `{"type":"input_file","file_data":"data:application/pdf;base64,AAAA"}`,
			`{"file":{"file_data":"data:application/pdf;base64,AAAA"},"type":"file"}`,
		},
	} {
		req, drops, err := New().RequestToCanonical([]byte(`{"model":"m","input":[{"role":"` + tc.role + `","content":[{"type":"input_text","text":"Read this."},` + tc.part + `]}]}`))
		if err != nil || len(drops) != 0 || len(req.Messages) != 1 {
			t.Errorf("%s: %+v, drops %q, error %v", name, req, drops, err)
			continue
		}
		if got, want := string(req.Messages[0].Content), `[{"text":"Read this.","type":"text"},`+tc.want+`]`; got != want {
			t.Errorf("%s: content\n%s, want\n%s", name, got, want)
		}
	}
}

func TestInputFileURLThatCannotBeSentIsRefused(t *testing.T) {
	for name, tc := range map[string]struct{ role, url, code string }{
		"a local file":           {"user", "file:///etc/passwd", "invalid_input"},
		"a script":               {"user", "javascript:alert(1)", "invalid_input"},
		"a path":                 {"user", "invoices/a.pdf", "invalid_input"},
		"a bucket":               {"user", "gs://bucket/a.pdf", "invalid_input"},
		"in the instructions":    {"developer", "https://files.test/a.pdf", "unsupported_responses_feature"},
		"in an earlier answer":   {"assistant", "https://files.test/a.pdf", "unsupported_responses_feature"},
		"in the system messages": {"system", "https://files.test/a.pdf", "unsupported_responses_feature"},
	} {
		_, _, err := New().RequestToCanonical([]byte(`{"model":"m","input":[{"role":"` + tc.role + `","content":[{"type":"input_file","file_url":"` + tc.url + `"}]}]}`))
		var refusal *models.APIError
		if !errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != tc.code {
			t.Errorf("%s: %v, want 400 %s", name, err, tc.code)
			continue
		}
		if strings.Contains(refusal.Message, tc.url) {
			t.Errorf("%s: the refusal repeats the link: %s", name, refusal.Message)
		}
	}
}

// File data or a file id in the same part does not make a refused link acceptable.
func TestInputFileURLIsRefusedBesideOtherFileFields(t *testing.T) {
	const (
		link = `"file_url":"https://files.test/a.pdf"`
		data = `"file_data":"data:application/pdf;base64,AAAA"`
		id   = `"file_id":"file-1"`
	)
	for _, tc := range []struct{ role, fields, code string }{
		{"developer", link + `,` + data, "unsupported_responses_feature"},
		{"system", link + `,` + data, "unsupported_responses_feature"},
		{"assistant", link + `,` + data, "unsupported_responses_feature"},
		{"developer", link + `,` + id, "unsupported_responses_feature"},
		{"assistant", link + `,` + data + `,` + id, "unsupported_responses_feature"},
		{"user", `"file_url":"gs://bucket/a.pdf",` + data, "invalid_input"},
		{"user", `"file_url":"file:///etc/passwd",` + data, "invalid_input"},
		{"user", `"file_url":"javascript:alert(1)",` + data + `,` + id, "invalid_input"},
		{"developer", `"file_url":"gs://bucket/a.pdf",` + data, "invalid_input"},
		{"assistant", `"file_url":"file:///etc/passwd",` + data, "invalid_input"},
	} {
		_, _, err := New().RequestToCanonical([]byte(`{"model":"m","input":[{"role":"` + tc.role + `","content":[{"type":"input_file",` + tc.fields + `}]}]}`))
		var refusal *models.APIError
		if !errors.As(err, &refusal) || refusal.Status != http.StatusBadRequest || refusal.Code != tc.code {
			t.Errorf("%s, %s: %v, want 400 %s", tc.role, tc.fields, err, tc.code)
		}
	}
}

// In a user message a link and file data are both kept, for the adapter to choose from.
func TestInputFileURLBesideFileDataInAUserMessage(t *testing.T) {
	req, drops, err := New().RequestToCanonical([]byte(`{"model":"m","input":[{"role":"user","content":[{"type":"input_file","file_url":"https://files.test/a.pdf","file_data":"data:application/pdf;base64,AAAA"}]}]}`))
	if err != nil || len(drops) != 0 || len(req.Messages) != 1 {
		t.Fatalf("%+v, drops %q, error %v", req, drops, err)
	}
	const want = `[{"file":{"file_data":"data:application/pdf;base64,AAAA","file_url":"https://files.test/a.pdf"},"type":"file"}]`
	if got := string(req.Messages[0].Content); got != want {
		t.Errorf("content\n%s, want\n%s", got, want)
	}
}
