from __future__ import annotations

import ast
import json
import logging
import math
import re
from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING, Any

import numpy as np
from qiskit import QuantumCircuit, qasm3  # type: ignore[import-untyped]
from qiskit.circuit.equivalence_library import (  # type: ignore[import-untyped]
    SessionEquivalenceLibrary,
)
from qiskit.circuit.library import XGate, ZGate  # type: ignore[import-untyped]
from qiskit.quantum_info import SparsePauliOp  # type: ignore[import-untyped]
from qiskit.transpiler import PassManager  # type: ignore[import-untyped]
from qiskit.transpiler.passes import (  # type: ignore[import-untyped]
    BasisTranslator,
)

from oqtopus_engine_core.interfaces.mitigator_interface.v1 import mitigator_pb2_grpc
from oqtopus_engine_core.interfaces.mitigator_interface.v1.mitigator_pb2 import (  # type: ignore[attr-defined]
    ReqQcxtPostProcessRequest,
    ReqQcxtPostProcessResponse,
    ReqQcxtPreProcessRequest,
    ReqQcxtPreProcessResponse,
)
from oqtopus_engine_mitigator.qcxt.device import DeviceData
from oqtopus_engine_mitigator.qcxt.simulator import Simulator
from oqtopus_engine_mitigator.qcxt.solver import (
    CutSelector,
    CutSettings,
    SelectedCut,
)

if TYPE_CHECKING:
    import grpc  # type: ignore[import-untyped]
    from qiskit.circuit import Operation  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

_PAULI_GATES: dict[str, XGate | ZGate] = {
    "X": XGate(),
    "Z": ZGate(),
}

# CX gate decomposition coefficients and corresponding Pauli operators for gate-cutting.
_CX_DECOMPOSITION: tuple[tuple[float, str, str], ...] = (
    (0.5, "I", "I"),
    (0.5, "Z", "I"),
    (0.5, "I", "X"),
    (-0.5, "Z", "X"),
)

# Each side of a bipartition cannot require more than half of the total fidelity.
_MAX_PARTITION_RATIO = 0.5

# Relative tolerance for comparing noiseless expectation values with and without cuts.
_NOISELESS_TOLERANCE = 1e-9

_PAULI_TERM = re.compile(r"([IXYZ])(\d+)")
_PAULI_STRING = re.compile(r"(?:[IXYZ]\d+)+")

# Sub-programs, their coefficients and the selected cuts that _preprocess returns.
type _PreprocessResult = tuple[list[str], list[float], list[dict[str, Any]]]


@dataclass(frozen=True)
class _CutInput:
    """Circuit and observable that one request evaluates."""

    circuit: QuantumCircuit  # Cut instruction indices refer to this circuit.
    bare_circuit: QuantumCircuit  # Without final measurements, for the simulators.
    operator: SparsePauliOp
    qubits: set[int]
    cx_pairs: set[tuple[int, int]]


