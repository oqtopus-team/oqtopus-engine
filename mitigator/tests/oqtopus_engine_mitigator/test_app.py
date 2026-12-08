import random
from typing import Any

import numpy as np
import pytest
from pydantic.dataclasses import dataclass
from qiskit import (  # type: ignore[import-untyped]
    ClassicalRegister,
    QuantumCircuit,
    qasm3,
)
from qiskit.result import QuasiDistribution  # type: ignore[import-untyped]

from oqtopus_engine_core.interfaces.mitigator_interface.v1 import mitigator_pb2
from oqtopus_engine_mitigator.app import ErrorMitigator, get_measured_qubits


@dataclass
class MesError:
    p0m1: float
    p1m0: float


@dataclass
class Qubit:
    id: int
    t1: float
    t2: float
    gate_error: float
    mes_error: MesError


@dataclass
class DeviceTopology:
    name: str
    qubits: list[Qubit]


@pytest.fixture(scope="session")
def error_mitigator():
    return ErrorMitigator()


def test_get_measured_qubits_multiple_measures():
    # Patch qasm3.loads to return a mock object with multiple measure instructions
    program = 'OPENQASM 3.0; include "stdgates.inc"; bit[5] c; rz(pi/2) $3; sx $3; rz(pi/2) $3; rz(pi/2) $4; sx $4; rz(pi/2) $4; rz(pi/2) $7; sx $7; rz(pi/2) $7; cx $7, $5; rz(pi/2) $5; sx $5; rz(pi/2) $5; cx $4, $5; rz(pi/2) $4; sx $4; rz(pi/2) $4; cx $4, $1; rz(pi/2) $1; sx $1; rz(pi/2) $1; cx $3, $1; rz(pi/2) $1; sx $1; rz(pi/2) $1; rz(pi/2) $3; sx $3; rz(pi/2) $3; rz(pi/2) $5; sx $5; rz(pi/2) $5; c[0] = measure $7; c[1] = measure $5; c[2] = measure $4; c[3] = measure $1; c[4] = measure $3;'

    actual = get_measured_qubits(program)
    expected = [7, 5, 4, 1, 3]
    assert actual == expected


def test_ro_error_mitigation_uses_sparse_qubit_ids(error_mitigator):
    topology = mitigator_pb2.DeviceTopology(
        qubits=[
            mitigator_pb2.Qubit(id=63, mes_error=mitigator_pb2.MesError(p0m1=0.1)),
            mitigator_pb2.Qubit(id=10, mes_error=mitigator_pb2.MesError()),
        ],
    )
    program = "OPENQASM 3.0; bit[2] c; c[0] = measure $10; c[1] = measure $63;"
    counts = {"00": 900, "10": 100}

    _, quasi = error_mitigator.ro_error_mitigation_with_quasi_probabilities(
        topology, counts, program
    )
    expectation, _, _ = error_mitigator.ro_error_mitigation_expectation_values(
        topology, counts, program, ["ZI"]
    )

    assert quasi["00"] == pytest.approx(1.0)
    assert expectation == pytest.approx([1.0])

    with pytest.raises(ValueError, match="No readout calibration for measured qubit 1"):
        error_mitigator.ro_error_mitigation(
            topology, {"0": 1}, "OPENQASM 3.0; bit c; c = measure $1;"
        )


