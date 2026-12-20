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

import argparse
import ipaddress
import os
from importlib.metadata import version as distribution_version

import gradio as gr
import uvicorn
from fastapi import APIRouter, Depends, FastAPI
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

# Configure logging before the API imports prompt settings.
from hugegraph_llm.utils.log import log

# isort: split

from hugegraph_llm.api.admin_api import admin_http_api
from hugegraph_llm.api.graph_extract_api import graph_extract_http_api
from hugegraph_llm.api.rag_api import rag_http_api
from hugegraph_llm.api.thin_api import thin_router
from hugegraph_llm.config import admin_settings, huge_settings, prompt, runtime_config_lock
from hugegraph_llm.demo.rag_demo.admin_block import create_admin_block, log_stream
from hugegraph_llm.demo.rag_demo.configs_block import (
    apply_embedding_config,
    apply_graph_config,
    apply_llm_config,
    apply_reranker_config,
    create_configs_block,
    get_header_with_language_indicator,
)
from hugegraph_llm.demo.rag_demo.other_block import create_other_block, lifespan
from hugegraph_llm.demo.rag_demo.rag_block import create_rag_block, rag_answer
from hugegraph_llm.demo.rag_demo.text2gremlin_block import (
    create_text2gremlin_block,
    graph_rag_recall,
    gremlin_generate_selective,
)
from hugegraph_llm.demo.rag_demo.vector_graph_block import create_vector_graph_block
from hugegraph_llm.resources.demo.css import CSS

sec = HTTPBearer()


def authenticate(credentials: HTTPAuthorizationCredentials = Depends(sec)):
    correct_token = admin_settings.user_token
    if credentials.credentials != correct_token:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token, please contact the admin",
            headers={"WWW-Authenticate": "Bearer"},
        )


def create_api_router() -> tuple[APIRouter, bool]:
    """Build the production API router, including its authentication boundary."""
    auth_enabled = admin_settings.is_login_enabled()
    log.info("(Status) Authentication is %s now.", "enabled" if auth_enabled else "disabled")
    api_router = APIRouter(dependencies=[Depends(authenticate)] if auth_enabled else [])
    api_router.include_router(thin_router)
    return api_router, auth_enabled


