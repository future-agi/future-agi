package server

import (
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Pieces of a stream in which the model asks for a shell command or a patch, in the order
// in which the provider sends them.
const inAContainer = `,"environment":{"type":"container_reference","container_id":"cntr_1"}`

func shellItem(id, more string, commands ...string) string {
	quoted := make([]string, len(commands))
	for i, command := range commands {
		quoted[i] = fmt.Sprintf("%q", command)
	}
	return fmt.Sprintf(`{"id":%q,"type":"shell_call","status":"in_progress","action":{"commands":[%s],"timeout_ms":null},"call_id":"c%s"%s}`, id, strings.Join(quoted, ","), id, more)
}

func shellEvent(event string, place, command int, text string) string {
	field := map[string]string{"added": "command", "delta": "delta", "done": "command"}[event]
	return fmt.Sprintf(`{"type":"response.shell_call_command.%s","output_index":%d,"command_index":%d,%q:%q}`, event, place, command, field, text)
}

func shellParts(place, command int, parts ...string) string {
	events := []string{shellEvent("added", place, command, "")}
	for _, part := range parts {
		events = append(events, shellEvent("delta", place, command, part))
	}
	return strings.Join(append(events, shellEvent("done", place, command, strings.Join(parts, ""))), "\x00")
}

func patchItem(diff string) string {
	return fmt.Sprintf(`{"id":"p","type":"apply_patch_call","status":"in_progress","call_id":"cp","operation":{"type":"create_file","diff":%q,"path":"a.md"}}`, diff)
}

func patchEvent(event, text string) string {
	field := map[string]string{"delta": "delta", "done": "diff"}[event]
	return fmt.Sprintf(`{"type":"response.apply_patch_call_operation_diff.%s","item_id":"p","output_index":0,%q:%q}`, event, field, text)
}

// askStream is a stream of these events; some pieces above are several.
func askStream(events ...string) string {
	return sse(strings.Split(strings.Join(events, "\x00"), "\x00")...)
}

// A shell that the provider runs is no call of the caller's. Its stream goes out as it came
// under each kind of rule, as the answer does when it is not streamed. The same events of a
// shell of the caller's, and those of a call that was never announced, are read.
func TestAStreamedShellIsReadByWhoRunsIt(t *testing.T) {
	const command = "echo " + forbiddenWord
	stream := func(id, environment string) string {
		return askStream(
			responsesItem("added", 0, shellItem(id, environment)), shellParts(0, 0, "echo ", "AKIAABCDEF", "GHIJKLMNOP"),
			responsesItem("done", 0, shellItem(id, environment, command)),
			responsesItem("added", 1, `{"id":"o","type":"shell_call_output","status":"in_progress","call_id":"c`+id+`","output":[]}`),
			`{"type":"response.shell_call_output_content.delta","item_id":"o","output_index":1,"command_index":0,"delta":{"stdout":"hi"}}`,
			responsesItem("done", 1, `{"id":"o","type":"shell_call_output","status":"completed","call_id":"c`+id+`","output":[{"stdout":"hi"}]}`),
			responsesEnd("completed", shellItem(id, environment, command)))
	}
	providers, callers := stream("s", inAContainer), stream("s", "")
	lateToSay := strings.Replace(providers, inAContainer, "", 1) // the item that is announced does not say who runs it
	unannounced := askStream(responsesItem("added", 0, shellItem("s", inAContainer)), shellParts(1, 0, command), responsesEnd("completed"))
	tools := func(cfg map[string]any) guardrails.Guardrail { return toolperm.New(toolPermissions, cfg) }

	for rule, tc := range map[string]struct {
		check                guardrails.Guardrail
		callers, unannounced bool // refused
	}{
		"a list that forbids another tool": {tools(map[string]any{"mode": "denylist", "tools": []any{"delete_*"}}), false, true},
		"a list that forbids the shell":    {tools(map[string]any{"mode": "denylist", "tools": []any{"shell"}}), true, true},
		"a list that allows another tool":  {tools(map[string]any{"mode": "allowlist", "tools": []any{"lookup"}}), true, true},
		"a list that allows the shell":     {tools(map[string]any{"mode": "allowlist", "tools": []any{"shell"}}), false, true},
		"a list that allows every tool":    {tools(map[string]any{"mode": "allowlist", "tools": []any{"*"}}), false, true},
		"the rule for MCP":                 {mcpsec.New("mcp-security", map[string]any{"blocked_tools": []any{"delete_all"}, "validate_outputs": false}), false, true},
		"a rule that reads the arguments":  {secrets.New(nil), true, true},
	} {
		for name, sent := range map[string]struct {
			stream  string
			refused bool
		}{
			"the provider's": {providers, false}, "the provider's, said late": {lateToSay, false},
			"the caller's": {callers, tc.callers}, "never announced": {unannounced, tc.unannounced},
		} {
			t.Run(rule+"/"+name, func(t *testing.T) {
				t.Parallel()
				g := newPostBlockGateway(t, postBlockSetup{staticRule: "the-rule", checks: map[string]guardrails.Guardrail{"the-rule": tc.check},
					upstream: func(w http.ResponseWriter, r *http.Request) {
						if r.Method == http.MethodPost {
							w.Header().Set("Content-Type", "text/event-stream")
							fmt.Fprint(w, sent.stream)
						}
					}})
				_, body := g.do(t, "/v1/responses", `{"model":"gpt-4o","stream":true,"input":"hello"}`)
				if refused := strings.Contains(body, "content_blocked") && !strings.Contains(body, "shell_call"); refused != sent.refused || !refused && body != sent.stream {
					t.Errorf("want refused %t, else the provider's stream; got %.700s", sent.refused, body)
				}
			})
		}
	}
}

// The rules get one call for each that the model made, with the arguments that the item
// has, or with what came of them. When a stream says two different things about a call, the
// client got both, and so do the rules.
func TestACallWithPartsOfItsOwnIsOneCall(t *testing.T) {
	const ls, both = `shell {"commands":["ls -a"],"timeout_ms":null}`, `shell {"commands":["ls -a","pwd"],"timeout_ms":null}`
	shell := func(event string, commands ...string) string {
		return responsesItem(event, 0, shellItem("s", "", commands...))
	}
	shellHere := func(event string, commands ...string) string {
		return responsesItem(event, 0, shellItem("s", `,"environment":{"type":"local"}`, commands...))
	}
	exec := func(event, command string) string {
		return responsesItem(event, 0, `{"type":"local_shell_call","id":"l","call_id":"c","action":{"type":"exec","command":`+command+`}}`)
	}
	approval := `{"type":"mcp_approval_request","id":"m","server_label":"docs","name":"drop","arguments":"{\"a\":1}"}`
	first, whole := responsesItem("done", 7, responsesCallItem(7, "a", "{}")), `{"type":"response.function_call_arguments.done","output_index":0,"arguments":"{}"}`
	another := strings.Replace(approval, "drop", "keep", 1)
	patch := func(diff string) string {
		return fmt.Sprintf(`apply_patch {"diff":%q,"path":"a.md","type":"create_file"}`, diff)
	}
	for name, tc := range map[string]struct {
		stream string
		want   []string
	}{
		"one command": {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), shell("done", "ls -a"), responsesEnd("completed", shellItem("s", "", "ls -a"))), []string{ls}},
		"two commands": {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), shellParts(0, 1, "pwd"), shell("done", "ls -a", "pwd"),
			responsesEnd("completed", shellItem("s", "", "ls -a", "pwd"))), []string{both}},
		"the item only in the last event":           {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), responsesEnd("completed", shellItem("s", "", "ls -a"))), []string{ls}},
		"two commands, cut off":                     {askStream(shell("added"), shellParts(0, 1, "pwd"), shellEvent("delta", 0, 0, "ls"), shellEvent("delta", 0, 0, " -a")), []string{both}},
		"a command that is only done, cut off":      {askStream(shell("added"), shellEvent("done", 0, 0, "ls -a")), []string{ls}},
		"failed after the parts":                    {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), responsesEnd("failed")), []string{ls}},
		"complete without the item":                 {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), responsesEnd("completed")), []string{ls}},
		"announced with its command, cut off":       {askStream(shell("added", "ls -a")), []string{ls}},
		"announced with a command, and parts of it": {askStream(shell("added", "ls"), shellParts(0, 0, "ls", " -a")), []string{ls}},
		"announced with a command, and more":        {askStream(shell("added", "ls -a"), shellParts(0, 1, "pwd")), []string{both}},
		"a command that ends as another":            {askStream(shell("added"), shellEvent("delta", 0, 0, "pwd"), shellEvent("done", 0, 0, "ls -a"), shell("done", "ls -a")), []string{`shell {"commands":["pwd"],"timeout_ms":null}`, ls}},
		"an item with another command":              {askStream(shell("added"), shellParts(0, 0, "ls", " -a"), shell("done", "pwd")), []string{ls, `shell {"commands":["pwd"],"timeout_ms":null}`}},
		"an item with a command less":               {askStream(shell("added"), shellParts(0, 0, "ls -a"), shellParts(0, 1, "pwd"), shell("done", "ls -a")), []string{both, ls}},
		"an item of another tool":                   {askStream(shell("added", "ls -a"), exec("done", `["ls"]`)), []string{ls, `local_shell {"type":"exec","command":["ls"]}`}},
		"two calls": {askStream(shell("added"), responsesItem("added", 1, shellItem("t", "")), shellParts(1, 0, "pwd"), shellParts(0, 0, "ls -a"),
			responsesItem("done", 1, shellItem("t", "", "pwd")), shell("done", "ls -a"), responsesEnd("completed", shellItem("s", "", "ls -a"), shellItem("t", "", "pwd"))),
			[]string{`shell {"commands":["pwd"],"timeout_ms":null}`, ls}},
		"two calls with one id, cut off": {askStream(shell("added"), responsesItem("added", 1, shellItem("s", "")), shellEvent("delta", 0, 0, "ls -a"), shellEvent("delta", 1, 0, "pwd")),
			[]string{ls, `shell {"commands":["pwd"],"timeout_ms":null}`}},
		"beside the provider's":                                   {askStream(responsesItem("added", 1, shellItem("t", inAContainer)), shell("added"), shellParts(1, 0, "pwd"), shellEvent("delta", 0, 0, "ls -a")), []string{ls}},
		"the provider's with its id":                              {askStream(shell("added"), responsesItem("added", 1, shellItem("s", inAContainer)), shellParts(1, 0, "pwd"), shellEvent("delta", 0, 0, "ls -a")), []string{ls}},
		"at another place, with the id of the provider's":         {askStream(responsesItem("added", 1, shellItem("t", inAContainer)), `{"type":"response.shell_call_command.delta","item_id":"t","output_index":0,"command_index":0,"delta":"pwd"}`), []string{" pwd"}},
		"local with its command, done as the provider's":          {askStream(shellHere("added", "ls -a"), responsesItem("done", 0, shellItem("s", inAContainer, "ls -a"))), []string{ls}},
		"local, in parts, done as the provider's":                 {askStream(shellHere("added"), shellParts(0, 0, "ls", " -a"), responsesItem("done", 0, shellItem("s", inAContainer, "ls -a"))), []string{ls}},
		"local, and the provider's at its place":                  {askStream(shellHere("added"), shellParts(0, 0, "ls -a"), responsesItem("added", 0, shellItem("s", inAContainer))), []string{ls}},
		"a patch in parts, and the provider's shell at its place": {askStream(responsesItem("added", 0, patchItem("")), patchEvent("delta", "+a"), responsesItem("done", 0, shellItem("p", inAContainer, "ls"))), []string{patch("+a")}},
		"a local shell, and the provider's at its place":          {askStream(exec("added", `["ls"]`), responsesItem("done", 0, shellItem("l", inAContainer, "ls")), responsesEnd("completed", shellItem("l", inAContainer, "ls"))), []string{`local_shell {"type":"exec","command":["ls"]}`}},
		"an approval, and the provider's shell at its place":      {askStream(responsesItem("added", 0, approval), responsesItem("added", 0, shellItem("m", inAContainer))), []string{`drop {"a":1}`}},
		"a computer action, and the provider's shell there":       {askStream(responsesItem("added", 0, `{"type":"computer_call","id":"u","call_id":"c","action":{"type":"wait"}}`), responsesItem("done", 0, shellItem("u", inAContainer, "ls"))), []string{`computer {"type":"wait"}`}},
		"a patch, and parts of the provider's shell with its id": {askStream(responsesItem("added", 0, patchItem("")), responsesItem("added", 1, shellItem("p", inAContainer)),
			`{"type":"response.shell_call_command.delta","item_id":"p","command_index":0,"delta":"ls"}`, patchEvent("delta", "+a")), []string{patch("+a")}},
		"places that are texts":                        {strings.ReplaceAll(askStream(responsesItem("added", 0, responsesCallItem(0, "a", "")), responsesItem("added", 1, shellItem("s", "")), responsesPart(0, "{}"), shellParts(1, 0, "ls -a")), `"output_index":1`, `"output_index":"1"`), []string{"a {}", ls}},
		"a call at a place that is a text":             {strings.ReplaceAll(askStream(responsesItem("added", 0, responsesCallItem(0, "a", "")), responsesPart(0, "{}")), `"output_index":0`, `"output_index":"0"`), []string{"a {}"}},
		"parts with the id alone":                      {askStream(shell("added"), responsesItem("added", 1, shellItem("s", inAContainer)), `{"type":"response.shell_call_command.delta","item_id":"s","command_index":0,"delta":"ls -a"}`), []string{ls}},
		"an index that is a text":                      {askStream(shell("added"), `{"type":"response.shell_call_command.delta","output_index":0,"command_index":"1","delta":"pwd"}`, shellEvent("delta", 0, 0, "ls -a")), []string{both}},
		"a part after its end":                         {askStream(shell("added"), shellParts(0, 0, "ls -a"), shellEvent("delta", 0, 0, "pwd")), []string{ls, `shell {"commands":["pwd"],"timeout_ms":null}`}},
		"arguments at the place of the provider's":     {askStream(first, responsesItem("added", 0, shellItem("i0", inAContainer)), responsesPart(0, "{}")), []string{"a {}", " {}"}},
		"all arguments at the place of the provider's": {askStream(first, responsesItem("added", 0, shellItem("i0", inAContainer)), whole), []string{"a {}", " {}"}},
		"arguments for a shell":                        {askStream(first, shell("added", "ls -a"), responsesPart(0, "{}")), []string{"a {}", " {}", ls}},
		"all arguments for a shell":                    {askStream(first, shell("added", "ls -a"), whole), []string{"a {}", " {}", ls}},
		"a diff for a shell":                           {askStream(shell("added", "ls -a"), patchEvent("delta", "+a")), []string{" +a", ls}},
		"an argument that is no JSON": {askStream(responsesItem("added", 0, `{"type":"shell_call","id":"s","call_id":"c","action":"ls"}`), shellEvent("delta", 0, 0, "pwd <&"),
			responsesItem("done", 0, `{"type":"shell_call","id":"s","call_id":"c","action":"ls"}`)), []string{`shell {"commands":["pwd <&"]}`, "shell ls"}},
		"a patch":                            {askStream(responsesItem("added", 0, patchItem("")), patchEvent("delta", "+<a>"), patchEvent("delta", "\n"), patchEvent("done", "+<a>\n"), responsesItem("done", 0, patchItem("+<a>\n")), responsesEnd("completed", patchItem("+<a>\n"))), []string{`apply_patch {"type":"create_file","diff":"+<a>\n","path":"a.md"}`}},
		"a patch, cut off":                   {askStream(responsesItem("added", 0, patchItem("")), patchEvent("delta", "+<a>"), patchEvent("delta", "\n")), []string{patch("+<a>\n")}},
		"a patch that has begun":             {askStream(responsesItem("added", 0, patchItem("+a\n")), patchEvent("delta", "+b\n")), []string{patch("+a\n+b\n")}},
		"a patch that is only done":          {askStream(responsesItem("added", 0, patchItem("")), patchEvent("done", "+a\n")), []string{patch("+a\n")}},
		"a patch without announcement":       {askStream(patchEvent("delta", "+a"), patchEvent("delta", "\n")), []string{" +a\n"}},
		"a local shell":                      {askStream(exec("added", "[]"), exec("done", `["ls","-a"]`), responsesEnd("completed", `{"type":"local_shell_call","id":"l","call_id":"c","action":{"type":"exec","command":["ls","-a"]}}`)), []string{`local_shell {"type":"exec","command":["ls","-a"]}`}},
		"a local shell, cut off":             {askStream(exec("added", `["ls"]`)), []string{`local_shell {"type":"exec","command":["ls"]}`}},
		"a local shell that ends as another": {askStream(exec("added", `["ls","-a"]`), exec("done", `["pwd"]`)), []string{`local_shell {"type":"exec","command":["ls","-a"]}`, `local_shell {"type":"exec","command":["pwd"]}`}},
		"an approval of another tool":        {askStream(responsesItem("added", 0, approval), responsesItem("done", 0, another)), []string{`drop {"a":1}`, `keep {"a":1}`}},
		"a call that is to be approved":      {askStream(responsesItem("added", 0, approval), responsesItem("done", 0, approval), responsesEnd("completed", approval)), []string{`drop {"a":1}`}},
	} {
		a := newSSEAnswer(true, newResponsesEvents)
		readStream(a, tc.stream)
		rc := &models.RequestContext{Metadata: map[string]string{}}
		a.giveTo(t.Context(), rc)
		var got []string
		if rc.Response != nil {
			for _, call := range rc.Response.Choices[0].Message.ToolCalls {
				got = append(got, call.Function.Name+" "+call.Function.Arguments)
			}
		}
		if !slices.Equal(got, tc.want) || !a.complete() {
			t.Errorf("%s: complete %t, %q\nwant %q", name, a.complete(), got, tc.want)
		}
	}
}

