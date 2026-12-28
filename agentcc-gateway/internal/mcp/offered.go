package mcp

import (
	"errors"
	"net/http"
)

// ErrOfferedUnknown: what the caller can call could not be found out, so an
// answer without its tools must not be read as "there are none".
var ErrOfferedUnknown = errors.New("the caller's tools could not be read")

// OfferedTool is a tool that a caller can call on the MCP endpoint, under Name.
type OfferedTool struct {
	Tool
	ServerID string
}

// OfferedTools is what the MCP endpoint offers the caller of r, a request on
// another route: the tools themselves, also where the virtual server is in search
// mode and lists its meta-tools in their place. It runs the steps of a tools/list,
// so each access rule, key list and review counts as there, but no span and no
// record. A caller that the endpoint does not serve has no tools.
func (s *Server) OfferedTools(r *http.Request) ([]OfferedTool, error) {
	if s.hostedAdmissionRequired() {
		return nil, ErrOfferedUnknown
	}
	caller := &callerAuth{anonymous: true}
	if s.keyAuth != nil {
		var fail *authFailure
		if caller, fail = s.resolveCaller(r); fail != nil {
			return nil, nil
		}
	}
	ctx := withToolLists(withCallerAuth(r.Context(), caller), caller.allowedTools, caller.deniedTools)
	cc := s.newCallContext(r.WithContext(ctx), &Message{Method: MethodToolsList}, nil)
	cc.observe = nil
	defer cc.runFinalizers()
	for _, st := range requestSteps {
		if st.name == hookStartSpan {
			continue
		}
		if d := st.run(s, cc); d != nil {
			return nil, refusedList(d)
		}
	}
	v := callViewOf(cc)
	if v == nil {
		v = &callView{} // the operator's servers, which have no virtual server
	}
	list, d := offeredTools(s, cc, v)
	if d != nil {
		return nil, refusedList(d)
	}
	out := make([]OfferedTool, 0, len(list))
	for _, t := range list {
		o := OfferedTool{Tool: t}
		if e, ok := v.tools.Lookup(t.Name); ok {
			o.ServerID = e.Member.Server
		} else if reg, ok := s.registry.ResolveTool(t.Name); ok {
			o.ServerID = reg.Server
		}
		out = append(out, o)
	}
	return out, nil
}

// refusedList is nil where the caller has no virtual server, and so no tools. Any
// other refusal says nothing of them.
func refusedList(d *Denial) error {
	if d.Code == "virtual_server_not_found" {
		return nil
	}
	return ErrOfferedUnknown
}
