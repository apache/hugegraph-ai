# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pure HugeGraph identity and extraction-prompt helpers."""

import math
import struct
from decimal import Decimal


def generate_extract_property_graph_prompt(text, schema=None) -> str:
    return f"""---
Following the full instructions above, try to extract the following text from the given schema, output the JSON result:
# Input
## Text:
{text}
## Graph schema
{schema}

# Output"""


_SORTABLE_SYMBOLS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz~"


def _encode_sortable_long(number: int) -> str:
    """Port HugeGraph's LongEncoding.encodeSortable() for a signed 64-bit integer."""
    sign = ""
    if number < 0:
        sign = "0"
        number += 2**63
    digits = ""
    while number or not digits:
        number, index = divmod(number, 64)
        digits = _SORTABLE_SYMBOLS[index] + digits
    return f"{sign}{len(digits):X}{digits}"


def _float_identity(value) -> tuple[bool, int]:
    """Round the decimal Number.toString value directly to IEEE float32, ties to even."""
    # struct's binary64 -> binary32 rounds 1.0000000596046448 down, whereas
    # Java Float.valueOf(Number.toString()) rounds its decimal spelling up.
    decimal = Decimal(str(value))
    numerator, denominator = decimal.copy_abs().as_integer_ratio()
    if not numerator:
        return decimal.is_signed(), 0
    exponent = numerator.bit_length() - denominator.bit_length()
    below_power = (numerator < denominator << exponent) if exponent >= 0 else (numerator << -exponent < denominator)
    if below_power:
        exponent -= 1
    # One integer unit below is the least positive float32 subnormal, 2**-149.
    shift = max(exponent - 23, -149)
    if shift >= 0:
        denominator <<= shift
    else:
        numerator <<= -shift
    rounded, remainder = divmod(numerator, denominator)
    if 2 * remainder > denominator or (2 * remainder == denominator and rounded % 2):
        rounded += 1
    return decimal.is_signed(), rounded << (shift + 149)


def _sortable_long(value, data_type: str | None) -> int | None:
    """Port NumericUtil.numberToSortableLong(); None means the server value is unknown."""
    if isinstance(value, int) and data_type in (None, "BYTE", "INT", "LONG", "DATE"):
        return value if -(2**63) <= value < 2**63 else None
    if not isinstance(value, (int, float)) or data_type not in ("FLOAT", "DOUBLE"):
        return None
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        if data_type == "DOUBLE":
            bits, magnitude = struct.unpack(">q", struct.pack(">d", number))[0], 2**63 - 1
        else:
            _, units = _float_identity(value)
            single = math.copysign(math.ldexp(units, -149), number)
            bits, magnitude = struct.unpack(">i", struct.pack(">f", single))[0], 2**31 - 1
    except OverflowError:
        return None
    return bits ^ magnitude if bits < 0 else bits


def _primary_key_text(value, data_type: str | None) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    number = _sortable_long(value, data_type)
    return str(value) if number is None else _encode_sortable_long(number)


def primary_key_id(vertex_label, properties, property_keys=None):
    """Return HugeGraph's escaped primary-key ID when the schema supplies one.

    Numbers use the server's default vertex.encode_primary_key_number=true form.
    ``property_keys`` maps names to schema definitions. Without a declared type only
    integers are encoded. Text DATE keys stay as written because their server ID
    depends on the server timezone, which the schema does not expose.
    """
    id_strategy = vertex_label.get("id_strategy")
    if id_strategy and str(id_strategy).upper() not in ("DEFAULT", "PRIMARY_KEY"):
        return None
    primary_keys = vertex_label.get("primary_keys", [])
    if not primary_keys or "id" not in vertex_label:
        return None
    values = []
    for key in primary_keys:
        value = properties.get(key)
        if value is None or value == "":
            return None
        data_type = (property_keys or {}).get(key, {}).get("data_type")
        values.append(_primary_key_text(value, data_type).replace("!", "`!"))
    # Match HugeGraph's concatValues(), followed by splicing().
    return ":".join(part.replace(":", "`:") for part in (str(vertex_label["id"]), "!".join(values)))