# pylint: disable=C0301
def init_rag_ui() -> gr.Interface:
    with gr.Blocks(
        title="HugeGraph RAG Platform",
    ) as hugegraph_llm_ui:
        gr.HTML(value=get_header_with_language_indicator(prompt.llm_settings.language), padding=True)

        """
        TODO: leave a general idea of the unresolved part
        graph_config_input = textbox_array_graph_config
         = [settings.graph_url, settings.graph_name, graph_user, settings.graph_pwd, settings.graph_space]

        llm_config_input = textbox_array_llm_config
         = if settings.llm_type == openai [settings.openai_api_key, settings.openai_api_base, settings.openai_language_model, settings.openai_max_tokens]
         = else if settings.llm_type == ollama [settings.ollama_host, settings.ollama_port, settings.ollama_language_model, ""]
         = else ["","","", ""]

        embedding_config_input = textbox_array_embedding_config
         = if settings.embedding_type == openai [settings.openai_api_key, settings.openai_api_base, settings.openai_embedding_model]
         = else if settings.embedding_type == ollama [settings.ollama_host, settings.ollama_port, settings.ollama_embedding_model]
         = else ["","",""]

        reranker_config_input = textbox_array_reranker_config
         = if settings.reranker_type == cohere [settings.reranker_api_key, settings.reranker_model, settings.cohere_base_url]
         = else if settings.reranker_type == siliconflow [settings.reranker_api_key, "BAAI/bge-reranker-v2-m3", ""]
         = else ["","",""]
        """

        textbox_array_graph_config = create_configs_block()

        with gr.Tab(label="1. Build RAG Index 💡"):
            textbox_input_text, textbox_input_schema, textbox_info_extract_template = create_vector_graph_block()
        with gr.Tab(label="2. (Graph)RAG & User Functions 📖"):
            (
                textbox_inp,
                textbox_answer_prompt_input,
                textbox_keywords_extract_prompt_input,
                textbox_custom_related_information,
            ) = create_rag_block()
        with gr.Tab(label="3. Text2gremlin ⚙️"):
            textbox_gremlin_inp, textbox_gremlin_schema, textbox_gremlin_prompt = create_text2gremlin_block()
        with gr.Tab(label="4. Graph Tools 🚧"):
            create_other_block()
        with gr.Tab(label="5. Admin Tools 🛠"):
            create_admin_block()

        def refresh_ui_config_prompt() -> tuple:
            # Reload and read the UI snapshot under the same lock as graph writes.
            with runtime_config_lock:
                huge_settings.__init__()  # type: ignore[misc] # pylint: disable=C2801
                prompt.ensure_yaml_file_exists()
                return (
                    huge_settings.graph_url,
                    huge_settings.graph_name,
                    huge_settings.graph_user,
                    huge_settings.graph_pwd,
                    huge_settings.graph_space,
                    prompt.doc_input_text,
                    prompt.graph_schema,
                    prompt.extract_graph_prompt,
                    prompt.default_question,
                    prompt.answer_prompt,
                    prompt.keywords_extract_prompt,
                    prompt.custom_rerank_info,
                    prompt.default_question,
                    huge_settings.graph_name,
                    prompt.gremlin_generate_prompt,
                )

        hugegraph_llm_ui.load(  # pylint: disable=E1101
            fn=refresh_ui_config_prompt,
            outputs=[
                textbox_array_graph_config[0],
                textbox_array_graph_config[1],
                textbox_array_graph_config[2],
                textbox_array_graph_config[3],
                textbox_array_graph_config[4],
                textbox_input_text,
                textbox_input_schema,
                textbox_info_extract_template,
                textbox_inp,
                textbox_answer_prompt_input,
                textbox_keywords_extract_prompt_input,
                textbox_custom_related_information,
                textbox_gremlin_inp,
                textbox_gremlin_schema,
                textbox_gremlin_prompt,
            ],
        )

    return hugegraph_llm_ui


def create_app():
    app = FastAPI(lifespan=lifespan, version=distribution_version("hugegraph-llm"))
    # Mounted prompts are read at startup; only explicit UI saves write them.
    api_auth, auth_enabled = create_api_router()

    hugegraph_llm = init_rag_ui()

    rag_http_api(
        api_auth,
        rag_answer,
        graph_rag_recall,
        apply_graph_config,
        apply_llm_config,
        apply_embedding_config,
        apply_reranker_config,
        gremlin_generate_selective,
    )
    admin_http_api(api_auth, log_stream)
    graph_extract_http_api(api_auth)

    app.include_router(api_auth)
    # Mount Gradio inside FastAPI
    # TODO: support multi-user login when need
    app = gr.mount_gradio_app(
        app,
        hugegraph_llm,
        path="/",
        theme="default",
        css=CSS,
        auth=("rag", admin_settings.user_token) if auth_enabled else None,
    )

    return app


def is_loopback_host(host: str) -> bool:
    normalized_host = host.strip()
    if normalized_host.lower() == "localhost":
        return True

    try:
        return ipaddress.ip_address(normalized_host).is_loopback
    except ValueError:
        return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", type=str, default="127.0.0.1", help="host")
    parser.add_argument("--port", type=int, default=8001, help="port")
    return parser.parse_args(argv)


def run_server(args: argparse.Namespace) -> None:
    if not is_loopback_host(args.host):
        log.warning(
            "SECURITY WARNING: The HugeGraph RAG HTTP API has no unified authentication. "
            "Binding to a non-loopback host can expose it to other machines. Configure reverse proxy authentication, "
            "a firewall, or a trusted network before continuing."
        )

    uvicorn.run(
        "hugegraph_llm.demo.rag_demo.app:create_app",
        host=args.host,
        port=args.port,
        factory=True,
        reload=os.getenv("HG_DEV_RELOAD") == "1",
    )


def main(argv: list[str] | None = None) -> None:
    run_server(parse_args(argv))


if __name__ == "__main__":
    main()
