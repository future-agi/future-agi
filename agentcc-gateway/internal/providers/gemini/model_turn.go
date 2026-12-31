package gemini

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A chat can end with a turn of the assistant: the begin of an answer that the model
// goes on with (prefill), or a conversation that is taken up again. It goes out as it
// is. Some models refuse such a chat with a 400, such as "Requests ending with a model
// turn are not supported". Only then is it sent once more, with a minimal user turn
// behind it.
// The refused request ran nothing. The model is remembered for as long as the provider
// lives, and its next chats have the turn at once.

// withUserTurn sends gr with send, and once more with a user turn at its end when the
// model does not take one of its own there.
func (p *Provider) withUserTurn(ctx context.Context, gr *geminiRequest, model string, send func(ctx context.Context) error) error {
	if gr.Contents[len(gr.Contents)-1].Role != "model" {
		return send(ctx)
	}
	if _, refused := p.refusedModelTurn.Load(model); refused {
		gr.addMinimalUserTurn()
		return send(ctx)
	}
	err := send(ctx)
	if !refusesModelTurn(err) {
		return err
	}
	gr.addMinimalUserTurn()
	if err = send(models.NextRequest(ctx)); err == nil {
		p.refusedModelTurn.Store(model, true)
	}
	return err
}

// addMinimalUserTurn ends gr with a user turn that says as good as nothing.
func (gr *geminiRequest) addMinimalUserTurn() {
	gr.Contents = append(gr.Contents, geminiContent{
		Role:  "user",
		Parts: []geminiPart{{Text: emptyContentsFallbackText}},
	})
}

// refusesModelTurn reports whether err is a server's refusal of a request that ends
// with a turn of the model. Some say instead that a request must "end with a user turn".
func refusesModelTurn(err error) bool {
	var refusal *models.APIError
	if !errors.As(err, &refusal) || refusal.ProviderStatus != http.StatusBadRequest {
		return false
	}
	message := strings.ToLower(refusal.Message)
	return strings.Contains(message, "ending with a model turn") ||
		strings.Contains(message, "end with a user") || strings.Contains(message, "ends with a user")
}
