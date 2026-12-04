import pytest
from qiskit import QuantumCircuit  # type: ignore[import-untyped]

from oqtopus_engine_mitigator.qcxt.device import DeviceData
from oqtopus_engine_mitigator.qcxt.solver import (
    _CutProblem,
    CutSelector,
    CutSettings,
    _CxEdge,
    select_cuts,
)


def make_device(*, two_qubit_fidelities: dict[tuple[int, int], float]) -> DeviceData:
    qubit_ids = sorted({q for pair in two_qubit_fidelities for q in pair})
    return DeviceData(
        one_qubit_fidelities=dict.fromkeys(qubit_ids, 0.999),
        two_qubit_fidelities=two_qubit_fidelities,
        readout_errors=dict.fromkeys(qubit_ids, 0.01),
    )


def test_solve_truncates_low_fidelity_cuts_to_max_cuts():
    device = make_device(
        two_qubit_fidelities={(0, 1): 0.90, (1, 2): 0.85, (0, 2): 0.80},
    )
    selector = CutSelector(
        device,
        CutSettings(max_cuts=2, fidelity_threshold=0.96, min_partition_ratio=0.0),
    )
    qc = QuantumCircuit(3)
    qc.cx(0, 1)
    qc.cx(1, 2)
    qc.cx(0, 2)

    cuts = selector.solve(selector.circuit_to_graph(qc, {0, 1, 2}))

    # Only max_cuts (=2) cuts remain.
    assert len(cuts) == 2
    selected_fidelities = sorted(cut.fidelity for cut in cuts)
    assert selected_fidelities == pytest.approx([0.80, 0.85])
    # The highest-fidelity low edge (0.90) is dropped by the count truncation.
    assert all(cut.fidelity != pytest.approx(0.90) for cut in cuts)


def test_solve_sets_cx_index_to_cx_ordinal():
    device = make_device(two_qubit_fidelities={(0, 1): 0.90, (1, 2): 0.99})
    selector = CutSelector(
        device,
        CutSettings(max_cuts=1, fidelity_threshold=0.96, min_partition_ratio=0.0),
    )
    qc = QuantumCircuit(3)
    qc.h(0)
    qc.cx(1, 2)
    qc.cx(0, 1)
    graph = selector.circuit_to_graph(qc, {0, 1, 2})
    # The graph lists the edges by node, so the second CX comes first.
    assert [key for _, _, key in graph.edges(keys=True)] == [1, 0]

    cuts = selector.solve(graph)

    assert len(cuts) == 1
    assert (cuts[0].control, cuts[0].target) == (0, 1)
    assert cuts[0].cx_index == 1
    assert cuts[0].instruction_index == 2


def test_select_cuts_cuts_high_fidelity_cx_to_balance_partitions():
    problem = _CutProblem(
        qubit_fidelities=dict.fromkeys(range(4), 0.999),
        edges=(
            _CxEdge(
                control=0, target=1, fidelity=0.99, instruction_index=0, cx_index=0
            ),
            _CxEdge(
                control=1, target=2, fidelity=0.99, instruction_index=1, cx_index=1
            ),
            _CxEdge(
                control=2, target=3, fidelity=0.99, instruction_index=2, cx_index=2
            ),
        ),
        settings=CutSettings(
            max_cuts=3, fidelity_threshold=0.96, min_partition_ratio=0.4
        ),
    )

    cuts = select_cuts(problem)

    # Only the split {0, 1} | {2, 3} needs a single cut.
    assert [(cut.control, cut.target) for cut in cuts] == [(1, 2)]


def test_select_cuts_falls_back_to_lowest_fidelity_cuts_when_infeasible():
    problem = _CutProblem(
        qubit_fidelities=dict.fromkeys(range(4), 0.999),
        edges=(
            _CxEdge(
                control=0, target=1, fidelity=0.99, instruction_index=0, cx_index=0
            ),
            _CxEdge(
                control=1, target=2, fidelity=0.97, instruction_index=1, cx_index=1
            ),
            _CxEdge(
                control=2, target=3, fidelity=0.98, instruction_index=2, cx_index=2
            ),
        ),
        # No partition holds more than half of the total fidelity on both sides.
        settings=CutSettings(
            max_cuts=2, fidelity_threshold=0.96, min_partition_ratio=0.6
        ),
    )

    cuts = select_cuts(problem)

    # The worst max_cuts (=2) edges are cut even though none is below the threshold.
    assert [(cut.control, cut.target) for cut in cuts] == [(1, 2), (2, 3)]
