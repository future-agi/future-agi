package toolview

import (
	"context"
	"encoding/json"
	"slices"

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
func ReadChatTool(ctx context.Context, tool models.Tool) (entry ChatTool, named, ok bool) {
	if (tool.Type != "custom" && tool.Type != "mcp") || len(tool.Raw) == 0 {
		return entry, false, false
	}
	root, err := parseNative(ctx, tool.Raw)
	if err != nil {
		return entry, true, false
	}
	switch tool.Type {
	case "custom":
		own := root.field("custom")
		if own == nil {
			own = root
		} else if beside := root.field("name"); beside != nil && beside.str() != own.field("name").str() {
			return entry, true, false // two names
		}
		if !nativeSet(own.field("name")) {
			return entry, false, false
		}
		entry.Name, entry.Group = own.field("name").str(), tool.Type
		return entry, true, entry.Name != ""
	default:
		if !nativeSet(root.field("server_label")) {
			unlabelled := Snapshot{tools: []Descriptor{{group: "mcp"}}, declarations: []*nativeNode{root}}
			unlabelled.nameOffered()
			return entry, len(unlabelled.named) > 0, false
		}
		view := Responses([]byte(`{"tools":[` + string(tool.Raw) + `]}`))
		tools, err := view.ToolSnapshot(ctx)
		unseen := func(n Named) bool { return n.name == "" }
		if err != nil || tools.Len() != 1 || slices.ContainsFunc(tools.named, unseen) {
			return entry, true, false
		}
		server, _ := tools.Tool(0)
		return ChatTool{Name: server.PolicyName(), Group: server.Group(), view: view, tools: tools}, true, true
	}
}

// Names is how many tools of its server the entry names.
func (e ChatTool) Names() int { return e.tools.NamedCount() }

// Without is the entry without the tools of the server that denied names, and how many
// of its tools those are. The entry is nil when no name is left.
func (e ChatTool) Without(ctx context.Context, denied func(name string) bool) (raw json.RawMessage, tools int) {
	if e.view == nil {
		return nil, 0
	}
	server, _ := e.tools.Tool(0)
	keep, gone := []ToolID{server.ID()}, map[string]bool{}
	for _, n := range e.tools.Named() {
		if denied(n.Name()) {
			gone[n.Name()] = true
			continue
		}
		keep = append(keep, n.ID())
	}
	if len(gone) == 0 || e.view.ApplyToolFilter(ctx, e.tools, keep) != nil {
		return nil, len(gone)
	}
	root, err := parseNative(ctx, e.view.Body())
	if err != nil {
		return nil, len(gone)
	}
	left, _ := nativeList(root.field("tools"), false)
	if len(left) != 1 {
		return nil, len(gone)
	}
	return json.RawMessage(e.view.Body()[left[0].start:left[0].end]), len(gone)
}
