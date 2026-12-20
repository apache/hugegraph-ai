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

# pylint: disable=E1101

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import AsyncGenerator, Literal, Optional, Tuple

import gradio as gr
import pandas as pd
from gradio.utils import NamedString

from hugegraph_llm.config import huge_settings, llm_settings, prompt, resource_file, resource_path, runtime_config_lock
from hugegraph_llm.flows import FlowName
from hugegraph_llm.flows.scheduler import SchedulerSingleton
from hugegraph_llm.utils.decorators import with_task_id
from hugegraph_llm.utils.log import log


def rag_answer(
    text: str,
    raw_answer: bool,
    vector_only_answer: bool,
    graph_only_answer: bool,
    graph_vector_answer: bool,
    graph_ratio: float,
    rerank_method: Literal["bleu", "reranker"],
    near_neighbor_first: bool,
    custom_related_information: str,
    answer_prompt: str,
    keywords_extract_prompt: str,
    gremlin_tmpl_num: Optional[int] = -1,
    gremlin_prompt: Optional[str] = None,
    max_graph_items=30,
    topk_return_results=20,
    vector_dis_threshold=0.9,
    topk_per_keyword=1,
) -> Tuple:
    """
    Generate an answer using the RAG (Retrieval-Augmented Generation) pipeline.
    Fetch the Scheduler to deal with the request
    """
    gremlin_prompt = gremlin_prompt or prompt.gremlin_generate_prompt
    vector_search = vector_only_answer or graph_vector_answer
    graph_search = graph_only_answer or graph_vector_answer
    if raw_answer is False and not vector_search and not graph_search:
        gr.Warning("Please select at least one generate mode.")
        return "", "", "", ""

    scheduler = SchedulerSingleton.get_instance()
    try:
        # Select workflow by mode to avoid fetching the wrong pipeline from the pool
        if graph_vector_answer or (graph_only_answer and vector_only_answer):
            flow_key = FlowName.RAG_GRAPH_VECTOR
        elif vector_only_answer:
            flow_key = FlowName.RAG_VECTOR_ONLY
        elif graph_only_answer:
            flow_key = FlowName.RAG_GRAPH_ONLY
        elif raw_answer:
            flow_key = FlowName.RAG_RAW
        else:
            raise RuntimeError("Unsupported flow type")

        res = scheduler.schedule_flow(
            flow_key,
            query=text,
            vector_search=vector_search,
            graph_search=graph_search,
            raw_answer=raw_answer,
            vector_only_answer=vector_only_answer,
            graph_only_answer=graph_only_answer,
            graph_vector_answer=graph_vector_answer,
            graph_ratio=graph_ratio,
            rerank_method=rerank_method,
            near_neighbor_first=near_neighbor_first,
            custom_related_information=custom_related_information,
            answer_prompt=answer_prompt,
            keywords_extract_prompt=keywords_extract_prompt,
            gremlin_tmpl_num=gremlin_tmpl_num,
            gremlin_prompt=gremlin_prompt,
            max_graph_items=max_graph_items,
            topk_return_results=topk_return_results,
            vector_dis_threshold=vector_dis_threshold,
            topk_per_keyword=topk_per_keyword,
        )
        if res.get("switch_to_bleu"):
            gr.Warning("Online reranker fails, automatically switches to local bleu rerank.")
        return (
            res.get("raw_answer", ""),
            res.get("vector_only_answer", ""),
            res.get("graph_only_answer", ""),
            res.get("graph_vector_answer", ""),
        )
    except ValueError as e:
        log.critical(e)
        raise gr.Error(str(e))
    except Exception as e:
        log.critical(e)
        raise gr.Error(f"An unexpected error occurred: {str(e)}")


