# Good first task: Add type hints

A small improvement for newcomers is to add missing type hints in utility functions.

Example:

```python
from typing import Any


def process_graph(data: dict[str, Any]) -> dict[str, Any]:
    ...
```

Operator `run` methods return dictionaries, and graph extraction places records under the `vertices` and `edges` keys.

This improves static checking with `ty`. Follow the [Development](../README.md#development) section in the root README for the workspace sync and type-check commands.
