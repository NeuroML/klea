# Per-model parameter gating from the models.dev catalogue

Status: implemented in the backend (utils package).

This devdoc records how Klea reads per-model parameter capabilities from the
models.dev catalogue and uses them to shape the request that is handed to a
provider constructor. It covers the catalogue accessor, the single gating
hook in `LLMModel.build_config`, the temperature gate, the reasoning wire
mapping per provider surface, and the fallback for endpoints that the
catalogue does not know about.

Files involved:

```
utils_pkg/klea_utils/models_catalog.py   capability accessor + ModelCapabilities
utils_pkg/klea_utils/model_parameter_rules.json   local provider/model overrides
utils_pkg/klea_utils/llm.py              apply_model_capabilities + call site
devdocs/system/model-parameters.md       this document
```


## 1. The capability accessor

The catalogue read lives beside the existing limit accessor and has the same
shape and failure behaviour:

```python
def get_catalog_model_capabilities(
    provider: str, model_name: str
) -> ModelCapabilities | None:
```

`provider` is a Klea provider id (`openai`, `anthropic`, `modelis`, `ollama`,
`custom`, ...) and `model_name` is the model id as written in the catalogue.

`ModelCapabilities` is a `NamedTuple` with every field optional:

```
temperature         bool | None   default None
reasoning           bool          default False
reasoning_options   list[dict] | None   default None
structured_output   bool | None   default None
tool_call           bool | None   default None
attachment          bool | None   default None
interleaved         dict | None   default None
status              str | None    default None
```

Conventions:

- `None` means "no information available". Callers must not gate behaviour on
  a value they do not know.
- `reasoning` defaults to `False` and is set with a strict `is True` test: an
  absent or non-boolean catalogue value means the model does not reason.
- `reasoning_options` holds the raw catalogue entries, each a dict with a
  `type` and, optionally, `values` (a list) or `max` (an int).
- `temperature`, `structured_output`, `tool_call` and `attachment` go through
  `_catalog_flag`, which returns the value only when it is a real Python
  `bool`. The catalogue occasionally carries such flags as strings; those are
  treated as "no information" rather than guessed at.

The accessor returns `None` (never raises) when:

- the provider has no catalogue entry (`_catalog_provider_key` returns
  `None`, e.g. `ollama`, or the provider is in
  `MODELS_DEV_PROVIDERS_IGNORED`, which contains `huggingface`);
- the provider entry or the model entry is missing from the catalogue;
- the catalogue could not be loaded at all (offline with no usable disk
  cache). A `WARNING` is logged in that case; a plain miss logs nothing.

Provider mapping notes:

- `custom` resolves to the `openai` catalogue key (the same mapping
  `LLMModel.build_config` uses), so a custom endpoint serving an OpenAI
  catalogue model id inherits that model's capabilities. A custom endpoint
  serving an unlisted id simply misses and yields `None`.
- Unknown providers are passed through verbatim and miss, returning `None`.


## 2. Where gating happens

All gating is done in one place, at the end of `LLMModel.build_config`:

```python
apply_provider_overrides(overrides, session_id=session_id, user_agent=self.user_agent)

apply_model_capabilities(overrides)  # <-- per-model parameter gating

# ... streaming flags, then:
return cast(RunnableConfig, {"configurable": overrides})
```

`apply_model_capabilities(overrides: dict[str, Any]) -> None` mutates the
merged `config["configurable"]` dict in place, mirroring the existing
`apply_provider_overrides` helper.

It reads the provider and model straight out of `overrides`:

```python
provider = overrides.get("model_provider") or "openai"
model = overrides.get("model")
```

and does nothing when `model` is not a non-empty string. No extra plumbing of
the parsed model name into the call site is required.

Because `build_config` runs after the five-layer merge (role, context, node,
provider defaults, api key mapping), node-level temperatures are covered by
the same gate. `nodes/base.py`'s existing provider field-filter stage is left
as it is: there is exactly one place to reason about parameter filtering.

If the accessor returns `None`, the helper returns after applying any local
model rule (see section 6).


## Local model parameter rules

`klea_utils/model_parameter_rules.json` holds packaged rules keyed by exact
provider and model IDs. These rules apply before the catalogue, including when
the catalogue is unavailable, and take precedence over permissive catalogue
values. The model API reports the same resolved temperature capability.
`temperature: false` omits temperature from the request. Currently the
OpenAI `gpt-6-luna` rule conservatively omits temperature in every reasoning
mode: the API rejected a non-default temperature with reasoning enabled, and
behavior with reasoning disabled has not been verified. Add rules only when
supported by documentation or verified behavior. The file is loaded once per
process; restart Klea after editing it.

## 3. The temperature gate

```python
if caps.temperature is False and overrides.pop("temperature", None) is not None:
    logger.debug(...)
```

