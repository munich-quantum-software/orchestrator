# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Run the matchgate-shadow H2 experiment with MQT Core and a QDMI device."""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parent / "upstream/examples/hybrid_quantum_algorithms/Quantum_Monte_Carlo_Chemistry"),
)

from mqt.core.mlir import CompilationOptions
from mqt.core.plugins.pennylane import DDSIMDevice, QDMIDevice
from mqt.core.qdmi import builtin_driver

from allocated_device import resolve_device

DEFAULT_DEVICE_ID = "mqt.ddsim.default"
WORKLOADS = {
    "smoke": {"shadows": 4, "shots": 16, "walkers": 4, "quantum_steps": 3, "classical_steps": 3},
    "default": {"shadows": 128, "shots": 100, "walkers": 4, "quantum_steps": 8, "classical_steps": 8},
    "full": {"shadows": 4000, "shots": 100, "walkers": 1440, "quantum_steps": 100, "classical_steps": 600},
}


def shadow_device(device_id: str, seed: int) -> QDMIDevice:
    """Open the selected device for four-wire shadows with seeded compilation.

    Returns:
        Core's PennyLane device, compiling for and executing on the same QDMI device.
    """
    options = CompilationOptions(seed=seed)
    if device_id == DEFAULT_DEVICE_ID:
        return DDSIMDevice(wires=4, seed=seed, compile_options=options)
    return QDMIDevice(device_id, wires=4, compile_options=options)


def measure(args: argparse.Namespace) -> None:
    """Sample the trial-state shadows on the allocated device and save them.

    Raises:
        ValueError: If the returned shadows, permutations or shot totals are incomplete.
    """
    workload = WORKLOADS[args.workload]
    device_id = resolve_device(args.device, builtin_driver.registered_device_ids(), default=DEFAULT_DEVICE_ID)
    if device_id == DEFAULT_DEVICE_ID:
        os.environ.setdefault("MQT_CORE_DD_WORKER_BUDGET", os.environ.get("SLURM_CPUS_PER_TASK", "1"))
    os.environ["SEED"] = str(args.seed)  # Upstream seeds its single shadow-generation call from SEED.
    with ThreadPoolExecutor(max_workers=1) as pool:
        opening = pool.submit(shadow_device, device_id, args.seed)
        from afqmc.shadow_collection import run as collect_shadows  # ruff: ignore[import-outside-top-level] - Load the shadow code while connecting to the device.

        device = opening.result()
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        counts, permutations = collect_shadows(workload["shadows"], workload["shots"], device)
    finally:
        # Report each shared handle once, even when collection fails.
        entries = device.last_job.entries if device.last_job else ()
        for attempt in (a for entry in entries for a in entry.attempts):
            if attempt.handle is not None and attempt.program_index == 0:
                with suppress(Exception):
                    sys.stderr.write(f"QDMI job ID: {attempt.handle.id}\n")
    if (
        len(counts) != workload["shadows"]
        or len(permutations) != len(counts)
        or any(sum(snapshot.values()) != workload["shots"] for snapshot in counts)
    ):
        msg = "Incomplete shadow measurements or signed permutations"
        raise ValueError(msg)
    measurements = {
        "molecule": {"bond_length_angstrom": args.bond_length, "basis": "sto-3g", "trial_angle_radians": 0.12},
        "workload": {"name": args.workload, **workload},
        "device": device_id,
        "seed": args.seed,
        "qdmi_jobs": device.submitted_jobs,
        "output": counts,
        "Q_save": permutations,
    }
    path = args.output / "measurements.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(measurements) + "\n", encoding="utf-8")
    temporary.replace(path)


def main() -> None:
    """Prepare H2, measure its trial state, propagate walkers, and save results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage", choices=("all", "measure", "propagate"), default="all", help="Run the full workflow or one stage."
    )
    parser.add_argument("--device", help=f"QDMI device ID (allocated device in Slurm; locally {DEFAULT_DEVICE_ID}).")
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument(
        "--full", dest="workload", action="store_const", const="full", help="Use the upstream notebook workload."
    )
    workload.add_argument(
        "--smoke", dest="workload", action="store_const", const="smoke", help="Use a minimal integration workload."
    )
    parser.set_defaults(workload="default")
    parser.add_argument("--bond-length", type=float, default=0.75, help="H2 bond length in angstrom (STO-3G).")
    parser.add_argument(
        "--seed",
        type=int,
        default=7,
        help="Seed for preparation, sampling and MPI walkers (default 7). Local walkers use OS entropy.",
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="Local AFQMC worker processes (default: 1; ignored with MPI)."
    )
    parser.add_argument("--mpi", action="store_true", help="Distribute propagation over the launched MPI ranks.")
    parser.add_argument(
        "--checkpoints",
        type=Path,
        help="With --mpi: directory shared by all ranks in which walkers save their state and continue from it.",
    )
    parser.add_argument("--output", type=Path, default=Path("results"), help="Output directory (default: results).")
    args = parser.parse_args()
    if not math.isfinite(args.bond_length) or args.bond_length <= 0:
        parser.error("--bond-length must be positive and finite")
    if args.workers < 1 or args.seed not in range(2**32):
        parser.error("--workers must be positive and --seed must be an unsigned 32-bit integer")
    if args.mpi and args.stage != "propagate":
        parser.error("--mpi requires --stage propagate")
    if args.checkpoints and not args.mpi:
        parser.error("--checkpoints requires --mpi")

    if args.stage in {"all", "measure"}:
        measure(args)
    if args.stage == "measure":
        return

    from qmc import mpi_afqmc, propagate  # ruff: ignore[import-outside-top-level] - Keep propagation off the measurement path.

    if args.mpi:
        from mpi4py import MPI  # ruff: ignore[import-outside-top-level] - Only the distributed stage initializes MPI.

        if MPI.COMM_WORLD.rank != 0:
            mpi_afqmc(MPI.COMM_WORLD)
            return
        propagate(args, MPI.COMM_WORLD)
    else:
        propagate(args)


if __name__ == "__main__":
    mp.set_start_method("spawn")
    main()
