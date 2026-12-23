from __future__ import annotations

import base64
import json

PERSONAL_DOMAINS = (
    "@gmail.com",
    "@outlook.com",
    "@hotmail.com",
    "@qq.com",
    "@163.com",
)


def encode_varint(value: int) -> bytes:
    val = int(value)
    if val < 0:
        raise ValueError("Varint cannot be negative")
    out = bytearray()
    while val >= 128:
        out.append((val & 127) | 128)
        val >>= 7
    out.append(val)
    return bytes(out)


def read_varint(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    pos = offset
    while pos < len(data):
        byte = data[pos]
        result |= (byte & 127) << shift
        pos += 1
        if (byte & 128) == 0:
            return result, pos
        shift += 7
    raise ValueError("Incomplete varint data")


def skip_field(data: bytes, offset: int, wire_type: int) -> int:
    if wire_type == 0:
        _, next_offset = read_varint(data, offset)
        return next_offset
    if wire_type == 1:
        if offset + 8 > len(data):
            raise ValueError("Truncated 64-bit field")
        return offset + 8
    if wire_type == 2:
        length, next_offset = read_varint(data, offset)
        end = next_offset + length
        if end > len(data):
            raise ValueError("Truncated length-delimited field")
        return end
    if wire_type == 5:
        if offset + 4 > len(data):
            raise ValueError("Truncated 32-bit field")
        return offset + 4
    raise ValueError(f"Unknown wire type: {wire_type}")


def encode_len_delim_field(field_num: int, data: bytes) -> bytes:
    tag = (field_num << 3) | 2
    return encode_varint(tag) + encode_varint(len(data)) + data


def encode_string_field(field_num: int, value: str) -> bytes:
    return encode_len_delim_field(field_num, value.encode("utf-8"))


def encode_varint_field(field_num: int, value: int) -> bytes:
    tag = (field_num << 3) | 0
    return encode_varint(tag) + encode_varint(value)


def get_field(data: bytes, field_num: int) -> bytes | None:
    offset = 0
    while offset < len(data):
        tag, next_offset = read_varint(data, offset)
        wire_type = tag & 7
        current_field = tag >> 3
        if current_field == field_num:
            if wire_type == 2:
                length, data_start = read_varint(data, next_offset)
                return data[data_start : data_start + length]
            return None
        offset = skip_field(data, next_offset, wire_type)
    return None


def is_personal_account_email(email: str) -> bool:
    lowered = email.lower()
    return any(lowered.endswith(domain) for domain in PERSONAL_DOMAINS)


def create_oauth_info(
    access_token: str,
    refresh_token: str,
    expiry: int,
    is_gcp_tos: bool = False,
    id_token: str | None = None,
    email: str | None = None,
) -> bytes:
    include_gcp_tos = bool(is_gcp_tos)
    if email and is_personal_account_email(email) and include_gcp_tos:
        include_gcp_tos = False

    parts = [
        encode_string_field(1, access_token),
        encode_string_field(2, "Bearer"),
        encode_string_field(3, refresh_token),
    ]
    timestamp_msg = encode_varint_field(1, int(expiry)) + encode_varint_field(2, 0)
    parts.append(encode_len_delim_field(4, timestamp_msg))
    if id_token:
        parts.append(encode_string_field(5, id_token))
    if include_gcp_tos:
        parts.append(encode_varint_field(6, 1))
    return b"".join(parts)


def create_unified_topic_entry(sentinel_key: str, payload: bytes) -> bytes:
    row = encode_string_field(1, base64.b64encode(payload).decode("ascii"))
    data_entry = encode_string_field(1, sentinel_key) + encode_len_delim_field(2, row)
    return encode_len_delim_field(1, data_entry)


def create_unified_state_entry(sentinel_key: str, payload: bytes) -> str:
    topic = create_unified_topic_entry(sentinel_key, payload)
    return base64.b64encode(topic).decode("ascii")


def _reject_nonstandard_json_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant in inline auth context: {token}")


def _decode_topic_data_entry(data_entry: bytes) -> tuple[str, bytes]:
    sentinel_key_bytes = get_field(data_entry, 1)
    if sentinel_key_bytes is None:
        raise ValueError("Topic data entry key not found")
    row_blob = get_field(data_entry, 2)
    if row_blob is None:
        raise ValueError("Topic row not found")
    encoded_payload_bytes = get_field(row_blob, 1)
    if encoded_payload_bytes is None:
        raise ValueError("Topic row value not found")
    sentinel_key = sentinel_key_bytes.decode("utf-8")
    if sentinel_key == "authStateWithContextSentinelKey" and encoded_payload_bytes.lstrip().startswith(b"{"):
        # IDE stores this context as inline JSON alongside Base64 protobuf rows.
        json.loads(encoded_payload_bytes.decode("utf-8"), parse_constant=_reject_nonstandard_json_constant)
        return sentinel_key, encoded_payload_bytes
    payload = base64.b64decode(encoded_payload_bytes.decode("ascii"), validate=True)
    return sentinel_key, payload


def decode_unified_state_topic_entries(topic_blob: bytes) -> list[tuple[str, bytes]]:
    """Decode entries from a unified state topic blob.

    Note: ``authStateWithContextSentinelKey`` may carry validated raw UTF-8 JSON bytes
    rather than base64-decoded protobuf bytes; callers must not feed it back into
    ``create_unified_topic_entry`` directly.
    """
    entries: list[tuple[str, bytes]] = []
    offset = 0
    while offset < len(topic_blob):
        field_start = offset
        tag, next_offset = read_varint(topic_blob, offset)
        wire_type = tag & 7
        current_field = tag >> 3
        field_end = skip_field(topic_blob, next_offset, wire_type)

        if current_field == 1 and wire_type == 2:
            length, data_start = read_varint(topic_blob, next_offset)
            data_entry = topic_blob[data_start : data_start + length]
            entries.append(_decode_topic_data_entry(data_entry))

        offset = field_end
        if offset <= field_start:
            raise ValueError("Failed to advance while decoding unified topic entries")
    return entries


def remove_unified_topic_entry(topic_blob: bytes, target_sentinel_key: str) -> bytes:
    chunks: list[bytes] = []
    offset = 0
    while offset < len(topic_blob):
        field_start = offset
        tag, next_offset = read_varint(topic_blob, offset)
        wire_type = tag & 7
        current_field = tag >> 3
        field_end = skip_field(topic_blob, next_offset, wire_type)
        should_remove = False
        if current_field == 1 and wire_type == 2:
            length, data_start = read_varint(topic_blob, next_offset)
            data_entry = topic_blob[data_start : data_start + length]
            key_bytes = get_field(data_entry, 1)
            if key_bytes is not None and key_bytes.decode("utf-8", errors="replace") == target_sentinel_key:
                should_remove = True
        if not should_remove:
            chunks.append(topic_blob[field_start:field_end])
        offset = field_end
    return b"".join(chunks)


def replace_unified_topic_entry(topic_blob: bytes, sentinel_key: str, payload: bytes) -> bytes:
    return remove_unified_topic_entry(topic_blob, sentinel_key) + create_unified_topic_entry(
        sentinel_key, payload
    )


def create_minimal_user_status_payload(email: str) -> bytes:
    return encode_string_field(3, email) + encode_string_field(7, email)


def create_string_value_payload(value: str) -> bytes:
    return encode_string_field(3, value)