- `caps.temperature is False` -> `temperature` is removed from `overrides`,
  wherever it came from (user config, role default, node default).
- `caps.temperature is True` or `None` -> `temperature` is left untouched,
  unless a local rule already removed it.

Other sampling parameters (`top_p`, `top_k`, presence/frequency penalties,
`seed`, `stop`, `logprobs`) have no catalogue flag, so they are never gated.
Gating them is deliberately deferred.


## 4. Reasoning inputs

Three explicit configurable keys are recognised, and none of them is ever
defaulted:

```
reasoning_effort        str    e.g. "low", "medium", "high", "max"
thinking_budget_tokens  int    budget for Anthropic-style thinking
enable_thinking         bool   toggle for toggle-only models
```

If none of the three is present, the helper adds no reasoning parameter at
all, so behaviour is unchanged for every existing configuration.

Validation against the model's advertised `reasoning_options`:

- If `caps.reasoning is not True`, all three are dropped with a `WARNING`.
- `reasoning_effort` is kept only when the model advertises an `effort`
  option whose `values` list contains it; otherwise it is dropped with a
  `WARNING`.
- `thinking_budget_tokens` is kept only when the model advertises a
  `budget_tokens` option, it is a real `int` (not a `bool`), and it does not
  exceed the option's `max` when a `max` is given. Otherwise it is dropped
  with a `WARNING`.

All three intermediate keys are always popped from `overrides` before the
helper returns, so `thinking_budget_tokens` and `enable_thinking` never reach
a provider constructor as unknown kwargs.


## 5. Wire mapping per provider surface

`reasoning_options` types map to different wire parameters depending on the
API surface the resolved chat class speaks.

```
+---------------+--------------------------------+-----------------------------+-----------------------------+
| option type   | Chat Completions               | Anthropic Messages          | OpenAI Responses            |
|               | (openai, opencode, deepseek,   | (/v1/messages: anthropic,   | (/responses)                |
|               | x-ai, modelis, ...)            | custom -> anthropic)        |                             |
+---------------+--------------------------------+-----------------------------+-----------------------------+
| effort        | reasoning_effort: <value>      | not advertised; drop        | reasoning:                  |
|               |                                |                             |   {"effort": <value>}       |
+---------------+--------------------------------+-----------------------------+-----------------------------+
| toggle        | reasoning_effort: "none"       | thinking:                   | reasoning:                  |
|               | when the effort ladder         |   {"type": "enabled"}       |   {"effort": "none"}        |
|               | advertises "none", else drop   | (omitted when disabled)     | or omit                     |
+---------------+--------------------------------+-----------------------------+-----------------------------+
| budget_tokens | no wire field; drop (deferred) | thinking:                   | not advertised; drop        |
|               |                                |   {"type": "enabled",       |                             |
|               |                                |    "budget_tokens": n}      |                             |
+---------------+--------------------------------+-----------------------------+-----------------------------+
```

Delivery details:

- Anthropic Messages surface (`provider == "anthropic"`): the helper writes
  `overrides["thinking"]`. A budget wins over the bare toggle; the toggle is
  emitted only when `enable_thinking` is not `False`. `effort` is not part of
  this surface and is dropped.
- Chat Completions surface (every other provider): the wire parameter is
  written into `overrides["extra_body"]` (merged with any existing
  `extra_body` dict), so a provider class that does not declare the field is
  not handed an unknown constructor kwarg. `budget_tokens` has no Chat
  Completions wire parameter and is skipped with a debug log.
- OpenAI Responses surface: recorded here for completeness but not reachable
  today; it is not wired in this backend phase.


## 6. Uncatalogued endpoints

If the accessor returns `None`, `apply_model_capabilities` applies any local
model rule and skips catalogue-based gating. This covers:

- local `ollama` models (no catalogue entry);
- `huggingface` (in `MODELS_DEV_PROVIDERS_IGNORED`; note that `build_config`
  has already rewritten `overrides["model"]` to the resolved HF backend id);
- unknown providers and uncatalogued model ids;
- a catalogue that could not be fetched and has no usable disk cache.

For models without a local rule, requests remain unchanged. A local rule may
remove temperature even without catalogue data. Reasoning settings are left
untouched when the catalogue is unavailable; no provider-specific reasoning
translation is attempted.


## 7. Deferred work

- Gating the sampling parameters that have no catalogue flag (`top_p`,
  `top_k`, penalties, `seed`, `stop`, `logprobs`).
- `budget_tokens` on the Chat Completions surface.
- The OpenAI Responses wire mapping.
- Surfacing capabilities in the API/UI layers (model pickers, config
  editors).


## 8. Tests

