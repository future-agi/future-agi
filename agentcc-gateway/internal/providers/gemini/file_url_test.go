package gemini

import (
	"encoding/json"
	"testing"
)

func TestFileURLIsFileData(t *testing.T) {
	const text = `{"type":"text","text":"Read this."}`
	file := func(mimeType, uri string) string {
		return `{"fileData":{"mimeType":"` + mimeType + `","fileUri":"` + uri + `"}}`
	}
	for _, tc := range []struct{ name, file, want string }{
		{"file_url", `{"file_url":"https://files.test/a.pdf"}`, file("application/pdf", "https://files.test/a.pdf")},
		{"file_url without an extension", `{"file_url":"https://files.test/download"}`, file("application/pdf", "https://files.test/download")},
		{"file_url with a file name", `{"file_url":"https://files.test/download","filename":"a.csv"}`, file("text/csv", "https://files.test/download")},
		{"file_url of a text", `{"file_url":"https://files.test/a.txt?sig=1"}`, file("text/plain", "https://files.test/a.txt?sig=1")},
		{"file_url beside a file id", `{"file_url":"https://files.test/a.pdf","file_id":"file-1"}`, file("application/pdf", "https://files.test/a.pdf")},
		{"file_url beside file_data", `{"file_url":"https://files.test/a.pdf","file_data":"data:application/pdf;base64,JVBERi0x"}`, `{"inlineData":{"mimeType":"application/pdf","data":"JVBERi0x"}}`},
		{"no web address", `{"file_url":"file:///etc/passwd"}`, ""},
		// As before.
		{"file_data", `{"file_data":"data:application/pdf;base64,JVBERi0x","filename":"a.pdf"}`, `{"inlineData":{"mimeType":"application/pdf","data":"JVBERi0x"}}`},
		{"file_id", `{"file_id":"https://files.test/a.pdf"}`, file("application/octet-stream", "https://files.test/a.pdf")},
		{"file_id with a format", `{"file_id":"https://files.test/a","format":"video/mp4"}`, file("video/mp4", "https://files.test/a")},
		{"file_id beside file_data that is none", `{"file_id":"https://files.test/a.pdf","file_data":"JVBERi0x"}`, ""},
		{"file_id in Cloud Storage beside file_data that is none", `{"file_id":"gs://bucket/a.pdf","file_data":"JVBERi0x"}`, ""},
	} {
		const sent = `{"text":"Read this."}`
		want := `[` + sent + `,` + tc.want + `,` + sent + `]`
		if tc.want == "" {
			want = `[` + sent + `,` + sent + `]`
		}
		parts, err := translateVisionContent(json.RawMessage(`[` + text + `,{"type":"file","file":` + tc.file + `},` + text + `]`))
		if err != nil {
			t.Errorf("%s: %v", tc.name, err)
			continue
		}
		got, err := json.Marshal(parts)
		if err != nil || string(got) != want {
			t.Errorf("%s: %v\n%s, want\n%s", tc.name, err, got, want)
		}
	}
}
