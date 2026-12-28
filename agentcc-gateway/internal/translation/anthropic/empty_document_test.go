package anthropic

import "testing"

// A message whose only block is left out has an empty text, as one without any block, and
// not null, which is no content.
func TestAMessageWithAnEmptyDocumentAloneHasAText(t *testing.T) {
	text := func(data string) ContentBlock {
		return ContentBlock{Type: "document", Source: &ImageSource{Type: "text", MediaType: "text/plain", Data: data}}
	}
	for name, tc := range map[string]struct {
		blocks []ContentBlock
		want   string
	}{
		"empty":                    {[]ContentBlock{text("")}, `""`},
		"two, and an empty text":   {[]ContentBlock{text(""), text(""), {Type: "text"}}, `""`},
		"no block":                 {nil, `""`},
		"empty, beside a question": {[]ContentBlock{text(""), {Type: "text", Text: "hi"}}, `[{"type":"text","text":"hi"}]`},
	} {
		if got, _, err := convertContentParts(tc.blocks); err != nil || string(got) != tc.want {
			t.Errorf("%s: %s, %v, want %s", name, got, err, tc.want)
		}
	}
}
