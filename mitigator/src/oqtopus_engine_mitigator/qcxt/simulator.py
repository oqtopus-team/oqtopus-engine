from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import numpy as np
import stim  # type: ignore[import-untyped]
from qiskit.exceptions import QiskitError  # type: ignore[import-untyped]
from qiskit.quantum_info import Clifford  # type: ignore[import-untyped]
from qiskit_aer import AerSimulator  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from qiskit import QuantumCircuit  # type: ignore[import-untyped]
    from qiskit.circuit import Operation  # type: ignore[import-untyped]
    from qiskit.quantum_info import SparsePauliOp  # type: ignore[import-untyped]

    from oqtopus_engine_mitigator.qcxt.device import DeviceData

logger = logging.getLogger(__name__)

# Tableau -> name of every 1- and 2-qubit unitary Stim gate, taken from Stim itself.
_STIM_GATE_BY_TABLEAU: dict[str, str] = {
    str(gate.tableau): name
    for name, gate in stim.gate_data().items()
    if gate.is_unitary
    and name == gate.name  # Skip aliases.
    and (gate.is_single_qubit_gate or gate.is_two_qubit_gate)
}
# Z rotations are frame changes without a pulse, so they get no noise.
_VIRTUAL_STIM_GATES: frozenset[str] = frozenset({"I", "Z", "S", "S_DAG"})
# Stim gates that rotate the eigenbasis of each Pauli to the Z basis.
_BASIS_CHANGE_OPS: dict[str, tuple[str, ...]] = {
    "X": ("H",),
    "Y": ("S_DAG", "H"),
    "Z": (),
}

type _GateKey = tuple[str, tuple[Any, ...]]  # (name, params)
type _StimGateCache = dict[_GateKey, stim.Circuit | None]  # None if not Clifford.


