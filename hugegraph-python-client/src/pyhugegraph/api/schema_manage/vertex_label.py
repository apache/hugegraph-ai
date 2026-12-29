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

import json
from urllib.parse import quote

from pyhugegraph.api.common import HugeParamsBase
from pyhugegraph.utils.huge_decorator import decorator_create, decorator_params
from pyhugegraph.utils.log import log
from pyhugegraph.utils.util import ResponseValidation


class VertexLabel(HugeParamsBase):
    @decorator_params
    def use_automatic_id(self) -> "VertexLabel":
        self._parameter_holder.set("id_strategy", "AUTOMATIC")
        return self

    @decorator_params
    def use_customize_string_id(self) -> "VertexLabel":
        self._parameter_holder.set("id_strategy", "CUSTOMIZE_STRING")
        return self

    @decorator_params
    def use_customize_number_id(self) -> "VertexLabel":
        self._parameter_holder.set("id_strategy", "CUSTOMIZE_NUMBER")
        return self

    @decorator_params
    def use_primary_key_id(self) -> "VertexLabel":
        self._parameter_holder.set("id_strategy", "PRIMARY_KEY")
        return self

    @decorator_params
    def properties(self, *args) -> "VertexLabel":
        self._parameter_holder.set("properties", list(args))
        return self

    @decorator_params
    def primary_keys(self, *args) -> "VertexLabel":
        self._parameter_holder.set("primary_keys", list(args))
        return self

    @decorator_params
    def nullable_keys(self, *args) -> "VertexLabel":
        self._parameter_holder.set("nullable_keys", list(args))
        return self

    @decorator_params
    def enable_label_index(self, flag) -> "VertexLabel":
        self._parameter_holder.set("enable_label_index", flag)
        return self

    @decorator_params
    def userdata(self, *args) -> "VertexLabel":
        if "user_data" not in self._parameter_holder.get_keys():
            self._parameter_holder.set("user_data", {})
        user_data = self._parameter_holder.get_value("user_data")
        i = 0
        while i < len(args):
            user_data[args[i]] = args[i + 1]
            i += 2
        return self

    def if_not_exist(self) -> "VertexLabel":
        name = self._parameter_holder.get_value("name")
        # Probe the collection endpoint: HugeGraph 1.8.0 answers an encoded
        # slash in a path segment with an empty HTTP 500.
        path = "schema/vertexlabels"
        if _ := self._sess.request(path, params={"names": name}, validator=ResponseValidation(strict=False)):
            self._parameter_holder.set("not_exist", False)
        return self

    @decorator_create
    def create(self):
        dic = self._parameter_holder.get_dic()
        key_list = [
            "name",
            "id_strategy",
            "primary_keys",
            "nullable_keys",
            "index_labels",
            "properties",
            "enable_label_index",
            "user_data",
        ]
        data = {}
        for key in key_list:
            if key in dic:
                data[key] = dic[key]
        path = "schema/vertexlabels"
        self.clean_parameter_holder()
        if response := self._sess.request(path, "POST", data=json.dumps(data)):
            return f'create VertexLabel success, Detail: "{response!s}"'
        log.error("create VertexLabel failed, Detail: %s", str(response))
        return ""

    @decorator_params
    def append(self) -> str:
        dic = self._parameter_holder.get_dic()
        properties = dic.get("properties", [])
        nullable_keys = dic.get("nullable_keys", [])
        user_data = dic.get("user_data", {})
        path = f"schema/vertexlabels/{quote(str(dic['name']), safe='')}?action=append"
        data = {
            "name": dic["name"],
            "properties": properties,
            "nullable_keys": nullable_keys,
            "user_data": user_data,
        }
        self.clean_parameter_holder()
        if response := self._sess.request(path, "PUT", data=json.dumps(data)):
            return f'append VertexLabel success, Detail: "{response!s}"'
        log.error("append VertexLabel failed, Detail: %s", str(response))
        return ""

    @decorator_params
    def remove(self) -> str:
        name = self._parameter_holder.get_value("name")
        path = f"schema/vertexlabels/{quote(str(name), safe='')}"
        self.clean_parameter_holder()
        if response := self._sess.request(path, "DELETE"):
            return f'remove VertexLabel success, Detail: "{response!s}"'
        log.error("remove VertexLabel failed, Detail: %s", str(response))
        return ""

    @decorator_params
    def eliminate(self) -> str:
        name = self._parameter_holder.get_value("name")
        path = f"schema/vertexlabels/{quote(str(name), safe='')}/?action=eliminate"

        dic = self._parameter_holder.get_dic()
        user_data = dic.get("user_data", {})
        data = {
            "name": self._parameter_holder.get_value("name"),
            "user_data": user_data,
        }
        self.clean_parameter_holder()
        if response := self._sess.request(path, "PUT", data=json.dumps(data)):
            return f'eliminate VertexLabel success, Detail: "{response!s}"'
        log.error("eliminate VertexLabel failed, Detail: %s", str(response))
        return ""

    # Legacy public names share the canonical implementations.
    enableLabelIndex = enable_label_index  # noqa: N815
    ifNotExist = if_not_exist  # noqa: N815
    nullableKeys = nullable_keys  # noqa: N815
    primaryKeys = primary_keys  # noqa: N815
    useAutomaticId = use_automatic_id  # noqa: N815
    useCustomizeNumberId = use_customize_number_id  # noqa: N815
    useCustomizeStringId = use_customize_string_id  # noqa: N815
    usePrimaryKeyId = use_primary_key_id  # noqa: N815
