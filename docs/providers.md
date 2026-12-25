# Providers and models

Derrick works with any model that can call tools. A **provider** is where a model comes from: a
service on the internet, or a program on your own machine. You choose a model as `PROVIDER/MODEL`,
such as `groq/openai/gpt-oss-20b`.

## What a provider sees

Everything Derrick shows the model is sent to the provider: what you type, the files Derrick reads,
and the output of commands and searches. Derrick removes the secrets it recognizes first (see
[security](security.md#secrets)), but not everything that is private. Use a provider you are content
to send your code to, or a local model.

## Built-in providers

| Provider | Kind | API key |
|---|---|---|
| `openrouter` | Many models from many companies, some free | `OPENROUTER_API_KEY` |
| `groq` | Fast hosted open-weight models | `GROQ_API_KEY` |
| `ollama` | Models on your own machine, through [Ollama](https://ollama.com) | none |

`derrick setup` sets up any of these, or another OpenAI-compatible provider. To manage keys later:

```bash
derrick auth login groq     # check a key with the provider, then save it in your keychain
derrick auth status         # where each key comes from; keys are never shown
derrick auth logout groq    # forget it
derrick providers list      # your providers, and whether each has a key
derrick providers test      # check that each one answers, with your keys
```

## Choosing a model

```bash
derrick models list              # every model your providers offer
derrick models list groq         # just one provider's
derrick models use groq/openai/gpt-oss-20b
derrick --model ollama/qwen3:4b  # use another, just this time
```

In a chat, `/model` changes the model.

Derrick needs a model that can **call tools**. `derrick doctor` says if yours isn't known to. Models
differ a lot in how well they work with Derrick: small ones may misuse tools or give up. The
[benchmarks](../benchmarks/README.md) show how some have done, and how to test one yourself.

## Ollama

Install [Ollama](https://ollama.com), download a model that supports tools (`ollama pull qwen3:4b`),
then choose it with `derrick models use ollama/qwen3:4b`.

Derrick asks Ollama for a context window of 8,192 tokens. A larger one lets Derrick work with more
at once, but needs more memory. To change it, in `~/.config/derrick/config.yaml`:

```yaml
providers:
  ollama:
    type: ollama
    context_window: 32768
```

## Other OpenAI-compatible providers

Any service or local server with an OpenAI-style chat API works, such as LM Studio or vLLM. Choose
"Another OpenAI-compatible provider" in `derrick setup`, or add it to the config:

```yaml
providers:
  lm-studio:
    type: openai_compatible
    base_url: http://localhost:1234/v1
    # api_key_env: LM_STUDIO_API_KEY   # the name of an environment variable, if it needs a key
    models:
      my-local-model:
        tool_calling: true
        context_window: 32768
```

An API key is only ever sent over HTTPS, or to your own machine. Derrick refuses a provider that
would send one anywhere else over plain HTTP.

Some providers don't say what their models can do. Under `models`, you can say:

| Setting | Meaning |
|---|---|
| `tool_calling` | The model can call tools. Derrick needs this |
| `structured_output` | The model can answer in a given JSON format |
| `context_window` | How many tokens it can take at once |
| `max_output_tokens` | How many tokens it can answer with |

## When a provider fails

Derrick retries failures that may pass, such as a provider being briefly unavailable, up to 5 times
by default, and says how long it is waiting: "The provider didn't answer. Waiting 3s to try again
(attempt 2/5)". A rate limit that says when it ends, such as Groq's limit of tokens per minute,
passes if Derrick waits, so Derrick waits for it however often it is hit, up to 5 minutes in all
for one call: "Waiting 12s for the provider's rate limit". It doesn't retry failures that can't
pass, and says what to do:

| Problem | What to do |
|---|---|
| The key is wrong or has expired | `derrick auth login PROVIDER` |
| Your credits or free allowance are used up | Check your account, or choose another model |
| The provider doesn't have the model | `derrick models list PROVIDER` |
| The conversation is too long for the model | Start a new one with `/new`, or ask about less at once |
| Too many requests | Wait, then try again |

If an answer breaks off partway, Derrick doesn't retry, because you may already have seen part of
it.

If the model's answer can't be used, such as a tool call whose arguments aren't valid JSON, Derrick
says why and tries again, up to twice in a row. The model is told what was wrong, in Derrick's own
words: the provider's message isn't passed on, and the note isn't kept in the conversation.

A failure never loses your conversation: continue it with `derrick --continue`. Tools that had
already run aren't run again. The message that failed isn't kept, as it may be why it failed, so
send it again if you need to.

The number of attempts, the longest wait between them, and how long one call may wait for rate
limits in all are in the config:

```yaml
retry:
  max_attempts: 5
  max_delay_seconds: 60
  max_rate_limit_wait_seconds: 300
```
