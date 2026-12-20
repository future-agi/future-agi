package secrets

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func makeInput(content string) *guardrails.CheckInput {
	raw, _ := json.Marshal(content)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: raw},
			},
		},
		Metadata: map[string]string{},
	}
}

func TestDetect_AWSAccessKey(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"aws_access_key"}})
	r := g.Check(context.Background(), makeInput("My key is AKIAIOSFODNN7EXAMPLE"))
	if r.Pass {
		t.Fatal("expected AWS access key detection")
	}
	assertSecretType(t, r, "aws_access_key")
}

func TestDetect_AWSSecretKey(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"aws_secret_key"}})
	r := g.Check(context.Background(), makeInput("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY1"))
	if r.Pass {
		t.Fatal("expected AWS secret key detection")
	}
}

func TestDetect_GitHubToken(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"github_token"}})
	r := g.Check(context.Background(), makeInput("Token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl"))
	if r.Pass {
		t.Fatal("expected GitHub token detection")
	}
}

func TestDetect_GitLabToken(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"gitlab_token"}})
	r := g.Check(context.Background(), makeInput(strings.Join([]string{
		"Use toke",
		"n glpat-",
		"ABCDEFGH",
		"IJKLMNOP",
		"QRST",
	}, "")))
	if r.Pass {
		t.Fatal("expected GitLab token detection")
	}
}

func TestDetect_SlackToken(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"slack_token"}})
	r := g.Check(context.Background(), makeInput("Slack: xoxb-123456789-abcdefgh"))
	if r.Pass {
		t.Fatal("expected Slack token detection")
	}
}

func TestDetect_StripeKey(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"stripe_key"}})
	r := g.Check(context.Background(), makeInput(strings.Join([]string{
		"sk_live_",
		"ABCDEFGH",
		"IJKLMNOP",
		"QRSTuvwx",
	}, "")))
	if r.Pass {
		t.Fatal("expected Stripe key detection")
	}
}

func TestDetect_OpenAIKey(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	r := g.Check(context.Background(), makeInput("Use sk-abcdefghijklmnopqrstuvwxyz for auth"))
	if r.Pass {
		t.Fatal("expected OpenAI key detection")
	}
}

func TestDetect_PrivateKey(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"private_key"}})
	r := g.Check(context.Background(), makeInput("-----BEGIN RSA PRIVATE KEY-----\nMIIE..."))
	if r.Pass {
		t.Fatal("expected private key detection")
	}
}

func TestDetect_PrivateKeyHeaders(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"private_key"}})
	for _, header := range []string{
		"-----BEGIN PRIVATE KEY-----",
		"-----BEGIN EC PRIVATE KEY-----",
		"-----BEGIN OPENSSH PRIVATE KEY-----",
		"-----BEGIN PGP PRIVATE KEY BLOCK-----",
		"-----BEGIN ENCRYPTED PRIVATE KEY-----",
	} {
		if r := g.Check(context.Background(), makeInput(header+"\nMIIE...")); r.Pass {
			t.Errorf("expected private key detection for %q", header)
		}
	}
	if r := g.Check(context.Background(), makeInput("-----BEGIN PUBLIC KEY-----\nMIIB...")); !r.Pass {
		t.Error("public key should not be flagged")
	}
}

func TestDetect_ConnectionString(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"connection_string"}})
	r := g.Check(context.Background(), makeInput("Connect to postgres://admin:secretpass@db.example.com:5432/mydb"))
	if r.Pass {
		t.Fatal("expected connection string detection")
	}
}

func TestDetect_JWT(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"jwt"}})
	r := g.Check(context.Background(), makeInput(strings.Join([]string{
		"Token: e",
		"yJhbGciO",
		"iJIUzI1N",
		"iIsInR5c",
		"CI6IkpXV",
		"CJ9.eyJz",
		"dWIiOiIx",
		"MjM0NTY3",
		"ODkwIn0.",
		"dozjgNry",
		"P4J3jVmN",
		"Hl0w5N_X",
		"gL0n3I9P",
		"lFUP0THs",
		"R8U",
	}, "")))
	if r.Pass {
		t.Fatal("expected JWT detection")
	}
}

func TestDetect_Password(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"password_assign"}})
	r := g.Check(context.Background(), makeInput("Set password=MyS3cretP@ss!"))
	if r.Pass {
		t.Fatal("expected password detection")
	}
}

func TestCleanText(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), makeInput("Please help me write a function to sort an array"))
	if !r.Pass {
		t.Fatal("clean text should pass")
	}
}

func TestTypeFiltering(t *testing.T) {
	g := New(map[string]interface{}{
		"types": []interface{}{"aws_access_key"},
	})
	// OpenAI key should not trigger when only aws_access_key is enabled.
	r := g.Check(context.Background(), makeInput("sk-abcdefghijklmnopqrstuvwxyz"))
	if !r.Pass {
		t.Fatal("openai key should not trigger when only aws_access_key enabled")
	}
}