// What waits for its whole item counts against the bound of the answer.
func TestCallsThatWaitAreBounded(t *testing.T) {
	const part = 1 << 20
	for name, events := range map[string]func(i int) string{
		"parts":    func(int) string { return patchEvent("delta", strings.Repeat("x", part)) },
		"commands": func(i int) string { return shellEvent("delta", 1, i, strings.Repeat("x", part)) },
		"calls":    func(i int) string { return responsesItem("added", i+2, patchItem(strings.Repeat("x", part))) },
		"ids of calls": func(i int) string {
			return responsesItem("added", i+2, fmt.Sprintf(`{"type":"shell_call","id":"%d%s","call_id":"c","action":{"commands":[]}}`, i, strings.Repeat("x", part)))
		},
		"ids of shells": func(i int) string {
			return responsesItem("added", i+2, shellItem(fmt.Sprint(i, strings.Repeat("x", part)), inAContainer))
		},
		"call ids": func(i int) string {
			return responsesItem("added", i+2, fmt.Sprintf(`{"type":"shell_call","id":"%d","call_id":"%s","action":{"commands":[]}}`, i, strings.Repeat("x", part)))
		},
		"names": func(i int) string {
			return responsesItem("added", i+2, fmt.Sprintf(`{"type":"mcp_approval_request","id":"%d","name":"%s","arguments":"{}"}`, i, strings.Repeat("x", part)))
		},
		"ids of functions": func(i int) string {
			return responsesItem("done", i+2, fmt.Sprintf(`{"type":"function_call","id":"%d%s","call_id":"c%d","name":"a","arguments":"{}"}`, i, strings.Repeat("x", part), i))
		},
		"shells of others": func(i int) string {
			return many(part/itemOverhead, func(j int) string { return responsesItem("added", 2+i<<20+j, shellItem("s", inAContainer)) })
		},
	} {
		a := newSSEAnswer(true, newResponsesEvents)
		readStream(a, sse(responsesItem("added", 0, patchItem("")), responsesItem("added", 1, shellItem("s", ""))))
		read := 0
		for ; a.complete() && read < 4; read++ {
			next := events(read)
			if !strings.HasPrefix(next, "data:") {
				next = sse(next)
			}
			readStream(a, next)
		}
		if read != maxStreamCaptureBytes/part {
			t.Errorf("%s: %d MiB were read", name, read)
		}
	}
}

