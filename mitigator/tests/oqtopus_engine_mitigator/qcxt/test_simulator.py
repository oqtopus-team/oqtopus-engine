import math

import pytest
from qiskit import QuantumCircuit  # type: ignore[import-untyped]
from qiskit.quantum_info import SparsePauliOp  # type: ignore[import-untyped]

from oqtopus_engine_mitigator.qcxt.device import DeviceData
from oqtopus_engine_mitigator.qcxt.simulator import Simulator, _to_stim


def make_bell_circuit() -> QuantumCircuit:
    qc = QuantumCircuit(2)
    qc.h(0)
    qc.cx(0, 1)
    return qc


def make_ideal_device() -> DeviceData:
    return DeviceData(
        one_qubit_fidelities=dict.fromkeys(range(3), 1.0),
        two_qubit_fidelities={},
        readout_errors=dict.fromkeys(range(3), 0.0),
    )


def test_noisy_expval_measures_each_pauli_in_its_basis():
    simulator = Simulator(device=make_ideal_device())
    qc = QuantumCircuit(3)
    qc.h(0)
    qc.h(1)
    qc.s(1)
    qc.x(2)
    operator = SparsePauliOp.from_sparse_list(
        [("X", [0], 0.25), ("Y", [1], 0.125), ("Z", [2], 1.0)], num_qubits=3
    )

    expval = simulator.noisy_expval([qc], operator, shots=50, coefficients=[1.0])

    # <X0> = +1, <Y1> = +1 and <Z2> = -1.
    assert expval == pytest.approx(0.25 + 0.125 - 1.0, abs=1e-9)


def test_noisy_expval_applies_readout_error_to_measured_qubit():
    device = DeviceData(
        one_qubit_fidelities={0: 1.0},
        two_qubit_fidelities={},
        readout_errors={0: 1.0},
    )
    simulator = Simulator(device=device)
    operator = SparsePauliOp.from_sparse_list([("Z", [0], 1.0)], num_qubits=1)

    expval = simulator.noisy_expval(
        [QuantumCircuit(1)], operator, shots=50, coefficients=[1.0]
    )

    assert expval == pytest.approx(-1.0, abs=1e-9)


def stim_instructions(circuit: QuantumCircuit) -> list[tuple[str, list[int]]]:
    stim_circuit = _to_stim(circuit, {}, make_noisy_device())
    return [
        (instruction.name, [target.value for target in instruction.targets_copy()])
        for instruction in stim_circuit
    ]


def make_noisy_device() -> DeviceData:
    return DeviceData(
        one_qubit_fidelities={0: 0.99, 1: 0.98, 2: 0.97},
        two_qubit_fidelities={(0, 1): 0.9},
        readout_errors={0: 0.01, 1: 0.02, 2: 0.03},
    )


def test_to_stim_adds_noise_to_cx_and_one_qubit_pulses():
    qc = QuantumCircuit(2)
    qc.sx(0)
    qc.x(1)
    qc.rz(math.pi / 2, 0)
    qc.id(1)
    qc.delay(100, 0)
    qc.cx(0, 1)

    assert stim_instructions(qc) == [
        ("SQRT_X", [0]),
        ("DEPOLARIZE1", [0]),
        ("X", [1]),
        ("DEPOLARIZE1", [1]),
        ("S", [0]),
        ("I", [1, 0]),
        ("CX", [0, 1]),
        ("DEPOLARIZE2", [0, 1]),
    ]


def test_to_stim_adds_noise_by_action_of_gate_outside_default_basis():
    qc = QuantumCircuit(2)
    qc.h(0)
    qc.s(1)
    qc.cz(0, 1)

    assert stim_instructions(qc) == [
        ("H", [0]),
        ("DEPOLARIZE1", [0]),
        ("S", [1]),
        ("CZ", [0, 1]),
    ]


def test_to_stim_uses_error_rates_of_the_device():
    qc = QuantumCircuit(2)
    qc.sx(1)
    qc.cx(0, 1)

    stim_circuit = _to_stim(qc, {}, make_noisy_device())

    assert stim_circuit[1].gate_args_copy() == pytest.approx([0.02])
    assert stim_circuit[3].gate_args_copy() == pytest.approx([0.1])


