from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Self

import networkx as nx  # type: ignore[import-untyped]
import numpy as np
from scipy.optimize import (  # type: ignore[import-untyped]
    Bounds,
    LinearConstraint,
    OptimizeResult,
    milp,
)
from scipy.sparse import coo_matrix  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from qiskit import QuantumCircuit  # type: ignore[import-untyped]

    from oqtopus_engine_mitigator.qcxt.device import DeviceData

logger = logging.getLogger(__name__)

_MIN_ERROR_RATE = 1e-9
_BINARY_THRESHOLD = 0.5


@dataclass(frozen=True)
class CutSettings:
    """Settings of the cut selection.

    Attributes:
        max_cuts: Maximum number of cuts allowed.
        fidelity_threshold: Fidelity threshold below which cuts are forced.
        min_partition_ratio: Minimum ratio of total node fidelity for partitioning.

    """

    max_cuts: int
    fidelity_threshold: float
    min_partition_ratio: float


@dataclass(frozen=True)
class _CxEdge:
    """One CX gate as the MIP input.

    Attributes:
        control: The control qubit index of the CX gate.
        target: The target qubit index of the CX gate.
        fidelity: The fidelity of the CX gate.
        instruction_index: The index of the instruction in the original circuit.
        cx_index: The 0-based ordinal of the CX gate among the CX gates.

    """

    control: int
    target: int
    fidelity: float
    instruction_index: int
    cx_index: int


@dataclass(frozen=True)
class SelectedCut:
    """One CX gate selected to be cut.

    Attributes:
        control: The control qubit index of the CX gate.
        target: The target qubit index of the CX gate.
        cx_index: The 0-based ordinal of the CX gate among the CX gates.
        fidelity: The fidelity of the CX gate.
        instruction_index: The index of the instruction in the original circuit.

    """

    control: int
    target: int
    cx_index: int
    fidelity: float
    instruction_index: int

    @classmethod
    def from_edge(cls, edge: _CxEdge) -> Self:
        """Create the cut of a CX edge.

        Returns:
            A SelectedCut with the fields of the edge.

        """
        return cls(
            control=edge.control,
            target=edge.target,
            cx_index=edge.cx_index,
            fidelity=edge.fidelity,
            instruction_index=edge.instruction_index,
        )


@dataclass(frozen=True)
class _CutProblem:
    """Input of the cut selection problem and the column layout of its MIP variables.

    Attributes:
        qubit_fidelities: Fidelity of each qubit, in the order of the x variables.
        edges: CX gates, in the order of the z variables.
        settings: Settings of the cut selection.

    """

    qubit_fidelities: dict[int, float]
    edges: tuple[_CxEdge, ...]
    settings: CutSettings

    @cached_property
    def x_cols(self) -> dict[int, int]:
        """Column of the partition variable x of each qubit."""
        return {qubit: col for col, qubit in enumerate(self.qubit_fidelities)}

    @property
    def z_cols(self) -> range:
        """Columns of the cut variables z, in the order of edges."""
        start = len(self.qubit_fidelities)
        return range(start, start + len(self.edges))

    @property
    def num_vars(self) -> int:
        """Total number of MIP variables."""
        return len(self.qubit_fidelities) + len(self.edges)

    def low_fidelity_edge_indices(self) -> list[int]:
        """Edge indices whose fidelity is below the fidelity_threshold.

        Returns:
            A list of edge indices (no fidelity-based ordering).

        """
        return [
            k
            for k, edge in enumerate(self.edges)
            if edge.fidelity < self.settings.fidelity_threshold
        ]

    def take_lowest_fidelity_edge_indices(self, edge_indices: list[int]) -> list[int]:
        """Sort edge indices by fidelity and return the lowest ones up to max_cuts.

        Returns:
            The edge indices sorted by fidelity, limited to max_cuts.

        """
        sorted_indices = sorted(edge_indices, key=lambda k: self.edges[k].fidelity)
        return sorted_indices[: self.settings.max_cuts]

    def forced_cut_edge_indices(self) -> set[int]:
        """Select indices of edges that must be cut based on the fidelity threshold.

        Edges whose fidelity is below the threshold are forced to be cut,
        limited to the worst max_cuts of them.

        Returns:
            A set of edge indices that are forced to be cut.

        """
        return set(
            self.take_lowest_fidelity_edge_indices(self.low_fidelity_edge_indices())
        )

    def fallback_cut_edge_indices(self) -> set[int]:
        """Select indices of edges to cut when the MIP solver fails.

        The worst max_cuts of all edges are cut, regardless of the threshold.

        Returns:
            A set of edge indices to cut as the fallback.

        """
        return set(self.take_lowest_fidelity_edge_indices(list(range(len(self.edges)))))