class Qcxt(mitigator_pb2_grpc.QcxtService):
    """qCxT service implementation for gRPC."""

    def __init__(
        self,
        *,
        max_cuts: int,
        fidelity_threshold: float,
        min_partition_ratio: float,
        max_non_clifford_qubits: int,
    ) -> None:
        if max_cuts < 0:
            logger.debug("max_cuts=%d is negative; using 0 (no cuts).", max_cuts)
            max_cuts = 0
        if not 0.0 <= fidelity_threshold <= 1.0:
            logger.debug("fidelity_threshold=%s is outside [0, 1].", fidelity_threshold)
        if not 0.0 <= min_partition_ratio <= _MAX_PARTITION_RATIO:
            logger.debug(
                "min_partition_ratio=%s is outside [0, 0.5]; the MIP is "
                "infeasible and falls back to the lowest-fidelity cuts.",
                min_partition_ratio,
            )
        self.cut_settings = CutSettings(
            max_cuts=max_cuts,
            fidelity_threshold=fidelity_threshold,
            min_partition_ratio=min_partition_ratio,
        )
        self.max_non_clifford_qubits = max_non_clifford_qubits
        logger.info(
            "qCxT settings",
            extra={
                "max_cuts": max_cuts,
                "fidelity_threshold": fidelity_threshold,
                "min_partition_ratio": min_partition_ratio,
                "max_non_clifford_qubits": max_non_clifford_qubits,
            },
        )

    def ReqQcxtPreProcess(  # type: ignore[override]  # ruff: ignore[invalid-function-name]
        self,
        request: ReqQcxtPreProcessRequest,
        context: grpc.ServicerContext,  # ruff: ignore[unused-method-argument]
    ) -> ReqQcxtPreProcessResponse:
        """Select the CX gates to cut and build the sub-programs of the cut circuit.

        Returns:
            The sub-programs, coefficients and cuts, or the program as is if not cut.

        """
        try:
            logger.info("Start qCxT preprocess")
            logger.debug(
                "qCxT preprocess request",
                extra={
                    "shots": request.shots,
                    "basis_gates": request.basis_gates,
                    "operators": request.operators,
                    "mapping_list": request.mapping_list,
                    "program": request.program,
                },
            )
            sub_programs, coefficients, virtual_couplings = self._preprocess(
                request.program,
                json.loads(request.device_info),
                request.shots,
                request.basis_gates,
                request.operators,
                request.mapping_list,
            )
            logger.debug(
                "qCxT preprocess result",
                extra={
                    "coefficients": coefficients,
                    "virtual_couplings": virtual_couplings,
                    "sub_programs": sub_programs,
                },
            )
            return ReqQcxtPreProcessResponse(
                sub_programs=sub_programs,
                coefficients=coefficients,
                virtual_couplings=[json.dumps(cut) for cut in virtual_couplings],
            )
        except Exception:
            logger.exception("qCxT job preprocess failed")
        finally:
            logger.info("Finish qCxT preprocess")

    def ReqQcxtPostProcess(  # type: ignore[override]  # ruff: ignore[invalid-function-name]
        self,
        request: ReqQcxtPostProcessRequest,
        context: grpc.ServicerContext,  # ruff: ignore[unused-method-argument]
    ) -> ReqQcxtPostProcessResponse:
        """Combine the results of the sub-programs into one expectation value.

        Returns:
            The expectation value and an upper bound of its standard deviation.

        """
        try:
            logger.info("Start qCxT postprocess")
            logger.debug(
                "qCxT postprocess request",
                extra={
                    "sub_expvals": request.sub_expvals,
                    "sub_stds": request.sub_stds,
                    "coefficients": request.coefficients,
                },
            )
            expval, std = self._postprocess(
                request.sub_expvals, request.sub_stds, request.coefficients
            )
            logger.debug(
                "qCxT postprocess result", extra={"expval": expval, "std": std}
            )
            return ReqQcxtPostProcessResponse(exp_val=expval, stds=std)
        except Exception:
            logger.exception("qCxT job postprocess failed")
        finally:
            logger.info("Finish qCxT postprocess")

    def _preprocess(  # ruff: ignore[too-many-arguments, too-many-positional-arguments]
        self,
        program: str,
        device_info: dict[str, Any],
        shots: int,
        basis_gates: list[str],
        operators: str,
        mapping_list: list[int],
    ) -> _PreprocessResult:
        uncut: _PreprocessResult = ([program], [1.0], [])
        cut_input = _load_cut_input(program, operators, mapping_list)
        if not cut_input.cx_pairs or not _has_only_basis_gates(
            cut_input.bare_circuit, basis_gates
        ):
            logger.debug("Cut skipped: no CX gates or unsupported instructions.")
            return uncut

        device = DeviceData.from_dict(device_info)
        if not device.covers(cut_input.qubits, cut_input.cx_pairs):
            logger.debug("Cut skipped: invalid device_info.")
            return uncut

        simulator = Simulator(device)
        # Stim simulates Clifford circuits; a statevector simulates small other ones.
        is_clifford = simulator.is_clifford(cut_input.bare_circuit)
        if not is_clifford and len(cut_input.qubits) > self.max_non_clifford_qubits:
            logger.debug(
                "Cut skipped: non-Clifford circuit uses %d qubits "
                "(max_non_clifford_qubits=%d).",
                len(cut_input.qubits),
                self.max_non_clifford_qubits,
            )
            return uncut

        cuts = self._select_cuts(device, cut_input)
        if not cuts:
            return uncut

        sub_circuits, coefficients = _cut(cut_input.circuit, cuts, basis_gates)
        if not _should_apply_cut(
            simulator,
            cut_input,
            sub_circuits,
            coefficients,
            shots,
            is_clifford=is_clifford,
        ):
            return uncut

        sub_programs = [_dump_subcircuit(sub_circuit) for sub_circuit in sub_circuits]
        virtual_couplings = [
            {
                "control": cut.control,
                "target": cut.target,
                "fidelity": cut.fidelity,
                "cx_index": cut.cx_index,
            }
            for cut in cuts
        ]
        return sub_programs, coefficients, virtual_couplings

    def _select_cuts(
        self, device: DeviceData, cut_input: _CutInput
    ) -> list[SelectedCut]:
        selector = CutSelector(device, self.cut_settings)
        graph = selector.circuit_to_graph(cut_input.circuit, cut_input.qubits)
        cuts = selector.solve(graph)
        if not cuts:
            logger.debug("Cut skipped: no cuts selected.")
            return cuts

        logger.debug("Cut candidates: %s", cuts)
        return cuts

    def _postprocess(  # ruff: ignore[no-self-use]
        self,
        sub_expvals: list[float],
        sub_stds: list[float],
        coefficients: list[float],
    ) -> tuple[np.float64, np.float64]:
        coefficient_array = np.asarray(coefficients, dtype=np.float64)
        expvals = np.asarray(sub_expvals, dtype=np.float64)
        stds = np.asarray(sub_stds, dtype=np.float64)
        expval = np.dot(coefficient_array, expvals)
        std = np.dot(np.abs(coefficient_array), stds)
        return expval, std