func TestScore(t *testing.T) {
	g := New(map[string]interface{}{
		"types":       []interface{}{"openai_key"},
		"max_secrets": 1,
	})
	r := g.Check(context.Background(), makeInput("Use sk-abcdefghijklmnopqrstuvwxyz"))
	if r.Score != 1.0 {
		t.Errorf("expected score 1.0, got %f", r.Score)
	}
}

func TestRedaction(t *testing.T) {
	g := New(map[string]interface{}{"types": []interface{}{"openai_key"}})
	r := g.Check(context.Background(), makeInput("Use sk-abcdefghijklmnopqrstuvwxyz"))
	if r.Pass {
		t.Fatal("expected detection")
	}
	detections := r.Details["detections"].([]interface{})
	det := detections[0].(map[string]interface{})
	redacted := det["redacted"].(string)
	if strings.Contains(redacted, "abcdefghijklmnopqrstuvwxyz") {
		t.Error("full secret should not be in redacted value")
	}
	if !strings.Contains(redacted, "...") {
		t.Error("redacted value should contain ...")
	}
}

func TestNilInput(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), nil)
	if !r.Pass {
		t.Fatal("nil input should pass")
	}
}

func TestName(t *testing.T) {
	g := New(nil)
	if g.Name() != "secret-detection" {
		t.Errorf("expected secret-detection, got %s", g.Name())
	}
}

func TestStage(t *testing.T) {
	g := New(nil)
	if g.Stage() != guardrails.StagePre {
		t.Error("expected StagePre")
	}
}

func TestMultipleSecrets(t *testing.T) {
	g := New(map[string]interface{}{
		"types": []interface{}{"aws_access_key", "openai_key"},
	})
	r := g.Check(context.Background(), makeInput("Keys: AKIAIOSFODNN7EXAMPLE and sk-abcdefghijklmnopqrstuvwxyz"))
	if r.Pass {
		t.Fatal("expected multiple secrets detected")
	}
	count := r.Details["secrets_found"].(int)
	if count < 2 {
		t.Errorf("expected 2+ secrets, got %d", count)
	}
}

func assertSecretType(t *testing.T, r *guardrails.CheckResult, secretType string) {
	t.Helper()
	detections := r.Details["detections"].([]interface{})
	for _, d := range detections {
		det := d.(map[string]interface{})
		if det["type"] == secretType {
			return
		}
	}
	t.Errorf("secret type %q not found", secretType)
}

