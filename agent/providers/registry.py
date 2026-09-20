"""Choosing a provider by name.

The indirection everything else in this service is built on: settings name a
provider, this resolves it, and no caller anywhere holds a reference to a
concrete backend. Moving from the self-hosted Ollama to a hosted model is:

    LLM_PROVIDER=openai_compatible
    LLM_BASE_URL=https://api.openai.com/v1
    LLM_API_KEY=...
    LLM_MODEL=...

and a restart.

**Adding a provider.** Subclass :class:`agent.providers.base.LLMProvider`,
implement ``stream_chat`` and ``health``, and call :func:`register_provider`.
Nothing else changes -- not the runtime, not the views, not the frontend.

An Anthropic provider is the obvious next one, and is deliberately not written
here yet: it should be built on the official ``anthropic`` SDK rather than
hand-rolled HTTP, and adding that dependency to a service configured for a
local model would be carrying weight nobody is using. When it is wanted, it is
one file -- ``pip install anthropic``, an ``AnthropicProvider`` whose
``stream_chat`` wraps ``client.messages.stream(...)``, and one
``register_provider`` call.
"""
import threading

from django.conf import settings

from .base import LLMProvider
from .echo import EchoProvider
from .ollama import OllamaProvider
from .openai_compatible import OpenAICompatibleProvider

_REGISTRY = {}
_lock = threading.Lock()


def register_provider(provider_class):
    """Make a provider selectable by its ``name``."""
    if not issubclass(provider_class, LLMProvider):
        raise TypeError("A provider must subclass LLMProvider")
    if not provider_class.name:
        raise ValueError("A provider must declare a name")
    _REGISTRY[provider_class.name] = provider_class
    return provider_class


register_provider(OllamaProvider)
register_provider(OpenAICompatibleProvider)
register_provider(EchoProvider)


def available_providers():
    return sorted(_REGISTRY)


# One instance per configuration, built on first use. Providers hold no
# connection state -- each call opens its own httpx client -- so sharing one is
# safe, and rebuilding it per request would be pure allocation.
_instances = {}


def get_provider(name=None, **overrides):
    """The configured provider, or a named one.

    ``overrides`` bypasses the cache, which is what a caller wanting a
    different model for one call (a cheap model for title generation, say)
    should use.
    """
    name = name or getattr(settings, 'LLM_PROVIDER', 'ollama')

    provider_class = _REGISTRY.get(name)
    if provider_class is None:
        raise LookupError(
            f"Unknown LLM provider {name!r}. Available: {', '.join(available_providers())}"
        )

    config = {
        'model': getattr(settings, 'LLM_MODEL', ''),
        'base_url': getattr(settings, 'LLM_BASE_URL', ''),
        'api_key': getattr(settings, 'LLM_API_KEY', ''),
        'connect_timeout': getattr(settings, 'LLM_CONNECT_TIMEOUT', 10),
        'request_timeout': getattr(settings, 'LLM_REQUEST_TIMEOUT', 180),
        'temperature': getattr(settings, 'LLM_TEMPERATURE', 0.2),
        'max_tokens': getattr(settings, 'LLM_MAX_TOKENS', 1024),
    }

    if overrides:
        config.update(overrides)
        return provider_class(**config)

    # Key on the config, not just the name: ``override_settings`` in a test, or
    # a settings reload, must not be served a provider built from the old one.
    cache_key = (name,) + tuple(sorted(config.items()))
    with _lock:
        instance = _instances.get(cache_key)
        if instance is None:
            instance = provider_class(**config)
            _instances[cache_key] = instance
        return instance


def reset_instances():
    """Drop cached providers. Used by tests."""
    with _lock:
        _instances.clear()