`utils_pkg/tests/test_models_catalog.py::TestModelCapabilities` covers the
accessor offline (temp-dir disk cache, `_catalog.cache_clear()` per test):
all capability fields, the effort ladder, toggle plus budget_tokens,
temperature true/false, non-reasoning models, unknown model, unknown
provider, `ollama`, and a failing catalogue that logs a `WARNING` and yields
`None`. The suite asserts `_fetch_catalog` is not called, so the tests never
hit the network.


## 9. Catalogue API

`GET /chat/{user_id}/models/catalogue` exposes the catalogue to the frontends
(`utils_pkg/klea_utils/api/models.py`).  It has two response shapes.

Providers branch (no `provider` query parameter), unchanged by this feature:

```
{"providers": ["anthropic", "custom", "ollama", "openai", ...]}
```

Provider branch (`?provider=<id>`):

```
{
  "provider": "openai",
  "models": ["gpt-4o", "gpt-4o-mini", ...],
  "capabilities": {"gpt-4o": {...}, ...}
}
```

`provider` and `models` keep their previous meaning, so existing consumers are
unaffected.  `capabilities` is keyed by model id and each value holds the
`ModelCapabilities` fields of section 1 as a plain mapping:

```
temperature         bool | None
reasoning           bool
reasoning_options   list[dict] | None
structured_output   bool | None
tool_call           bool | None
attachment          bool | None
interleaved         dict | None
status              str | None
```

The values are passed through verbatim from
`get_catalog_model_capabilities`; nothing is defaulted or guessed.

Omission rule: a model whose lookup returns `None` is left out of
`capabilities` entirely -- no null entry and no error.  This covers
uncatalogued model ids, `ollama` models and `huggingface` models (sections 1
and 6).  When nothing resolves, `capabilities` is `{}`; the key is always
present on the provider branch.

The lookup runs in a worker thread next to the existing `list_catalog_models`
call, so a first call that has to download the models.dev catalog does not
block the event loop.

Frontend access goes through two client helpers:

- `fetch_catalogue_capabilities(server_url, user_id, provider)` in
  `utils_pkg/klea_utils/api/sse.py` calls the provider branch and returns its
  `capabilities` mapping, or `{}` on a non-200 response, invalid JSON or a
  non-mapping body.  It is async only; no synchronous counterpart exists
  because no synchronous consumer reads capabilities.
- `CatalogueCache.load_capabilities(provider)` in
  `utils_pkg/klea_utils/ui/model_config.py` fetches a provider's capabilities
  once and caches them for the life of the instance, while
  `CatalogueCache.capabilities_for(provider)` reads that cache without
  fetching and returns `{}` for a provider that has not been loaded.

Both empty-dict fallbacks keep an uncatalogued or unreachable provider
unconstrained instead of raising.


## 10. The `#variant` model-string grammar

A model string is `provider:model`, optionally followed by a trailing
`#variant` suffix:

```
openai:gpt-4o#high
```

Rules:

- Parsing splits on the last `#` only, so a model id that itself contains `#`
  keeps its earlier occurrences and only the final segment is read as the
  variant.
- An empty variant after the `#` means "no variant" and is stored as `None`,
  never as an empty string.
- A string with no `#` is unchanged by parsing: its variant is `None`.
- Building re-appends `#variant` only when a non-empty variant is present, so
  a parse/build round trip is stable and no-variant strings are emitted exactly
  as they were before.
- The parsed variant is carried on `ParsedModelName` / `ModelOrigin` and is
  persisted as `provider:model#effort`, so the reasoning-effort selection made
  in the dialog survives a save and reload of the model string.


## 11. The web model dialog

The model dialog reads the selected provider's capabilities through
`CatalogueCache.load_capabilities` / `capabilities_for` (section 9) and uses
them only to shape what it shows. It never gates on a capability it does not
know.

- Capability note: `capability_note` turns a capabilities mapping into a short
  human-readable note. Today it reports a model that does not support
  temperature (`temperature is False`); for any other value -- including a
  missing key -- it returns the empty string, so a supported or unknown
  temperature produces no note.
- Reasoning-effort select: `reasoning_effort_options` reads the model's
  `reasoning_options` and returns the values of the `effort` entry (for
  example `["low", "high"]`). The dialog shows a select fed from that list
  only when the list is non-empty, and the chosen effort becomes the `#variant`
  suffix of section 10. The saved effort is restored into the select when the
  dialog is reopened (falling back to `(default)` when the model is
  uncatalogued or does not advertise it), and it is carried in the per-role
  override `model` string for both chat and session scope, so `models/active`
  returns it when a chat is resumed.
- Unknown-capability fallback: when the provider is uncatalogued, unreachable
  or answers with `{}` (sections 6 and 9), `capability_note` returns no note
  and `reasoning_effort_options` returns an empty list, so the dialog shows no
  note and no effort select. Nothing raises and the model string is built
  exactly as before.
