import json
from unittest.mock import patch

import pytest
from qiskit import qasm3  # type: ignore[import-untyped]
from qiskit.quantum_info import SparsePauliOp  # type: ignore[import-untyped]

from oqtopus_engine_core.interfaces.mitigator_interface.v1.mitigator_pb2 import (  # type: ignore[attr-defined]
    ReqQcxtPostProcessRequest,
    ReqQcxtPreProcessRequest,
)
from oqtopus_engine_mitigator.qcxt.service import Qcxt, _build_operator
from oqtopus_engine_mitigator.qcxt.simulator import Simulator

BELL_QASM = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\n'
    "rz(pi/2) q[0];\nsx q[0];\nrz(pi/2) q[0];\ncx q[0], q[1];\n"
)
PHYSICAL_BELL_QASM = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nbit[2] c;\n'
    "rz(pi/2) $9;\nsx $9;\nrz(pi/2) $9;\ncx $9, $11;\n"
    "c[0] = measure $9;\nc[1] = measure $11;\n"
)
BASIS_GATES = ["cx", "id", "rz", "sx", "x"]
OPERATORS = '[["Z 0 Z 1", 1.0]]'
# <Z 0> of the Bell circuit keeps its noiseless value under the cut.
CUT_SAFE_OPERATORS = '[["Z 0", 1.0]]'


@pytest.fixture(scope="session")
def qcxt() -> Qcxt:
    return Qcxt(
        max_cuts=1,
        fidelity_threshold=0.96,
        min_partition_ratio=0.0,
        max_non_clifford_qubits=12,
    )


def make_device_info(*, coupling_fidelity: float) -> dict:
    return {
        "qubits": [
            {
                "id": 0,
                "fidelity": 0.999,
                "meas_error": {"readout_assignment_error": 0.01},
            },
            {
                "id": 1,
                "fidelity": 0.998,
                "meas_error": {"readout_assignment_error": 0.02},
            },
        ],
        "couplings": [
            {"control": 0, "target": 1, "fidelity": coupling_fidelity},
        ],
    }


def test_reqqcxt_preprocess_returns_response(qcxt: Qcxt):
    request = ReqQcxtPreProcessRequest(
        program=BELL_QASM,
        device_info=json.dumps(make_device_info(coupling_fidelity=0.99)),
        shots=1000,
        basis_gates=BASIS_GATES,
        operators=OPERATORS,
    )

    response = qcxt.ReqQcxtPreProcess(request, None)

    assert response is not None
    assert list(response.sub_programs) == [BELL_QASM]
    assert list(response.coefficients) == pytest.approx([1.0])
    assert list(response.virtual_couplings) == []


def test_reqqcxt_postprocess_returns_response(qcxt: Qcxt):
    request = ReqQcxtPostProcessRequest(
        sub_expvals=[0.1, 0.9, -0.1, -0.9],
        sub_stds=[0.01, -0.01, -0.02, 0.02],
        coefficients=[0.5, 0.5, 0.5, -0.5],
    )

    response = qcxt.ReqQcxtPostProcess(request, None)

    assert response is not None
    assert response.exp_val == pytest.approx(
        0.5 * 0.1 + 0.5 * 0.9 + 0.5 * -0.1 + -0.5 * -0.9, abs=1e-6
    )
    assert response.stds == pytest.approx(
        0.5 * 0.01 + 0.5 * -0.01 + 0.5 * -0.02 + 0.5 * 0.02, abs=1e-6
    )


def test_preprocess_falls_back_when_judge_false(qcxt: Qcxt):
    device_info = make_device_info(coupling_fidelity=0.90)

    with patch.object(Simulator, "judge", return_value=False):
        sub_programs, coefficients, virtual_couplings = qcxt._preprocess(
            BELL_QASM, device_info, 1000, BASIS_GATES, CUT_SAFE_OPERATORS, []
        )

    # The input program is returned as it is, not a re-exported one.
    assert sub_programs == [BELL_QASM]
    assert coefficients == [1.0]
    assert virtual_couplings == []


