# Good first task: Add type hints

A small improvement for newcomers is to add missing type hints in utility functions.

Example:

```python
from typing import Any


def process_graph(data: dict[str, Any]) -> list[dict[str, Any]]:
    ...
```

Graph payloads in this repository are string-keyed dictionaries, and processing helpers typically return a list of vertex or edge records.

This improves static checking with `ty`. From the repository root:

```bash
uv run --extra dev ty check hugegraph-llm/src/hugegraph_llm hugegraph-python-client/src/pyhugegraph
uv run --extra dev ty check hugegraph-llm-sdk/src/hugegraph_llm_sdk
```
