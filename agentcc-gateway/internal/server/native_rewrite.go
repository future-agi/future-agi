package server

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Native routes whose forwarded request is plain text (a legacy completion's
// prompt and suffix, an embeddings input, a speech input) let an Enforce
// redact/mask remediation rewrite that request instead of refusing it. The
// view has one user message per forwarded text field, in order, so every
// remediator edits the same fields and their edits compose.

// viewTexts returns the text of each of the view's n messages, or false when
// the view no longer has that shape or a message is not a plain string.
func viewTexts(view *models.ChatCompletionRequest, n int) ([]string, bool) {
	if view == nil || len(view.Messages) != n {
		return nil, false
	}
	texts := make([]string, n)
	for i, m := range view.Messages {
		if !strings.HasPrefix(strings.TrimSpace(string(m.Content)), `"`) || json.Unmarshal(m.Content, &texts[i]) != nil {
			return nil, false
		}
	}
	return texts, true
}

// textInputCount is the number of texts in a string or string-array input.
func textInputCount(raw json.RawMessage) (int, bool) {
	messages, ok := textInputMessages(raw)
	return len(messages), ok
}

// rewriteTextInput re-encodes texts in the original input's form: a string
// stays a string, an array stays an array.
func rewriteTextInput(raw json.RawMessage, texts []string) (json.RawMessage, bool) {
	var out []byte
	var err error
	if strings.HasPrefix(strings.TrimSpace(string(raw)), `"`) {
		if len(texts) != 1 {
			return nil, false
		}
		out, err = json.Marshal(texts[0])
	} else {
		out, err = json.Marshal(texts)
	}
	return out, err == nil
}

type completionRewriter struct {
	req  *models.CompletionRequest
	chat *models.ChatCompletionRequest // the joined-prompt view other plugins read
}

func (r completionRewriter) RewriteView() *models.ChatCompletionRequest {
	messages, ok := textInputMessages(r.req.Prompt)
	if !ok {
		return nil
	}
	if r.req.Suffix != "" {
		messages = append(messages, textMessage("user", r.req.Suffix))
	}
	return &models.ChatCompletionRequest{Model: r.req.Model, User: r.req.User, Messages: messages}
}

func (r completionRewriter) ApplyRewrite(view *models.ChatCompletionRequest) bool {
	n, ok := textInputCount(r.req.Prompt)
	if !ok {
		return false
	}
	total := n
	if r.req.Suffix != "" {
		total++
	}
	texts, ok := viewTexts(view, total)
	if !ok {
		return false
	}
	prompt, ok := rewriteTextInput(r.req.Prompt, texts[:n])
	if !ok {
		return false
	}
	r.req.Prompt = prompt
	if r.req.Suffix != "" {
		r.req.Suffix = texts[n]
	}
	if r.chat != nil && len(r.chat.Messages) == 1 {
		r.chat.Messages[0].Content, _ = json.Marshal(r.req.PromptString())
	}
	return true
}

type embeddingRewriter struct{ req *models.EmbeddingRequest }

func (r embeddingRewriter) RewriteView() *models.ChatCompletionRequest {
	view, ok := embeddingGuardrailRequest(r.req)
	if !ok {
		return nil
	}
	return view
}

func (r embeddingRewriter) ApplyRewrite(view *models.ChatCompletionRequest) bool {
	n, ok := textInputCount(r.req.Input)
	if !ok {
		return false
	}
	texts, ok := viewTexts(view, n)
	if !ok {
		return false
	}
	input, ok := rewriteTextInput(r.req.Input, texts)
	if !ok {
		return false
	}
	r.req.Input = input
	return true
}

type speechRewriter struct{ req *models.SpeechRequest }

func (r speechRewriter) RewriteView() *models.ChatCompletionRequest {
	return speechGuardrailRequest(r.req)
}

func (r speechRewriter) ApplyRewrite(view *models.ChatCompletionRequest) bool {
	texts, ok := viewTexts(view, 1)
	if !ok || texts[0] == "" {
		return false
	}
	r.req.Input = texts[0]
	return true
}
