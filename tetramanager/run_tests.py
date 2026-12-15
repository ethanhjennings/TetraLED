"""Unified test runner executing both `test_smoke.py` and all unit/integration tests under `tests/`."""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_smoke
from tests import (
    test_ddp_and_effects,
    test_e2e_wire_sim,
    test_engine_modules,
    test_jobs_media_and_sync,
    test_reliability_and_hil,
    test_sequencer_and_sandbox,
    test_ws_rpc_and_api_integration,
)


def main() -> None:
    t0 = time.perf_counter()
    print("=== Running Smoke Suite (test_smoke.py) ===")
    smoke_fns = [
        fn for name, fn in sorted(vars(test_smoke).items())
        if name.startswith("test_") and callable(fn)
    ]
    for fn in smoke_fns:
        fn()
    print(f"Smoke suite passed ({len(smoke_fns)} tests)\n")

    print("=== Running Unit & Integration Suite (tests/) ===")
    suites = (
        test_ddp_and_effects,
        test_engine_modules,
        test_sequencer_and_sandbox,
        test_ws_rpc_and_api_integration,
        test_jobs_media_and_sync,
        test_reliability_and_hil,
        test_e2e_wire_sim,
    )
    unit_count = 0
    for mod in suites:
        mod_fns = [
            fn for name, fn in sorted(vars(mod).items())
            if name.startswith("test_") and callable(fn)
        ]
        for fn in mod_fns:
            fn()
            unit_count += 1
        print(f"  {mod.__name__} OK ({len(mod_fns)} tests)")

    elapsed = time.perf_counter() - t0
    print(f"\nALL {len(smoke_fns) + unit_count} TESTS PASSED in {elapsed:.2f}s")


if __name__ == "__main__":
    main()
