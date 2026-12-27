package providers

// DocumentsAnswerSchemas reports whether p sends its requests to an API whose own pages
// say that it takes a JSON Schema for the answer. False is any other address, such as a
// server of one's own or an unknown one with OpenAI's API: nobody says what that does
// with a schema.
//
// Amazon Bedrock's pages say that it takes one, and it is not among them nevertheless:
// "The first request that uses a new schema compiles a grammar, which can take up to
// approximately 90 seconds", longer than the 60 seconds that a request usually has. So
// that request would fail, which is answered without the schema.
// https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html
func DocumentsAnswerSchemas(p Provider) bool {
	documented, ok := p.(interface{ DocumentsAnswerSchemas() bool })
	return ok && documented.DocumentsAnswerSchemas()
}