def test_to_stim_skips_barrier_and_drops_non_clifford_gate():
    qc = QuantumCircuit(2)
    qc.barrier()
    qc.t(0)
    qc.rz(0.3, 1)
    qc.x(0)

    assert stim_instructions(qc) == [("X", [0]), ("DEPOLARIZE1", [0])]


def test_noiseless_stim_expval_places_paulis_by_qubit_index():
    simulator = Simulator(device=make_ideal_device())
    qc = QuantumCircuit(3)
    qc.x(2)
    qc.h(1)
    qc.s(1)
    operator = SparsePauliOp.from_sparse_list(
        [("Z", [2], 1.0), ("Z", [0], 0.25), ("Y", [1], 0.125)], num_qubits=3
    )

    expval = simulator.noiseless_stim_expval([qc], operator, [1.0])

    # <Z2> = -1, <Z0> = +1 and <Y1> = +1.
    assert expval == pytest.approx(-1.0 + 0.25 + 0.125, abs=1e-12)


def test_noiseless_stim_expval_matches_statevector_for_clifford_outside_basis():
    simulator = Simulator(device=make_ideal_device())
    qc = QuantumCircuit(2)
    qc.h(0)
    qc.sx(1)
    qc.crz(math.pi, 1, 0)
    qc.h(0)
    qc.sx(1)
    operator = SparsePauliOp.from_sparse_list(
        [
            ("Z", [0], 1.0),
            ("Z", [1], 0.5),
            ("X", [0], 0.25),
            ("Y", [1], 0.125),
            ("ZZ", [0, 1], 2.0),
            ("XY", [0, 1], 4.0),
        ],
        num_qubits=2,
    )

    noiseless = simulator.noiseless_stim_expval([qc], operator, [1.0])
    statevector = simulator.noiseless_statevector_expval([qc], operator, [1.0])

    assert noiseless == pytest.approx(statevector, abs=1e-12)


def test_noiseless_statevector_expval_simulates_non_clifford_gate():
    qc = QuantumCircuit(1)
    qc.sx(0)
    qc.rz(math.pi / 4, 0)
    qc.sx(0)
    operator = SparsePauliOp.from_sparse_list(
        [("Z", [0], 2.0), ("", [], 0.25)], num_qubits=1
    )

    expval = Simulator.noiseless_statevector_expval([qc], operator, [1.0])

    # sx rz(theta) sx rotates |0> so that <Z> = -cos(theta).
    assert expval == pytest.approx(-2.0 * math.cos(math.pi / 4) + 0.25, abs=1e-12)


def test_noiseless_statevector_expval_matches_noiseless_stim_expval_for_clifford_circuit():
    simulator = Simulator(device=make_ideal_device())
    bell = make_bell_circuit()
    flipped = make_bell_circuit()
    flipped.x(1)
    flipped.s(0)
    operator = SparsePauliOp.from_sparse_list(
        [("ZZ", [0, 1], 0.5), ("XY", [0, 1], 2.0), ("Z", [1], -1.0), ("", [], 0.25)],
        num_qubits=2,
    )

    statevector = simulator.noiseless_statevector_expval(
        [bell, flipped], operator, [0.6, 0.4]
    )
    noiseless = simulator.noiseless_stim_expval([bell, flipped], operator, [0.6, 0.4])

    assert statevector == pytest.approx(noiseless, abs=1e-12)


def test_noiseless_statevector_expval_uses_only_active_qubits_of_wide_register():
    qc = QuantumCircuit(64)
    qc.sx(9)
    qc.rz(math.pi / 4, 9)
    qc.sx(9)
    qc.cx(9, 63)
    operator = SparsePauliOp.from_sparse_list(
        [("ZZ", [9, 63], 1.0), ("Z", [63], 0.5)], num_qubits=64
    )

    expval = Simulator.noiseless_statevector_expval([qc], operator, [1.0])

    assert expval == pytest.approx(1.0 - 0.5 * math.cos(math.pi / 4), abs=1e-12)


def test_is_clifford_skips_barrier_and_detects_non_clifford_gate():
    simulator = Simulator(device=make_ideal_device())
    qc = make_bell_circuit()
    qc.barrier()

    assert simulator.is_clifford(qc)

    qc.rz(math.pi / 4, 1)

    assert not simulator.is_clifford(qc)