async def rag_answer_streaming(
    text: str,
    raw_answer: bool,
    vector_only_answer: bool,
    graph_only_answer: bool,
    graph_vector_answer: bool,
    graph_ratio: float,
    rerank_method: Literal["bleu", "reranker"],
    near_neighbor_first: bool,
    custom_related_information: str,
    answer_prompt: str,
    keywords_extract_prompt: str,
    gremlin_tmpl_num: Optional[int] = -1,
    gremlin_prompt: Optional[str] = None,
) -> AsyncGenerator[Tuple[str, str, str, str], None]:
    """
    Generate an answer using the RAG (Retrieval-Augmented Generation) pipeline.
    Fetch the Scheduler to deal with the request
    """
    gremlin_prompt = gremlin_prompt or prompt.gremlin_generate_prompt
    vector_search = vector_only_answer or graph_vector_answer
    graph_search = graph_only_answer or graph_vector_answer
    if raw_answer is False and not vector_search and not graph_search:
        gr.Warning("Please select at least one generate mode.")
        yield "", "", "", ""
        return

    try:
        # Select the specific streaming workflow
        scheduler = SchedulerSingleton.get_instance()
        if graph_vector_answer or (graph_only_answer and vector_only_answer):
            flow_key = FlowName.RAG_GRAPH_VECTOR
        elif vector_only_answer:
            flow_key = FlowName.RAG_VECTOR_ONLY
        elif graph_only_answer:
            flow_key = FlowName.RAG_GRAPH_ONLY
        elif raw_answer:
            flow_key = FlowName.RAG_RAW
        else:
            raise RuntimeError("Unsupported flow type")

        async for res in scheduler.schedule_stream_flow(
            flow_key,
            query=text,
            vector_search=vector_search,
            graph_search=graph_search,
            raw_answer=raw_answer,
            vector_only_answer=vector_only_answer,
            graph_only_answer=graph_only_answer,
            graph_vector_answer=graph_vector_answer,
            graph_ratio=graph_ratio,
            rerank_method=rerank_method,
            near_neighbor_first=near_neighbor_first,
            custom_related_information=custom_related_information,
            answer_prompt=answer_prompt,
            keywords_extract_prompt=keywords_extract_prompt,
            gremlin_tmpl_num=gremlin_tmpl_num,
            gremlin_prompt=gremlin_prompt,
        ):
            if res.get("switch_to_bleu"):
                gr.Warning("Online reranker fails, automatically switches to local bleu rerank.")
            yield (
                res.get("raw_answer", ""),
                res.get("vector_only_answer", ""),
                res.get("graph_only_answer", ""),
                res.get("graph_vector_answer", ""),
            )
    except ValueError as e:
        log.critical(e)
        raise gr.Error(str(e))
    except Exception as e:
        log.critical(e)
        raise gr.Error(f"An unexpected error occurred: {str(e)}")


def _batch_directory() -> Path:
    """Resolve the current graph on each callback, independently of graph index directories."""
    with runtime_config_lock:
        space = huge_settings.graph_space
        target = (
            huge_settings.graph_url.rstrip("/"),
            space if space and space.strip() else "DEFAULT",
            huge_settings.graph_name,
        )
    # Keep URL components and user-supplied names out of filesystem paths.
    key = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    return Path(resource_path) / ".rag-batches" / key