def test_preprocess_applies_cut_when_judge_true(qcxt: Qcxt):
    device_info = make_device_info(coupling_fidelity=0.90)

    with patch.object(Simulator, "judge", return_value=True):
        sub_programs, coefficients, virtual_couplings = qcxt._preprocess(
            BELL_QASM, device_info, 1000, BASIS_GATES, CUT_SAFE_OPERATORS, []
        )

    assert (
        len(sub_programs) == 4
    )  # max_cuts=1 forces 1 cut, resulting in 4 sub-programs.
    assert len(coefficients) == 4
    assert all("barrier" not in program for program in sub_programs)
    assert len(virtual_couplings) == 1
    cut = virtual_couplings[0]
    assert cut["control"] == 0
    assert cut["target"] == 1
    assert cut["fidelity"] == pytest.approx(0.90)
    assert cut["cx_index"] == 0


# Non-Clifford circuit: the target is rotated about X by pi/4 after the CX.
NON_CLIFFORD_QASM = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[3] q;\n'
    "cx q[0], q[1];\nsx q[1];\nrz(pi/4) q[1];\nsx q[1];\n"
)


def make_qcxt(*, max_non_clifford_qubits: int) -> Qcxt:
    return Qcxt(
        max_cuts=1,
        fidelity_threshold=0.96,
        min_partition_ratio=0.0,
        max_non_clifford_qubits=max_non_clifford_qubits,
    )


def make_three_qubit_device_info() -> dict:
    device_info = make_device_info(coupling_fidelity=0.90)
    device_info["qubits"].append({
        "id": 2,
        "fidelity": 0.997,
        "meas_error": {"readout_assignment_error": 0.03},
    })
    return device_info


def test_preprocess_cuts_small_non_clifford_circuit():
    qcxt = make_qcxt(max_non_clifford_qubits=2)

    with patch.object(Simulator, "judge", return_value=True):
        sub_programs, coefficients, virtual_couplings = qcxt._preprocess(
            NON_CLIFFORD_QASM,
            make_three_qubit_device_info(),
            1000,
            BASIS_GATES,
            '[["Z 1", 1.0]]',
            [],
        )

    assert len(sub_programs) == 4
    assert coefficients == pytest.approx([0.5, 0.5, 0.5, -0.5])
    assert len(virtual_couplings) == 1


def test_preprocess_skips_qcxt_when_non_clifford_circuit_is_too_large():
    qcxt = make_qcxt(max_non_clifford_qubits=1)

    with patch.object(Simulator, "judge", return_value=True):
        result = qcxt._preprocess(
            NON_CLIFFORD_QASM,
            make_three_qubit_device_info(),
            1000,
            BASIS_GATES,
            '[["Z 1", 1.0]]',
            [],
        )

    assert result == ([NON_CLIFFORD_QASM], [1.0], [])


def test_preprocess_rejects_cut_that_changes_noiseless_expval(qcxt: Qcxt):
    device_info = make_device_info(coupling_fidelity=0.90)
    # Control in |1>: <Z 1> is -1, but the weighted sum of the sub-circuits is +1.
    program = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\n'
        "x q[0];\ncx q[0], q[1];\n"
    )

    with patch.object(Simulator, "judge", return_value=True):
        result = qcxt._preprocess(
            program, device_info, 1000, BASIS_GATES, '[["Z 1", 1.0]]', []
        )

    assert result == ([program], [1.0], [])


@pytest.mark.parametrize(
    "body",
    [
        "h q[0];\ncx q[0], q[1];\n",
        "c[0] = measure q[0];\ncx q[0], q[1];\n",
        "rz(theta) q[0];\ncx q[0], q[1];\n",
    ],
    ids=["gate_outside_basis", "mid_circuit_measure", "unbound_parameter"],
)
def test_preprocess_skips_qcxt_when_instruction_is_not_bound_basis_gate(
    qcxt: Qcxt, body: str
):
    device_info = make_device_info(coupling_fidelity=0.90)
    program = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\ninput float theta;\n'
        "qubit[2] q;\nbit[2] c;\n" + body
    )
    # A mid-circuit measure is not a basis gate even if measure is listed.
    basis_gates = [*BASIS_GATES, "measure"]

    with patch.object(Simulator, "judge", return_value=True):
        result = qcxt._preprocess(
            program, device_info, 1000, basis_gates, '[["Z 1", 1.0]]', []
        )

    assert result == ([program], [1.0], [])


def test_preprocess_cuts_circuit_with_id_and_barrier(qcxt: Qcxt):
    device_info = make_device_info(coupling_fidelity=0.90)
    program = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[2] q;\n'
        "id q[1];\nbarrier q;\nsx q[0];\ncx q[0], q[1];\n"
    )

    with patch.object(Simulator, "judge", return_value=True):
        sub_programs, _coefficients, virtual_couplings = qcxt._preprocess(
            program, device_info, 1000, BASIS_GATES, CUT_SAFE_OPERATORS, []
        )

    assert len(sub_programs) == 4
    assert len(virtual_couplings) == 1