def _build_operator(
    operators: str,
    mapping_list: list[int],
    num_qubits: int,
) -> SparsePauliOp:
    """Build the observable and map its qubits to circuit qubits with mapping_list.

    Returns:
        The observable on the circuit qubits.

    Raises:
        ValueError: If a Pauli term is malformed.

    """
    terms: list[tuple[str, list[int], complex]] = []
    for pauli, coefficient in ast.literal_eval(operators):
        compact_pauli = pauli.replace(" ", "")
        # Only the identity "I" may omit its index.
        if compact_pauli == "I":
            compact_pauli = "I0"
        elif _PAULI_STRING.fullmatch(compact_pauli) is None:
            message = f"The specified operator is invalid: {pauli!r}"
            raise ValueError(message)
        labels_and_indices = _PAULI_TERM.findall(compact_pauli)
        label = "".join(label for label, _ in labels_and_indices)
        indices = [int(index) for _, index in labels_and_indices]
        terms.append((label, indices, complex(coefficient, 0.0)))
    operator = SparsePauliOp.from_sparse_list(terms, num_qubits=num_qubits)

    # Pad the layout in the same way as the estimator to get the same observable.
    if len(mapping_list) == 0:
        mapping_list = list(range(num_qubits))
    elif len(mapping_list) != num_qubits:
        full_indices = list(range(max(mapping_list) + 1))
        missing_list = list(set(full_indices) - set(mapping_list))
        mapping_list = list(mapping_list) + missing_list
    return operator.apply_layout(mapping_list, num_qubits=num_qubits)


def _collect_used_qubits_and_cx_pairs(
    circuit: QuantumCircuit,
    operator_qubits: set[int],
) -> tuple[set[int], set[tuple[int, int]]]:
    """Collect the qubits and CX pairs whose device values the request reads.

    Returns:
        The qubits and the (control, target) pairs of the CX gates.

    """
    # Barriers are skipped because no device value is read for them.
    qubits = {
        circuit.find_bit(qubit).index
        for instruction in circuit.data
        if instruction.operation.name != "barrier"
        for qubit in instruction.qubits
    } | operator_qubits
    cx_pairs = {
        (
            circuit.find_bit(instruction.qubits[0]).index,
            circuit.find_bit(instruction.qubits[1]).index,
        )
        for instruction in circuit.data
        if instruction.operation.name == "cx"
    }
    return qubits, cx_pairs