def test_ro_error_mitigation_expectation_values(error_mitigator):
    device_topology = DeviceTopology(
        name="sc",
        qubits=[
            Qubit(
                id=0,
                t1=100e-6,
                t2=100e-6,
                gate_error=1e-2,
                mes_error=MesError(p0m1=0.2, p1m0=0.0),
            ),
            Qubit(
                id=1,
                t1=100e-6,
                t2=100e-6,
                gate_error=1e-2,
                mes_error=MesError(p0m1=0.0, p1m0=0.0),
            ),
            Qubit(
                id=2,
                t1=100e-6,
                t2=100e-6,
                gate_error=1e-2,
                mes_error=MesError(p0m1=0.1, p1m0=0.15),
            ),
        ],
    )
    counts = {"00": 1200, "01": 6800, "10": 300, "11": 1700}
    circuit = QuantumCircuit(3, 2)
    circuit.measure([2, 0], [0, 1])

    expectation_values, standard_deviations, before_expectation_values = (
        error_mitigator.ro_error_mitigation_expectation_values(
            device_topology,
            counts,
            qasm3.dumps(circuit),
            ["ZI", "IZ", "ZZ", "II"],
        )
    )

    assert expectation_values == pytest.approx([1.0, -1.0, -1.0, 1.0])
    assert before_expectation_values == pytest.approx([0.6, -0.7, -0.42, 1.0])
    assert all(value > 0 for value in standard_deviations[:3])
    assert standard_deviations[3] == 0.0