@dataclass
class _ConstraintBuilder:
    """Linear constraints collected as COO triplets and the bounds of each row."""

    rows: list[int] = field(default_factory=list)
    cols: list[int] = field(default_factory=list)
    vals: list[float] = field(default_factory=list)
    lower: list[float] = field(default_factory=list)
    upper: list[float] = field(default_factory=list)
    row_count: int = 0

    def add_constraint(
        self,
        terms: list[tuple[int, float]],
        *,
        lower: float,
        upper: float,
    ) -> None:
        """Append a new linear constraint row to the builder.

        Args:
            terms: A list of (column_index, coefficient) pairs.
            lower: Lower bound for the constraint.
            upper: Upper bound for the constraint.

        """
        for col, val in terms:
            self.rows.append(self.row_count)
            self.cols.append(col)
            self.vals.append(val)
        self.lower.append(lower)
        self.upper.append(upper)
        self.row_count += 1


class CutSelector:
    """Select CX gates to cut in a quantum circuit using a MIP formulation.

    Attributes:
        device: Fidelities of the device qubits and couplings.
        settings: Settings of the cut selection.

    """

    def __init__(self, device: DeviceData, settings: CutSettings) -> None:
        self.device = device
        self.settings = settings

    def circuit_to_graph(
        self, circuit: QuantumCircuit, qubits: set[int]
    ) -> nx.MultiDiGraph:
        """Build a graph with the given qubits as nodes and the CX gates as edges.

        Gates other than CX are ignored.

        Returns:
            The graph, with the fidelity on every node and edge.

        """
        graph = nx.MultiDiGraph()

        # Nodes and edges use circuit qubit indices as the device qubit IDs.
        for qubit in qubits:
            graph.add_node(qubit, fidelity=self.device.one_qubit_fidelities[qubit])

        cx_index = 0
        for instruction_index, instruction in enumerate(circuit.data):
            if instruction.operation.name != "cx":
                continue
            control = circuit.find_bit(instruction.qubits[0]).index
            target = circuit.find_bit(instruction.qubits[1]).index

            graph.add_edge(
                control,
                target,
                key=cx_index,
                fidelity=self.device.two_qubit_fidelities[control, target],
                instruction_index=instruction_index,
            )
            cx_index += 1

        return graph

    def solve(self, graph: nx.MultiDiGraph) -> list[SelectedCut]:
        """Select the CX gates to cut by solving the MIP problem.

        Returns:
            The CX gates to cut.

        """
        problem = _CutProblem(
            qubit_fidelities={
                qubit: data["fidelity"] for qubit, data in graph.nodes(data=True)
            },
            edges=tuple(
                _CxEdge(
                    control=control,
                    target=target,
                    fidelity=data["fidelity"],
                    instruction_index=data["instruction_index"],
                    cx_index=key,
                )
                for control, target, key, data in graph.edges(keys=True, data=True)
            ),
            settings=self.settings,
        )
        return select_cuts(problem)


def select_cuts(problem: _CutProblem) -> list[SelectedCut]:
    """Select the CX gates to cut by solving the MIP problem.

    Returns:
        The CX gates to cut.

    """
    # Worst-fidelity edges are forced to be cut up front.
    forced_cuts = problem.forced_cut_edge_indices()
    logger.debug(
        "Forced cuts (below fidelity threshold): count=%d",
        len(forced_cuts),
    )

    result = milp(
        c=_build_objective(problem, forced_cuts),
        constraints=_build_constraints(problem),
        integrality=np.ones(problem.num_vars),
        bounds=_build_bounds(problem, forced_cuts),
    )

    # Without a feasible partition, the worst edges are cut regardless of the threshold.
    if not result.success:
        logger.debug(
            "MIP solver failed with status %s. "
            "Falling back to the lowest-fidelity cuts up to max_cuts=%d.",
            result.message,
            problem.settings.max_cuts,
        )
        return [
            SelectedCut.from_edge(problem.edges[k])
            for k in sorted(problem.fallback_cut_edge_indices())
        ]

    return _collect_cuts_from_solution(result, problem)


