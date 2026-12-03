"""Measure desktop interactions with synthetic models and disposable preferences."""
from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time
import tracemalloc


def summary(samples):
    ordered = sorted(samples)
    return {"median_ms": statistics.median(ordered),
            "p95_ms": ordered[min(len(ordered) - 1, int(len(ordered) * .95))],
            "samples": len(ordered), "samples_ms": samples}


def run(source: Path, count: int, samples: int):
    sys.path.insert(0, str(source))
    started = time.perf_counter()
    from cliproxy_config.gui import App
    from cliproxy_config.gateway import Gateway
    imported = time.perf_counter()
    rows = tuple({"id": f"gpt-fixture-{index:04}", "owned_by": "benchmark",
                  "codex": {"slug": f"gpt-fixture-{index:04}", "context_window": 272000,
                            "input_modalities": ["text", "image"],
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            "default_reasoning_level": "high"}}
                 for index in range(count))
    with tempfile.TemporaryDirectory(prefix="cliproxy-benchmark-") as temporary:
        root = Path(temporary)
        previous = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(root / "client")
        try:
            before_window = time.perf_counter()
            app = App(preferences_path=root / "preferences.json")
            app.withdraw()
            app.update_idletasks()
            window_ms = (time.perf_counter() - before_window) * 1000
            try:
                def measure(action):
                    values = []
                    for index in range(samples + 1):
                        start = time.perf_counter()
                        action(index)
                        app.update_idletasks()
                        elapsed = (time.perf_counter() - start) * 1000
                        if index:
                            values.append(elapsed)
                    return summary(values)

                source_render = measure(lambda _: (
                    app.selection.use_gateway(Gateway("https://fixture.invalid/v1", ("fixture-key",), tuple(list(rows)))),
                    app._render_models()))
                app._select_all(True)
                toggle = measure(lambda _: app._toggle(str(count // 2)))
                queries = ("gpt-fixture-0", "gpt-fixture-01", "gpt-fixture-019", "")
                search = measure(lambda index: app.search.set(queries[index % len(queries)]))
                app.search.set("")
                select_all = measure(lambda index: app._select_all(index % 2 == 0))
                app._select_all(True)
                payload = measure(lambda _: app._payload())
                saved = app._payload()
                node_load = measure(lambda _: app.selection.use_connection(saved))
                gc.collect()
                tracemalloc.start()
                try:
                    app.selection.use_gateway(Gateway("https://fixture.invalid/v1", ("fixture-key",), rows))
                    app._render_models()
                    app._select_all(True)
                    app.search.set("gpt-fixture-01")
                    app.search.set("")
                    gc.collect()
                    retained, peak = tracemalloc.get_traced_memory()
                    app.selection.clear()
                    app._render_models()
                    gc.collect()
                    after_clear, _ = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                return {"environment": {"python": platform.python_version(), "system": platform.system(),
                                        "architecture": platform.machine(), "models": count},
                        "startup": {"gui_import_ms": (imported - started) * 1000, "first_window_ms": window_ms},
                        "projection_memory": {"retained_python_bytes": retained, "peak_python_bytes": peak,
                                              "after_clear_python_bytes": after_clear},
                        "scenarios": {"replace_source": source_render, "toggle_one": toggle,
                                      "search_cycle": search, "select_all": select_all, "payload": payload,
                                      "node_load": node_load}}
            finally:
                app.destroy()
        finally:
            if previous is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--models", type=int, default=2048)
    parser.add_argument("--samples", type=int, default=21)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if not 1 <= options.models <= 2048 or options.samples < 3:
        parser.error("models must be 1..2048 and samples at least 3")
    result = run(options.source.resolve(), options.models, options.samples)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if options.output:
        options.output.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