// Many calls of a few bytes count with what each takes beside its text.
func TestSmallCallsThatWaitAreBounded(t *testing.T) {
	a := newSSEAnswer(true, newResponsesEvents)
	a.holdAll(new(models.RequestContext), new(heldMemory))
	most := a.capture.maxBytes() / itemOverhead
	small := func(from, n int) string {
		return many(n, func(i int) string { return responsesItem("added", from+i, shellItem("s", "")) })
	}
	if readStream(a, small(0, most/2)); !a.complete() {
		t.Fatalf("%d small calls are too many", most/2)
	}
	if readStream(a, small(most/2, most/2)); a.complete() {
		t.Errorf("%d small calls are not too many", most)
	}
}

// They count as calls too: a capture that is not of a held answer takes few.
func TestCallsThatWaitCountAsCalls(t *testing.T) {
	for calls, whole := range map[int]bool{maxStreamCaptureTools: true, maxStreamCaptureTools + 1: false} {
		for held, want := range map[bool]bool{false: whole, true: true} {
			a := newSSEAnswer(true, newResponsesEvents)
			if held {
				a.holdAll(new(models.RequestContext), new(heldMemory))
			}
			readStream(a, many(calls, func(i int) string { return responsesItem("added", i, shellItem(fmt.Sprint(i), "")) }))
			if a.complete() != want {
				t.Errorf("%d calls, held %t: complete %t", calls, held, a.complete())
			}
		}
	}
	// One that is done waits no more.
	a := newSSEAnswer(true, newResponsesEvents)
	readStream(a, many(2*(maxStreamCaptureTools-1), func(i int) string {
		return responsesItem([]string{"added", "done"}[i%2], i/2, shellItem(fmt.Sprint(i/2), ""))
	}))
	if !a.complete() {
		t.Error("calls that are done count twice")
	}
}
