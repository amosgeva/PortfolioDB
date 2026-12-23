# Advisor LLM providers

> **Not investment advice.** The advisor is a language model reading your ledger
> and your own written rules. It will sometimes be confidently wrong, and it has
> no duty of care to you. Treat its output as a prompt to think, never as a
> recommendation to act on — and never let it place a trade, which is why this
> project has no broker credentials at all.

The advisor works with any of five provider modes. Provider and model are set
from the dashboard (**Manage → Settings**) or via env vars; the **API key and
the base URL live in the repo-root `.env` only** — neither is stored in the
database, and the key is never shown in the UI.

Resolution order for provider and model: Settings page → env var → default.
The base URL is `LLM_BASE_URL` → the provider's default, and nothing else.

Why the base URL is not a Settings field: the base URL is where the
OpenAI-compatible client sends the API key, and the dashboard's write pages are
guarded by one shared password, not by accounts. A URL that anyone holding that
password — or anyone who could reach the page before the password existed —
could type in would let them collect `OPENAI_API_KEY` with one advisor request.
So it is set where the key is set.
On top of that, a vendor's named key only ever travels to that vendor:
pointing `openai`, `xai` or `openrouter` at another server with `LLM_BASE_URL` sends
the generic `LLM_API_KEY` instead (and fails with a clear message if there is
none), so a proxy or a self-hosted server gets a credential meant for it and
never the vendor's.

| Provider | Default model | Key env var(s) | Base URL |
|---|---|---|---|
| `anthropic` (default) | `claude-sonnet-5` | `LLM_API_KEY` or `ANTHROPIC_API_KEY` | — (native SDK) |
| `openai` | `gpt-6.1-sol` (was `gpt-5` before 1.8.0; it retires 2026-12-11) | `LLM_API_KEY` or `OPENAI_API_KEY` | default |
| `xai` | `grok-4.7` | `LLM_API_KEY` or `XAI_API_KEY` | `https://api.x.ai/v1` |
| `openrouter` | `anthropic/claude-sonnet-5` | `LLM_API_KEY` or `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1` |
| `ollama` | `llama3.3` | none needed | `http://localhost:11434/v1` |
| `custom` | (set your own) | `LLM_API_KEY` (if the server wants one) | set your own |

Only two code paths exist (`app/llm.py`): the native `anthropic` SDK, and one
OpenAI-compatible path that covers everything else — xAI's Grok API, OpenRouter
(which proxies 300+ models), and the same dialect is spoken by Ollama, LM
Studio, Groq, Mistral, DeepSeek, etc.

One detail differs by provider: `openai` and `xai` are sent
`max_completion_tokens` (xAI documents `max_tokens` as deprecated), every other
OpenAI-compatible provider is sent `max_tokens`.

## When a default model is retired

The defaults above are what an install uses until someone sets `LLM_MODEL` (or
the model on the Settings page), and vendors retire model IDs on their own
schedule. Setting `LLM_MODEL` always wins, so an operator is never stuck on a
default — but a default that has been withdrawn is a broken advisor for
everyone who never set one. So the defaults are watched:

- `DEFAULT_MODEL_REVIEW` in `app/llm.py` records, for each default, the day it
  was last checked against the vendor's catalogue (with that page's link), a
  **review-by date at most 180 days later**, and a public listing that can
  check it without a key.
- `tools/check_default_models.py` runs every Monday in the
  [security scan](../.github/workflows/security-scan.yml) (`llm-models` job).
  It fails when a review-by date has passed — on the date alone, because
  Anthropic's, OpenAI's and xAI's own model lists need an API key — and, online, when
  a public listing no longer has the ID or lists it as expiring within 45 days:
  [OpenRouter's model list](https://openrouter.ai/api/v1/models), which mirrors
  the Anthropic, OpenAI and xAI catalogues and carries an `expiration_date` for
  models being withdrawn, and the Ollama registry. A scheduled failure opens
  the same tracking issue as a failed vulnerability scan.
- `tools/tests/test_default_models.py` keeps the registry in step with the
  defaults on every pull request, so a default cannot change without its entry.

When it goes red: check the vendor's page, pick the successor, change
`_DEFAULT_MODEL` and its `DEFAULT_MODEL_REVIEW` entry together (moving
`reviewed` and `review_by`), and update the table above. Run it yourself with
`python3 tools/check_default_models.py --online`. The check proves an ID is
still listed, not that it suits the daily brief — see below for that.

## Examples

**xAI (Grok)** — one key from the [xAI console](https://console.x.ai):

```env
LLM_PROVIDER=xai
LLM_MODEL=grok-4.7   # optional; this is the default
XAI_API_KEY=xai-...
```

`XAI_API_KEY` only ever travels to `https://api.x.ai`. To reach Grok through a
proxy instead, set `LLM_BASE_URL` and `LLM_API_KEY`.

**OpenRouter** (any hosted model, one key):

```env
LLM_PROVIDER=openrouter
LLM_MODEL=deepseek/deepseek-chat
OPENROUTER_API_KEY=sk-or-...
```

**Fully local with Ollama** — your financial data never leaves your machine,
LLM included:

```env
LLM_PROVIDER=ollama
LLM_MODEL=llama3.3
```

Running the dashboard in Docker with Ollama on the host? The host is not
`localhost` from inside a container — set
`LLM_BASE_URL=http://host.docker.internal:11434/v1` in `.env` (and on Linux
add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service).

## Weaker / local models and the daily brief

The structured brief asks the model for JSON. Strong models comply; smaller
local models sometimes return prose or malformed JSON. The advisor never
errors on this: the raw text is kept as the brief's markdown (which is what
you actually read), the structured insight/suggestion lists come back empty,
and the payload is flagged with `parse_error: true`. Chat streaming works
with any provider regardless.
