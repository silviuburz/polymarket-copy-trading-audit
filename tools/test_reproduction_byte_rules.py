import io
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("git") is None, reason="Git archive byte-rule check requires Git")
def test_archive_keeps_hashed_text_lf_and_compressed_inputs_binary(tmp_path):
    root = Path(__file__).resolve().parents[1]
    attrs = (root / ".gitattributes").read_text(encoding="utf-8")
    if "* text=auto eol=lf" not in attrs:
        pytest.skip("Standalone LF .gitattributes rule applies to the release repository")
    shutil.copyfile(root / ".gitattributes", tmp_path / ".gitattributes")
    text = b'{"value": 1}\n'
    binary = b"\x1f\x8b\x00\r\n\x00\n"
    (tmp_path / "input.json").write_bytes(text)
    (tmp_path / "input.json.gz").write_bytes(binary)

    def git(*args):
        return subprocess.run(
            ["git", "-c", "core.autocrlf=true", *args], cwd=tmp_path,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout

    git("init", "-q")
    git("add", ".gitattributes", "input.json", "input.json.gz")
    tree = git("write-tree").decode().strip()
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", tree))) as archive:
        assert archive.extractfile("input.json").read() == text
        assert archive.extractfile("input.json.gz").read() == binary
