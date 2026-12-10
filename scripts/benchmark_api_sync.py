"""Measure idle API synchronization using disposable synthetic profiles only."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time


def summary(values):
    ordered = sorted(values)
    return {"median_ms": statistics.median(ordered),
            "p95_ms": ordered[min(len(ordered) - 1, int(len(ordered) * .95))],
            "samples_ms": values}


def run(source, instances, settings, samples, iterations):
    sys.path.insert(0, str(source))
    from cliproxy_config import codex_api_runtime as runtime
    import tomlkit

    with tempfile.TemporaryDirectory(prefix="api-sync-benchmark-") as temporary:
        root = Path(temporary)
        base = root / "synthetic-original"
        base.mkdir()
        document = tomlkit.document()
        document.update(model="fixture-original", model_provider="openai", approval_policy="on-request")
        document["fixture_common"] = {"setting_" + str(index): "synthetic-value-" + str(index) for index in range(settings)}
        (base / "config.toml").write_text(tomlkit.dumps(document), encoding="utf-8")
        for name in runtime._SHARED:
            path = base / name
            if name in runtime._FILES:
                path.write_text("synthetic shared " + name, encoding="utf-8")
            else:
                path.mkdir()
        syncs = []
        for number in range(instances):
            support = root / ("synthetic-api-" + str(number))
            support.mkdir()
            sync = runtime.ProfileSync(support, base, support / "profile")
            if sync.initialize()["status"] != "ok":
                raise RuntimeError("Synthetic profile initialization failed")
            syncs.append(sync)
        for sync in syncs:
            if sync.sync_once()["status"] != "ok":
                raise RuntimeError("Synthetic profile warmup failed")

        parse_calls = 0
        original_parse = runtime.tomlkit.parse
        def counted_parse(*args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return original_parse(*args, **kwargs)
        runtime.tomlkit.parse = counted_parse
        wall_samples, cpu_samples = [], []
        try:
            for _ in range(samples):
                wall, cpu = time.perf_counter(), time.process_time()
                for _ in range(iterations):
                    for sync in syncs:
                        if sync.sync_once()["status"] != "ok":
                            raise RuntimeError("Synthetic idle synchronization failed")
                wall_samples.append((time.perf_counter() - wall) * 1000 / iterations)
                cpu_samples.append((time.process_time() - cpu) * 1000 / iterations)
        finally:
            runtime.tomlkit.parse = original_parse
        cached_bytes = [sum(len(raw) for raw in cache[0] if raw is not None)
                        for sync in syncs if (cache := getattr(sync, "_config_cache", None)) is not None]
        return {"scenario": "idle full sync cycle of all synthetic API instances",
                "environment": {"python": platform.python_version(), "system": platform.system(),
                                "architecture": platform.machine(), "instances": instances,
                                "common_settings": settings, "config_bytes": (base / "config.toml").stat().st_size,
                                "samples": samples, "iterations_per_sample": iterations,
                                "runtime_sha256": hashlib.sha256(Path(runtime.__file__).read_bytes()).hexdigest()},
                "wall_cycle": summary(wall_samples), "cpu_cycle": summary(cpu_samples),
                "toml_parse_calls": parse_calls, "sync_calls": samples * iterations * instances,
                "cached_config_bytes_total": sum(cached_bytes),
                "cached_config_bytes_largest_instance": max(cached_bytes, default=0),
                "all_statuses_ok": True, "temporary_profiles_removed_on_return": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--instances", type=int, default=3)
    parser.add_argument("--settings", type=int, default=128)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if not (1 <= options.instances <= 16 and 1 <= options.settings <= 4096
            and 3 <= options.samples <= 101 and 1 <= options.iterations <= 100):
        parser.error("instances=1..16, settings=1..4096, samples=3..101, iterations=1..100")
    result = run(options.source.resolve(), options.instances, options.settings, options.samples, options.iterations)
    content = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if options.output:
        options.output.write_text(content, encoding="utf-8")
    print(content, end="")


if __name__ == "__main__":
    main()