@with_task_id
def create_rag_block():
    # pylint: disable=R0915 (too-many-statements),C0301
    gr.Markdown("""## 1. HugeGraph RAG Query""")
    with gr.Row():
        with gr.Column(scale=2):
            # with gr.Blocks().queue(max_size=20, default_concurrency_limit=5):
            inp = gr.Textbox(
                value=prompt.default_question,
                label="Question",
                buttons=["copy"],
                lines=3,
            )

            # Match the longer delimiter first so $$ is not treated as an empty inline expression.
            answer_math_delimiters = [
                {"left": "$$", "right": "$$", "display": True},
                {"left": "$", "right": "$", "display": False},
            ]
            gr.Markdown("Basic LLM Answer", elem_classes="output-box-label")
            raw_out = gr.Markdown(
                elem_classes="output-box",
                buttons=["copy"],
                latex_delimiters=answer_math_delimiters,
            )
            gr.Markdown("Vector-only Answer", elem_classes="output-box-label")
            vector_only_out = gr.Markdown(
                elem_classes="output-box",
                buttons=["copy"],
                latex_delimiters=answer_math_delimiters,
            )
            gr.Markdown("Graph-only Answer", elem_classes="output-box-label")
            graph_only_out = gr.Markdown(
                elem_classes="output-box",
                buttons=["copy"],
                latex_delimiters=answer_math_delimiters,
            )
            gr.Markdown("Graph-Vector Answer", elem_classes="output-box-label")
            graph_vector_out = gr.Markdown(
                elem_classes="output-box",
                buttons=["copy"],
                latex_delimiters=answer_math_delimiters,
            )
            answer_prompt_input = gr.Textbox(
                value=prompt.answer_prompt,
                label="Query Prompt",
                buttons=["copy"],
                lines=7,
            )
            keywords_extract_prompt_input = gr.Textbox(
                value=prompt.keywords_extract_prompt,
                label="Keywords Extraction Prompt",
                buttons=["copy"],
                lines=7,
            )

        with gr.Column(scale=1):
            with gr.Row():
                raw_radio = gr.Radio(choices=[True, False], value=False, label="Basic LLM Answer")
                vector_only_radio = gr.Radio(choices=[True, False], value=False, label="Vector-only Answer")
            with gr.Row():
                graph_only_radio = gr.Radio(choices=[True, False], value=True, label="Graph-only Answer")
                graph_vector_radio = gr.Radio(choices=[True, False], value=False, label="Graph-Vector Answer")

            def toggle_slider(enable):
                return gr.update(interactive=enable)

            with gr.Column():
                with gr.Row():
                    online_rerank = llm_settings.reranker_type
                    rerank_method = gr.Dropdown(
                        choices=["bleu", ("rerank (online)", "reranker")],
                        value="reranker" if online_rerank else "bleu",
                        label="Rerank method",
                    )
                    example_num = gr.Number(
                        value=-1,
                        label="Template Num (<0 means disable text2gql) ",
                        precision=0,
                    )
                    graph_ratio = gr.Slider(0, 1, 0.6, label="Graph Ratio", step=0.1, interactive=False)

                graph_vector_radio.change(toggle_slider, inputs=graph_vector_radio, outputs=graph_ratio)  # pylint: disable=no-member
                near_neighbor_first = gr.Checkbox(
                    value=False,
                    label="Near neighbor first(Optional)",
                    info="One-depth neighbors > two-depth neighbors",
                )
                custom_related_information = gr.Text(
                    prompt.custom_rerank_info,
                    label="Query related information(Optional)",
                )
                btn = gr.Button("Answer Question", variant="primary")

    btn.click(  # pylint: disable=no-member
        fn=rag_answer_streaming,
        inputs=[
            inp,
            raw_radio,
            vector_only_radio,
            graph_only_radio,
            graph_vector_radio,
            graph_ratio,
            rerank_method,
            near_neighbor_first,
            custom_related_information,
            answer_prompt_input,
            keywords_extract_prompt_input,
            example_num,
        ],
        outputs=[raw_out, vector_only_out, graph_only_out, graph_vector_out],
        queue=True,  # Enable queueing for this event
        concurrency_limit=5,  # Maximum of 5 concurrent executions
    )

    gr.Markdown(
        """## 2. (Batch) Back-testing
    > 1. Download the template file & fill in the questions you want to test.
    > 2. Upload the file & click the button to generate answers. (Preview shows the first 40 lines)
    > 3. The answer options are the same as the above RAG/Q&A frame
    """
    )
    tests_df_headers = [
        "Question",
        "Expected Answer",
        "Basic LLM Answer",
        "Vector-only Answer",
        "Graph-only Answer",
        "Graph-Vector Answer",
    ]
    questions_template_path = resource_file("demo", "questions_template.xlsx", root=resource_path)

    def read_file_to_excel(file: NamedString, line_count: Optional[int] = None):
        if not file:
            return pd.DataFrame(), 1
        output_dir = _batch_directory()
        extension = os.path.splitext(file.name)[1].lower()
        if extension not in {".xlsx", ".csv"}:
            raise gr.Error("Please upload a .xlsx or .csv file using the downloaded template.")
        try:
            if extension == ".xlsx":
                df = pd.read_excel(file.name, nrows=line_count)
            else:
                df = pd.read_csv(file.name, nrows=line_count)
        except Exception as exc:
            raise gr.Error("Could not read the question file. Please upload a valid .xlsx or .csv template.") from exc
        if len(df.columns) != len(tests_df_headers):
            raise gr.Error(
                f"Invalid question file: expected {len(tests_df_headers)} columns, found {len(df.columns)}. "
                "Please use the downloaded template."
            )
        df.columns = tests_df_headers
        output_dir.mkdir(parents=True, exist_ok=True)
        # Stage on the same filesystem so failed writes leave the previous upload intact.
        with TemporaryDirectory(prefix=".questions-upload-", dir=output_dir) as temp_dir:
            staged_path = os.path.join(temp_dir, "questions.xlsx")
            df.to_excel(staged_path, index=False)
            os.replace(staged_path, output_dir / "questions.xlsx")
        if df.empty:
            df = pd.DataFrame([[""] * len(tests_df_headers)], columns=tests_df_headers)
        # truncate the dataframe if it's too long
        if len(df) > 40:
            return df.head(40), 40
        return df, len(df)

    def change_showing_excel(line_count):
        output_dir = _batch_directory()
        for name in ("questions_answers.xlsx", "questions.xlsx"):
            if (path := output_dir / name).is_file():
                return pd.read_excel(path, nrows=line_count)
        return pd.read_excel(questions_template_path, nrows=line_count)

    def several_rag_answer(
        is_raw_answer: bool,
        is_vector_only_answer: bool,
        is_graph_only_answer: bool,
        is_graph_vector_answer: bool,
        graph_ratio_ui: float,
        rerank_method_ui: Literal["bleu", "reranker"],
        near_neighbor_first_ui: bool,
        custom_related_information_ui: str,
        answer_prompt: str,
        keywords_extract_prompt: str,
        answer_max_line_count_ui: int = 1,
        progress=gr.Progress(track_tqdm=True),
    ):
        output_dir = _batch_directory()

        def check_graph():
            if _batch_directory() != output_dir:
                raise gr.Error("The graph changed during the batch. Please run it again.")

        questions_path = output_dir / "questions.xlsx"
        if not questions_path.is_file():
            raise gr.Error("Please upload a question file for the current graph before generating answers.")
        df = pd.read_excel(questions_path, dtype=str)
        total_rows = len(df)
        for index, row in df.iterrows():
            check_graph()
            question = row.iloc[0]
            (
                basic_llm_answer,
                vector_only_answer,
                graph_only_answer,
                graph_vector_answer,
            ) = rag_answer(
                question,
                is_raw_answer,
                is_vector_only_answer,
                is_graph_only_answer,
                is_graph_vector_answer,
                graph_ratio_ui,
                rerank_method_ui,
                near_neighbor_first_ui,
                custom_related_information_ui,
                answer_prompt,
                keywords_extract_prompt,
            )
            df.at[index, "Basic LLM Answer"] = basic_llm_answer
            df.at[index, "Vector-only Answer"] = vector_only_answer
            df.at[index, "Graph-only Answer"] = graph_only_answer
            df.at[index, "Graph-Vector Answer"] = graph_vector_answer
            progress((index + 1, total_rows))
        check_graph()
        answers_path = output_dir / "questions_answers.xlsx"
        df.to_excel(answers_path, index=False)
        return df.head(answer_max_line_count_ui), str(answers_path)

    with gr.Row():
        with gr.Column():
            questions_file = gr.File(file_types=[".xlsx", ".csv"], label="Questions File (.xlsx & csv)")
        with gr.Column():
            gr.File(value=questions_template_path, label="Download Template File")
            answer_max_line_count = gr.Number(1, label="Max Lines To Show", minimum=1, maximum=40)
            answers_btn = gr.Button("Generate Answer (Batch)", variant="primary")
    # TODO: Set individual progress bars for dataframe
    qa_dataframe = gr.DataFrame(label="Questions & Answers (Preview)", headers=tests_df_headers)
    answers_btn.click(
        several_rag_answer,
        inputs=[
            raw_radio,
            vector_only_radio,
            graph_only_radio,
            graph_vector_radio,
            graph_ratio,
            rerank_method,
            near_neighbor_first,
            custom_related_information,
            answer_prompt_input,
            keywords_extract_prompt_input,
            answer_max_line_count,
        ],
        outputs=[qa_dataframe, gr.File(label="Download Answered File", min_width=40)],
    )
    questions_file.change(read_file_to_excel, questions_file, [qa_dataframe, answer_max_line_count])
    answer_max_line_count.change(change_showing_excel, answer_max_line_count, qa_dataframe)
    return (
        inp,
        answer_prompt_input,
        keywords_extract_prompt_input,
        custom_related_information,
    )
