package common

import "testing"

func TestIsRefusedRequest(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		want   bool
	}{
		{400, `{"detail":"Unsupported parameter: metadata"}`, true},
		{422, `{"detail":[{"loc":["body","n"],"msg":"Input should be a valid integer"}]}`, true},
		{413, `{"object":"error","message":"too long","type":"BadRequestError","code":413}`, true},
		{400, `{"error":"n must be 1"}`, true},
		{400, `{"error":{"code":"bad_shape"}}`, true},
		{404, `{"detail":"Not Found"}`, false}, // most often a wrong base_url
		{401, `{"detail":"Not authenticated"}`, false},
		{429, `{"detail":"Too many requests"}`, false},
		{500, `{"detail":"Internal Server Error"}`, false},
		{400, `{"detail":"Invalid API key"}`, false},
		{400, `<html>400 The plain HTTP request was sent to HTTPS port</html>`, false},
		{400, `synthetic refusal`, false},
		{400, `{`, false},
		{400, `{}`, false},
		{400, `{"detail":null,"message":"","error":{}}`, false},
		{400, `"text"`, false},
		{400, ``, false},
	} {
		if got := IsRefusedRequest(tc.status, []byte(tc.body)); got != tc.want {
			t.Errorf("%d %s: %v, want %v", tc.status, tc.body, got, tc.want)
		}
	}
}

func TestIsRateLimited(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		want   bool
	}{
		{429, `{"object":"error","message":"Rate limit exceeded","type":"rate_limited","param":null,"code":"1300"}`, true},
		{429, `{"detail":"Too many requests"}`, true},
		{429, `{"message":"Rate limit for this API key exceeded"}`, true},
		{429, `{"error":"slow down"}`, true},
		{503, `{"message":"Rate limit exceeded"}`, false},
		{400, `{"message":"Rate limit exceeded"}`, false},
		{429, `{"message":""}`, false},
		{429, `{}`, false},
		{429, `[]`, false},
		{429, `<html>429</html>`, false},
		{429, ``, false},
	} {
		if got := IsRateLimited(tc.status, []byte(tc.body)); got != tc.want {
			t.Errorf("%d %s: %v, want %v", tc.status, tc.body, got, tc.want)
		}
	}
}
