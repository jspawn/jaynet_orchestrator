"""Exercise the Python snippet preamble with no site packages or GUI."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from runtime.eval_cases import parse_case
from runtime.eval_runner import _seed_project
from scripts.screenshot_pages import capture_finished_chat
from tools.code.chart import save_chart
from tools.code.run import _PREAMBLE

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("case_id", "name", "digest"), [
    ("vision-ocr-dense-grid", "inventory_scan.png",
     "6813a7aea3680da751180b0d1b06750ff06660bdeb03ac75e8e437785db398a2"),
    ("vision-ui-screenshot-triage", "dashboard.png",
     "d361f47abe2a206d517b2fd83668f06c1ce839f47e28b0a210ba012a76478d3f"),
])
def test_vision_inputs_match_original_seeds(tmp_path, case_id, name, digest):
    data = (ROOT / "evals" / f"{case_id}.yaml").read_text()
    case = parse_case(case_id, data, "builtin")
    assert "seed_code" not in case.project
    _, workspace, _ = _seed_project(str(tmp_path), case)
    assert hashlib.sha256((Path(workspace) / name).read_bytes()).hexdigest() == digest
    case.project["png_fixture"] = "../other.png"
    with pytest.raises(ValueError, match="unknown bundled PNG"):
        _seed_project(str(tmp_path), case)


def test_svg_without_site_packages(tmp_path):
    code = """
save_chart(['A & B', '<script>'], [-1, 2], title='Costs <demo>')
save_chart(['x', 'y'], [0, 0], kind='line', filename='trend.svg')
"""
    subprocess.run([sys.executable, "-I", "-S", "-"], input=_PREAMBLE + code, text=True,
                   env={**os.environ, "ORCH_EXEC_OUT": str(tmp_path), "ORCH_EXEC_WORK": str(tmp_path)},
                   check=True, timeout=10)
    chart = ElementTree.parse(tmp_path / "chart.svg").getroot()
    assert chart.findtext("{*}title") == "Costs <demo>"
    assert chart.find(".//{*}script") is None
    assert len(chart.findall(".//{*}rect")) == 3
    trend = ElementTree.parse(tmp_path / "trend.svg").getroot()
    assert trend.find(".//{*}polyline") is not None


def test_chart_rejects_bad_input_and_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_EXEC_OUT", str(tmp_path))
    for args in ({"filename": "../out.svg"}, {"filename": "plot.html"}, {"kind": "bad"}):
        with pytest.raises(ValueError):
            save_chart(["a"], [1], **args)
    for values in ([1, 2], [], [float("nan")], [float("inf")]):
        with pytest.raises(ValueError):
            save_chart(["a"], values)
    save_chart(["a"], [1])
    with pytest.raises(FileExistsError):
        save_chart(["a"], [2])


@pytest.mark.parametrize("height", [800, 940, 1100])
def test_hero_uses_viewport_or_clips_in_playwright(tmp_path, height):
    class Page:
        viewport_size = {"width": 1480, "height": height}

        def screenshot(self, *, path, clip=None):
            if clip:
                assert clip == {"x": 0, "y": 0, "width": 1480, "height": 940}
            frame = b"clip" if clip else b"frame"
            Path(path).write_bytes(frame)
            return frame

    capture_finished_chat(Page(), tmp_path)
    assert (tmp_path / "chat-run.png").read_bytes() == b"frame"
    assert (tmp_path / "chat-hero.png").read_bytes() == (b"clip" if height > 940 else b"frame")
