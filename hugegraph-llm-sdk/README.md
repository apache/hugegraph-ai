# HugeGraph-LLM SDK

[中文文档](README.zh-CN.md)

Standalone Python interface for HugeGraph-LLM capabilities. The distribution name is `hugegraph-llm-sdk` and the import name is `hugegraph_llm_sdk`. It currently provides property-graph schema design, schema validation, graph extraction, review, and bounded repair; pass your own model client with no graph database, Gradio UI, or HTTP server required.

The SDK name leaves room for future composable LLM capabilities while its current scope remains focused on graph design and extraction. It follows HugeGraph property-graph rules and depends only on Pydantic in its base installation. Model provider adapters are installed on demand as extras; the SDK does not load legacy application configs, read or write `.env` / YAML files, create log files, or configure host application logging.

## Package boundaries

The [eval SDK](eval/README.md) lives under `eval/` as a separate workspace package and distribution, `hugegraph-llm-eval` (import `hugegraph_llm_eval`). It is not included in the extraction SDK's wheel or source distribution, and neither package implicitly depends on the other. Consumers integrate evaluation through its public input and result contracts.

## Install into Another Project

This SDK is provided from the current source tree and is not yet assumed to be published on a public package index. Install it from a repository path or from a locally built wheel.

```bash
# Run from your own Python project directory; replace the path with your checkout
uv add --editable /absolute/path/hugegraph-ai/hugegraph-llm-sdk

# Install an optional provider extra when you want the built-in OpenAI adapter
uv add --editable /absolute/path/hugegraph-ai/hugegraph-llm-sdk --extra openai
```

You can also build a wheel and install it into an external project:

```bash
uv build --no-sources /absolute/path/hugegraph-ai/hugegraph-llm-sdk --out-dir /tmp/llm-sdk-dist
uv add /tmp/llm-sdk-dist/hugegraph_llm_sdk-1.8.0-py3-none-any.whl
```

Both the SDK and the application support Python 3.12–3.14 and are verified via an isolated install matrix. After editing source files referenced by an editable install, the external project picks up those changes on the next run without copying files or reinstalling the wheel.

## Minimal Usage

```python
from hugegraph_llm_sdk import (
    FunctionModel,
    design_schema,
    extract_graph,
    validate_schema,
)

model = FunctionModel(generate=lambda prompt: my_agent_model.invoke(prompt).content)

draft = design_schema(
    ["Alice works for Acme."],
    questions=["Which company does each person work for?"],
    model=model,
)
if draft.issues:
    # Surface issues to callers, adjust draft.schema, and re-validate
    raise ValueError(draft.issues)

schema = draft.schema
assert not validate_schema(schema)
result = extract_graph("Alice works for Acme.", schema=schema, model=model)

for chunk in result.chunks:
    if chunk.status == "final":
        my_save(chunk.graph)
    else:
        my_record_issue(chunk.index, chunk.status, chunk.issues, chunk.reason)
```

`my_agent_model`, `my_save`, and `my_record_issue` belong to the caller. You do not need to subclass the legacy application's `BaseLLM`; any existing object implementing `generate(prompt=...) -> str` can also be passed directly as `model`.

[basic.py](examples/basic.py) is a complete credential-free example using scripted model responses to demonstrate the "design → edit schema → validate → extract" flow. It checks integration wiring rather than real model quality.

## Inputs, Results, and Defaults

| API | Behavior |
| --- | --- |
| `design_schema` / `adesign_schema` | Produces `SchemaDraft(schema, issues)` from input texts, domain questions, and optional examples; schema issues found in valid JSON are returned in `issues` for caller review |
| `validate_schema` | Returns structured issues without mutating input or auto-filling primary keys, types, or nullable defaults |
| `extract_graph` / `aextract_graph` | Validates the schema before extraction and returns `ExtractionResult(status, chunks, graph)` |

Validation scope matches what the schema explicitly declares: omitting `propertykeys` skips global property-key reference checks; omitting `properties` on a label leaves that label's property set unrestricted, whereas an explicit `properties: []` forbids all properties. Declare both `properties` and `propertykeys` in full when you require a strict property allowlist and type validation; `validate_schema` does not backfill omitted declarations.

Edge label `sort_keys` cannot overlap with `nullable_keys`. When `frequency` is explicitly declared, `SINGLE` / `DEFAULT` disallow sort keys and `MULTIPLE` requires non-empty sort keys; when `frequency` is omitted, no default is inferred or injected.

- A single string is one text unit and each string in a list is one chunk; the SDK never implicitly re-splits input. Reading and chunking PDFs, DOCX files, or web pages is the caller's responsibility.
- Review and repair are enabled by default, with up to 2 reviews and 1 repair and default concurrency of 1. Call-count budgets exclude network retries inside the underlying model SDK.
- Default chunk statuses are `final`, `candidate`, `blocked`, or `failed`. Only `final` chunks are merged into `result.graph`; budget-exhausted `candidate` chunks remain preserved for caller handling.
- Passing `review=False` performs extraction and local validation only without calling review or repair models; passing chunks have status `validated` and are merged into `result.graph`.
- Overall `status` is `succeeded`, `partial`, or `failed`. Per-chunk or model failures do not discard other chunks; callers should inspect `status` rather than relying solely on exceptions.
- Invalid arguments or invalid schemas raise errors before invoking the model. The merged graph concatenates completed chunks in input order without cross-chunk entity resolution, deduplication, or semantic merging.
- The SDK does not write to a database, refresh indexes, or persist jobs; saving and post-processing results belong to the caller.

## Customizing Models, Prompts, and Validators

