"""Curated picker metadata keyed by exact serving endpoint ID.

Add an entry when a model's provider, family and licensing are verified against
the provider's model card and the Databricks supported-model documentation:
https://docs.databricks.com/en/machine-learning/foundation-model-apis/supported-models.html

This table describes models, not workspace availability (discovered at runtime).
open_source is the picker's existing open-source/open-weight grouping, not a
specific license identifier or a statement that all weights use an OSI license.
Unlisted IDs, including custom aliases, have unknown family and licensing; never
infer these from words in an endpoint name.
"""

AI_MODELS = {
    "databricks-claude-sonnet-5": {
        "label": "Claude Sonnet 5", "provider": "Anthropic",
        "family": "Claude", "open_source": False,
    },
    "databricks-claude-opus-5": {
        "label": "Claude Opus 5", "provider": "Anthropic",
        "family": "Claude", "open_source": False,
    },
    "databricks-claude-sonnet-4-6": {
        "label": "Claude Sonnet 4.6", "provider": "Anthropic",
        "family": "Claude", "open_source": False,
    },
    "databricks-claude-opus-4-6": {
        "label": "Claude Opus 4.6", "provider": "Anthropic",
        "family": "Claude", "open_source": False,
    },
    "databricks-gpt-5-6": {
        "label": "GPT-5.6", "provider": "OpenAI",
        "family": "GPT", "open_source": False,
    },
    "databricks-gpt-5-4": {
        "label": "GPT-5.4", "provider": "OpenAI",
        "family": "GPT", "open_source": False,
    },
    "databricks-gpt-5-4-mini": {
        "label": "GPT-5.4 Mini", "provider": "OpenAI",
        "family": "GPT", "open_source": False,
    },
    "databricks-gemini-2-5-pro": {
        "label": "Gemini 2.5 Pro", "provider": "Google",
        "family": "Gemini", "open_source": False,
    },
    "databricks-gemini-2-5-flash": {
        "label": "Gemini 2.5 Flash", "provider": "Google",
        "family": "Gemini", "open_source": False,
    },
    "databricks-gemma-2-9b": {
        "label": "Gemma 2 9B", "provider": "Google",
        "family": "Gemma", "open_source": True,
    },
    "databricks-gemma-7b": {
        "label": "Gemma 7B", "provider": "Google",
        "family": "Gemma", "open_source": True,
    },
    "databricks-meta-llama-3-70b": {
        "label": "Llama 3 70B", "provider": "Meta",
        "family": "Llama", "open_source": True,
    },
    "databricks-qwen2-5": {
        "label": "Qwen 2.5", "provider": "Alibaba",
        "family": "Qwen", "open_source": True,
    },
    "databricks-mixtral-8x7b": {
        "label": "Mixtral 8x7B", "provider": "Mistral AI",
        "family": "Mistral", "open_source": True,
    },
    "databricks-dbrx-instruct": {
        "label": "DBRX Instruct", "provider": "Databricks",
        "family": "DBRX", "open_source": True,
    },
    "databricks-gpt-oss-120b": {
        "label": "GPT OSS 120B", "provider": "OpenAI",
        "family": "GPT", "open_source": True,
    },
    "databricks-gpt-oss-20b": {
        "label": "GPT OSS 20B", "provider": "OpenAI",
        "family": "GPT", "open_source": True,
    },
    "databricks-deepseek-v3": {
        "label": "DeepSeek V3", "provider": "DeepSeek",
        "family": "DeepSeek", "open_source": True,
    },
    "databricks-phi-4": {
        "label": "Phi 4", "provider": "Microsoft",
        "family": "Phi", "open_source": True,
    },
}
