package openai

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ChatNeedsCompletions reports whether req targets a legacy plain-completions-only
// model (such as gpt-3.5-turbo-instruct, davinci-002, or babbage-002) on an
// upstream that supports native /v1/completions.
func (p *Provider) ChatNeedsCompletions(req *models.ChatCompletionRequest) bool {
	return req != nil && p.SupportsNativeTextCompletion() && models.IsLegacyCompletionModel(req.Model)
}

// chatToCompletionRequest translates a chat completion request into a legacy
// /v1/completions request for plain-completions-only models. Chat-only features
// that cannot be represented on /v1/completions return a 400 APIError.
func chatToCompletionRequest(req *models.ChatCompletionRequest, stream bool) (*models.CompletionRequest, *models.APIError) {
	if len(req.Tools) > 0 || (len(req.ToolChoice) > 0 && !bytes.Equal(bytes.TrimSpace(req.ToolChoice), []byte("null"))) {
		return nil, models.ErrBadRequest("unsupported_over_completions",
			fmt.Sprintf("Model %q is a legacy completions model and does not support tools or tool_choice.", req.Model))
	}
	if req.ResponseFormat != nil && (req.ResponseFormat.Type == "json_schema" || req.ResponseFormat.Type == "json_object") {
		return nil, models.ErrBadRequest("unsupported_over_completions",
			fmt.Sprintf("Model %q is a legacy completions model and does not support response_format type %q.", req.Model, req.ResponseFormat.Type))
	}

	for _, msg := range req.Messages {
		ex := models.ExtractContentParts(msg.Content)
		if len(ex.NonTextParts) > 0 {
			return nil, models.ErrBadRequest("unsupported_over_completions",
				fmt.Sprintf("Model %q is a legacy completions model and does not support multimodal content parts.", req.Model))
		}
	}

	var promptText string
	if len(req.Messages) == 1 && req.Messages[0].Role == "user" {
		promptText = models.ExtractContentParts(req.Messages[0].Content).Text
	} else {
		var sb strings.Builder
		for i, msg := range req.Messages {
			if i > 0 {
				sb.WriteString("\n\n")
			}
			roleLabel := roleDisplayName(msg.Role)
			text := models.ExtractContentParts(msg.Content).Text
			sb.WriteString(roleLabel)
			sb.WriteString(": ")
			sb.WriteString(text)
		}
		if len(req.Messages) > 0 {
			sb.WriteString("\n\nAssistant:")
		}
		promptText = sb.String()
	}

	rawPrompt, err := json.Marshal(promptText)
	if err != nil {
		return nil, models.ErrBadRequest("invalid_request", fmt.Sprintf("encoding completion prompt: %v", err))
	}

	maxTokens := req.MaxTokens
	if maxTokens == nil {
		maxTokens = req.MaxCompletionTokens
	}

	return &models.CompletionRequest{
		Model:            req.Model,
		Prompt:           rawPrompt,
		MaxTokens:        maxTokens,
		Temperature:      req.Temperature,
		TopP:             req.TopP,
		N:                req.N,
		Stream:           stream,
		StreamOptions:    req.StreamOptions,
		Stop:             req.Stop,
		PresencePenalty:  req.PresencePenalty,
		FrequencyPenalty: req.FrequencyPenalty,
		LogitBias:        req.LogitBias,
		User:             req.User,
		Seed:             req.Seed,
	}, nil
}

func roleDisplayName(role string) string {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "system", "developer":
		return "System"
	case "assistant":
		return "Assistant"
	case "tool":
		return "Tool"
	default:
		return "User"
	}
}

// ChatCompletionViaCompletions executes a non-streaming chat completion request
// against the legacy /v1/completions endpoint and translates the response back
// into ChatCompletionResponse shape.
func (p *Provider) ChatCompletionViaCompletions(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	compReq, apiErr := chatToCompletionRequest(req, false)
	if apiErr != nil {
		return nil, apiErr
	}
	compResp, err := p.TextCompletion(ctx, compReq)
	if err != nil {
		return nil, err
	}
	return chatFromCompletionResponse(compResp), nil
}

func chatFromCompletionResponse(compResp *models.CompletionResponse) *models.ChatCompletionResponse {
	choices := make([]models.Choice, 0, len(compResp.Choices))
	for _, c := range compResp.Choices {
		content, _ := json.Marshal(c.Text)
		choices = append(choices, models.Choice{
			Index: c.Index,
			Message: models.Message{
				Role:    "assistant",
				Content: content,
			},
			FinishReason: c.FinishReason,
			Logprobs:     c.Logprobs,
		})
	}
	return &models.ChatCompletionResponse{
		ID:                compResp.ID,
		Object:            "chat.completion",
		Created:           compResp.Created,
		Model:             compResp.Model,
		Choices:           choices,
		Usage:             compResp.Usage,
		SystemFingerprint: compResp.SystemFingerprint,
	}
}

// StreamChatCompletionViaCompletions executes a streaming chat completion
// request against /v1/completions and adapts each CompletionStreamChunk into
// canonical models.StreamChunk events.
func (p *Provider) StreamChatCompletionViaCompletions(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	compReq, apiErr := chatToCompletionRequest(req, true)
	if apiErr != nil {
		chunks := make(chan models.StreamChunk)
		errs := make(chan error, 1)
		close(chunks)
		errs <- apiErr
		close(errs)
		return chunks, errs
	}

	compChunks, compErrs := p.StreamTextCompletion(ctx, compReq)
	out := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)

	go func() {
		defer close(out)
		defer close(errs)

		sentRole := make(map[int]bool)
		var pendingErr error
		for compChunks != nil || compErrs != nil {
			select {
			case c, ok := <-compChunks:
				if !ok {
					compChunks = nil
					continue
				}
				sc := models.StreamChunk{
					ID:                c.ID,
					Object:            "chat.completion.chunk",
					Created:           c.Created,
					Model:             c.Model,
					Usage:             c.Usage,
					SystemFingerprint: c.SystemFingerprint,
				}
				if len(c.Choices) > 0 {
					sc.Choices = make([]models.StreamChoice, 0, len(c.Choices))
					for _, ch := range c.Choices {
						delta := models.Delta{}
						if !sentRole[ch.Index] {
							delta.Role = "assistant"
							sentRole[ch.Index] = true
						}
						if ch.Text != "" {
							text := ch.Text
							delta.Content = &text
						}
						sc.Choices = append(sc.Choices, models.StreamChoice{
							Index:        ch.Index,
							Delta:        delta,
							FinishReason: ch.FinishReason,
						})
					}
				}
				chunkSize := 0
				for _, ch := range c.Choices {
					chunkSize += len(ch.Text)
				}
				select {
				case out <- sc:
					answer.Taken(ctx, out, chunkSize)
				case <-ctx.Done():
					return
				}
			case err, ok := <-compErrs:
				if !ok {
					compErrs = nil
					continue
				}
				if err != nil {
					// Preserve the error while draining any chunks already buffered by
					// the producer. Returning immediately can drop those chunks and
					// leave the producer blocked on its channel.
					pendingErr = err
					compErrs = nil
				}
			case <-ctx.Done():
				return
			}
		}
		if pendingErr != nil {
			select {
			case errs <- pendingErr:
			case <-ctx.Done():
			}
		}
	}()

	return out, errs
}
