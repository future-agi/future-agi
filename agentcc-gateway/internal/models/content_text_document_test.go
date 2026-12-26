package models

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestDocumentPartContextAndTextSourceData(t *testing.T) {
	raw := json.RawMessage(`[{
		"type": "document",
		"title": "Doc title",
		"context": "Doc context note",
		"source": {
			"type": "text",
			"media_type": "text/plain",
			"data": "Plain text body"
		}
	}]`)

	got, ok := ContentText(raw)
	if !ok {
		t.Fatal("ContentText returned ok=false, want true")
	}
	for _, want := range []string{"Doc title", "Doc context note", "Plain text body"} {
		if !strings.Contains(got, want) {
			t.Errorf("ContentText = %q, missing %q", got, want)
		}
	}

	rewritten, changed := RewriteContent(raw, func(s string) string {
		return strings.ReplaceAll(s, "Plain text body", "REDACTED")
	})
	if !changed {
		t.Fatal("RewriteContent returned changed=false, want true")
	}
	if !strings.Contains(string(rewritten), "REDACTED") || strings.Contains(string(rewritten), "Plain text body") {
		t.Fatalf("RewriteContent = %s, want source.data rewritten", rewritten)
	}
}

func TestDocumentPartSkipsEncodedSourceData(t *testing.T) {
	raw := json.RawMessage(`[{
		"type": "document",
		"title": "PDF title",
		"context": "PDF context",
		"source": {
			"type": "base64",
			"media_type": "application/pdf",
			"data": "JVBERi0xLjcK"
		}
	}]`)

	got, ok := ContentText(raw)
	if !ok {
		t.Fatal("ContentText returned ok=false, want true")
	}
	if !strings.Contains(got, "PDF title") || !strings.Contains(got, "PDF context") {
		t.Errorf("ContentText = %q, want title and context", got)
	}
	if strings.Contains(got, "JVBERi0xLjcK") {
		t.Errorf("ContentText = %q, must not read base64 source.data", got)
	}
}

func TestDocumentPartOneKeyPerFieldDeduplicatesContextAndSource(t *testing.T) {
	in := `[{"type":"document","Context":"old","context":"kept","Source":{"Type":"base64","Data":"old"},"source":{"type":"text","DATA":"old-data","data":"kept-data"}}]`
	out := OneKeyPerField([]byte(in), ContentPartShape)
	got, ok := ContentText(out)
	if !ok {
		t.Fatalf("ContentText(%s) returned ok=false", out)
	}
	if got != "kept kept-data" {
		t.Fatalf("ContentText(%s) = %q, want %q", out, got, "kept kept-data")
	}
}