Built-in provider adapters accept explicit arguments and do not read legacy application configuration:

```python
from hugegraph_llm_sdk.providers.openai import OpenAIClient

model = OpenAIClient(
    api_key=my_api_key,
    api_base=my_api_base,
    model_name=my_model_name,
)
```

Optional provider extras are `openai`, `ollama`, and `litellm`, exposing `OpenAIClient`, `OllamaClient`, and `LiteLLMClient` in their respective provider modules. Import only the provider you use. Adapters treat truncated model outputs as errors by default; providers may still enforce their own context or output token limits.

The caller owns the lifecycle of any `model` passed directly; the SDK does not close it automatically. The OpenAI and Ollama adapters provide `close()` for synchronous cleanup and `await aclose()` for async and sync cleanup. The LiteLLM adapter uses the provider's shared connection pool and does not own or close a global transport.

Extraction, review, and repair prompts can be overridden via `GraphPrompts(extract=..., review=..., repair=...)`; omitted fields keep built-in defaults. Schema design accepts `design_schema(..., prompt=...)` with template placeholders `{raw_texts}`, `{query_examples}`, and `{few_shot_schema}`.

Custom validators accept `(graph, schema, text)` and return `list[Issue]`. They run after built-in validation, feed issues into the repair loop, and re-run on repaired graphs. See the offline runnable example [customization.py](examples/customization.py).

To customize individual runtime stages, subclass `PropertyGraphBundle` (`extract` / `validate` / `review` / `repair`) and run it with `run_chunk` / `run_chunks`. Async counterparts are `aextract` / `areview` / `arepair` (local `validate` remains synchronous) with `arun_chunk` / `arun_chunks`. These types and helpers live in `hugegraph_llm_sdk.extraction_runtime.property_graph` and `hugegraph_llm_sdk.extraction_runtime.review`.

```python
from hugegraph_llm_sdk.extraction_runtime.property_graph import PropertyGraphBundle
from hugegraph_llm_sdk.extraction_runtime.review import ChunkInput, ExtractionOptions, run_chunk


class ProjectBundle(PropertyGraphBundle):
    def validate(self, graph, chunk):
        issues = super().validate(graph, chunk)
        return issues + project_rules(graph, self.schema, chunk.text)


chunk = run_chunk(
    bundle=ProjectBundle(llm=model, schema=schema),
    chunk=ChunkInput(0, text),
    options=ExtractionOptions(max_workers=1),
)
```

## Async and Batch Processing

Native async applications pass a model implementing `agenerate(prompt=...)` or `FunctionModel(agenerate=async_function)` and call `adesign_schema` / `aextract_graph`. See [async_example.py](examples/async_example.py).

When you only have a synchronous model, wrap it explicitly with `ThreadedModel(sync_model)` to run calls on a worker thread. If the calling task is cancelled, the adapter asynchronously awaits any in-flight thread-pool call before propagating `CancelledError`, after which factory-created models are cleaned up. The event loop stays responsive while waiting, but synchronous calls cannot be forcibly interrupted, so cancellation may complete only after the underlying request returns; configure request timeouts on the sync model and account for thread-pool queuing time. Lifecycle of directly passed models still belongs to the caller.

When concurrency (`max_workers`) is greater than 1, pass a zero-argument `model_factory` returning an independent model instance per chunk:

```python
from hugegraph_llm_sdk import ExtractionOptions, extract_graph

result = extract_graph(
    chunks,
    schema=schema,
    model_factory=lambda: OpenAIClient(api_key=my_api_key, model_name=my_model_name),
    options=ExtractionOptions(max_workers=4),
)
```

Provide either `model` or `model_factory`, not both, and do not return a shared mutable client from `model_factory`. Returned chunk results always preserve input order, and extraction, review, and repair for the same chunk reuse that chunk's model instance.

The SDK manages cleanup for models created by `model_factory`. Inputs run in batches of at most `max_workers` chunks; after each batch finishes or stops, its models are closed before starting the next batch so unclosed factory models never exceed the concurrency limit. Slower chunks delay the next batch. Sync entry points invoke `close()` on the batch-calling thread (not guaranteed to be the worker thread that created the model); async entry points prefer `await aclose()` and fall back to running `close()` in a thread. Cleanup still runs on cancellation; if one model's close coroutine is cancelled, remaining models in the batch are closed before re-raising cancellation. Custom models without a close method do not need a no-op stub. Because `model_factory` is synchronous, avoid blocking network I/O during construction.

## Relationship to the Legacy Application

The SDK and the application sit side by side at the repository root: `hugegraph-llm-sdk/` provides the independently installable Python interface, while `hugegraph-llm/` provides the UI, HTTP server, and application workflows. The dependency direction is one-way from the application to the SDK; the SDK does not depend on the application or require installing workspace-wide dependencies.

Legacy UI and HTTP graph design/extraction entry points reuse the SDK while preserving their existing parameters, form persistence, configuration files, and response contracts. The legacy `/graph/extract` endpoint still enables review via explicit `review_options` and keeps its previous default concurrency rather than adopting the standalone SDK defaults.

Starting the full HTTP service, retrieval, graph ingestion, indexing, and file uploads remain part of `hugegraph-llm` and are not exposed as standalone interfaces in this SDK.

## Verification

CI builds and installs the wheel outside the repository workspace across Python 3.12, 3.13, and 3.14. The base environment runs isolated smoke checks, offline examples, and SDK tests; provider adapters have separate contract tests with extras installed and network requests stubbed at the boundary.

During source development, you can run SDK tests from the root workspace environment. Before release, always run standalone wheel verification rather than relying on source-path imports.
