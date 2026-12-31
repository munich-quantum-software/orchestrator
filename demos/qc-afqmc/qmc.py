# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Walker execution using Amazon Braket AFQMC."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import time
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from afqmc.qmc.classical import classical_afqmc, full_imag_time_evolution, imag_time_propogator
from afqmc.qmc.quantum_shadow import cqa_afqmc, cqa_imag_time_evolution, cqa_imag_time_propogator
from afqmc.trial_wavefunction.quantum_ovlp import QTrial
from afqmc.trial_wavefunction.single_slater import SingleSlater
from afqmc.utils.chemical_preparation import chemistry_preparation
from afqmc.utils.shadow import shadow_from_json
from matplotlib.figure import Figure
from pyscf import fci, gto, lib

if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator

    from afqmc.utils.chemical_preparation import ChemicalProperties
    from mpi4py.MPI import Comm


DTAU = 0.005


def local_afqmc(
    num_walkers: int,
    num_steps: int,
    dtau: float,
    trial: QTrial | SingleSlater,
    psi0: np.ndarray,
    *,
    prop: ChemicalProperties | None = None,
    workers: int = 1,
) -> tuple[np.ndarray, np.ndarray]:
    """Run upstream full trajectories with independent OS-entropy initialization.

    Supply ``prop`` for classical propagation. ``workers`` bounds the upstream
    process pool; each trajectory initializes its own random stream.

    Returns:
        Per-walker energies and pre-step weights.
    """
    if prop is None:
        return cqa_afqmc(num_walkers, num_steps, dtau, trial, psi0, max_pool=workers)
    return classical_afqmc(num_walkers, num_steps, dtau, trial, prop, max_pool=workers)


