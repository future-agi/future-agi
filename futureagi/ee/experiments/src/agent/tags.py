import json
import math

from openai import OpenAI

from agentic_eval.core.embeddings.embeddings_v2 import get_embedding_model
from agentic_eval.core.llm.provider_keys import required_provider_key

# Squared L2 distance between unit-normalised embeddings, the distance the
# previous vector-store backend reported. 0.5 here is a cosine similarity of
# 0.75.
SIMILAR_TAG_MAX_DISTANCE = 0.5


def _normalise(vector):
    values = [float(v) for v in vector]
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0:
        return values
    return [v / norm for v in values]


class TagStore:
    """In-process store of the tags generated for one metric.

    Keeps each tag's text, sentiment and unit-normalised embedding, and finds
    the nearest stored tag by squared L2 distance.
    """

    def __init__(self, embed):
        self._embed = embed
        self._entries = []

    def documents(self):
        return [document for document, _, _ in self._entries]

    def add(self, document, sentiment):
        self._entries.append((document, sentiment, _normalise(self._embed(document))))

    def nearest(self, text):
        """Return (document, sentiment, distance) of the closest tag, or None."""
        if not self._entries:
            return None
        query = _normalise(self._embed(text))
        return min(
            (
                (
                    document,
                    sentiment,
                    sum((a - b) ** 2 for a, b in zip(query, vector, strict=True)),
                )
                for document, sentiment, vector in self._entries
            ),
            key=lambda entry: entry[2],
        )


class Tags:
    def __init__(self, metric_properties: dict):
        self.metric_id = metric_properties["id"]
        self.metric_properties = metric_properties
        self.client = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=required_provider_key("openrouter", None, "OPENROUTER_API_KEY"),
        )
        self.embedding_model = get_embedding_model()
        if self.embedding_model is None:
            raise ValueError("Text embeddings are not available for tag matching.")
        self.tag_db = TagStore(self.embedding_model)

    def add_tags(self, tags: list):
        for tag in tags:
            sentiment, _, text = tag.partition(":")
            self.tag_db.add(text, sentiment)

    def get_existing_tags(self):
        return self.tag_db.documents()

    def _get_tags_from_reason(self, reason: str):
        completion = self.client.chat.completions.create(
            model="anthropic/claude-3.5-sonnet:beta",
            messages=[
                {
                    "role": "user",
                    "content": f"""You are the very best tag generator. You will take a review. This review is a critique of outputs of an AI model against some evaluation criteria. You will generate tags, which reflect the nature of the review. You will pick up key points which the review states and make a tag out of those. You can make anywhere between 2 to 5 tags, but you will keep it to a minimum to keep the tags unique. The least number of tags is desirable, covering all aspects. Each tag can have a maximum of 2 words. Prepend it with the sentiment of the tag. By sentiment, I mean if the tag represents a good thing for the critique or a bad thing. It can only be "POSITIVE" or "NEGATIVE". For e.g. POSTIVE:concise, NEGATIVE:inaccurate, NEGATIVE:bad-chronology. You will return a list of tags with the key "tags" in JSON format. Do not insert backticks.
                    Evaluation Criteria: {self.metric_properties["eval_instructions"]}
                    Critique: {reason}""",
                },
            ],
            response_format={"type": "json_object"},
        )
        tag_list = json.loads(completion.choices[0].message.content)["tags"]
        return tag_list

    def generate_tags(self, reason: str):
        tag_list = self._get_tags_from_reason(reason)
        new_tags = []
        for tag in tag_list:
            sentiment, _, text = tag.partition(":")
            match = self.tag_db.nearest(text)
            if match is not None and match[2] < SIMILAR_TAG_MAX_DISTANCE:
                retrieved_tag, retrieved_sentiment, _ = match
                new_tags.append(f"{retrieved_sentiment}:{retrieved_tag}")
            else:
                self.tag_db.add(text, sentiment)
                new_tags.append(tag)
        return new_tags


if __name__ == "__main__":
    metric_properties = {
        "id": "test_metric",
        "eval_instructions": "How polite is the model response?",
    }
    tags = Tags(metric_properties)

    test_reason = (
        "The model response was very courteous and used respectful language throughout."
    )
    generated_tags = tags.generate_tags(test_reason)
    test_reason = "the model was very rude"
    generated_tags = tags.generate_tags(test_reason)

    print("Generated tags:", generated_tags)

    existing_tags = tags.get_existing_tags()
    print("Existing tags:", existing_tags)

    print("Test completed successfully.")
