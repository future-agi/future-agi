package common

import (
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A word that a picture stands in the middle of must not become whole on its way to
// the provider: the guardrails did not see it.
func TestTextAroundAPictureIsWhatTheGuardrailsRead(t *testing.T) {
	const picture = `{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}`
	for _, content := range []string{
		`[{"type":"text","text":"for"},` + picture + `,{"type":"text","text":"bidden"}]`,
		`[{"type":"text","text":"a"},` + picture + `,{"type":"text","text":""},{"type":"text","text":"b"},` + picture + `]`,
		`[` + picture + `,{"type":"text","text":"a"}]`,
		`[` + picture + `]`,
	} {
		read, _ := models.ContentText(json.RawMessage(content))
		if text, media := SplitMedia(json.RawMessage(content)); text != read || len(media) == 0 {
			t.Errorf("%s: sent %q, read %q", content, text, read)
		}
	}
}
