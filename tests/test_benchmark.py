"""Check the repository benchmark tool without imposing timing thresholds."""

import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("numpy")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/benchmark.py"
spec = importlib.util.spec_from_file_location("frame_benchmark", SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def run_benchmark(tmp_path, *arguments):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--backend",
            "host",
            "--width",
            "8",
            "--height",
            "4",
            "--iterations",
            "2",
            "--repeats",
            "2",
            *arguments,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_saved_host_run_and_comparison(tmp_path):
    before, after = tmp_path / "runs/before.json", tmp_path / "runs/after.json"
    result = run_benchmark(tmp_path, "--output", str(before))
    assert result.returncode == 0, result.stderr
    baseline = json.loads(before.read_text())
    assert baseline["environment"] == {}
    assert (baseline["width"], baseline["height"]) == (8, 4)
    assert {row["name"] for row in baseline["results"]} == {"host/upload", "host/download", "host/download-reuse"}
    for row in baseline["results"]:
        assert math.isfinite(row["ms"]) and row["ms"] > 0
        assert row["peak_mib"] >= 0
        assert len(row["samples_ms"]) == 2
    baseline["environment"] = {"device": "private-device"}
    before.write_text(json.dumps(baseline))
    result = run_benchmark(tmp_path, "--compare", str(before), "--output", str(after))
    assert result.returncode == 0, result.stderr
    assert "private-device" not in after.read_text() + result.stdout
    report = json.loads(after.read_text())
    assert report["comparison_warnings"] == []
    assert len(report["comparison"]) == 3
    assert all(math.isfinite(row["speedup"]) and row["speedup"] > 0 for row in report["comparison"])


@pytest.mark.metal
def test_metal_run_separates_async_submission_from_completion(tmp_path):
    import Metal

    if Metal.MTLCreateSystemDefaultDevice() is None:
        pytest.skip("A Metal device is required")
    path = tmp_path / "metal.json"
    result = run_benchmark(tmp_path, "--backend", "metal", "--output", str(path))
    assert result.returncode == 0, result.stderr
    rows = {row["name"] for row in json.loads(path.read_text())["results"]}
    assert "metal/publish-default" in rows
    assert "metal/publish-complete" in rows
    assert "metal/publish-async-submission" in rows
    assert "metal/publish-submission" not in rows
    for fmt in ("rgba", "bgra"):
        assert f"metal/upload-publish-{fmt}-sync" in rows
        assert f"metal/upload-publish-{fmt}-double" in rows


@pytest.mark.parametrize("include_finish,expected_ms", [(False, 1), (True, 3)])
def test_batch_timing_can_include_final_gpu_wait(monkeypatch, include_finish, expected_ms):
    now = 0

    def operation():
        nonlocal now
        now += 1_000_000

    def finish():
        nonlocal now
        now += 4_000_000

    monkeypatch.setattr(benchmark.time, "perf_counter_ns", lambda: now)
    row = benchmark.measure("case", operation, iterations=2, repeats=1, finish=finish, include_finish=include_finish)
    assert row["ms"] == expected_ms


@pytest.mark.parametrize("depth", [1, 2])
def test_pipeline_waits_before_reuse_and_drains_partial_batches(monkeypatch, depth):
    busy = set()
    uploads = []
    server = Mock()
    server.command_queue.commandBuffer.side_effect = Mock

    def upload(image, texture):
        assert texture not in busy
        uploads.append(texture)

    def publish(texture, *, command_buffer, auto_commit):
        assert not auto_commit
        command_buffer.commit.side_effect = lambda: busy.add(texture)
        command_buffer.status.return_value = benchmark.Metal.MTLCommandBufferStatusCommitted
        command_buffer.waitUntilCompleted.side_effect = lambda: busy.remove(texture)
        command_buffer.error.return_value = None

    monkeypatch.setattr(benchmark.image_utils, "copy_image_to_mtl_texture", upload)
    server.publish_frame_texture.side_effect = publish
    benchmark.pipeline_case(server, object(), list(range(depth)), "case", {"iterations": 3, "repeats": 1})
    assert not busy
    assert uploads == [i % depth for i in range(7)]  # warmup, sample and allocation check


def test_failed_publish_still_drains_other_buffers():
    buffers = [Mock(), Mock()]
    for buffer in buffers:
        buffer.status.return_value = benchmark.Metal.MTLCommandBufferStatusCommitted
    buffers[0].error.return_value = "GPU timeout"
    buffers[1].error.return_value = None
    with pytest.raises(RuntimeError, match="GPU timeout"):
        benchmark.finish_publishes(buffers.copy())
    for buffer in buffers:
        buffer.waitUntilCompleted.assert_called_once_with()


def report(rows, *, device="Example GPU"):
    return {"schema_version": 1, "width": 8, "height": 4, "environment": {"device": device}, "results": rows}


def test_comparison_matches_names_and_marks_new_cases():
    previous = report([{"name": "download", "ms": 2, "peak_mib": 8}])
    current = report([{"name": "new", "ms": 1, "peak_mib": 0}, {"name": "download", "ms": 1, "peak_mib": 4}])
    comparisons, warnings = benchmark.compare_reports(current, previous)
    assert warnings == []
    assert comparisons[0]["previous_ms"] is None
    assert comparisons[0]["speedup"] is None
    assert comparisons[1]["speedup"] == 2
    assert comparisons[1]["previous_peak_mib"] == 8


def test_environment_differences_are_flagged():
    _, warnings = benchmark.compare_reports(report([], device="Other GPU"), report([]))
    assert len(warnings) == 1 and "Environment differs: device" in warnings[0]


@pytest.mark.parametrize("field,value", [("ms", 0), ("ms", -1), ("peak_mib", -1), ("peak_mib", None)])
def test_invalid_measurements_fail_cleanly(tmp_path, field, value):
    row = {"name": "host/upload", "ms": 1, "peak_mib": 0}
    row[field] = value
    path = tmp_path / "previous.json"
    path.write_text(json.dumps(report([row])))
    result = run_benchmark(tmp_path, "--compare", str(path))
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


def test_different_dimensions_fail_before_measurement(tmp_path):
    previous = report([])
    previous["width"] = 16
    path = tmp_path / "previous.json"
    path.write_text(json.dumps(previous))
    result = run_benchmark(tmp_path, "--compare", str(path))
    assert result.returncode == 2
    assert "different image dimensions" in result.stderr


@pytest.mark.parametrize("contents", ["not json", "{}", '{"schema_version": 2}'])
def test_invalid_reports_fail_cleanly(tmp_path, contents):
    path = tmp_path / "previous.json"
    path.write_text(contents)
    result = run_benchmark(tmp_path, "--compare", str(path))
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


def test_empty_images_are_rejected(tmp_path):
    result = run_benchmark(tmp_path, "--width", "0")
    assert result.returncode == 2
    assert "positive integer" in result.stderr
