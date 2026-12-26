package toolview

import (
	"context"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ChatTool is an entry of a chat request's tools that is a custom tool or an MCP
// server, as a policy knows it: by its own name, and by its type for a list that
// names all of them. A server's entry has the form that it has in the Responses API.
type ChatTool struct {
	Name  string
	Group string
	view  *NativeRequest // of a server
	tools Snapshot
}

// ReadChatTool reads such an entry. named is false for one of another type, or one that
// gives no name: a policy knows it by its type. ok is false for one that gives a name
// which cannot be read.
func ReadChatTool(tool models.Tool) (entry ChatTool, named, ok bool) {
	if (tool.Type != "custom" && tool.Type != "mcp") || len(tool.Raw) == 0 {
		return entry, false, false
	}
	root, err := parseNative(context.Background(), tool.Raw)
	if err != nil {
		return entry, true, false
	}
	switch tool.Type {
	case "custom":
		own := root.field("custom")
		if own == nil {
			own = root
		} else if root.field("name") != nil {
			return entry, true, false // two names
		}
		if !nativeSet(own.field("name")) {
			return entry, false, false
		}
		entry.Name, entry.Group = own.field("name").str(), tool.Type
		return entry, true, entry.Name != ""
	default:
		if !nativeSet(root.field("server_label")) && !nativeSet(root.field("allowed_tools")) && !nativeSet(root.field("require_approval")) {
			return entry, false, false
		}
		view := Responses([]byte(`{"tools":[` + string(tool.Raw) + `]}`))
		tools, err := view.ToolSnapshot(context.Background())
		if err != nil || tools.Len() != 1 {
			return entry, true, false
		}
		server, _ := tools.Tool(0)
		return ChatTool{Name: server.PolicyName(), Group: server.Group(), view: view, tools: tools}, true, true
	}
}

// Names is how many tools of its server the entry names.
func (e ChatTool) Names() int { return len(e.tools.Named()) }

// Without is the entry without the tools of the server that denied names, and how many
// of its names those are. The entry is nil when no name is left.
func (e ChatTool) Without(denied func(name string) bool) (raw json.RawMessage, named int) {
	if e.view == nil {
		return nil, 0
	}
	server, _ := e.tools.Tool(0)
	keep := []ToolID{server.ID()}
	for _, n := range e.tools.Named() {
		if denied(n.Name()) {
			named++
			continue
		}
		keep = append(keep, n.ID())
	}
	if named == 0 || e.view.ApplyToolFilter(context.Background(), e.tools, keep) != nil {
		return nil, named
	}
	root, err := parseNative(context.Background(), e.view.Body())
	if err != nil {
		return nil, named
	}
	left, _ := nativeList(root.field("tools"), false)
	if len(left) != 1 {
		return nil, named
	}
	return json.RawMessage(e.view.Body()[left[0].start:left[0].end]), named
}
