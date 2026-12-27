package requestview

import (
	"encoding/json"
	"errors"
	"sort"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Responses is a Responses API body.
func Responses(body []byte) *View { return &View{body: body, read: readResponses} }

// readResponses reads a Responses API body into the chat shape: the
// instructions as a system message, a stored prompt's variables as a user
// message, then the input: a string as a user message, or each item in
// order. A message item is a message of its role, its input_text,
// output_text and refusal parts its text and an input_image its image; a
// function, custom tool, shell, apply_patch, code interpreter or MCP call is
// the assistant's tool call (its arguments, input or code read as the string
// they are, or as JSON when they are another JSON value), and its output a
// tool message (a shell
// command's stdout and stderr, a code interpreter's logs, read by their
// fields). A reasoning item is the model's own and is not read. What is stored at the provider and named by id is not read: an
// item_reference, a file, an image by file id, the turns a
// previous_response_id or a conversation names, and a stored prompt's own
// text. The text of an item or part of a type the reader does not know is
// read as the user's.
func readResponses(d *doc) (*chat, error) {
	top, ok := d.object(d.body)
	if !ok {
		return nil, errors.New("the body is not a JSON object")
	}
	b := newBuilder(d)
	req := b.c.req
	req.Model, _ = stringField(top, nil, "model")
	req.User, _ = stringField(top, nil, "user")
	_ = json.Unmarshal(top["stream"], &req.Stream)
	_ = json.Unmarshal(top["max_output_tokens"], &req.MaxTokens)
	_ = json.Unmarshal(top["temperature"], &req.Temperature)
	_ = json.Unmarshal(top["top_p"], &req.TopP)

	if raw := top["instructions"]; !absent(raw) {
		s, ok := asString(raw)
		if !ok {
			return nil, readError(path{"instructions"}, "is not a string")
		}
		m := &message{role: "system"}
		m.addText(text{at: path{"instructions"}, value: s})
		b.add(m)
	}

	if raw := top["prompt"]; !absent(raw) {
		if err := responsesPrompt(b, raw); err != nil {
			return nil, err
		}
	}

	if raw := top["input"]; !absent(raw) {
		at := path{"input"}
		switch first(raw) {
		case '"':
			s, _ := asString(raw)
			m := &message{role: "user"}
			m.addText(text{at: at, value: s})
			b.add(m)
		case '[':
			items, ok := d.array(raw)
			if !ok {
				return nil, readError(at, "is not a list of items")
			}
			b.grow(sureMessages(items))
			for i, item := range items {
				if err := responsesItem(b, item, at.to(i)); err != nil {
					return nil, err
				}
			}
		default:
			return nil, readError(at, "is neither a string nor a list of items")
		}
	}

	if raw := top["tools"]; !absent(raw) {
		tools, ok := d.array(raw)
		if !ok {
			return nil, readError(path{"tools"}, "is not a list")
		}
		for i, raw := range tools {
			at := path{"tools", i}
			o, ok := d.object(raw)
			if !ok {
				return nil, readError(at, "is not an object")
			}
			kind, _ := stringField(o, at, "type")
			switch kind {
			case "function", "custom":
				name, err := stringField(o, at, "name")
				if err != nil {
					return nil, err
				}
				description, _ := stringField(o, at, "description")
				b.tool(name, description, o["parameters"], at, "parameters")
			case "mcp":
				// An MCP server's tools, by the server: mcp:<its label>,
				// as on /v1/messages.
				label, _ := stringField(o, at, "server_label")
				b.tool(mcpToolName(label), "", nil, nil, "")
			default:
				// A tool the provider runs (web search, file search, ...),
				// by its type.
				b.tool(kind, "", nil, nil, "")
			}
		}
	}
	output, _ := d.object(top["text"])
	b.c.sent.ResponseSchemas = []json.RawMessage{output["format"]}
	return &b.c, nil
}

// responsesPrompt reads a stored prompt's variables, which the provider puts
// into the prompt's text: each a string or an input part.
func responsesPrompt(b *builder, raw json.RawMessage) error {
	at := path{"prompt"}
	o, ok := b.d.object(raw)
	if !ok {
		return readError(at, "is not an object")
	}
	vars := o["variables"]
	if absent(vars) {
		return nil
	}
	vat := at.to("variables")
	vo, ok := b.d.object(vars)
	if !ok {
		return readError(vat, "is not an object")
	}
	names := make([]string, 0, len(vo))
	for name := range vo {
		names = append(names, name)
	}
	sort.Strings(names)
	m := &message{role: "user"}
	for _, name := range names {
		v, at := vo[name], vat.to(name)
		if s, ok := asString(v); ok {
			m.addText(text{at: at, value: s})
			continue
		}
		if err := responsesPart(b.d, m, v, at); err != nil {
			return err
		}
	}
	b.add(m)
	return nil
}

// sureMessages is how many messages items give at least. It stops at the first
// item that may be an error, so an unreadable input takes no room for the items
// after it.
func sureMessages(items []json.RawMessage) int {
	n := 0
	for _, item := range items {
		gives, readable := givesMessage(item)
		if !readable {
			break
		}
		if gives {
			n++
		}
	}
	return n
}

// givesMessage says whether responsesItem surely gives a message for item, and
// whether it surely gives no error.
func givesMessage(item json.RawMessage) (gives, readable bool) {
	rawKind := models.FieldValue(item, "type")
	kind, ok := asString(rawKind)
	if first(item) != '{' || (!ok && !absent(rawKind)) {
		return false, false
	}
	key := "output"
	switch kind {
	case "function_call", "custom_tool_call", "local_shell_call", "shell_call", "apply_patch_call", "code_interpreter_call":
		return true, true
	case "function_call_output", "custom_tool_call_output", "local_shell_call_output", "shell_call_output", "apply_patch_call_output":
	case "message", "":
		role := models.FieldValue(item, "role")
		if kind == "" && role == nil {
			return false, true
		}
		if !absent(role) && first(role) != '"' {
			return false, false
		}
		key = "content"
	default:
		return false, kind != "mcp_call"
	}
	value := models.FieldValue(item, key)
	if first(value) == '"' {
		return string(value) != `""`, true
	}
	return false, absent(value) // a list of parts can have an error
}

// responsesItem reads one input item.
func responsesItem(b *builder, raw json.RawMessage, at path) error {
	d := b.d
	o, ok := d.object(raw)
	if !ok {
		return readError(at, "is not an object")
	}
	kind, err := stringField(o, at, "type")
	if err != nil {
		return err
	}
	_, hasRole := o["role"]
	switch {
	case kind == "message" || (kind == "" && hasRole):
		role, err := stringField(o, at, "role")
		if err != nil {
			return err
		}
		if role == "" {
			role = "user"
		}
		m := &message{role: role}
		if err := responsesContent(d, m, o["content"], at.to("content")); err != nil {
			return err
		}
		b.add(m)
	case kind == "function_call" || kind == "custom_tool_call" || kind == "mcp_call" || kind == "local_shell_call" ||
		kind == "shell_call" || kind == "apply_patch_call" || kind == "code_interpreter_call":
		m := &message{role: "assistant"}
		id, _ := stringField(o, at, "call_id")
		if id == "" {
			id, _ = stringField(o, at, "id")
		}
		name, _ := stringField(o, at, "name")
		// Where the call's arguments are: a string field, or a JSON value.
		key, str := "arguments", true
		switch kind {
		case "custom_tool_call":
			key = "input"
		case "local_shell_call":
			name, key, str = "local_shell", "action", false
		case "shell_call":
			name, key, str = "shell", "action", false
		case "apply_patch_call":
			name, key, str = "apply_patch", "operation", false
		case "code_interpreter_call":
			name, key = "code_interpreter", "code"
		}
		// A value the API defines as a string that is another JSON value
		// (an object, a list, a number) is read as JSON, and a rewrite of
		// it is written back as JSON, as for a shell call's action. Before,
		// it was read as no arguments at all, with nowhere to write a
		// rewrite, and passed through unread.
		if raw := o[key]; str && !absent(raw) && first(raw) != '"' {
			str = false
		}
		var args string
		var argsAt path
		if str {
			args, _ = stringField(o, at, key)
		} else if raw := o[key]; !absent(raw) {
			args = string(raw)
		}
		if raw, ok := o[key]; ok && !absent(raw) && (!str || first(raw) == '"') {
			argsAt = at.to(key)
		}
		m.addCall(id, name, args, argsAt, str)
		b.add(m)
		switch kind {
		case "mcp_call":
			// The MCP server's output and error are read as the call's result.
			tm := &message{role: "tool", toolCallID: id}
			if rawOut := o["output"]; !absent(rawOut) {
				if s, ok := asString(rawOut); ok {
					tm.addText(text{at: at.to("output"), value: s})
				} else if first(rawOut) == '[' || first(rawOut) == '{' {
					outAt := at.to("output")
					d.pickText(tm, rawOut, outAt)
					responsesStructuredToolFields(d, tm, rawOut, outAt, len(outAt))
				} else {
					return readError(at.to("output"), "is not a string or structured output")
				}
			}
			if rawErr := o["error"]; !absent(rawErr) {
				if s, ok := asString(rawErr); ok {
					tm.addText(text{at: at.to("error"), value: s})
				} else if first(rawErr) == '[' || first(rawErr) == '{' {
					errAt := at.to("error")
					d.pickText(tm, rawErr, errAt)
					responsesStructuredToolError(d, tm, rawErr, errAt, len(errAt))
				} else {
					return readError(at.to("error"), "is not a string or structured error")
				}
			}
			b.add(tm)
		case "code_interpreter_call":
			// Its outputs are read as the call's result: the logs (an image
			// output is not text).
			tm := &message{role: "tool", toolCallID: id}
			d.pickText(tm, o["outputs"], at.to("outputs"))
			b.add(tm)
		}
	case kind == "function_call_output" || kind == "custom_tool_call_output" || kind == "local_shell_call_output" ||
		kind == "shell_call_output" || kind == "apply_patch_call_output":
		// A string, or a list of parts; a shell call's output is a list of
		// a command's stdout and stderr, read by their fields (pickText).
		id, _ := stringField(o, at, "call_id")
		if id == "" {
			id, _ = stringField(o, at, "id")
		}
		tm := &message{role: "tool", toolCallID: id}
		if err := responsesToolOutput(d, tm, o["output"], at.to("output")); err != nil {
			return err
		}
		b.add(tm)
	case kind == "mcp_approval_response":
		reason, err := stringField(o, at, "reason")
		if err != nil {
			return err
		}
		if reason != "" {
			m := &message{role: "user"}
			m.addText(text{at: at.to("reason"), value: reason})
			b.add(m)
		}
	case kind == "reasoning" || kind == "item_reference":
		// The model's own reasoning, and an item stored at the provider.
	default:
		m := &message{role: "user"}
		d.pickText(m, raw, at)
		if kind == "mcp_call_output" || kind == "mcp_list_tools" {
			responsesStructuredToolFields(d, m, raw, at, len(at))
		}
		b.add(m)
	}
	// What a check that blocks reads of the item, and no message above holds.
	leave := func(raw ...json.RawMessage) { b.c.sent.Others = append(b.c.sent.Others, raw...) }
	switch kind {
	case "mcp_approval_request":
		leave(o["arguments"])
	case "mcp_call_output", "mcp_list_tools":
		if first(o["error"]) == '"' {
			leave(o["error"])
		}
		tools, _ := d.array(o["tools"])
		for _, raw := range tools {
			tool, _ := d.object(raw)
			leave(tool["name"], tool["description"], tool["input_schema"])
		}
	case "custom_tool_call", "local_shell_call", "shell_call", "apply_patch_call", "code_interpreter_call", "mcp_call",
		"custom_tool_call_output", "local_shell_call_output", "shell_call_output", "apply_patch_call_output",
		"reasoning", "item_reference":
		models.EachText(o["content"], func(text string) { leave(marshalString(text)) })
	}
	return nil
}

// responsesContent reads a message's content, or a tool call's output: a
// string, or a list of content parts.
func responsesContent(d *doc, m *message, raw json.RawMessage, at path) error {
	switch {
	case absent(raw):
		return nil
	case first(raw) == '"':
		s, _ := asString(raw)
		m.addText(text{at: at, value: s})
		return nil
	case first(raw) == '[':
		parts, ok := d.array(raw)
		if !ok {
			return readError(at, "is not a list of content parts")
		}
		for j, part := range parts {
			if err := responsesPart(d, m, part, at.to(j)); err != nil {
				return err
			}
		}
		return nil
	}
	return readError(at, "is neither a string nor a list of content parts")
}

// responsesPart reads one content part (or a prompt variable that is one).
func responsesPart(d *doc, m *message, raw json.RawMessage, at path) error {
	o, ok := d.object(raw)
	if !ok {
		return readError(at, "is not an object")
	}
	kind, err := stringField(o, at, "type")
	if err != nil {
		return err
	}
	switch kind {
	case "input_text", "output_text", "text", "summary_text":
		s, err := stringField(o, at, "text")
		if err != nil {
			return err
		}
		m.addText(text{at: at.to("text"), value: s, part: at})
	case "refusal":
		s, err := stringField(o, at, "refusal")
		if err != nil {
			return err
		}
		m.addText(text{at: at.to("refusal"), value: s, part: at})
	case "input_image":
		url, _ := stringField(o, at, "image_url")
		if url == "" {
			d.skipMedia(raw)
		}
		m.addImage(url)
		d.mediaText(m, o, at)
	case "input_file", "input_audio":
		d.skipMedia(raw) // by id or inline
		d.mediaText(m, o, at)
	default:
		d.pickText(m, raw, at)
	}
	return nil
}

// responsesToolOutput reads a Responses tool output item's output field: a
// string or a list of content parts, additionally inspecting structured tool
// fields (input_file filename/file_url, error.message, and structuredContent).
func responsesToolOutput(d *doc, m *message, raw json.RawMessage, at path) error {
	switch {
	case absent(raw):
		return nil
	case first(raw) == '"':
		s, _ := asString(raw)
		m.addText(text{at: at, value: s})
		return nil
	case first(raw) == '[':
		parts, ok := d.array(raw)
		if !ok {
			return readError(at, "is not a list of content parts")
		}
		for j, part := range parts {
			partAt := at.to(j)
			if err := responsesPart(d, m, part, partAt); err != nil {
				return err
			}
			responsesStructuredToolFields(d, m, part, partAt, len(partAt))
		}
		return nil
	}
	return readError(at, "is neither a string nor a list of content parts")
}

// responsesStructuredToolFields walks structured Responses tool output/error
// values to collect fields outside models.TextField: input_file filename and
// file_url, error.message, and string leaves under structuredContent.
func responsesStructuredToolFields(d *doc, m *message, raw json.RawMessage, at path, depth int) {
	switch first(raw) {
	case '{':
		if depth >= MaxDepth {
			d.tooDeep(at)
			return
		}
		keys, values, ok := d.members(raw)
		if !ok {
			return
		}
		last := lastOf(keys)
		kind := ""
		for i, k := range keys {
			if last(i) && k == "type" {
				kind, _ = asString(values[i])
			}
		}
		for i, k := range keys {
			if !last(i) || k == "input" || k == "arguments" {
				continue
			}
			v := values[i]
			switch {
			case kind == "input_file" && (k == "filename" || k == "file_url"):
				if s, ok := asString(v); ok && s != "" {
					m.addText(text{at: at.to(k), value: s, canEmpty: true})
				}
			case k == "structuredContent":
				responsesStructuredStrings(d, m, v, at.to(k), depth+1)
			case k == "error" && (first(v) == '{' || first(v) == '['):
				responsesStructuredToolError(d, m, v, at.to(k), depth+1)
			case first(v) == '{' || first(v) == '[':
				responsesStructuredToolFields(d, m, v, at.to(k), depth+1)
			}
		}
	case '[':
		if depth >= MaxDepth {
			d.tooDeep(at)
			return
		}
		a, ok := d.array(raw)
		if !ok {
			return
		}
		for i, v := range a {
			responsesStructuredToolFields(d, m, v, at.to(i), depth+1)
		}
	}
}

// responsesStructuredToolError collects error.message and nested structured
// fields from a structured Responses tool error value.
func responsesStructuredToolError(d *doc, m *message, raw json.RawMessage, at path, depth int) {
	if first(raw) != '{' {
		responsesStructuredToolFields(d, m, raw, at, depth)
		return
	}
	if depth >= MaxDepth {
		d.tooDeep(at)
		return
	}
	keys, values, ok := d.members(raw)
	if !ok {
		return
	}
	last := lastOf(keys)
	for i, k := range keys {
		if !last(i) {
			continue
		}
		v := values[i]
		switch {
		case k == "message":
			if s, ok := asString(v); ok {
				m.addText(text{at: at.to(k), value: s, canEmpty: true})
			}
		case k == "structuredContent":
			responsesStructuredStrings(d, m, v, at.to(k), depth+1)
		case first(v) == '{' || first(v) == '[':
			responsesStructuredToolFields(d, m, v, at.to(k), depth+1)
		}
	}
}

// responsesStructuredStrings collects string leaves inside structuredContent
// while skipping keys/lists already collected by doc.pickText.
func responsesStructuredStrings(d *doc, m *message, raw json.RawMessage, at path, depth int) {
	switch first(raw) {
	case '"':
		if s, ok := asString(raw); ok {
			m.addText(text{at: at, value: s, canEmpty: true})
		}
	case '{':
		if depth >= MaxDepth {
			d.tooDeep(at)
			return
		}
		keys, values, ok := d.members(raw)
		if !ok {
			return
		}
		last := lastOf(keys)
		for i, k := range keys {
			if !last(i) {
				continue
			}
			v := values[i]
			field, _ := models.TextField([]byte(k), false)
			if field != "" {
				if first(v) == '"' {
					continue
				}
				if first(v) == '[' && depth+1 < MaxDepth {
					if a, ok := d.array(v); ok {
						for j, e := range a {
							if first(e) == '"' {
								continue
							}
							responsesStructuredStrings(d, m, e, at.to(k, j), depth+2)
						}
						continue
					}
				}
			}
			responsesStructuredStrings(d, m, v, at.to(k), depth+1)
		}
	case '[':
		if depth >= MaxDepth {
			d.tooDeep(at)
			return
		}
		a, ok := d.array(raw)
		if !ok {
			return
		}
		for i, v := range a {
			responsesStructuredStrings(d, m, v, at.to(i), depth+1)
		}
	}
}
