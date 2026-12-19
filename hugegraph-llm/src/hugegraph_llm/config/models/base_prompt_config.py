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

import logging
import os
from pathlib import Path

import yaml

# The server configures this named logger at startup. Importing settings must
# also work in applications that manage their own handlers and working directory.
log = logging.getLogger("llm")
dir_name = os.path.dirname
F_NAME = "config_prompt.yaml"
PROMPT_CONFIG_PATH_ENV_VAR = "HUGEGRAPH_LLM_PROMPT_CONFIG_PATH"


def _source_prompt_yaml_path() -> Path | None:
    package_root = Path(__file__).resolve().parents[2]
    if package_root.parent.name != "src":
        return None
    project_root = package_root.parent.parent
    if (project_root / "pyproject.toml").exists():
        return package_root / "resources" / "demo" / F_NAME
    return None


def _user_prompt_yaml_path() -> Path:
    config_home = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return config_home / "hugegraph-llm" / F_NAME


def resolve_prompt_yaml_path() -> str:
    explicit_prompt_path = os.getenv(PROMPT_CONFIG_PATH_ENV_VAR)
    if explicit_prompt_path:
        return str(Path(explicit_prompt_path).expanduser())

    if resources := os.getenv("HUGEGRAPH_LLM_RESOURCE_PATH"):
        return str(Path(resources).expanduser() / "demo" / F_NAME)

    source_prompt_path = _source_prompt_yaml_path()
    if source_prompt_path is not None:
        return str(source_prompt_path)

    return str(_user_prompt_yaml_path())


yaml_file_path = resolve_prompt_yaml_path()


class LiteralStr(str):
    pass


def literal_str_representer(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")


class _PromptDumper(yaml.Dumper):
    """Keep prompt-specific formatting local to prompt files."""


_PromptDumper.add_representer(LiteralStr, literal_str_representer)


class BasePromptConfig:
    graph_schema: str = ""
    extract_graph_prompt: str = ""
    review_graph_prompt: str = ""
    repair_graph_prompt: str = ""
    default_question: str = ""
    custom_rerank_info: str = ""
    answer_prompt: str = ""
    keywords_extract_prompt: str = ""
    text2gql_graph_schema: str = ""
    gremlin_generate_prompt: str = ""
    doc_input_text: str = ""
    graph_extract_split_type: str = "document"
    schema_generator_query_examples: str = ""
    schema_generator_few_shot_examples: str = ""
    _language_generated: str = ""
    generate_extract_prompt_template: str = ""

    def ensure_yaml_file_exists(self):
        if os.path.exists(yaml_file_path):
            with open(yaml_file_path, "r", encoding="utf-8") as file:
                data = yaml.safe_load(file)

            if data is None:
                # Remove saved overrides from the instance to expose class defaults.
                for key in self._prompt_yaml_values():
                    vars(self).pop(key, None)
                self._set_language_defaults()
                log.info("Prompt file %s is empty; using built-in defaults without writing", yaml_file_path)
                return

            for key, value in data.items():
                setattr(self, key, value)
            log.info("Loading prompt file '%s' successfully.", F_NAME)

            # Check if the language in the .env file matches the language in the YAML file
            env_lang = (
                self.llm_settings.language.lower()
                if hasattr(self, "llm_settings") and self.llm_settings.language
                else "en"
            )
            yaml_lang = data.get("_language_generated", "en").lower()
            if env_lang.strip() != yaml_lang.strip():
                log.warning(
                    "Prompt was changed '.env' language is '%s', "
                    "but '%s' was generated for '%s'. "
                    "Regenerating the prompt file...",
                    env_lang,
                    F_NAME,
                    yaml_lang,
                )
                if self.llm_settings.language.lower() == "cn":
                    self.answer_prompt = self.answer_prompt_CN
                    self.extract_graph_prompt = self.extract_graph_prompt_CN
                    self.gremlin_generate_prompt = self.gremlin_generate_prompt_CN
                    self.keywords_extract_prompt = self.keywords_extract_prompt_CN
                    self.doc_input_text = self.doc_input_text_CN
                else:
                    self.answer_prompt = self.answer_prompt_EN
                    self.extract_graph_prompt = self.extract_graph_prompt_EN
                    self.gremlin_generate_prompt = self.gremlin_generate_prompt_EN
                    self.keywords_extract_prompt = self.keywords_extract_prompt_EN
                    self.doc_input_text = self.doc_input_text_EN
        else:
            self._set_language_defaults()
            log.info("Prompt file %s is absent; using built-in defaults without writing", yaml_file_path)

    def _prompt_yaml_values(self) -> dict[str, str]:
        return {
            "graph_schema": self.graph_schema,
            "text2gql_graph_schema": self.text2gql_graph_schema,
            "extract_graph_prompt": self.extract_graph_prompt,
            "review_graph_prompt": self.review_graph_prompt,
            "repair_graph_prompt": self.repair_graph_prompt,
            "default_question": self.default_question,
            "custom_rerank_info": self.custom_rerank_info,
            "answer_prompt": self.answer_prompt,
            "keywords_extract_prompt": self.keywords_extract_prompt,
            "gremlin_generate_prompt": self.gremlin_generate_prompt,
            "doc_input_text": self.doc_input_text,
            "graph_extract_split_type": self.graph_extract_split_type,
            "schema_generator_query_examples": self.schema_generator_query_examples,
            "schema_generator_few_shot_examples": self.schema_generator_few_shot_examples,
            "_language_generated": self._language_generated,
            "generate_extract_prompt_template": self.generate_extract_prompt_template,
        }

    def save_to_yaml(self):
        data: dict[str, str] = {
            key: LiteralStr(value) if isinstance(value, str) else value
            for key, value in self._prompt_yaml_values().items()
        }
        data["_language_generated"] = str(self.llm_settings.language).lower().strip()
        Path(yaml_file_path).parent.mkdir(parents=True, exist_ok=True)
        with open(yaml_file_path, "w", encoding="utf-8") as file:
            yaml.dump(data, file, Dumper=_PromptDumper, allow_unicode=True, sort_keys=False, default_flow_style=False)

    def _set_language_defaults(self):
        if self.llm_settings.language.lower() == "cn":
            self.answer_prompt = self.answer_prompt_CN
            self.extract_graph_prompt = self.extract_graph_prompt_CN
            self.gremlin_generate_prompt = self.gremlin_generate_prompt_CN
            self.keywords_extract_prompt = self.keywords_extract_prompt_CN
            self.doc_input_text = self.doc_input_text_CN
        else:
            self.answer_prompt = self.answer_prompt_EN
            self.extract_graph_prompt = self.extract_graph_prompt_EN
            self.gremlin_generate_prompt = self.gremlin_generate_prompt_EN
            self.keywords_extract_prompt = self.keywords_extract_prompt_EN
            self.doc_input_text = self.doc_input_text_EN

    def generate_yaml_file(self):
        if os.path.exists(yaml_file_path):
            log.info(
                "%s already exists, do you want to override with the default configuration? (y/n)",
                yaml_file_path,
            )
            update = input()
            if update.lower() != "y":
                return

        self._set_language_defaults()
        self.save_to_yaml()
        log.info("Prompt file '%s' has been generated with default values.", yaml_file_path)

    def update_yaml_file(self):
        self.save_to_yaml()
        log.info("Prompt file '%s' updated successfully.", F_NAME)
