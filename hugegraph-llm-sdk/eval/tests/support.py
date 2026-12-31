# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Shared fixtures: in-memory artifacts and neutral graph inputs."""

from fakes import NOW

from hugegraph_llm_eval.artifacts.memory import InMemoryArtifactStore
from hugegraph_llm_eval.contracts.domain.evaluation import EvaluationInput
from hugegraph_llm_eval.samples import graph_extraction_input, graph_review_input


def make_store() -> InMemoryArtifactStore:
    return InMemoryArtifactStore(clock=lambda: NOW)


def graph_candidate() -> dict[str, object]:
    return {
        "chunk_id": "chunk-1",
        "vertices": [
            {"label": "Person", "name": "Alice", "properties": {"name": "Alice"}},
            {"label": "Skill", "name": "GraphQL", "properties": {}},
        ],
        "edges": [
            {
                "label": "HAS_SKILL",
                "outVLabel": "Person",
                "outV": "Alice",
                "inVLabel": "Skill",
                "inV": "GraphQL",
                "properties": {},
            },
        ],
    }


def graph_schema() -> dict[str, object]:
    return {
        "vertexlabels": [
            {"name": "Person", "primary_keys": ["name"]},
            {"name": "Skill", "primary_keys": []},
        ],
        "edgelabels": [
            {"name": "HAS_SKILL", "source_label": "Person", "target_label": "Skill"},
        ],
    }


def graph_input(
    store: InMemoryArtifactStore,
    *,
    candidate_payload: dict[str, object] | None = None,
) -> EvaluationInput:
    return graph_review_input(
        store,
        candidate=graph_candidate() if candidate_payload is None else candidate_payload,
        schema=graph_schema(),
        source_text="Alice knows GraphQL.",
    )


def extraction_input(
    store: InMemoryArtifactStore,
    *,
    candidate_payload: dict[str, object] | None = None,
    reference_payload: dict[str, object] | None = None,
) -> EvaluationInput:
    candidate = graph_candidate() if candidate_payload is None else candidate_payload
    return graph_extraction_input(
        store,
        candidate=candidate,
        reference=candidate if reference_payload is None else reference_payload,
        schema=graph_schema(),
        source_text="Alice knows GraphQL.",
    )
