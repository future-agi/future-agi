package anthropic

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// maxToolName is how many bytes a function name may have for OpenAI and most others. The
// Messages API takes longer ones. Those providers want only ASCII letters, digits, "_" and
// "-" in it, too.
const maxToolName = 64

// shortenToolNames gives every longer tool name of req, a translated request, one short
// form in its tools, its tool_choice and the calls of its history, also for a tool that is
// offered no more. No two names of the request share a form. The forms are in
// Extra["tool_name_mapping"] with the client's names, for the answer to have those, and a
// shortened tool keeps its own in DeclaredName.
func shortenToolNames(req *models.ChatCompletionRequest) {
	chosen, _ := models.NamedToolChoice(req.ToolChoice)
	taken := map[string]bool{chosen: true}
	long := len(chosen) > maxToolName
	see := func(name string) {
		taken[name] = true
		long = long || len(name) > maxToolName
	}
	for i := range req.Tools {
		see(req.Tools[i].Function.Name)
	}
	for i := range req.Messages {
		for _, call := range req.Messages[i].ToolCalls {
			see(call.Function.Name)
		}
	}
	if !long {
		return
	}

	short, original := map[string]string{}, map[string]string{}
	shorten := func(name string) string {
		if len(name) <= maxToolName {
			return name
		}
		if form, ok := short[name]; ok {
			return form
		}
		form := shortToolName(name, 0)
		for n := 1; taken[form]; n++ {
			form = shortToolName(name, n)
		}
		taken[form], short[name], original[form] = true, form, name
		return form
	}
	for i := range req.Tools {
		tool := &req.Tools[i]
		if name := tool.Function.Name; len(name) > maxToolName {
			tool.Function.Name, tool.DeclaredName = shorten(name), name
		}
	}
	if len(chosen) > maxToolName {
		req.ToolChoice = functionChoice(shorten(chosen))
	}
	for i := range req.Messages {
		calls := req.Messages[i].ToolCalls
		for j := range calls {
			calls[j].Function.Name = shorten(calls[j].Function.Name)
		}
	}
	if req.Extra == nil {
		req.Extra = make(map[string]json.RawMessage)
	}
	req.Extra["tool_name_mapping"], _ = json.Marshal(original) // texts always encode
}

// shortToolName is the beginning of name, with "_" for each character that a provider does
// not take, and a hash of all of name. It depends on nothing else, so that a tool has the
// same form on every turn and the provider's prompt cache holds. n is 0, or counts the
// forms before this one that another name has.
func shortToolName(name string, n int) string {
	hashed := name
	if n > 0 {
		hashed = strconv.Itoa(n) + ":" + name
	}
	sum := sha256.Sum256([]byte(hashed))
	suffix := "_" + hex.EncodeToString(sum[:6])
	start := strings.Map(providerNameRune, name) // ASCII, so any cut is between characters
	start = start[:min(len(start), maxToolName-len(suffix))]
	if strings.Trim(start, "_-") == "" {
		start = "tool" // nothing of the name is left to read
	}
	return start + suffix
}

// providerNameRune is r, or "_" when a provider does not take r in a function name.
func providerNameRune(r rune) rune {
	switch {
	case 'a' <= r && r <= 'z', 'A' <= r && r <= 'Z', '0' <= r && r <= '9', r == '_', r == '-':
		return r
	}
	return '_'
}

// functionChoice is the tool_choice of OpenAI that asks for the function name.
func functionChoice(name string) json.RawMessage {
	choice, _ := json.Marshal(map[string]any{ // texts always encode
		"type":     "function",
		"function": map[string]string{"name": name},
	})
	return choice
}
