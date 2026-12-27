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

# ============================================================================
# Context Precision: Per-context relevance binary judgment
# Reference: RAGAS ContextPrecisionPrompt
# ============================================================================

CONTEXT_PRECISION_PROMPT = """\
Decide whether each passage in contexts helps answer the question. Use ground_truth as a reference when provided.
Return only a JSON object with one verdict per supplied context_index. Keep each index and give a brief reason.

Example input:
{"question":"When does the library open?","ground_truth":"At nine.","contexts":[
  {"context_index":2,"text":"The library opens at nine."},
  {"context_index":3,"text":"The library has two floors."}]}
Example output:
{"verdicts":[
  {"context_index":2,"relevant":true,"reason":"The passage gives the opening time."},
  {"context_index":3,"relevant":false,"reason":"Floor count gives no opening time."}]}
"""

_CONTEXT_PRECISION_PROMPT_ZH = """\
分别判断 contexts 中的每个段落是否有助于回答问题。如果提供了 ground_truth，请以它为参考。
只返回含 verdicts 的 JSON 对象。每个输入的 context_index 恰好出现一次，保留原编号并简述理由。

示例输入：
{"question":"图书馆几点开门？","ground_truth":"九点。","contexts":[
  {"context_index":2,"text":"图书馆九点开门。"},
  {"context_index":3,"text":"图书馆有两层。"}]}
示例输出：
{"verdicts":[
  {"context_index":2,"relevant":true,"reason":"段落给出了开门时间。"},
  {"context_index":3,"relevant":false,"reason":"楼层数与开门时间无关。"}]}
"""

# Reference: GraphRAG-Benchmark context_relevance.py
CONTEXT_RELEVANCE_PROMPT = """\
Score each passage independently using only its text and the question.
Use 0 for no relevant information, 1 for a partial answer and 2 for a complete answer.
Return only a JSON object with one verdict per supplied context_index. Keep each index and give a brief reason.

Example input:
{"question":"When does the library open and close?","contexts":[
  {"context_index":2,"text":"The library opens at nine."},
  {"context_index":3,"text":"The library is open from nine to six."}]}
Example output:
{"verdicts":[
  {"context_index":2,"score":1,"reason":"Only the opening time is given."},
  {"context_index":3,"score":2,"reason":"Both times are given."}]}
"""

_CONTEXT_RELEVANCE_PROMPT_ZH = """\
只根据问题和段落本身，分别给 contexts 中的段落打分。无相关信息记 0 分，能部分回答记 1 分，能完整回答记 2 分。
只返回含 verdicts 的 JSON 对象。每个输入的 context_index 恰好出现一次，保留原编号并简述理由。

示例输入：
{"question":"图书馆几点开门，几点关门？","contexts":[
  {"context_index":2,"text":"图书馆上午九点开门。"},
  {"context_index":3,"text":"图书馆从上午九点开放到下午六点。"}]}
示例输出：
{"verdicts":[
  {"context_index":2,"score":1,"reason":"只给出了开门时间。"},
  {"context_index":3,"score":2,"reason":"给出了开门和关门时间。"}]}
"""

# ============================================================================
# Entity Extraction (Context Entity Recall)
# Reference: RAGAS ContextEntityRecall (ExtractEntitiesPrompt)
# ============================================================================

ENTITY_EXTRACT_PROMPT = """\
Given a text, extract unique entities without repetition. Ensure you consider \
different forms or mentions of the same entity as a single entity. An entity \
is any named or specifically-identified concept the text treats as a \
discrete thing — this includes persons, locations, organizations, dates, \
monetary amounts, and other proper nouns, but is NOT limited to that list. \
In domain-specific text (e.g. a service manual), entities also include named \
components, parts, statuses/warning indicators, and specifications/parameters \
(e.g. "auth service", "auth timeout alarm", "timeout 5s").

Example:
Text: The Eiffel Tower, located in Paris, France, is one of the most iconic \
landmarks globally. Completed in 1889, it was constructed in time for the \
1889 World's Fair.

Output:
{{
  "entities": ["Eiffel Tower", "Paris", "France", "1889", "World's Fair"]
}}

Now do the same for:
Text: {text}

Output format: Return a JSON object with a single key "entities" containing \
a list of strings, each a unique named entity. Return no additional keys or text.
"""

