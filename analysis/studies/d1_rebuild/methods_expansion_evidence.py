"""Stream candidate evidence as valid JSON without retaining every rejected row."""
from __future__ import annotations

import gzip
import io
import json
import os
from contextlib import contextmanager
from pathlib import Path

ARRAY_MARKER = ',"candidate_records":[\n'


@contextmanager
def candidate_writer(path: Path, header: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        with temporary.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                with io.TextIOWrapper(compressed, encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(header, allow_nan=False, separators=(",", ":"))[:-1] + ARRAY_MARKER)
                    first = True

                    def append(row):
                        nonlocal first
                        if not first:
                            handle.write(",\n")
                        json.dump(row, handle, allow_nan=False, separators=(",", ":"))
                        first = False

                    yield append
                    handle.write("\n]}\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def candidate_records(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        first = handle.readline()
        if first.endswith(ARRAY_MARKER):
            for line in handle:
                value = line.strip()
                if value == "]}":
                    break
                if value:
                    yield json.loads(value.removesuffix(","))
        else:
            content = json.loads(first + handle.read())
            yield from content["candidate_records"]


class _JSONReader:
    def __init__(self, handle):
        self.handle, self.buffer, self.position, self.eof = handle, "", 0, False
        self.decoder = json.JSONDecoder()

    def more(self):
        self.buffer = self.buffer[self.position:]
        self.position = 0
        text = self.handle.read(65536)
        self.eof = not text
        self.buffer += text

    def peek(self):
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position].isspace():
                self.position += 1
            if self.position < len(self.buffer):
                return self.buffer[self.position]
            if self.eof:
                raise EOFError("unexpected end of captured JSON")
            self.more()

    def expect(self, value):
        if self.peek() != value:
            raise ValueError(f"captured JSON does not contain expected {value!r}")
        self.position += 1

    def value(self):
        self.peek()
        while True:
            try:
                result, end = self.decoder.raw_decode(self.buffer, self.position)
            except json.JSONDecodeError:
                if self.eof:
                    raise
                self.more()
            else:
                if end == len(self.buffer) and not self.eof:
                    self.more()
                    continue
                self.position = end
                return result

    def array(self):
        self.expect("[")
        if self.peek() == "]":
            self.position += 1
            return
        while True:
            yield self.value()
            if self.peek() == "]":
                self.position += 1
                return
            self.expect(",")


def root_array(path: Path, field: str):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        reader = _JSONReader(handle)
        reader.expect("{")
        while reader.peek() != "}":
            key = reader.value()
            reader.expect(":")
            if key == field:
                for row in reader.array():
                    if not isinstance(row, dict):
                        raise ValueError(f"{field} capture row is not an object")
                    yield row
                return
            if reader.peek() == "[":
                for _ in reader.array():
                    pass
            else:
                reader.value()
            if reader.peek() == "}":
                break
            reader.expect(",")
        raise KeyError(f"captured JSON lacks root array {field}")


def capture_header(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        reader, result = _JSONReader(handle), {}
        reader.expect("{")
        while reader.peek() != "}":
            key = reader.value()
            reader.expect(":")
            if key in ("response_records", "trades", "positions"):
                return result
            result[key] = reader.value()
            if reader.peek() == "}":
                break
            reader.expect(",")
        return result
