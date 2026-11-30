"""Creek classification pipeline — LLM providers, privacy, and review queue.

This package provides the classification subsystem for the Creek pipeline.
Classification is the model's or nothing (epic #2155): the keyword
``RuleClassifier`` was deleted in #2157.

- **LLMClassifier**: LLM-powered classification via Ollama or Anthropic.
- **AnthropicProvider**: Opt-in cloud classification provider (Anthropic API).
- **PrivacyClassifier**: Assigns Open/Personal/Intimate tier and enforces handling.
- **ReviewQueueGenerator**: Generates a markdown review queue for uncertain fragments.
"""

from creek.classify.llm import AnthropicProvider, LLMClassifier
from creek.classify.privacy import RECOVERY_KEYWORDS, PrivacyClassifier
from creek.classify.review import ReviewQueueGenerator

__all__ = [
    "RECOVERY_KEYWORDS",
    "AnthropicProvider",
    "LLMClassifier",
    "PrivacyClassifier",
    "ReviewQueueGenerator",
]