def _has_only_basis_gates(circuit: QuantumCircuit, basis_gates: list[str]) -> bool:
    """Check that a circuit holds only bound basis gates and barriers.

    Returns:
        True if every instruction is a bound basis gate or a barrier.

    """
    # A mid-circuit measure or reset has no single noiseless value, even if listed.
    allowed = set(basis_gates) - {"measure", "reset"}
    for instruction in circuit.data:
        operation = instruction.operation
        # qasm3.loads reads `id` as u(0, 0, 0).
        is_id = operation.name == "u" and all(param == 0 for param in operation.params)
        name = "id" if is_id else operation.name
        if name == "barrier":
            continue
        if name not in allowed or operation.is_parameterized():
            return False
    return True


def _load_cut_input(program: str, operators: str, mapping_list: list[int]) -> _CutInput:
    """Load the circuit and the observable of a request.

    Returns:
        The circuit, the observable, and the qubits and CX pairs that they use.

    """
    circuit: QuantumCircuit = qasm3.loads(program)
    logger.debug(
        "QASM program successfully loaded",
        extra={
            "qubits": circuit.num_qubits,
            "clbits": circuit.num_clbits,
            "cx_gates": circuit.count_ops().get("cx", 0),
        },
    )
    bare_circuit = circuit.remove_final_measurements(inplace=False)
    operator = _build_operator(operators, mapping_list, circuit.num_qubits)

    # The operator qubits are measured even if the circuit does not use them.
    operator_qubits = {
        index for _, indices, _ in operator.to_sparse_list() for index in indices
    }
    qubits, cx_pairs = _collect_used_qubits_and_cx_pairs(bare_circuit, operator_qubits)
    return _CutInput(circuit, bare_circuit, operator, qubits, cx_pairs)


def _translate_single_pauli_to_basis(
    pauli: str,
    basis_gates: list[str],
) -> list[Operation]:
    """Translate a single-qubit Pauli gate to operations in the target basis.

    Returns:
        A list of operations in the target basis equivalent to the given Pauli gate.

    """
    pm = PassManager([BasisTranslator(SessionEquivalenceLibrary, basis_gates)])

    one_qubit_circuit = QuantumCircuit(1)
    one_qubit_circuit.append(_PAULI_GATES[pauli], [0])
    translated = pm.run(one_qubit_circuit)

    return [instruction.operation for instruction in translated.data]


def _build_decomposed_circuit(
    circuit: QuantumCircuit,
    cut_index_set: set[int],
    term_by_index: dict[int, tuple[str, str]],
    translated_pauli_ops: dict[str, list[Operation]],
) -> QuantumCircuit:
    """Build a circuit where selected CX gates are replaced by Pauli terms.

    Returns:
        A decomposed circuit preserving the original register structure.

    """
    result = circuit.copy_empty_like()

    for instruction_index, instruction in enumerate(circuit.data):
        if instruction_index in cut_index_set:
            control, target = instruction.qubits
            control_pauli, target_pauli = term_by_index[instruction_index]
            for op in translated_pauli_ops[control_pauli]:
                result.append(op, [control])
            for op in translated_pauli_ops[target_pauli]:
                result.append(op, [target])
        else:
            result.append(instruction)

    return result


def _dump_subcircuit(circuit: QuantumCircuit) -> str:
    """Export a cut circuit while preserving its physical qubit count.

    Returns:
        OpenQASM 3 for the Estimator.

    """
    # Consider a physical circuit with no qubit register declaration:
    #   OPENQASM 3.0;
    #   include "stdgates.inc";
    #   cx $0, $1;
    # The I ⊗ I term of the CX decomposition removes both qubit references.
    # Without a mapping, the Estimator would reload this as a zero-qubit circuit.
    # A trailing "barrier $1;" preserves the width of two qubits on import.
    # The Estimator then removes the barrier before adding measurements.
    if circuit.layout is not None and circuit.num_qubits:
        last = circuit.qubits[-1]
        if not any(last in instruction.qubits for instruction in circuit.data):
            circuit.barrier(last)
    return qasm3.dumps(circuit)


