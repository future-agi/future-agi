package a2a

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// upstreamFailureDetail is the fixed error detail returned to callers when an
// upstream A2A agent fails; diagnostic detail goes only to the redacted log.
const upstreamFailureDetail = "upstream server error"

// upstreamLogAttrs formats an upstream A2A failure for operator logs: HTTP
// status failures log class and status rather than whole upstream bodies, and
// any logged error text passes through full RedactSecrets.
func upstreamLogAttrs(err error) []any {
	if err == nil {
		return nil
	}
	var statusErr *httpStatusError
	if errors.As(err, &statusErr) {
		return []any{
			"error_class", "http_status",
			"status", statusErr.statusCode,
			"error", fmt.Sprintf("a2a http %d", statusErr.statusCode),
		}
	}
	var rpcErr *rpcFailureError
	if errors.As(err, &rpcErr) {
		return []any{
			"error_class", "rpc_error",
			"rpc_code", rpcErr.code,
			"error", models.RedactSecrets(rpcErr.Error()),
		}
	}
	return []any{
		"error_class", "transport",
		"error", models.RedactSecrets(err.Error()),
	}
}

// Provider implements the providers.Provider interface for A2A agents.
// Requests with model "a2a/<agent-name>" are forwarded to the named agent
// via the A2A protocol and results are translated back to OpenAI format.
type Provider struct {
	registry *Registry
}

// NewProvider creates a provider backed by the A2A agent registry.
func NewProvider(registry *Registry) *Provider {
	return &Provider{registry: registry}
}

// ID returns the provider identifier.
func (p *Provider) ID() string { return "a2a" }

// ChatCompletion sends the request to an A2A agent and returns an OpenAI-compatible response.
// The model field must be "a2a/<agent-name>".
func (p *Provider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	agentName := extractAgentName(req.Model)
	if agentName == "" {
		return nil, fmt.Errorf("a2a provider: model must be 'a2a/<agent-name>', got %q", req.Model)
	}

	agent, ok := p.registry.Get(agentName)
	if !ok {
		return nil, fmt.Errorf("a2a provider: agent %q not found in registry", agentName)
	}
	if !agent.Healthy() {
		return nil, fmt.Errorf("a2a provider: agent %q is unhealthy", agentName)
	}

	// The agent is sent text only: a file behind a link is refused, not left out.
	if models.HasFileLink(req.Messages) {
		return nil, models.ErrBadRequest("unsupported_content", "a2a provider: a file part with file_url is not supported; agents are sent text only")
	}

	// Convert OpenAI messages to a single A2A text message.
	text := extractTextFromMessages(req.Messages)
	if text == "" {
		return nil, fmt.Errorf("a2a provider: no text content in messages")
	}

	msg := TextMessage("user", text)
	client := NewClient(agent)

	task, err := client.SendMessage(ctx, msg)
	if err != nil {
		slog.Error("a2a provider request failed", append([]any{"agent", agentName}, upstreamLogAttrs(err)...)...)
		if answer.HasWaited(err) { // it says nothing about the agent
			return nil, common.ReadError(err, http.StatusOK, fmt.Sprintf("a2a provider: reading the answer of %q", agentName))
		}
		return nil, fmt.Errorf("a2a provider: send to %q: %s", agentName, upstreamFailureDetail)
	}

	if task.Status.State == TaskStatusFailed {
		errMsg := "task failed"
		if len(task.Status.Message) > 0 {
			errMsg = task.Status.Message[0].Text
		}
		slog.Error("a2a provider task failed",
			"agent", agentName,
			"task_id", task.ID,
			"error_class", "task_failed",
			"error", models.RedactSecrets(errMsg),
		)
		return nil, fmt.Errorf("a2a provider: agent %q failed: %s", agentName, upstreamFailureDetail)
	}

	// Convert A2A task back to OpenAI ChatCompletionResponse.
	var resp *models.ChatCompletionResponse
	answer.InTurn(ctx, 0, func() { resp = taskToResponse(task, req.Model) })
	return resp, nil
}

// StreamChatCompletion is not supported for A2A agents (they use task-based async).
// Returns a single chunk with the full response.
func (p *Provider) StreamChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	// Capture routing fields before returning, not after the goroutine starts.
	// Nested payloads remain read-only for the call's lifetime.
	snapshot := *req
	req = &snapshot
	chunks := make(chan models.StreamChunk, 2)
	errCh := make(chan error, 1)

	go func() {
		defer close(chunks)
		defer close(errCh)

		resp, err := p.ChatCompletion(ctx, req)
		if err != nil {
			errCh <- err
			return
		}

		// Emit a single chunk with the full response content.
		if len(resp.Choices) > 0 {
			var content string
			if err := answer.Unmarshal(ctx, resp.Choices[0].Message.Content, &content); err != nil {
				content = string(resp.Choices[0].Message.Content)
			}
			finish := "stop"
			chunks <- models.StreamChunk{
				ID:      resp.ID,
				Object:  "chat.completion.chunk",
				Created: resp.Created,
				Model:   resp.Model,
				Choices: []models.StreamChoice{
					{
						Index: 0,
						Delta: models.Delta{
							Role:    "assistant",
							Content: &content,
						},
						FinishReason: &finish,
					},
				},
			}
		}
	}()

	return chunks, errCh
}

// ListModels returns A2A agents as model objects.
func (p *Provider) ListModels(ctx context.Context) ([]models.ModelObject, error) {
	agents := p.registry.List()
	result := make([]models.ModelObject, 0, len(agents))
	for _, a := range agents {
		result = append(result, models.ModelObject{
			ID:      "a2a/" + a.Name,
			Object:  "model",
			OwnedBy: "a2a",
		})
	}
	return result, nil
}

// Close releases resources.
func (p *Provider) Close() error { return nil }

// extractAgentName strips the "a2a/" prefix from a model name.
func extractAgentName(model string) string {
	if strings.HasPrefix(model, "a2a/") {
		return model[4:]
	}
	return ""
}

// extractTextFromMessages concatenates user message content into a single text.
func extractTextFromMessages(messages []models.Message) string {
	var parts []string
	for _, msg := range messages {
		if msg.Role == "system" || msg.Role == "user" {
			// Content is json.RawMessage — can be a string or array of content parts.
			var text string
			if err := json.Unmarshal(msg.Content, &text); err == nil {
				if text != "" {
					parts = append(parts, text)
				}
				continue
			}

			// Try array of content parts (multimodal format).
			var contentParts []struct {
				Type string `json:"type"`
				Text string `json:"text"`
			}
			if err := json.Unmarshal(msg.Content, &contentParts); err == nil {
				for _, cp := range contentParts {
					if cp.Type == "text" && cp.Text != "" {
						parts = append(parts, cp.Text)
					}
				}
			}
		}
	}
	return strings.Join(parts, "\n")
}

// taskToResponse converts an A2A Task into an OpenAI ChatCompletionResponse.
func taskToResponse(task *Task, model string) *models.ChatCompletionResponse {
	text := ExtractText(task)
	contentJSON, _ := json.Marshal(text)

	return &models.ChatCompletionResponse{
		ID:      "a2a-" + task.ID,
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   model,
		Choices: []models.Choice{
			{
				Index: 0,
				Message: models.Message{
					Role:    "assistant",
					Content: contentJSON,
				},
				FinishReason: "stop",
			},
		},
	}
}