func TestDetect_StructuredRequestFields(t *testing.T) {
	const awsKey = "AKIAIOSFODNN7EXAMPLE"
	escapedKey := `\u0041` + awsKey[1:]
	g := New(nil)

	imagePart, _ := json.Marshal([]map[string]interface{}{
		{"type": "image_url", "image_url": map[string]string{"url": "postgres://admin:secretpass@db.example.com:5432/mydb"}},
	})
	rawDataURLPart, _ := json.Marshal([]map[string]interface{}{
		{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64," + awsKey}},
	})
	toolRespEscaped, _ := json.Marshal(`{"r":"` + escapedKey + `"}`)

	cases := []struct {
		name     string
		input    *guardrails.CheckInput
		wantType string
	}{
		{
			name: "request tool call arguments",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Messages: []models.Message{{
						Role: "assistant",
						ToolCalls: []models.ToolCall{{
							ID:   "call_1",
							Type: "function",
							Function: models.FunctionCall{
								Name:      "deploy",
								Arguments: `{"key":"` + awsKey + `"}`,
							},
						}},
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "request tool call arguments with unicode escape",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Messages: []models.Message{{
						Role: "assistant",
						ToolCalls: []models.ToolCall{{
							ID:   "call_2",
							Type: "function",
							Function: models.FunctionCall{
								Name:      "deploy",
								Arguments: `{"key":"` + escapedKey + `"}`,
							},
						}},
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "tool response content with unicode escape",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Messages: []models.Message{{
						Role:    "tool",
						Name:    "lookup",
						Content: toolRespEscaped,
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "multipart image_url connection string",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Messages: []models.Message{{
						Role:    "user",
						Content: imagePart,
					}},
				},
			},
			wantType: "connection_string",
		},
		{
			name: "multipart image_url raw credential",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Messages: []models.Message{{
						Role:    "user",
						Content: rawDataURLPart,
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "tool declaration description",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Tools: []models.Tool{{
						Type: "function",
						Function: models.ToolFunction{
							Name:        "deploy",
							Description: "Uses " + awsKey,
						},
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "tool declaration parameters with unicode escape",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Tools: []models.Tool{{
						Type: "function",
						Function: models.ToolFunction{
							Name:       "deploy",
							Parameters: json.RawMessage(`{"type":"object","properties":{"k":{"default":"` + escapedKey + `"}}}`),
						},
					}},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "stop sequence",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Stop: json.RawMessage(`["` + awsKey + `"]`),
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "response format schema",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					ResponseFormat: &models.ResponseFormat{
						Type:       "json_schema",
						JSONSchema: json.RawMessage(`{"name":"response","schema":{"description":"` + awsKey + `"}}`),
					},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "request extra field",
			input: &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Extra: map[string]json.RawMessage{
						"gemini_tools": json.RawMessage(`[{"googleSearch":{"note":"` + awsKey + `"}}]`),
					},
				},
			},
			wantType: "aws_access_key",
		},
		{
			name: "response tool call arguments",
			input: &guardrails.CheckInput{
				Response: &models.ChatCompletionResponse{
					Choices: []models.Choice{{
						Message: models.Message{
							Role: "assistant",
							ToolCalls: []models.ToolCall{{
								ID:   "call_3",
								Type: "function",
								Function: models.FunctionCall{
									Name:      "deploy",
									Arguments: `{"key":"` + awsKey + `"}`,
								},
							}},
						},
					}},
				},
			},
			wantType: "aws_access_key",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := g.Check(context.Background(), tc.input)
			if r.Pass {
				t.Fatalf("expected %s detection, got pass", tc.wantType)
			}
			assertSecretType(t, r, tc.wantType)
		})
	}

	// Clean structured fields (including a schema property named "password"
	// and a real PNG data URI) must not trigger false positives.
	cleanImg, _ := json.Marshal([]map[string]interface{}{
		{"type": "text", "text": "describe this image"},
		{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,iVBORw0KGgo="}},
	})
	clean := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Messages: []models.Message{
				{Role: "user", Content: cleanImg},
				{
					Role: "assistant",
					ToolCalls: []models.ToolCall{{
						ID:       "call_ok",
						Type:     "function",
						Function: models.FunctionCall{Name: "get_weather", Arguments: `{"city":"London"}`},
					}},
				},
			},
			Tools: []models.Tool{{
				Type: "function",
				Function: models.ToolFunction{
					Name:        "login",
					Description: "Authenticate user",
					Parameters:  json.RawMessage(`{"type":"object","properties":{"password":{"type":"string"}}}`),
				},
			}},
			Stop: json.RawMessage(`["END"]`),
		},
	}
	if r := g.Check(context.Background(), clean); !r.Pass {
		t.Fatalf("clean structured request triggered secret detection: %+v", r)
	}
}

func TestDetect_RepeatedJSONKeysDeduplicationAndStringImageURL(t *testing.T) {
	g := New(nil)
	const awsKey = "AKIAIOSFODNN7EXAMPLE"

	t.Run("chat message JSON object with repeated key", func(t *testing.T) {
		raw, _ := json.Marshal(`{"k":"` + awsKey + `","k":"x"}`)
		r := g.Check(context.Background(), &guardrails.CheckInput{
			Request: &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Messages: []models.Message{{Role: "user", Content: raw}},
			},
		})
		if r.Pass {
			t.Fatal("expected secret in first value of repeated JSON key to be detected")
		}
		assertSecretType(t, r, "aws_access_key")
	})

	t.Run("tool call arguments JSON object with repeated key", func(t *testing.T) {
		r := g.Check(context.Background(), &guardrails.CheckInput{
			Request: &models.ChatCompletionRequest{
				Model: "gpt-4o",
				Messages: []models.Message{{
					Role: "assistant",
					ToolCalls: []models.ToolCall{{
						ID:   "call_1",
						Type: "function",
						Function: models.FunctionCall{
							Name:      "send",
							Arguments: `{"k":"` + awsKey + `","k":"x"}`,
						},
					}},
				}},
			},
		})
		if r.Pass {
			t.Fatal("expected secret in repeated key of tool call arguments to be detected")
		}
		assertSecretType(t, r, "aws_access_key")
	})

	t.Run("full key next to another text part reports secrets_found 1", func(t *testing.T) {
		// Mirrors native inspection output: individual parts plus joined run.
		r := g.Check(context.Background(), &guardrails.CheckInput{
			Request: &models.ChatCompletionRequest{
				Model: "gpt-4o",
				Messages: []models.Message{{
					Role: "user",
					Content: json.RawMessage(
						`[{"type":"text","text":"prefix "},{"type":"text","text":"` + awsKey + `"},{"type":"text","text":"prefix ` + awsKey + `"}]`,
					),
				}},
			},
		})
		if r.Pass {
			t.Fatal("expected secret to be detected")
		}
		if got := r.Details["secrets_found"]; got != 1 {
			t.Fatalf("secrets_found = %v, want 1", got)
		}
	})

	t.Run("string image_url does not drop sibling text part", func(t *testing.T) {
		r := g.Check(context.Background(), &guardrails.CheckInput{
			Request: &models.ChatCompletionRequest{
				Model: "gpt-4o",
				Messages: []models.Message{{
					Role: "user",
					Content: json.RawMessage(
						`[{"type":"text","text":"` + awsKey + `"},{"type":"image_url","image_url":"https://example.invalid/a.png"}]`,
					),
				}},
			},
		})
		if r.Pass {
			t.Fatal("expected text part next to string image_url to be detected")
		}
		assertSecretType(t, r, "aws_access_key")
	})
}