def mpi_afqmc(
    comm: Comm,
    inputs: tuple[int, int, int, float, QTrial, SingleSlater, ChemicalProperties, np.ndarray] | None = None,
    *,
    walker_seed: int | None = None,
    checkpoints: Path | None = None,
    checkpoint_tag: str = "",
    checkpoint_seconds: float = 600.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Run upstream full trajectories for this rank's share of the walkers.

    Rank zero supplies ``inputs`` as walker count, quantum steps, classical
    steps, time step, quantum trial, classical trial, chemical properties, and
    initial walker; the other ranks pass only ``comm``. When supplied, the
    root's walker seed selects deterministic streams by ensemble and global walker
    index, so the result does not depend on the number of ranks. A seeded walker
    whose weight turns negative or non-finite stops, and its later weights are
    NaN: the other walkers finish and the caller decides what to do.

    With ``checkpoints``, the root's directory on a file system all ranks share,
    every seeded walker saves its state there each ``checkpoint_seconds`` and when
    it ends. A later call with the same ``checkpoint_tag``, seed and step counts
    continues each walker after its last saved step and draws the numbers it would
    have drawn without the stop, also with another number of ranks. Rank zero
    prints its own progress at every save.

    Returns:
        Quantum energies/weights and classical energies/weights on rank zero,
        each with shape ``(num_walkers, steps)``; None on the other ranks.

    Raises:
        ValueError: If checkpoints are requested without a walker seed.
    """
    timing_path = os.environ.get("AFQMC_WALKER_TIMINGS")
    trace_root = bool(timing_path) and comm.rank == 0
    if trace_root:
        broadcast_utc = time.time_ns()
        broadcast_start = time.perf_counter_ns()
    if comm.rank == 0 and checkpoints is not None:
        if walker_seed is None:
            msg = "Checkpoints need a walker seed: an unseeded walker cannot draw the same numbers again."
            raise ValueError(msg)
        checkpoints.mkdir(parents=True, exist_ok=True)
        sys.stdout.write(f"Walker checkpoints every {checkpoint_seconds:g} s in {checkpoints}\n")
        sys.stdout.flush()
    saving = None if checkpoints is None else (str(checkpoints), checkpoint_tag, checkpoint_seconds)
    inputs, walker_seed, saving = comm.bcast((inputs, walker_seed, saving), root=0)
    if trace_root:
        broadcast_elapsed = time.perf_counter_ns() - broadcast_start
    num_walkers, quantum_steps, classical_steps, dtau, quantum_trial, classical_trial, prop, psi0 = inputs
    count = len(range(comm.rank, num_walkers, comm.size))
    classical_shift = classical_trial.compute_trial_energy(prop)
    samples: list[dict[str, int | str]] = []
    # What earlier calls spent on the walker in hand: wall time, CPU time, number of calls.
    earlier = [0, 0, 0]

    def walkers(ensemble: str) -> Iterator[int]:
        if not timing_path:
            yield from range(count)
            return
        for local_index in range(count):
            utc = time.time_ns()
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            yield local_index
            sample = {
                "ensemble": ensemble,
                "rank_local_index": local_index,
                "walker_id": comm.rank + local_index * comm.size,
                "start_unix_ns": utc,
                "elapsed_ns": time.perf_counter_ns() - start,
                "process_cpu_ns": time.process_time_ns() - cpu,
            }
            if saving:
                # The three values above cover this call only. A walker that an earlier,
                # interrupted call started or finished took these in addition.
                sample |= dict(
                    zip(("earlier_elapsed_ns", "earlier_process_cpu_ns", "earlier_calls"), earlier, strict=True)
                )
            samples.append(sample)

    def checkpoint_file(ensemble: int, index: int) -> Path:
        return Path(saving[0]) / f"{('shadow', 'classical')[ensemble]}-{index:06d}.npz"

    def restore(ensemble: int, index: int, steps: int) -> dict[str, np.ndarray] | None:
        """Load a walker's checkpoint.

        Returns:
            The saved arrays, or None when the walker has no checkpoint that can be read.

        Raises:
            ValueError: If the checkpoint belongs to other measurements or settings.
        """
        path = checkpoint_file(ensemble, index)
        if not path.is_file():
            return None
        try:
            with np.load(path) as archive:
                saved = dict(archive)
            belongs = str(saved["belongs_to"])
        except (OSError, ValueError, KeyError, EOFError) as error:
            # Files are replaced whole, so this should not happen; one walker starts again.
            sys.stderr.write(f"Unreadable walker checkpoint {path} ({error}); this walker starts again\n")
            return None
        expected = json.dumps([saving[1], walker_seed, ensemble, index, steps, dtau])
        if belongs != expected:
            msg = (
                f"{path} belongs to another propagation ({belongs}, expected {expected}). "
                "Remove the checkpoint directory to start again."
            )
            raise ValueError(msg)
        return saved

    def save(ensemble: int, index: int, steps: int, **state: object) -> None:
        """Replace a walker's checkpoint in one step, so a stop never leaves half a file."""
        path = checkpoint_file(ensemble, index)
        scratch = path.with_name(f"{path.name}.rank-{comm.rank}.tmp")
        # ruff: ignore[numpy-legacy-random] - The upstream step kernels draw from this RNG.
        _, keys, position, has_gauss, cached_gaussian = np.random.get_state()
        with scratch.open("wb") as stream:
            np.savez(
                stream,
                belongs_to=json.dumps([saving[1], walker_seed, ensemble, index, steps, dtau]),
                rng_keys=keys,
                rng_position=position,
                rng_has_gauss=has_gauss,
                rng_cached_gaussian=cached_gaussian,
                # Read by study/propagation_progress.py only.
                host=socket.gethostname(),
                rank=comm.rank,
                ranks=comm.size,
                **state,
            )
        scratch.replace(path)

    def seeded_trajectory(ensemble: int, local_index: int) -> tuple[np.ndarray, np.ndarray]:
        # Upstream full-trajectory wrappers reseed from OS entropy on entry.
        index = comm.rank + local_index * comm.size
        seed_words = np.random.SeedSequence([walker_seed, ensemble, index]).generate_state(4)
        np.random.seed(seed_words)  # ruff: ignore[numpy-legacy-random] - Both upstream step kernels draw from this RNG.
        steps = quantum_steps if ensemble == 0 else classical_steps
        energies = np.zeros(steps, dtype=complex)
        weights = np.zeros(steps)
        walker, weight = psi0.copy(), 1.0
        first_step = 0
        earlier[:] = 0, 0, 0
        saved = restore(ensemble, index, steps) if saving else None
        if saved is not None:
            energies, weights = saved["energies"], saved["weights"]
            earlier[:] = int(saved["elapsed_ns"]), int(saved["process_cpu_ns"]), int(saved["calls"])
            if comm.rank == 0:
                state = f"continues at step {int(saved['next_step']) + 1} of {steps}"
                if saved["done"]:
                    state = "is finished"
                sys.stdout.write(
                    f"Rank 0: {('shadow', 'classical')[ensemble]} walker {local_index + 1} of {count} {state} "
                    f"from its checkpoint ({earlier[0] / 3.6e12:.2f} h so far)\n"
                )
                sys.stdout.flush()
            if saved["done"]:
                return energies, weights
            walker, weight, first_step = saved["walker"], float(saved["weight"]), int(saved["next_step"])
            np.random.set_state((  # ruff: ignore[numpy-legacy-random] - The upstream kernels draw from this RNG.
                "MT19937",
                saved["rng_keys"],
                int(saved["rng_position"]),
                int(saved["rng_has_gauss"]),
                float(saved["rng_cached_gaussian"]),
            ))
        began, began_cpu = time.perf_counter_ns(), time.process_time_ns()
        last_save = time.monotonic()

        def keep(next_step: int, *, done: bool) -> None:
            elapsed = earlier[0] + time.perf_counter_ns() - began
            save(
                ensemble,
                index,
                steps,
                energies=energies,
                weights=weights,
                walker=walker,
                weight=weight,
                next_step=next_step,
                done=done,
                elapsed_ns=elapsed,
                process_cpu_ns=earlier[1] + time.process_time_ns() - began_cpu,
                calls=earlier[2] + 1,
            )
            if comm.rank == 0:
                name = ("shadow", "classical")[ensemble]
                left = "" if done else f", about {elapsed / next_step * (steps - next_step) / 3.6e12:.1f} h left"
                sys.stdout.write(
                    f"Rank 0: {name} walker {local_index + 1} of {count}, "
                    f"{'finished' if done else f'step {next_step} of {steps}'} "
                    f"after {elapsed / 3.6e12:.2f} h{left}\n"
                )
                sys.stdout.flush()

        for step in range(first_step, steps):
            weights[step] = weight
            if ensemble == 0:
                energy, walker, weight = cqa_imag_time_propogator(
                    dtau, quantum_trial, walker, weight, quantum_trial.E_shift
                )
            else:
                energy, walker, weight = imag_time_propogator(
                    dtau, classical_trial, walker, weight, prop, float(classical_shift.real)
                )
            energies[step] = energy
            if not np.isfinite(weight) or weight < 0:
                # Stopping here would end every rank and lose a day of propagation. Mark the rest
                # of this walker instead: the caller saves all walkers and then rejects the run.
                sys.stderr.write(f"Invalid weight for walker {index} of ensemble {ensemble} at step {step}\n")
                weights[step + 1 :] = np.nan
                break
            if weight == 0:
                break
            if saving and time.monotonic() - last_save >= saving[2]:
                keep(step + 1, done=False)
                last_save = time.monotonic()
        if saving:
            keep(steps, done=True)
        return energies, weights

    trajectories = (
        [
            cqa_imag_time_evolution(quantum_steps, dtau, quantum_trial, quantum_trial.E_shift, psi0, 1.0)
            if walker_seed is None
            else seeded_trajectory(0, i)
            for i in walkers("shadow")
        ],
        [
            full_imag_time_evolution(
                classical_steps, dtau, classical_trial, prop, classical_shift, classical_trial.psi0, 1.0
            )
            if walker_seed is None
            else seeded_trajectory(1, i)
            for i in walkers("classical")
        ],
    )
    rank_timing = {"rank": comm.rank, "host": socket.gethostname(), "samples": samples} if timing_path else None
    if trace_root:
        gather_utc = time.time_ns()
        gather_start = time.perf_counter_ns()
    gathered = comm.gather((trajectories, rank_timing), root=0)
    if trace_root:
        gather_elapsed = time.perf_counter_ns() - gather_start
        gathered[0][1]["collectives"] = [
            {"name": "comm.bcast()", "start_unix_ns": broadcast_utc, "elapsed_ns": broadcast_elapsed},
            {"name": "comm.gather()", "start_unix_ns": gather_utc, "elapsed_ns": gather_elapsed},
        ]
    if comm.rank != 0:
        return None
    if timing_path:
        Path(timing_path).write_text(json.dumps([timing for _, timing in gathered]) + "\n", encoding="utf-8")
    arrays = []
    for ensemble in range(2):
        energies, weights = zip(*(trajectory for rank, _ in gathered for trajectory in rank[ensemble]), strict=True)
        e, w = np.array(energies), np.array(weights)
        if walker_seed is not None:
            order = np.argsort([i for rank in range(comm.size) for i in range(rank, num_walkers, comm.size)])
            e, w = e[order], w[order]
        arrays.extend((e, w))
    return tuple(arrays)


def propagate(args: argparse.Namespace, comm: Comm | None = None) -> None:
    """Reconstruct the trial from saved shadows, propagate walkers, and save results.

    Raises:
        ValueError: If the reconstructed H₃⁺ chemistry differs from the measurement.
    """
    start_unix_ns = time.time_ns()
    start = time.perf_counter_ns()
    saved_measurements = (args.output / "measurements.json").read_bytes()
    measurements = json.loads(saved_measurements)
    molecule, workload = measurements["molecule"], measurements["workload"]
    num_walkers, quantum_steps, classical_steps = (
        workload[key] for key in ("walkers", "quantum_steps", "classical_steps")
    )
    lib.num_threads(1)
    shadow = shadow_from_json(measurements["output"], measurements["Q_save"])
    is_h3plus = molecule.get("molecule") == "H3+"
    if is_h3plus:
        from afqmc.h3plus import build_chemistry  # ruff: ignore[import-outside-top-level] - H₃⁺ only.

        prop, rebuilt = build_chemistry(mo_coeff=molecule["mo_coeff"])
        for key in (
            "basis",
            "geometry_angstrom",
            "active_orbitals_1based",
            "active_electrons",
            "num_qubits",
            "mo_coeff_sha256",
        ):
            if molecule[key] != rebuilt[key]:
                msg = f"H3+ measurement chemistry differs at {key}"
                raise ValueError(msg)
        hf_energy, fci_energy = rebuilt["hartree_fock_energy_hartree"], rebuilt["reference_energy_hartree"]
    else:
        mol = gto.M(
            atom=f"H 0 0 0; H 0 0 {molecule['bond_length_angstrom']}",
            basis=molecule["basis"],
            unit="Angstrom",
            verbose=0,
        )
        hf = mol.RHF().run()
        assert hf.converged, "Hartree-Fock did not converge."
        hf_energy = hf.e_tot
        fci_energy, _ = fci.FCI(hf).kernel()
        prop = chemistry_preparation(mol, hf)
    assert np.isfinite(fci_energy)
    assert fci_energy <= hf_energy + 1e-8, "FCI reference exceeds the variational Hartree-Fock energy."
    psi0 = np.eye(2 * prop.nbasis, prop.nup + prop.ndown)
    quantum_trial = QTrial(prop, shadow)
    classical_trial = SingleSlater(prop, psi0)

    prepared = time.perf_counter_ns()
    if comm is not None:
        workers = comm.size
        results = mpi_afqmc(
            comm,
            (num_walkers, quantum_steps, classical_steps, DTAU, quantum_trial, classical_trial, prop, psi0),
            walker_seed=measurements["seed"],
            # A checkpoint continues only the propagation of these very measurements.
            checkpoints=args.checkpoints,
            checkpoint_tag=hashlib.sha256(saved_measurements).hexdigest(),
        )
        assert results is not None
        quantum_local, quantum_weights, classical_local, classical_weights = results
        # Keep the walkers before any check below can discard hours of propagation.
        np.savez_compressed(
            args.output / "walkers.npz",
            quantum_local_energies=quantum_local,
            quantum_weights=quantum_weights,
            classical_local_energies=classical_local,
            classical_weights=classical_weights,
        )
    else:
        workers = min(args.workers, num_walkers)
        quantum_local, quantum_weights = local_afqmc(
            num_walkers, quantum_steps, DTAU, quantum_trial, psi0, workers=workers
        )
        classical_local, classical_weights = local_afqmc(
            num_walkers, classical_steps, DTAU, classical_trial, classical_trial.psi0, prop=prop, workers=workers
        )

    propagated = time.perf_counter_ns()
    for energies, weights, steps in (
        (quantum_local, quantum_weights, quantum_steps),
        (classical_local, classical_weights, classical_steps),
    ):
        assert energies.shape == weights.shape == (num_walkers, steps)
        assert np.isfinite(energies).all(), "AFQMC produced non-finite local energies."
        assert np.isfinite(weights).all()
        assert (weights >= 0).all()
        assert (weights.sum(axis=0) > 0).all(), "All walkers lost their weight."
    quantum_energy = np.real(np.average(quantum_local, weights=quantum_weights, axis=0))
    classical_energy = np.real(np.average(classical_local, weights=classical_weights, axis=0))
    quantum_time = DTAU * np.arange(quantum_steps)
    classical_time = DTAU * np.arange(classical_steps)
    if workload["name"] == "smoke":
        # A loose small-system sanity bound, not a confidence interval or convergence claim.
        assert abs(quantum_energy[-1] - fci_energy) < 0.25
        assert abs(classical_energy[-1] - fci_energy) < 0.25

    np.savez_compressed(
        args.output / "results.npz",
        quantum_local_energies=quantum_local,
        quantum_weights=quantum_weights,
        quantum_energy=quantum_energy,
        quantum_time=quantum_time,
        classical_local_energies=classical_local,
        classical_weights=classical_weights,
        classical_energy=classical_energy,
        classical_time=classical_time,
        **{f"shadow_{key}": value for key, value in shadow.items()},
    )
    summary = {
        "molecule": molecule,
        "workload": workload,
        "device": measurements["device"],
        "seed": measurements["seed"],
        "qdmi_jobs": measurements["qdmi_jobs"],
        "dtau": DTAU,
        "workers": workers,
        "hartree_fock_energy": float(hf_energy),
        "fci_energy": float(fci_energy),
        "final_quantum_energy": float(quantum_energy[-1]),
        "final_classical_energy": float(classical_energy[-1]),
        "versions": {name: version(name) for name in ("mqt-core", "pennylane", "pyscf")},
    }
    if comm is not None:
        summary["walker_seed"] = measurements["seed"]
        summary["walker_rng"] = (
            "np.random.seed(SeedSequence([walker_seed, ensemble, walker_id]).generate_state(4)); shadow=0 classical=1"
        )
    if "upstream_revision" in measurements:
        summary["upstream_revision"] = measurements["upstream_revision"]
    if os.environ.get("AFQMC_WALKER_TIMINGS"):
        summary["propagation_start_unix_ns"] = start_unix_ns
        summary["rank_zero_elapsed_ns"] = {
            "load_shadows_chemistry_and_trials": prepared - start,
            "propagation_call_including_collectives": propagated - prepared,
            "validation_reduction_and_save_arrays": time.perf_counter_ns() - propagated,
        }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    figure = Figure(figsize=(7, 4))
    axis = figure.subplots()
    axis.plot(quantum_time, quantum_energy, ".-", label="Quantum-assisted AFQMC")
    axis.plot(classical_time, classical_energy, ".-", label="Classical AFQMC")
    axis.axhline(fci_energy, color="black", linestyle="--", label="FCI")
    axis.axhline(hf_energy, color="gray", linestyle=":", label="Hartree-Fock")
    axis.set(
        xlabel="Imaginary time (1/hartree)",
        ylabel="Energy (hartree)",
        title=f"{molecule.get('molecule', 'H2')} matchgate-shadow AFQMC",
    )
    axis.legend()
    figure.tight_layout()
    figure.savefig(args.output / "energies.png", dpi=160)