class Simulator:
    """Simulator for gate-cutting expectation value estimation.

    Attributes:
        device: Device noise information.

    """

    def __init__(self, device: DeviceData) -> None:
        self.device = device
        # (name, params) -> Stim gates, shared by all circuits of one request.
        self._stim_gate_cache: _StimGateCache = {}

    def is_clifford(self, circuit: QuantumCircuit) -> bool:
        """Check whether Stim computes every instruction of a circuit.

        Barriers are skipped.

        Args:
            circuit: A circuit of bound basis gates without final measurements.

        Returns:
            True if every instruction is Clifford, False if a statevector is needed.

        """
        return all(
            _cached_stim_gates(instruction.operation, self._stim_gate_cache) is not None
            for instruction in circuit.data
            if instruction.operation.name != "barrier"
        )

    def noisy_expval(
        self,
        circuits: list[QuantumCircuit],
        operator: SparsePauliOp,
        shots: int,
        coefficients: list[float],
    ) -> float:
        """Estimate the expectation value of an operator by sampling with device noise.

        Non-Clifford gates are dropped.

        Args:
            circuits: Circuits without final measurements.
            operator: Observable on the circuit qubits.
            shots: Number of shots per circuit and measurement basis.
            coefficients: Expansion coefficients, one per circuit.

        Returns:
            The coefficient-weighted expectation value.

        """
        # Terms of one group are measured together in one basis setting.
        groups = operator.group_commuting(qubit_wise=True)
        total = 0.0
        for coefficient, circuit in zip(coefficients, circuits, strict=True):
            stim_circuit = _to_stim(circuit, self._stim_gate_cache, self.device)
            expval = sum(
                _sample_group_expval(stim_circuit, group, shots, self.device)
                for group in groups
            )
            total += coefficient * expval

        return float(total)

    def noiseless_stim_expval(
        self,
        circuits: list[QuantumCircuit],
        operator: SparsePauliOp,
        coefficients: list[float],
    ) -> float:
        """Calculate the noiseless expectation value of an operator without sampling.

        Non-Clifford gates are dropped.

        Args:
            circuits: Circuits without final measurements.
            operator: Observable on the circuit qubits.
            coefficients: Expansion coefficients, one per circuit.

        Returns:
            The coefficient-weighted expectation value.

        """
        paulis = _to_stim_paulis(operator)
        total = 0.0
        for coefficient, circuit in zip(coefficients, circuits, strict=True):
            tableau_simulator = stim.TableauSimulator()
            tableau_simulator.do(_to_stim(circuit, self._stim_gate_cache))
            expval = sum(
                weight * tableau_simulator.peek_observable_expectation(pauli)
                for weight, pauli in paulis
            )
            total += coefficient * expval

        return float(total)

    @staticmethod
    def noiseless_statevector_expval(
        circuits: list[QuantumCircuit],
        operator: SparsePauliOp,
        coefficients: list[float],
    ) -> float:
        """Calculate the noiseless expectation value of an operator with a statevector.

        Non-Clifford gates are simulated.

        Args:
            circuits: Circuits without final measurements.
            operator: Observable on the circuit qubits.
            coefficients: Expansion coefficients, one per circuit.

        Returns:
            The coefficient-weighted expectation value.

        """
        backend = AerSimulator(method="statevector")
        total = 0.0
        for coefficient, circuit in zip(coefficients, circuits, strict=True):
            # Aer drops the qubits without gates, so a wide register stays cheap.
            statevector_circuit = circuit.copy()
            statevector_circuit.save_expectation_value(
                operator, range(circuit.num_qubits)
            )
            result = backend.run(statevector_circuit, shots=1).result()
            total += coefficient * result.data()["expectation_value"]

        return float(total)

    @staticmethod
    def judge(
        *,
        noiseless: float,
        noisy_uncut: float,
        noisy_cut: float,
    ) -> bool:
        """Judge whether applying the gate cut reduces the error.

        Args:
            noiseless: Noiseless expectation value of the uncut circuit. For a
                non-Clifford circuit, its non-Clifford gates are dropped.
            noisy_uncut: Noisy expectation value of the uncut circuit.
            noisy_cut: Noisy expectation value of the cut circuit.

        Returns:
            True if the cut should be applied, False otherwise.

        """
        return abs(noiseless - noisy_cut) < abs(noiseless - noisy_uncut)


def _to_stim_gates(operation: Operation) -> stim.Circuit | None:
    """Find the Stim gates equal to a Qiskit operation up to global phase.

    Returns:
        The Stim gates on qubits 0 to n-1, or None if the operation is not Clifford.

    """
    # Check Clifford here: Stim alone maps e.g. rz(0.3) to I without an error.
    try:
        clifford = Clifford(operation)
    except QiskitError:
        return None
    tableau = stim.Tableau.from_unitary_matrix(clifford.to_matrix(), endian="little")
    name = _STIM_GATE_BY_TABLEAU.get(str(tableau))
    if name is None:
        return tableau.to_circuit(method="elimination")
    gates = stim.Circuit()
    gates.append(name, list(range(len(tableau))))
    return gates


def _cached_stim_gates(
    operation: Operation,
    cache: _StimGateCache,
) -> stim.Circuit | None:
    """Look up the Stim gates of a standard gate, converting it on the first use.

    Returns:
        The Stim gates on qubits 0 to n-1, or None if the operation is not Clifford.

    """
    key: _GateKey = (operation.name, tuple(operation.params))
    if key not in cache:
        cache[key] = _to_stim_gates(operation)
    return cache[key]


def _append_depolarize1(circuit: stim.Circuit, qubit: int, device: DeviceData) -> None:
    """Append the noise of one physical 1-qubit pulse (sx or x)."""
    error = 1.0 - device.one_qubit_fidelities[qubit]
    if error > 0.0:
        circuit.append("DEPOLARIZE1", [qubit], error)


