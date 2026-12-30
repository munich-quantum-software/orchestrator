# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Walker execution using Amazon Braket AFQMC."""

from __future__ import annotations

import json
from importlib.metadata import version
from typing import TYPE_CHECKING

import numpy as np
from afqmc.qmc.classical import classical_afqmc, full_imag_time_evolution
from afqmc.qmc.quantum_shadow import cqa_afqmc, cqa_imag_time_evolution
from afqmc.trial_wavefunction.quantum_ovlp import QTrial
from afqmc.trial_wavefunction.single_slater import SingleSlater
from afqmc.utils.chemical_preparation import chemistry_preparation
from afqmc.utils.shadow import shadow_from_json
from matplotlib.figure import Figure
from pyscf import fci, gto, lib

if TYPE_CHECKING:
    import argparse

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
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
    """Run upstream full trajectories for this rank's share of the walkers.

    Rank zero supplies ``inputs`` as walker count, quantum steps, classical
    steps, time step, quantum trial, classical trial, chemical properties, and
    initial walker; the other ranks pass only ``comm``. As in local execution,
    each trajectory seeds its own random stream from OS entropy.

    Returns:
        Quantum energies/weights and classical energies/weights on rank zero,
        each with shape ``(num_walkers, steps)``; None on the other ranks.
    """
    num_walkers, quantum_steps, classical_steps, dtau, quantum_trial, classical_trial, prop, psi0 = comm.bcast(
        inputs, root=0
    )
    count = len(range(comm.rank, num_walkers, comm.size))
    classical_shift = classical_trial.compute_trial_energy(prop)
    trajectories = (
        [
            cqa_imag_time_evolution(quantum_steps, dtau, quantum_trial, quantum_trial.E_shift, psi0, 1.0)
            for _ in range(count)
        ],
        [
            full_imag_time_evolution(
                classical_steps, dtau, classical_trial, prop, classical_shift, classical_trial.psi0, 1.0
            )
            for _ in range(count)
        ],
    )
    gathered = comm.gather(trajectories, root=0)
    if comm.rank != 0:
        return None
    arrays = []
    for ensemble in range(2):
        energies, weights = zip(*(trajectory for rank in gathered for trajectory in rank[ensemble]), strict=True)
        arrays.extend((np.array(energies), np.array(weights)))
    return tuple(arrays)


def propagate(args: argparse.Namespace, comm: Comm | None = None) -> None:
    """Reconstruct the trial from saved shadows, propagate walkers, and save results."""
    measurements = json.loads((args.output / "measurements.json").read_text(encoding="utf-8"))
    molecule, workload = measurements["molecule"], measurements["workload"]
    num_walkers, quantum_steps, classical_steps = (
        workload[key] for key in ("walkers", "quantum_steps", "classical_steps")
    )
    lib.num_threads(1)
    shadow = shadow_from_json(measurements["output"], measurements["Q_save"])
    mol = gto.M(
        atom=f"H 0 0 0; H 0 0 {molecule['bond_length_angstrom']}", basis=molecule["basis"], unit="Angstrom", verbose=0
    )
    hf = mol.RHF().run()
    assert hf.converged, "Hartree-Fock did not converge."
    fci_energy, _ = fci.FCI(hf).kernel()
    assert np.isfinite(fci_energy)
    assert fci_energy <= hf.e_tot + 1e-8, "FCI reference exceeds the variational Hartree-Fock energy."
    prop = chemistry_preparation(mol, hf)
    psi0 = np.eye(2 * prop.nbasis, prop.nup + prop.ndown)
    quantum_trial = QTrial(prop, shadow)
    classical_trial = SingleSlater(prop, psi0)

    if comm is not None:
        workers = comm.size
        results = mpi_afqmc(
            comm, (num_walkers, quantum_steps, classical_steps, DTAU, quantum_trial, classical_trial, prop, psi0)
        )
        assert results is not None
        quantum_local, quantum_weights, classical_local, classical_weights = results
    else:
        workers = min(args.workers, num_walkers)
        quantum_local, quantum_weights = local_afqmc(
            num_walkers, quantum_steps, DTAU, quantum_trial, psi0, workers=workers
        )
        classical_local, classical_weights = local_afqmc(
            num_walkers, classical_steps, DTAU, classical_trial, classical_trial.psi0, prop=prop, workers=workers
        )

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
        "hartree_fock_energy": float(hf.e_tot),
        "fci_energy": float(fci_energy),
        "final_quantum_energy": float(quantum_energy[-1]),
        "final_classical_energy": float(classical_energy[-1]),
        "versions": {name: version(name) for name in ("mqt-core", "pennylane", "pyscf")},
    }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    figure = Figure(figsize=(7, 4))
    axis = figure.subplots()
    axis.plot(quantum_time, quantum_energy, ".-", label="Quantum-assisted AFQMC")
    axis.plot(classical_time, classical_energy, ".-", label="Classical AFQMC")
    axis.axhline(fci_energy, color="black", linestyle="--", label="FCI")
    axis.axhline(hf.e_tot, color="gray", linestyle=":", label="Hartree-Fock")
    axis.set(xlabel="Imaginary time (1/hartree)", ylabel="Energy (hartree)", title="H2 matchgate-shadow AFQMC")
    axis.legend()
    figure.tight_layout()
    figure.savefig(args.output / "energies.png", dpi=160)
