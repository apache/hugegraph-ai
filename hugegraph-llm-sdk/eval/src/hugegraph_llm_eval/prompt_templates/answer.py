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

# ruff: noqa: E501

"""Bilingual answer prompts for the RAGAS and GraphRAG-Benchmark evaluation tasks."""

STATEMENT_DECOMPOSE_PROMPT = """\
Use the question to resolve pronouns in the answer text. Split the text into independently verifiable claims.
Keep the meaning and qualifiers of each claim. Return only a JSON object with a claims list, empty for no claims.

Example input:
{"task":"decompose_claims","question":"What did Mira do?","text":"She wrote the book Blue Sky and illustrated it."}
Example output:
{"claims":["Mira wrote the book Blue Sky.","Mira illustrated the book Blue Sky."]}
"""

_STATEMENT_DECOMPOSE_PROMPT_ZH = """\
给定一个问题和一个回答，请根据问题补全回答 text 中代词所指的人或事物，拆成可独立验证的陈述。
保留原意和限定条件。只返回包含 claims 列表的 JSON 对象，没有事实陈述时返回空列表。

示例输入：
{"task":"decompose_claims","question":"小林做了什么？","text":"她写了《蓝天》，还为这本书画了插图。"}
示例输出：
{"claims":["小林写了《蓝天》。","小林为《蓝天》画了插图。"]}
"""

NLI_STATEMENT_PROMPT = """\
Decide whether the context alone supports the full text of each statement. Missing or contradictory evidence means false.
Return only a JSON object with one verdict per supplied statement_index. Keep each index and give a brief reason.

Example input:
{"task":"verify_claims","context":"Mira wrote a book.","statements":[
  {"statement_index":4,"text":"Mira is an author."},
  {"statement_index":5,"text":"Mira illustrated the book."}]}
Example output:
{"verdicts":[
  {"statement_index":4,"entailed":true,"reason":"Mira wrote a book."},
  {"statement_index":5,"entailed":false,"reason":"The illustrator is not named."}]}
"""

_NLI_STATEMENT_PROMPT_ZH = """\
仅根据 context 判断每条陈述是否得到完整支持，证据不足或矛盾时 entailed 为 false。
只返回含 verdicts 的 JSON 对象。每个输入的 statement_index 恰好出现一次，保留原编号并简述理由。

示例输入：
{"task":"verify_claims","context":"小林写了一本书。","statements":[
  {"statement_index":4,"text":"小林是作者。"},
  {"statement_index":5,"text":"小林为这本书画了插图。"}]}
示例输出：
{"verdicts":[
  {"statement_index":4,"entailed":true,"reason":"小林写了一本书。"},
  {"statement_index":5,"entailed":false,"reason":"没有提到插图作者。"}]}
"""

CORRECTNESS_CLASSIFY_PROMPT = """\
Match each candidate claim to a reference claim that directly supports it. Use one-to-one matches and explain each decision briefly.
Use each candidate statement_index once, as candidate_index in matches or statement_index in false_positives.
Use each reference statement_index once, as reference_index in matches or statement_index in false_negatives.
Return only a JSON object with the three lists shown below. Use an empty list for any category without claims.

Example input:
{"task":"classify_correctness","question":"Which fruits are in the bag?",
 "candidate":[{"statement_index":0,"text":"The bag contains an apple."},
              {"statement_index":1,"text":"The bag contains a banana."}],
 "reference":[{"statement_index":0,"text":"The bag contains a pear."},
              {"statement_index":1,"text":"An apple is in the bag."}]}
Example output:
{"matches":[{"candidate_index":0,"reference_index":1,"reason":"Both mention the apple."}],
 "false_positives":[{"statement_index":1,"reason":"The reference does not mention a banana."}],
 "false_negatives":[{"statement_index":0,"reason":"The candidate omits the pear."}]}
"""

_CORRECTNESS_CLASSIFY_PROMPT_ZH = """\
给定标准答案和候选答案中的若干陈述，将每条候选陈述与能直接支持它的标准答案陈述一一匹配，并简述理由。
每个候选 statement_index 只出现一次，作为 matches 中的 candidate_index 或 false_positives 中的 statement_index。
每个标准答案 statement_index 只出现一次，作为 matches 中的 reference_index 或 false_negatives 中的 statement_index。
只返回包含以下三个列表的 JSON 对象，没有对应陈述的类别用空列表。

示例输入：
{"task":"classify_correctness","question":"袋里有哪些水果？",
 "candidate":[{"statement_index":0,"text":"袋里有苹果。"},{"statement_index":1,"text":"袋里有香蕉。"}],
 "reference":[{"statement_index":0,"text":"袋里有梨。"},{"statement_index":1,"text":"苹果在袋子里。"}]}
示例输出：
{"matches":[{"candidate_index":0,"reference_index":1,"reason":"双方都提到了苹果。"}],
 "false_positives":[{"statement_index":1,"reason":"标准答案未提到香蕉。"}],
 "false_negatives":[{"statement_index":0,"reason":"候选答案遗漏了梨。"}]}
"""
