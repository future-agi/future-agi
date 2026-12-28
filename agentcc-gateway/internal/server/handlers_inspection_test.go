package server

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A blocking guardrail may decide on text alone only when the text is all there
// is. A message with an image must never pass for that, also when its memory
// held a plain-text message of the same length just before.
func TestAMessageWithAnImageIsNeverCompleteText(t *testing.T) {
	const image = `[{"type":"text","text":"look"},{"type":"image_url","image_url":{"url":"https://x.invalid/a.png"}}]`
	text := `"` + strings.Repeat("a", len(image)-2) + `"`
	stop := time.Now().Add(2 * time.Second)
	var wg sync.WaitGroup
	for w := range 4 {
		wg.Go(func() {
			for i := w; time.Now().Before(stop) && !t.Failed(); i++ {
				content, want := text, true
				if i%2 == 0 {
					content, want = image, false
				}
				var req models.ChatCompletionRequest
				if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":`+content+`}]}`), &req); err != nil {
					t.Error(err)
					return
				}
				if got := completeTextRequest(&req); got != want {
					t.Errorf("request %d: complete text = %v, want %v for content %s", i, got, want, content)
				}
			}
		})
	}
	wg.Wait()
}