def _cut(
    circuit: QuantumCircuit,
    cuts: list[SelectedCut],
    basis_gates: list[str],
) -> tuple[list[QuantumCircuit], list[float]]:
    """Replace each cut CX gate with every term of its decomposition.

    Returns:
        The 4^k sub-circuits of k cuts and the coefficient of each sub-circuit.

    """
    cut_index_set = {cut.instruction_index for cut in cuts}

    sub_circuits: list[QuantumCircuit] = []
    coefficients: list[float] = []

    translated_pauli_ops = {
        "I": [],
        "X": _translate_single_pauli_to_basis("X", basis_gates),
        "Z": _translate_single_pauli_to_basis("Z", basis_gates),
    }

    for combination in product(_CX_DECOMPOSITION, repeat=len(cuts)):
        term_by_index = {
            cut.instruction_index: (control_pauli, target_pauli)
            for cut, (_, control_pauli, target_pauli) in zip(
                cuts, combination, strict=True
            )
        }
        result = _build_decomposed_circuit(
            circuit,
            cut_index_set,
            term_by_index,
            translated_pauli_ops,
        )

        sub_circuits.append(result)
        coefficients.append(math.prod(coefficient for coefficient, _, _ in combination))

    return sub_circuits, coefficients


def _should_apply_cut(  # ruff: ignore[too-many-arguments]
    simulator: Simulator,
    cut_input: _CutInput,
    sub_circuits: list[QuantumCircuit],
    coefficients: list[float],
    shots: int,
    *,
    is_clifford: bool,
) -> bool:
    """Simulate whether the cut keeps the noiseless value and reduces the error.

    Returns:
        True if the cut should be applied, False otherwise.

    """
    bare_circuit = cut_input.bare_circuit
    operator = cut_input.operator
    bare_sub_circuits = [
        sub_circuit.remove_final_measurements(inplace=False)
        for sub_circuit in sub_circuits
    ]

    noiseless_expval = (
        simulator.noiseless_stim_expval
        if is_clifford
        else simulator.noiseless_statevector_expval
    )
    noiseless_uncut = noiseless_expval([bare_circuit], operator, [1.0])
    noiseless_cut = noiseless_expval(bare_sub_circuits, operator, coefficients)
    tolerance = _NOISELESS_TOLERANCE * float(np.abs(operator.coeffs).sum())
    difference = abs(noiseless_uncut - noiseless_cut)
    if difference > tolerance:
        logger.debug(
            "Cut skipped: noiseless value changed "
            "(uncut=%f, cut=%f, diff=%.3e, tolerance=%.3e).",
            noiseless_uncut,
            noiseless_cut,
            difference,
            tolerance,
        )
        return False

    # Stim drops non-Clifford gates, so the reference drops them too.
    reference = (
        noiseless_uncut
        if is_clifford
        else simulator.noiseless_stim_expval([bare_circuit], operator, [1.0])
    )
    noisy_uncut = simulator.noisy_expval([bare_circuit], operator, shots, [1.0])
    noisy_cut = simulator.noisy_expval(bare_sub_circuits, operator, shots, coefficients)
    error_uncut = abs(reference - noisy_uncut)
    error_cut = abs(reference - noisy_cut)

    if not simulator.judge(
        noiseless=reference, noisy_uncut=noisy_uncut, noisy_cut=noisy_cut
    ):
        logger.debug(
            "Cut skipped: error not reduced (reference=%f, "
            "noisy_uncut=%f (error=%f), noisy_cut=%f (error=%f)).",
            reference,
            noisy_uncut,
            error_uncut,
            noisy_cut,
            error_cut,
        )
        return False
    logger.debug(
        "Cut applied: sub_programs=%d, reference=%f, "
        "noisy_uncut=%f (error=%f), noisy_cut=%f (error=%f).",
        len(sub_circuits),
        reference,
        noisy_uncut,
        error_uncut,
        noisy_cut,
        error_cut,
    )
    return True
