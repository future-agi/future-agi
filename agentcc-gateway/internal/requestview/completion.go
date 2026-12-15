package requestview

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// CompletionPrompt is a /v1/completions request that the handler forwards
// to an OpenAI-compatible provider's own completions API with its prompt and
// suffix as the client sent them. The checks read the chat request the handler
// built from that prompt (rc.Request, one user message, plus a second user
// message when suffix is non-empty); ApplyChecks writes what a check rewrote
// there into the prompt and suffix sent, and ChatRequest says when that prompt
// cannot be read (token ids). It implements models.PassThroughRequest.
type CompletionPrompt struct {
	req        *models.CompletionRequest
	chat       *models.ChatCompletionRequest
	readPrompt json.RawMessage // the chat request's prompt message content, as built
	hasSuffix  bool
	readSuffix json.RawMessage // the chat request's suffix message content, when present
}

// Completion is req's prompt (and suffix, when chat includes it as a second
// message), which the checks read as chat.
func Completion(req *models.CompletionRequest, chat *models.ChatCompletionRequest) *CompletionPrompt {
	p := &CompletionPrompt{req: req, chat: chat}
	if len(chat.Messages) >= 1 {
		p.readPrompt = chat.Messages[0].Content
	}
	if req != nil && req.Suffix != "" && len(chat.Messages) == 2 {
		p.hasSuffix = true
		p.readSuffix = chat.Messages[1].Content
	}
	return p
}

// ChatRequest is the chat request the checks read. It is nil, and the
// reason says why, when the prompt is not text the gateway can read: token
// ids (or a list of them, or a list that is not all strings), which the
// provider decodes into text the model reads while the chat request holds
// only their JSON text.
func (p *CompletionPrompt) ChatRequest(context.Context) (*models.ChatCompletionRequest, string) {
	switch first(p.req.Prompt) {
	case 0, '"', 'n': // no prompt, a string, null
		return p.chat, ""
	case '[':
		var prompts []string
		if json.Unmarshal(p.req.Prompt, &prompts) == nil {
			return p.chat, ""
		}
		return nil, "the gateway cannot read this request: prompt is a list of token ids, or not all text"
	}
	return nil, "the gateway cannot read this request: prompt is neither a string nor a list of strings"
}

// Body returns the serialized completion request so key-policy projection
// verification can inspect the prompt and suffix sent to the provider.
func (p *CompletionPrompt) Body() []byte {
	if p.req == nil {
		return nil
	}
	b, err := json.Marshal(p.req)
	if err != nil {
		return nil
	}
	return b
}

// ApplyChecks writes a check's rewrite of the chat request's messages into
// the prompt and suffix: a prompt string becomes the rewritten text, a list of
// prompts, which the chat request holds joined with newlines, gets each its
// share of it (split), and a suffix message writes back into req.Suffix. A
// rewrite that runs across two prompts, or of a prompt of token ids, or changes
// the message count, cannot be written, and is an error; the prompt and suffix
// are then left as they were.
func (p *CompletionPrompt) ApplyChecks() error {
	want := 1
	if p.hasSuffix {
		want = 2
	}
	if len(p.chat.Messages) != want {
		return fmt.Errorf("a check changed the number of messages (%d, built %d)", len(p.chat.Messages), want)
	}
	content := p.chat.Messages[0].Content
	var newPrompt json.RawMessage
	promptChanged := !bytes.Equal(content, p.readPrompt)
	if promptChanged {
		rewritten, ok := contentText(content)
		if !ok {
			return errors.New("a check rewrote the prompt into content that is not text")
		}
		switch first(p.req.Prompt) {
		case '"':
			newPrompt = marshal(rewritten)
		case '[':
			var prompts []string
			if json.Unmarshal(p.req.Prompt, &prompts) != nil {
				return errors.New("the rewrite cannot be written into a prompt of token ids")
			}
			shares, keep, err := split(prompts, "\n", rewritten)
			if err != nil {
				return err
			}
			for _, k := range keep {
				if !k {
					return errors.New("the rewrite runs across two prompts of the list")
				}
			}
			newPrompt = marshal(shares)
		default:
			return errors.New("the rewrite cannot be written into this prompt")
		}
	}
	var suffixContent json.RawMessage
	var newSuffix string
	suffixChanged := false
	if p.hasSuffix {
		suffixContent = p.chat.Messages[1].Content
		if !bytes.Equal(suffixContent, p.readSuffix) {
			rewritten, ok := contentText(suffixContent)
			if !ok {
				return errors.New("a check rewrote the suffix into content that is not text")
			}
			newSuffix = rewritten
			suffixChanged = true
		}
	}
	if promptChanged {
		p.req.Prompt = newPrompt
		p.readPrompt = content
	}
	if suffixChanged {
		p.req.Suffix = newSuffix
		p.readSuffix = suffixContent
	}
	return nil
}