def test_preprocess_skips_qcxt_when_device_info_is_invalid(qcxt: Qcxt):
    device_info = make_device_info(coupling_fidelity=0.90)
    device_info.pop("couplings")

    result = qcxt._preprocess(BELL_QASM, device_info, 1000, BASIS_GATES, OPERATORS, [])

    assert result == ([BELL_QASM], [1.0], [])


def make_physical_device_info(*, coupling_fidelity: float) -> dict:
    return {
        "qubits": [
            {
                "id": 9,
                "fidelity": 0.999,
                "meas_error": {"readout_assignment_error": 0.01},
            },
            {
                "id": 11,
                "fidelity": 0.998,
                "meas_error": {"readout_assignment_error": 0.02},
            },
        ],
        "couplings": [
            {"control": 9, "target": 11, "fidelity": coupling_fidelity},
        ],
    }


def test_preprocess_keeps_physical_qubit_notation(qcxt: Qcxt):
    device_info = make_physical_device_info(coupling_fidelity=0.90)

    with patch.object(Simulator, "judge", return_value=True):
        sub_programs, _coefficients, virtual_couplings = qcxt._preprocess(
            PHYSICAL_BELL_QASM,
            device_info,
            1000,
            BASIS_GATES,
            CUT_SAFE_OPERATORS,
            [9, 11],
        )

    assert len(sub_programs) == 4
    assert len(virtual_couplings) == 1
    assert virtual_couplings[0]["control"] == 9
    assert virtual_couplings[0]["target"] == 11
    assert virtual_couplings[0]["cx_index"] == 0
    for program in sub_programs:
        assert "q[" not in program
        assert "qubit[" not in program
        assert "$9" in program
        assert "$11" in program
        assert "measure" in program
        assert "barrier" not in program


@pytest.mark.parametrize(
    ("control", "target", "device_info"),
    [
        (0, 1, make_device_info(coupling_fidelity=0.90)),
        (9, 11, make_physical_device_info(coupling_fidelity=0.90)),
    ],
)
def test_cut_preserves_observable_qubit_without_mapping_or_measurements(
    qcxt: Qcxt, control: int, target: int, device_info: dict
):
    program = f'OPENQASM 3.0; include "stdgates.inc"; cx ${control}, ${target};'
    # Without a layout, the Estimator infers the width from each exported QASM.
    with patch.object(Simulator, "judge", return_value=True):
        sub_programs, _, cuts = qcxt._preprocess(
            program,
            device_info,
            1000,
            BASIS_GATES,
            f'[["Z {target}", 1.0]]',
            [],
        )

    assert len(cuts) == 1
    assert len(sub_programs) == 4
    for sub_program in sub_programs:
        circuit = qasm3.loads(sub_program)
        assert circuit.layout is not None
        assert circuit.num_qubits == target + 1
        # Only the two terms without an X on the target need a barrier.
        assert circuit.count_ops().get("barrier", 0) == int("x" not in circuit.count_ops())
        circuit.remove_final_measurements()
        assert circuit.num_qubits == target + 1
        assert "barrier" not in circuit.count_ops()


@pytest.mark.parametrize(
    ("gates", "operators"),
    [("", '[["I", 1.0]]'), ("x q[0];", '[["Z 0", 1.0]]')],
    ids=["empty-circuit-with-identity", "single-qubit-gate"],
)
def test_preprocess_skips_cut_selection_without_cx(
    qcxt: Qcxt, gates: str, operators: str
):
    program = f'OPENQASM 3.0; include "stdgates.inc"; qubit[2] q;\n{gates}'
    with patch.object(qcxt, "_select_cuts", return_value=[]) as select_cuts:
        result = qcxt._preprocess(
            program,
            make_device_info(coupling_fidelity=0.90),
            1000,
            BASIS_GATES,
            operators,
            [],
        )

    select_cuts.assert_not_called()
    assert result == ([program], [1.0], [])


def test_build_operator_maps_terms_to_circuit_qubits():
    operator = _build_operator('[["X 0 Z 2", 1.5], ["I", 2.0]]', [2, 0, 5], 6)

    expected = SparsePauliOp.from_sparse_list(
        [("XZ", [2, 5], 1.5), ("", [], 2.0)], num_qubits=6
    )
    assert operator == expected
