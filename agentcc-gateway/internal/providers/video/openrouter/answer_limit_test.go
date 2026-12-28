package openrouter

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	video "github.com/futureagi/agentcc-gateway/internal/providers/video"
)

func TestAnAnswerOfTooManyEntriesIsNotRead(t *testing.T) {
	a := testAdapter(t, func(w http.ResponseWriter, _ *http.Request) {
		_, _ = io.WriteString(w, `{"unknown":[`+strings.Repeat("1,", 510_000)+`1]}`)
	})
	_, err := a.Poll(context.Background(), video.ProviderRef{ProviderJobID: "gen-vid-1"})
	var schema *video.SchemaError
	if !errors.As(err, &schema) || !errors.Is(err, answer.ErrTooManyEntries) {
		t.Errorf("got %v", err)
	}
}
