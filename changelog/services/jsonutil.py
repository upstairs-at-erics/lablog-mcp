"""JSON for the ingest hot path. orjson when the image has it, the stdlib otherwise."""

try:
    import orjson

    def loads(raw):
        return orjson.loads(raw)

    def dumps(data):
        return orjson.dumps(data)

except ImportError:  # pragma: no cover - the image and the test venv both install orjson
    import json

    def loads(raw):
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode()
        return json.loads(raw)

    def dumps(data):
        return json.dumps(data).encode()
