"""Run one measured pipeline stage: ``python -m creek_mcp.bench.pipeline``.

Spawned by :class:`creek_mcp.bench.pipeline.run.FreshProcessRunner`, once per
stage; not meant to be run by hand. The import lives inside the guard, as in
``creek_mcp/bench/__main__.py``, so this file has no importable side effect.
"""

if __name__ == "__main__":  # pragma: no cover - exercised via a spawned worker
    from creek_mcp.bench.pipeline.stage import worker_main

    raise SystemExit(worker_main())
