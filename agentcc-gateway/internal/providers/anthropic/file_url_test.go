package anthropic

import (
	"encoding/json"
	"testing"
)

func TestFileURLIsADocumentBlock(t *testing.T) {
	const (
		text     = `{"type":"text","text":"Read this."}`
		document = `{"type":"document","source":{"type":"url","url":"https://files.test/a.pdf"}`
	)
	for _, tc := range []struct{ name, part, want string }{
		{"file_url", `{"type":"file","file":{"file_url":"https://files.test/a.pdf","filename":"a.pdf"}}`, document + `}`},
		{"file_url with a cache mark", `{"type":"file","file":{"file_url":"https://files.test/a.pdf"},"cache_control":{"type":"ephemeral"}}`, document + `,"cache_control":{"type":"ephemeral"}}`},
		{"file_url beside a file id", `{"type":"file","file":{"file_url":"https://files.test/a.pdf","file_id":"file-1"}}`, document + `}`},
		{"file_url beside file_data", `{"type":"file","file":{"file_url":"https://files.test/a.pdf","file_data":"data:application/pdf;base64,JVBERi0x"}}`, `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"JVBERi0x"}}`},
		{"no web address", `{"type":"file","file":{"file_url":"file:///etc/passwd"}}`, ""},
		// As before.
		{"file_data", `{"type":"file","file":{"file_data":"data:application/pdf;base64,JVBERi0x","filename":"a.pdf"}}`, `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"JVBERi0x"}}`},
		{"file_id", `{"type":"file","file":{"file_id":"https://files.test/a.mp4","format":"video/mp4"}}`, `{"type":"image","source":{"type":"url","url":"https://files.test/a.mp4"}}`},
	} {
		want := `[` + text + `,` + tc.want + `,` + text + `]`
		if tc.want == "" {
			want = `[` + text + `,` + text + `]`
		}
		blocks, err := translateVisionContent(json.RawMessage(`[` + text + `,` + tc.part + `,` + text + `]`))
		if err != nil {
			t.Errorf("%s: %v", tc.name, err)
			continue
		}
		got, err := json.Marshal(blocks)
		if err != nil || string(got) != want {
			t.Errorf("%s: %v\n%s, want\n%s", tc.name, err, got, want)
		}
	}
}
