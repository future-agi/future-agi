package anthropic

import "testing"

// An empty text document that is alone in its message is an empty text, as it always
// was: a provider can refuse a null content.
func TestAnEmptyDocumentAloneIsAnEmptyText(t *testing.T) {
	content, _, err := convertContentParts([]ContentBlock{{Type: "document", Source: &ImageSource{Type: "text"}}})
	if err != nil || string(content) != `""` {
		t.Fatalf("content = %s, %v, want an empty text", content, err)
	}
}
