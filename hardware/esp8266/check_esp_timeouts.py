import re
import sys


def _skip_comment_or_string(content: str, idx: int) -> int | None:
    length = len(content)
    ch = content[idx]
    nxt = content[idx + 1] if idx + 1 < length else ""
    if ch == "/" and nxt == "/":
        nl = content.find("\n", idx + 2)
        return length if nl == -1 else nl + 1
    if ch == "/" and nxt == "*":
        end_c = content.find("*/", idx + 2)
        return length if end_c == -1 else end_c + 2
    if ch in ('"', "'"):
        quote = ch
        pos = idx + 1
        while pos < length:
            if content[pos] == "\\":
                pos += 2
                continue
            if content[pos] == quote:
                return pos + 1
            pos += 1
        return length
    return None


def _extract_function_body(content: str, func_name: str) -> str | None:
    match = re.search(rf"\bvoid\s+{re.escape(func_name)}\s*\([^)]*\)\s*\{{", content)
    if not match:
        return None
    start = match.end()
    depth = 1
    idx = start
    length = len(content)
    while idx < length and depth > 0:
        skipped = _skip_comment_or_string(content, idx)
        if skipped is not None:
            idx = skipped
            continue
        if content[idx] == "{":
            depth += 1
        elif content[idx] == "}":
            depth -= 1
        idx += 1
    if depth != 0:
        return None
    return content[start : idx - 1]


def check_timeouts(file_path):
    with open(file_path, encoding="utf-8") as f:
        content = f.read()

    body = _extract_function_body(content, "connectMqtt")
    if body is None:
        print("ERROR: connectMqtt() function body not found")
        sys.exit(1)

    stop_pos = body.find("secureClient.stop();")
    timeout_pos = body.find("secureClient.setTimeout(3000);")
    connect_pos = body.find("mqtt.connect(")

    if stop_pos == -1:
        print("ERROR: secureClient.stop() not found inside connectMqtt()")
        sys.exit(1)

    if timeout_pos == -1:
        print("ERROR: secureClient.setTimeout(3000); not found inside connectMqtt()")
        sys.exit(1)

    if connect_pos == -1:
        print("ERROR: mqtt.connect( not found inside connectMqtt()")
        sys.exit(1)

    if not (stop_pos < timeout_pos < connect_pos):
        print(f"ERROR: Invalid call order inside connectMqtt(). stop={stop_pos}, timeout={timeout_pos}, connect={connect_pos}")
        sys.exit(1)

    print("Static check PASSED: secureClient.setTimeout(3000) is correctly placed between stop() and connect() inside connectMqtt().")
    sys.exit(0)


if __name__ == "__main__":
    check_timeouts(sys.argv[1])