_ENTITY_EXTRACT_PROMPT_ZH = """\
给定一段文本，请提取其中不重复的唯一实体。同一实体的不同表述形式或提法\
应视为同一个实体。实体是文本中被当作独立概念对待的、有名称或可具体指代的\
事物——包括但不限于人名、地名、组织机构名、日期、金额及其他专有名词。\
在领域文本中（例如服务运维手册），实体还包括具名的部件/零件、状态或告警指示、\
规格参数（例如"认证服务"、"认证超时告警"、"响应超时5秒"）。

示例：
文本：埃菲尔铁塔位于法国巴黎，是全球最具标志性的地标之一。它于1889年建成，\
是为1889年世界博览会而修建的。

输出：
{{
  "entities": ["埃菲尔铁塔", "巴黎", "法国", "1889年", "世界博览会"]
}}

现在请对以下内容做同样处理：
文本：{text}

输出格式：返回一个 JSON 对象，包含唯一的键 "entities"，其值为字符串列表，\
每个字符串是一个唯一命名实体。不得返回其他键或文本。
"""

# ============================================================================
# Evidence Recall: Gold evidence support verification
# Reference: GraphRAG-Bench evidence_recall.py
# ============================================================================
EVIDENCE_RECALL_PROMPT = """\
For each evidence item, decide whether the supplied contexts support its text. Use the question only as background.
Return only a JSON object with one verdict per supplied evidence_index. Keep each index and give a brief reason.

Example input:
{"question":"When is the library open?","contexts":["The library opens at nine."],"evidence":[
  {"evidence_index":4,"text":"The library opens at nine."},
  {"evidence_index":5,"text":"The library closes at six."}]}
Example output:
{"verdicts":[
  {"evidence_index":4,"attributed":true,"reason":"The opening time is stated."},
  {"evidence_index":5,"attributed":false,"reason":"The closing time is missing."}]}
"""

_EVIDENCE_RECALL_PROMPT_ZH = """\
逐条判断 contexts 中的内容是否支持 evidence 中的陈述。问题只提供背景。
只返回含 verdicts 的 JSON 对象。每个输入的 evidence_index 恰好出现一次，保留原编号并简述理由。

示例输入：
{"question":"图书馆的开放时间是什么？","contexts":["图书馆上午九点开门。"],"evidence":[
  {"evidence_index":4,"text":"图书馆上午九点开门。"},
  {"evidence_index":5,"text":"图书馆下午六点关门。"}]}
示例输出：
{"verdicts":[
  {"evidence_index":4,"attributed":true,"reason":"明确给出了开门时间。"},
  {"evidence_index":5,"attributed":false,"reason":"没有给出关门时间。"}]}
"""

# ============================================================================
# Claim Decomposition (Factual Correctness — bidirectional precision/recall)
# Reference: RAGAS ClaimDecompositionPrompt (factual_correctness)
# ============================================================================

CLAIM_DECOMPOSE_PROMPT = """\
You are given a question and a piece of text. Break down the text \
into a list of distinct, independently verifiable claims. \
Each claim should be a standalone assertion that can be checked on its own.

Example:
Question: What causes seasons?
Text: "Seasonal changes result from Earth's axial tilt. This tilt \
causes different hemispheres to receive varying sunlight."

Output:
{{
  "facts": [
    "Seasonal changes result from Earth's axial tilt",
    "The axial tilt causes different hemispheres to receive varying sunlight"
  ]
}}

Now do the same for:
Question: {question}
Text: {reference}

Output format: Return a JSON object with a single key "facts" containing a list \
of strings, each being an independently verifiable claim.
Return no additional keys or text.
"""

_CLAIM_DECOMPOSE_PROMPT_ZH = """\
给定一个问题和一段文本，请将该文本拆分为一系列独立的、可单独验证的\
主张（facts）。每个主张必须是可独立核查的完整断言。

示例：
问题：季节更替是由什么引起的？
文本："季节变化由地球自转轴倾斜造成。这种倾斜导致不同半球接收到的阳光不同。"

输出：
{{
  "facts": [
    "季节变化由地球自转轴倾斜造成",
    "自转轴倾斜导致不同半球接收到不同的阳光"
  ]
}}

现在请对以下内容做同样处理：
问题：{question}
文本：{reference}

输出格式：返回一个 JSON 对象，包含唯一的键 "facts"，其值为字符串列表，\
每个字符串是一个可独立验证的主张。
不得返回其他键或文本。
"""