def _append_gate_noise(
    circuit: stim.Circuit,
    name: str,
    gates: stim.Circuit,
    qubits: list[int],
    device: DeviceData,
) -> None:
    """Append the noise of the Qiskit gate that the Stim circuit ends with.

    A cx gets the noise of its pair. A one-qubit gate gets the noise of one pulse
    unless it is a Z rotation. Other gates get no noise.

    """
    if name == "cx":
        control, target = qubits
        error = 1.0 - device.two_qubit_fidelities[control, target]
        if error > 0.0:
            circuit.append("DEPOLARIZE2", [control, target], error)
    # Every one-qubit Clifford is a single Stim gate.
    elif len(qubits) == 1 and gates[0].name not in _VIRTUAL_STIM_GATES:
        _append_depolarize1(circuit, qubits[0], device)


def _append_readout_noise(
    circuit: stim.Circuit,
    qubits: list[int],
    device: DeviceData,
) -> None:
    """Append readout noise to the circuit based on readout error rates."""
    for qubit in qubits:
        error = device.readout_errors[qubit]
        if error > 0.0:
            circuit.append("X_ERROR", [qubit], error)


def _to_stim(
    circuit: QuantumCircuit,
    cache: _StimGateCache,
    device: DeviceData | None = None,
) -> stim.Circuit:
    """Convert a circuit without final measurements to a Stim circuit.

    Returns:
        A Stim circuit equivalent to the Clifford part of the circuit.

    """
    stim_circuit = stim.Circuit()
    for instruction in circuit.data:
        operation = instruction.operation
        if operation.name == "barrier":
            continue
        gates = _cached_stim_gates(operation, cache)
        if gates is None:
            continue  # Only the statevector has the gate; dropped.
        qubits = [circuit.find_bit(qubit).index for qubit in instruction.qubits]
        for gate in gates:
            targets = [qubits[target.value] for target in gate.targets_copy()]
            stim_circuit.append(gate.name, targets)
        if device is not None:
            _append_gate_noise(stim_circuit, operation.name, gates, qubits, device)

    return stim_circuit


def _to_stim_paulis(operator: SparsePauliOp) -> list[tuple[float, stim.PauliString]]:
    """Convert the terms of an operator to Stim Pauli strings.

    Returns:
        The coefficient and the Stim Pauli string of each term.

    """
    paulis: list[tuple[float, stim.PauliString]] = []
    for label, indices, coefficient in operator.to_sparse_list():
        pauli = stim.PauliString(operator.num_qubits)
        # Set by index: a Qiskit label puts qubit 0 last, Stim puts it first.
        for name, index in zip(label, indices, strict=True):
            pauli[index] = name
        paulis.append((coefficient.real, pauli))
    return paulis


def _sample_group_expval(
    circuit: stim.Circuit,
    group: SparsePauliOp,
    shots: int,
    device: DeviceData,
) -> float:
    """Estimate the expectation value of qubit-wise commuting terms by sampling.

    The basis change and the readout get the noise of the device.

    Returns:
        The sum of the estimated expectation values of the terms with coefficients.

    """
    terms = group.to_sparse_list()
    bases = {
        index: name
        for label, indices, _ in terms
        for name, index in zip(label, indices, strict=True)
    }
    qubits = sorted(bases)

    sampling_circuit = circuit.copy()
    for qubit in qubits:
        basis_change = _BASIS_CHANGE_OPS[bases[qubit]]
        for name in basis_change:
            sampling_circuit.append(name, [qubit])
        # The device changes the basis with one sx pulse.
        if basis_change:
            _append_depolarize1(sampling_circuit, qubit, device)
    _append_readout_noise(sampling_circuit, qubits, device)
    if qubits:
        sampling_circuit.append("M", qubits)

    samples = sampling_circuit.compile_sampler().sample(shots=shots)
    column_by_qubit = {qubit: column for column, qubit in enumerate(qubits)}
    total = 0.0
    for _, indices, coefficient in terms:
        columns = [column_by_qubit[index] for index in indices]
        parities = np.sum(samples[:, columns], axis=1) % 2
        total += coefficient.real * float(np.mean(1 - 2 * parities))
    return total