def _cut_cost(edge: _CxEdge) -> float:
    """Calculate the cost of cutting one CX gate.

    Returns:
        The cost, which grows with the fidelity of the gate.

    """
    return edge.fidelity / max(1.0 - edge.fidelity, _MIN_ERROR_RATE)


def _build_objective(problem: _CutProblem, forced_cuts: set[int]) -> np.ndarray:
    """Construct the objective function for the MIP problem.

    Returns:
        The objective coefficients: the cut cost of each non-forced edge.

    """
    objective = np.zeros(problem.num_vars)
    for k, edge in enumerate(problem.edges):
        if k not in forced_cuts:
            objective[problem.z_cols[k]] = _cut_cost(edge)
    return objective


def _build_bounds(problem: _CutProblem, forced_cuts: set[int]) -> Bounds:
    """Construct the variable bounds for the MIP problem.

    Returns:
        The bounds [0, 1] of every variable, with the forced cuts pinned to 1.

    """
    lower = np.zeros(problem.num_vars)
    for k in forced_cuts:
        lower[problem.z_cols[k]] = 1.0
    return Bounds(lower, np.ones(problem.num_vars))


def _add_cut_indicator_constraints(
    builder: _ConstraintBuilder, problem: _CutProblem
) -> None:
    """Enforce logical constraints between node assignments and cut variables."""
    for k, edge in enumerate(problem.edges):
        control_col = problem.x_cols[edge.control]
        target_col = problem.x_cols[edge.target]
        z_col = problem.z_cols[k]
        # Enforce z_k >= |x_control - x_target|.
        builder.add_constraint(
            [(control_col, -1.0), (target_col, 1.0), (z_col, 1.0)],
            lower=0.0,
            upper=np.inf,
        )
        builder.add_constraint(
            [(control_col, 1.0), (target_col, -1.0), (z_col, 1.0)],
            lower=0.0,
            upper=np.inf,
        )


def _add_max_cuts_constraint(builder: _ConstraintBuilder, problem: _CutProblem) -> None:
    """Add a constraint to limit the total number of cuts to max_cuts."""
    terms = [(z_col, 1.0) for z_col in problem.z_cols]
    builder.add_constraint(terms, lower=0.0, upper=float(problem.settings.max_cuts))


def _add_balance_constraint(builder: _ConstraintBuilder, problem: _CutProblem) -> None:
    """Add a constraint to balance the total node fidelity across two partitions."""
    total = sum(problem.qubit_fidelities.values())
    terms = [
        (problem.x_cols[qubit], fidelity)
        for qubit, fidelity in problem.qubit_fidelities.items()
    ]
    builder.add_constraint(
        terms,
        lower=problem.settings.min_partition_ratio * total,
        upper=(1.0 - problem.settings.min_partition_ratio) * total,
    )


def _build_constraints(problem: _CutProblem) -> LinearConstraint:
    """Construct the linear constraints of the MIP problem.

    Returns:
        The cut indicator, max-cuts and balance constraints as one LinearConstraint.

    """
    builder = _ConstraintBuilder()
    _add_cut_indicator_constraints(builder, problem)
    _add_max_cuts_constraint(builder, problem)
    _add_balance_constraint(builder, problem)

    matrix = coo_matrix(
        (builder.vals, (builder.rows, builder.cols)),
        shape=(builder.row_count, problem.num_vars),
    )
    return LinearConstraint(matrix, builder.lower, builder.upper)


def _collect_cuts_from_solution(
    result: OptimizeResult, problem: _CutProblem
) -> list[SelectedCut]:
    """Extract the selected cuts from the MIP solution.

    Returns:
        The cuts of the edges whose z variable is 1 in the solution.

    """
    z = np.asarray(result.x[problem.z_cols])
    cut_indices = np.flatnonzero(z > _BINARY_THRESHOLD).tolist()
    return [SelectedCut.from_edge(problem.edges[k]) for k in cut_indices]
