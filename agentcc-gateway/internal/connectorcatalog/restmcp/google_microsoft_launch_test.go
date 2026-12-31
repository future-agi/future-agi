package restmcp

import (
	"encoding/json"
	"testing"
)

// What each relaunched app sends for one call: a resource name keeps its
// slashes, a write's fields go out in the JSON body and never in the query, and
// Azure DevOps always gets its api-version.
func TestLaunchedAppsBuildTheVendorRequest(t *testing.T) {
	cat, err := loadRepoCatalog(t)
	if err != nil {
		t.Fatal(err)
	}
	compiled, err := Compile(cat.Records)
	if err != nil {
		t.Fatal(err)
	}
	apps := map[string]*App{}
	for _, app := range compiled {
		apps[app.ID] = app
	}
	for _, tc := range []struct{ app, tool, args, method, path, query, body string }{
		{"google-chat", "create_message", `{"parent":"spaces/AAA","body":{"text":"Hi"}}`, "POST", "/v1/spaces/AAA/messages", "", `{"text":"Hi"}`},
		{"google-chat", "list_members", `{"parent":"spaces/AAA"}`, "GET", "/v1/spaces/AAA/members", "", ""},
		{"google-contacts", "list_connections", `{"personFields":"names"}`, "GET", "/v1/people/me/connections", "personFields=names", ""},
		{"google-contacts", "create_contact", `{"body":{"names":[{"givenName":"Ada"}]}}`, "POST", "/v1/people:createContact", "", `{"names":[{"givenName":"Ada"}]}`},
		{"google-contacts", "delete_contact", `{"resourceName":"people/c1"}`, "DELETE", "/v1/people/c1:deleteContact", "", ""},
		{"google-forms", "batch_update_form", `{"formId":"f1","body":{"requests":[]}}`, "POST", "/v1/forms/f1:batchUpdate", "", `{"requests":[]}`},
		{"google-admin", "create_user", `{"body":{"primaryEmail":"a@example.com","name":{"givenName":"A","familyName":"B"},"password":"x"}}`, "POST", "/admin/directory/v1/users", "", `{"primaryEmail":"a@example.com","name":{"givenName":"A","familyName":"B"},"password":"x"}`},
		{"gcp-gcs", "get_object_metadata", `{"bucket":"b","object":"reports/q3.csv"}`, "GET", "/storage/v1/b/b/o/reports%2Fq3.csv", "", ""},
		{"gcp-pubsub", "publish_messages", `{"topic":"projects/p/topics/t","body":{"messages":[{"data":"SGk="}]}}`, "POST", "/v1/projects/p/topics/t:publish", "", `{"messages":[{"data":"SGk="}]}`},
		{"microsoft-onenote", "get_page_content", `{"pageId":"p1"}`, "GET", "/v1.0/me/onenote/pages/p1/content", "", ""},
		{"microsoft-planner", "create_task", `{"body":{"planId":"p","title":"T"}}`, "POST", "/v1.0/planner/tasks", "", `{"planId":"p","title":"T"}`},
		{"microsoft-todo", "update_task", `{"todoTaskListId":"l","taskId":"t","body":{"status":"completed"}}`, "PATCH", "/v1.0/me/todo/lists/l/tasks/t", "", `{"status":"completed"}`},
		{"azure-devops", "list_projects", `{"organization":"contoso"}`, "GET", "/contoso/_apis/projects", "api-version=7.1", ""},
		{"azure-devops", "create_pull_request", `{"organization":"o","project":"p","repositoryId":"r","body":{"sourceRefName":"refs/heads/a","targetRefName":"refs/heads/main","title":"T"}}`, "POST", "/o/p/_apis/git/repositories/r/pullrequests", "api-version=7.1", `{"sourceRefName":"refs/heads/a","targetRefName":"refs/heads/main","title":"T"}`},
	} {
		t.Run(tc.app+"/"+tc.tool, func(t *testing.T) {
			app := apps[tc.app]
			if app == nil || app.Tool(tc.tool) == nil {
				t.Fatal("the runtime does not serve this tool")
			}
			var args map[string]json.RawMessage
			if err := json.Unmarshal([]byte(tc.args), &args); err != nil {
				t.Fatal(err)
			}
			req, err := app.Tool(tc.tool).buildRequest(args)
			if err != nil {
				t.Fatal(err)
			}
			query := ""
			for _, q := range req.query {
				query += q.name + "=" + q.value
			}
			if req.method != tc.method || req.path != tc.path || query != tc.query || string(req.body) != tc.body {
				t.Errorf("sends %s %s ?%s %s\nwant  %s %s ?%s %s", req.method, req.path, query, req.body, tc.method, tc.path, tc.query, tc.body)
			}
		})
	}
	if _, err := apps["google-chat"].Tool("list_messages").buildRequest(map[string]json.RawMessage{"parent": json.RawMessage(`"spaces/../users"`)}); err == nil {
		t.Error("a parent that leaves its collection was placed in the path")
	}
}