def test_expectation_value_uses_optimized_contraction(
    error_mitigator: ErrorMitigator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device_topology = DeviceTopology(
        name="sc",
        qubits=[
            Qubit(
                id=index,
                t1=100e-6,
                t2=100e-6,
                gate_error=1e-2,
                mes_error=MesError(p0m1=0.0, p1m0=0.0),
            )
            for index in range(2)
        ],
    )
    circuit = QuantumCircuit(2, 2)
    circuit.measure(range(2), range(2))
    einsum_options = []
    original_einsum = np.einsum

    def tracked_einsum(*args: Any, **kwargs: Any) -> np.ndarray:
        einsum_options.append(kwargs.get("optimize"))
        return original_einsum(*args, **kwargs)

    monkeypatch.setattr(np, "einsum", tracked_einsum)

    expectation_values, _, _ = error_mitigator.ro_error_mitigation_expectation_values(
        device_topology,
        {"00": 1000},
        qasm3.dumps(circuit),
        ["ZZ"],
    )

    assert expectation_values == pytest.approx([1.0])
    assert einsum_options == ["greedy"]


def test_ro_error_mitigation_uses_expectation_register(error_mitigator):
    device_topology = DeviceTopology(
        name="sc",
        qubits=[
            Qubit(
                id=index,
                t1=100e-6,
                t2=100e-6,
                gate_error=1e-2,
                mes_error=MesError(p0m1=0.0, p1m0=0.0),
            )
            for index in range(2)
        ],
    )
    circuit = QuantumCircuit(2, 1)
    circuit.measure(1, 0)
    circuit.add_register(ClassicalRegister(1, "__c_Z"))
    circuit.measure(0, circuit.clbits[-1])

    expectation_values, _, _ = error_mitigator.ro_error_mitigation_expectation_values(
        device_topology,
        {"10": 500, "11": 500},
        qasm3.dumps(circuit),
        ["Z"],
    )

    assert expectation_values == pytest.approx([-1.0])


def test_req_expectation_value_mitigation_returns_expectation_values(
    error_mitigator,
):
    circuit = QuantumCircuit(1, 1)
    circuit.measure(0, 0)
    request = mitigator_pb2.ReqExpectationValueMitigationRequest(
        device_topology=mitigator_pb2.DeviceTopology(
            qubits=[
                mitigator_pb2.Qubit(
                    mes_error=mitigator_pb2.MesError(p0m1=0.1, p1m0=0.0)
                )
            ]
        ),
        counts={"0": 900, "1": 100},
        program=qasm3.dumps(circuit),
        paulis=["Z"],
    )

    response = error_mitigator.ReqExpectationValueMitigation(request, None)

    assert list(response.expectation_values) == pytest.approx([1.0])
    assert list(response.standard_deviation_upper_bounds)[0] > 0
    assert list(response.before_expectation_values) == pytest.approx([0.8])
    assert response.mitigation_details_available is True


def test_req_mitigation_returns_quasi_probabilities(
    error_mitigator: ErrorMitigator,
):
    circuit = QuantumCircuit(2, 1)
    circuit.measure(1, 0)
    request = mitigator_pb2.ReqMitigationRequest(  # type: ignore[attr-defined]
        device_topology=mitigator_pb2.DeviceTopology(  # type: ignore[attr-defined]
            qubits=[
                mitigator_pb2.Qubit(  # type: ignore[attr-defined]
                    mes_error=mitigator_pb2.MesError(),  # type: ignore[attr-defined]
                ),
                mitigator_pb2.Qubit(  # type: ignore[attr-defined]
                    mes_error=mitigator_pb2.MesError(  # type: ignore[attr-defined]
                        p0m1=0.1, p1m0=0.0
                    )
                )
            ]
        ),
        counts={"0": 900, "1": 100},
        program=qasm3.dumps(circuit),
    )

    response = error_mitigator.ReqMitigation(request, None)

    assert dict(response.quasi_probabilities) == {
        "0": pytest.approx(1.0),
        "1": pytest.approx(0.0, abs=1e-8),
    }
    assert response.mitigation_details_available is True


def test_ro_error_mitigation(error_mitigator):
    tolerance = 10
    device_topology = {
        "name": "anemone",
        "device_id": "anemone",
        "qubits": [
            {
                "id": 0,
                "physical_id": 16,
                "position": {"x": 0, "y": 8.88888888888889},
                "fidelity": 0.9965841095863902,
                "meas_error": {
                    "prob_meas1_prep0": 0.3323974609375,
                    "prob_meas0_prep1": 0.3970947265625,
                    "readout_assignment_error": 0.3629150390625,
                },
                "qubit_lifetime": {"t1": 2.5107063841533397, "t2": 5.011364719680054},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 1,
                "physical_id": 17,
                "position": {"x": 2.222222222222222, "y": 8.88888888888889},
                "fidelity": 0.999324072611772,
                "meas_error": {
                    "prob_meas1_prep0": 0.16162109375,
                    "prob_meas0_prep1": 0.207275390625,
                    "readout_assignment_error": 0.329345703125,
                },
                "qubit_lifetime": {"t1": 24.581372235073815, "t2": 11.176589609792144},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 2,
                "physical_id": 18,
                "position": {"x": 0, "y": 6.666666666666667},
                "fidelity": 0.9996653335131422,
                "meas_error": {
                    "prob_meas1_prep0": 0.154052734375,
                    "prob_meas0_prep1": 0.1993408203125,
                    "readout_assignment_error": 0.1722412109375,
                },
                "qubit_lifetime": {"t1": 22.69731343568506, "t2": 15.019474007535617},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 3,
                "physical_id": 19,
                "position": {"x": 2.222222222222222, "y": 6.666666666666667},
                "fidelity": 0.9991322438175152,
                "meas_error": {
                    "prob_meas1_prep0": 0.2884521484375,
                    "prob_meas0_prep1": 0.3282470703125,
                    "readout_assignment_error": 0.3155517578125,
                },
                "qubit_lifetime": {"t1": 24.72214845485995, "t2": 14.64287047050684},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 4,
                "physical_id": 20,
                "position": {"x": 3.3333333333333335, "y": 8.88888888888889},
                "fidelity": 0.9992133717596725,
                "meas_error": {
                    "prob_meas1_prep0": 0.2703857421875,
                    "prob_meas0_prep1": 0.2750244140625,
                    "readout_assignment_error": 0.2913818359375,
                },
                "qubit_lifetime": {"t1": 16.720393872775432, "t2": 17.291874372678198},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 5,
                "physical_id": 21,
                "position": {"x": 5.555555555555555, "y": 8.88888888888889},
                "fidelity": 0.9991630703335777,
                "meas_error": {
                    "prob_meas1_prep0": 0.099365234375,
                    "prob_meas0_prep1": 0.1490478515625,
                    "readout_assignment_error": 0.13604736328125,
                },
                "qubit_lifetime": {"t1": 34.41207265698719, "t2": 10.045905324013084},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 6,
                "physical_id": 22,
                "position": {"x": 3.3333333333333335, "y": 6.666666666666667},
                "fidelity": 0.9986489068293254,
                "meas_error": {
                    "prob_meas1_prep0": 0.165771484375,
                    "prob_meas0_prep1": 0.335205078125,
                    "readout_assignment_error": 0.230224609375,
                },
                "qubit_lifetime": {"t1": 13.043140067514669, "t2": 8.109249038330857},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
            {
                "id": 7,
                "physical_id": 23,
                "position": {"x": 5.555555555555555, "y": 6.666666666666667},
                "fidelity": 0.9981263105849967,
                "meas_error": {
                    "prob_meas1_prep0": 0.1497802734375,
                    "prob_meas0_prep1": 0.2210693359375,
                    "readout_assignment_error": 0.1826171875,
                },
                "qubit_lifetime": {"t1": 3.176197834631957, "t2": 6.294820561830519},
                "gate_duration": {"rz": 0, "sx": 16, "x": 24},
            },
        ],
        "couplings": [
            {
                "control": 0,
                "target": 1,
                "fidelity": 0.9682302660139286,
                "gate_duration": {"rzx90": 96},
            },
            {
                "control": 0,
                "target": 2,
                "fidelity": 0.9565445524490949,
                "gate_duration": {"rzx90": 112},
            },
            {
                "control": 3,
                "target": 6,
                "fidelity": 0.9258358706044788,
                "gate_duration": {"rzx90": 112},
            },
            {
                "control": 3,
                "target": 1,
                "fidelity": 0.9738254159121394,
                "gate_duration": {"rzx90": 80},
            },
            {
                "control": 3,
                "target": 2,
                "fidelity": 0.9334396602126768,
                "gate_duration": {"rzx90": 112},
            },
            {
                "control": 4,
                "target": 6,
                "fidelity": 0.9301881075382838,
                "gate_duration": {"rzx90": 128},
            },
            {
                "control": 4,
                "target": 5,
                "fidelity": 0.9744529843815672,
                "gate_duration": {"rzx90": 112},
            },
            {
                "control": 4,
                "target": 1,
                "fidelity": 0.9688870005185481,
                "gate_duration": {"rzx90": 96},
            },
            {
                "control": 7,
                "target": 5,
                "fidelity": 0.9918206269664449,
                "gate_duration": {"rzx90": 96},
            },
            {
                "control": 7,
                "target": 6,
                "fidelity": 0.9117222527155628,
                "gate_duration": {"rzx90": 112},
            },
        ],
        "calibrated_at": "2025-07-01T08:50:26.567095+09:00",
    }
    qubits = [
        Qubit(
            id=device_topology["qubits"][i]["id"],
            t1=device_topology["qubits"][i]["qubit_lifetime"]["t1"] * 1e-6,
            t2=device_topology["qubits"][i]["qubit_lifetime"]["t2"] * 1e-6,
            gate_error=device_topology["qubits"][i]["fidelity"],
            mes_error=MesError(
                p0m1=device_topology["qubits"][i]["meas_error"]["prob_meas1_prep0"],
                p1m0=device_topology["qubits"][i]["meas_error"]["prob_meas0_prep1"],
            ),
        )
        for i in range(8)
    ]
    device_topology = DeviceTopology(name="sc", qubits=qubits)
    counts = {
        "01011": 13,
        "00010": 24,
        "01100": 34,
        "10111": 20,
        "11111": 62,
        "01101": 24,
        "10110": 24,
        "00000": 122,
        "10001": 21,
        "00100": 44,
        "10101": 12,
        "11100": 37,
        "00011": 28,
        "01111": 36,
        "10011": 13,
        "11101": 31,
        "00110": 19,
        "01110": 39,
        "01000": 38,
        "00101": 11,
        "10000": 80,
        "11011": 24,
        "01010": 20,
        "01001": 13,
        "11010": 24,
        "11110": 63,
        "10010": 21,
        "10100": 29,
        "00001": 35,
        "00111": 13,
        "11000": 34,
        "11001": 16,
    }
    program = 'OPENQASM 3.0; include "stdgates.inc"; bit[5] c; rz(pi/2) $3; sx $3; rz(pi/2) $3; rz(pi/2) $4; sx $4; rz(pi/2) $4; rz(pi/2) $7; sx $7; rz(pi/2) $7; cx $7, $5; rz(pi/2) $5; sx $5; rz(pi/2) $5; cx $4, $5; rz(pi/2) $4; sx $4; rz(pi/2) $4; cx $4, $1; rz(pi/2) $1; sx $1; rz(pi/2) $1; cx $3, $1; rz(pi/2) $1; sx $1; rz(pi/2) $1; rz(pi/2) $3; sx $3; rz(pi/2) $3; rz(pi/2) $5; sx $5; rz(pi/2) $5; c[0] = measure $7; c[1] = measure $5; c[2] = measure $4; c[3] = measure $1; c[4] = measure $3;'
    mitigated_counts = error_mitigator.ro_error_mitigation(
        device_topology, counts, program
    )
    assert abs(mitigated_counts["00000"] - 288) <= tolerance
    assert abs(mitigated_counts["11111"] - 178) <= tolerance


def test_ro_error_mitigation_random(error_mitigator):
    # set test parameters
    num_qubits = 64
    num_measure = 5
    shots = 10000
    min_p0m1 = 0.8
    min_p1m0 = 0.9
    tolerance = 1

    # prepare 64 qubits topology
    qubits = [
        Qubit(
            id=i,
            t1=100e-6,
            t2=100e-6,
            gate_error=1e-2,
            mes_error=MesError(
                p0m1=random.uniform(min_p0m1, 1.0), p1m0=random.uniform(min_p1m0, 1.0)
            ),
        )
        for i in range(num_qubits)
    ]
    device_topology = DeviceTopology(name="sc", qubits=qubits)

    # prepare random counts follow normal distribution
    keys = np.array([f"{i:b}".zfill(num_measure) for i in range(2**num_measure)])
    norm_random = np.random.normal(0, 1, shots)
    values = np.histogram(norm_random, 2**num_measure)[0]
    counts = dict(zip(keys, values, strict=False))

    # prepare measured_qubits
    qc = QuantumCircuit(num_qubits, num_measure)

    # choose random measurement
    measured = np.random.choice(num_qubits, size=num_measure, replace=False)

    # measure selected qubits
    for idx, q in enumerate(measured):
        qc.measure(q, idx)
    program = qasm3.dumps(qc)

    # call Error Mitigation function
    mitigated_counts = error_mitigator.ro_error_mitigation(
        device_topology, counts, program
    )

    # calculate excpect counts
    expected_mmat = 1
    for i in get_measured_qubits(program):
        amat = np.array(
            [
                [
                    1 - qubits[i].mes_error.p0m1,
                    qubits[i].mes_error.p1m0,
                ],
                [
                    qubits[i].mes_error.p0m1,
                    1 - qubits[i].mes_error.p1m0,
                ],
            ],
            dtype=float,
        )
        try:
            mmat = np.linalg.inv(amat)
        except np.linalg.LinAlgError:
            mmat = np.linalg.pinv(amat)
        expected_mmat = np.kron(mmat, expected_mmat)

    expected_values = np.dot(expected_mmat, np.array(values))
    expected_quasi_counts = dict(zip(keys, expected_values, strict=False))
    quasi_dist = QuasiDistribution(expected_quasi_counts, shots)
    nearest_prob = quasi_dist.nearest_probability_distribution()
    expected_counts = nearest_prob.binary_probabilities(num_bits=num_measure)

    # assertion
    for key in mitigated_counts.keys():
        assert abs(expected_counts[key] - mitigated_counts[key]) <= tolerance
