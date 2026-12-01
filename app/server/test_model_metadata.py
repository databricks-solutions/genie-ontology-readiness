"""Exact-ID metadata and safe fallback for the grouped model picker."""

from unittest.mock import patch

import pytest

from server.model_metadata import AI_MODELS
from server.routes._shared import _model_record


@pytest.mark.parametrize(("model_id", "family", "open_source"), [
    ("databricks-claude-sonnet-5", "Claude", False),
    ("databricks-gpt-5-6", "GPT", False),
    ("databricks-gemini-2-5-pro", "Gemini", False),
    ("databricks-gemma-2-9b", "Gemma", True),
    ("databricks-meta-llama-3-70b", "Llama", True),
    ("databricks-qwen2-5", "Qwen", True),
    ("databricks-mixtral-8x7b", "Mistral", True),
    ("databricks-dbrx-instruct", "DBRX", True),
    ("databricks-gpt-oss-120b", "GPT", True),
    ("databricks-gpt-oss-20b", "GPT", True),
    ("databricks-deepseek-v3", "DeepSeek", True),
    ("databricks-phi-4", "Phi", True),
])
def test_known_models(model_id, family, open_source):
    rec = _model_record(model_id)
    assert rec["family"] == family
    assert rec["open_source"] is open_source
    assert set(rec) == {"id", "label", "provider", "family", "open_source"}


@pytest.mark.parametrize("model_id", [
    "some-custom-endpoint", "custom-gpt-oss", "custom-claude",
    "databricks-llama-future", "databricks-new-family", "",
])
def test_unknown_models_do_not_guess_from_name(model_id):
    rec = _model_record(model_id)
    assert rec["id"] == model_id
    assert rec["provider"] == rec["family"] == "Custom / unknown"
    assert rec["open_source"] is None


def test_metadata_drives_all_classification_fields():
    # Adding a new family or overriding a name needs only a data entry.
    metadata = dict(label="New model", provider="New provider",
                    family="New family", open_source=True)
    with patch.dict(AI_MODELS, {"custom-gpt": metadata}):
        assert _model_record("custom-gpt") == {"id": "custom-gpt", **metadata}
    assert _model_record("custom-gpt")["open_source"] is None


def test_curated_entries_have_explicit_metadata():
    for metadata in AI_MODELS.values():
        assert metadata["label"]
        assert metadata["provider"]
        assert metadata["family"]
        assert type(metadata["open_source"]) is bool
