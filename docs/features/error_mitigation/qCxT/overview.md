# qCxT: Quantum Circuit Cutting with Transpilation

qCxT is a gate-cutting error mitigation technique that reduces the effect of
device noise by decomposing selected CX gates into Pauli operator terms. Each
decomposition term defines a subcircuit, and qCxT executes these subcircuits
separately on the device. The results are then aggregated using the
decomposition coefficients to recover an estimate with improved accuracy.

## 1. Configuration and Pipeline Placement

A job enables qCxT by setting `mitigation_info.qcxt` to `True`. Jobs without
qCxT enabled pass through unchanged.

Whether qCxT is run is decided only by whether the user has enabled it with
`mitigation_info.qcxt`. It does not depend on the transpiler setting: qCxT runs
when the user enables it, even if no transpiler is specified, and is not run
when the user does not enable it.

`QcxtStep` performs circuit decomposition during pre-process, before the job
reaches the device. It splits an estimation job into child jobs, each
representing a subcircuit obtained by replacing selected CX gates with
Pauli operator terms. During post-process, `QcxtStep` joins child results back
to form the parent estimation result.

qCxT is currently limited to `estimation` job type only. Sampling jobs are not supported.

## 2. Gate-Cutting Concept

CX gates are expensive on near-term quantum devices due to their higher error
rates. Gate cutting replaces a CX gate with a linear combination of Pauli
operators:

$$
CX = \frac{1}{2} (I \otimes I + Z \otimes I + I \otimes X - Z \otimes X),
$$

where the left operator acts on the control qubit and the right operator acts
on the target qubit. Each term represents a Pauli operator pair (one on each
qubit). By replacing the CX gate with the corresponding Pauli operators for
each term, qCxT creates subcircuits. For $k$ selected cuts, the method
generates $4^k$ subcircuits (one per combination of decomposition terms), each
with a corresponding decomposition coefficient.

By executing each subcircuit on the device and aggregating their results
with the decomposition coefficients, qCxT recovers an estimate of the original
CX gate's effect while potentially avoiding the higher error rates
associated with the gate itself.

The weighted sum is not an identity for expectation values in general, because
the cross terms between different Pauli terms are dropped. qCxT therefore
applies the cuts only when a noiseless simulation confirms that the value is
unchanged (see Section 5.2).

## 3. Cut Selection Problem

The choice of which CX gates to cut affects both the number of subcircuits
generated and the potential improvement in result accuracy. qCxT selects cuts
to optimize this tradeoff.

### 3.1 Cut Selection Strategy

The cut selector uses a mixed-integer programming (MIP) formulation to choose
which CX gates to cut based on:

- **Gate fidelity**: CX gates with lower fidelity (higher error rates) are
  priority candidates for cutting.
- **Circuit structure**: The selection works on the graph of the circuit
  (qubits as nodes, CX gates as edges), annotated with the device's qubit
  and CX gate fidelity data.
- **Partition balance**: A constraint requires each side of the partition to
  hold at least `min_partition_ratio` of the total qubit fidelity. The default
  `0.0` disables it.
- **Maximum cut count**: An upper limit on the number of cuts controls the
  exponential growth of subcircuits.
- **Fidelity threshold**: CX gates below a specified fidelity threshold are
  forced to be cut.

If the MIP solver fails, the method falls back to selecting the lowest-fidelity
CX gates up to the maximum cut limit.

### 3.2 Device Data and Fidelities

The `DeviceData` class holds:

| Attribute | Purpose |
| --- | --- |
| `one_qubit_fidelities` | Per-qubit single-qubit gate fidelity (used in cut selection and noisy simulation). |
| `two_qubit_fidelities` | Per-pair CX gate fidelity (used in cut selection and noisy simulation). |
| `readout_errors` | Per-qubit measurement error rates (used in noisy simulation for error reduction judgment). |

The cut selector uses `one_qubit_fidelities` and `two_qubit_fidelities` to
annotate the circuit graph and formulate the MIP problem. The simulator also
uses them as the gate noise of its noisy simulations. The
`readout_errors` are used only by the simulator to evaluate the error
reduction judgment by running noisy simulations that include measurement noise.

## 4. Split/Join Pipeline

```mermaid
flowchart LR
    Parent["Parent estimation job<br/>(original circuit)"]
    PreProc["QcxtStep.pre_process"]
    Parent -->|mitigation_info.qcxt=true| PreProc
    PreProc -->|MIP solver| CutSel["Cut selection"]
    CutSel --> GenSub["Generate subcircuits"]
    GenSub --> Decide{"Error reduction?<br/>(simulate)"}
    Decide -->|Yes| Split["SPLIT_FOR_JOIN"]
    Decide -->|No| NoSplit["Keep original<br/>circuit"]
    Split -->|create child jobs| Children["Child jobs<br/>(subcircuits)"]
    NoSplit --> Single["Single child job<br/>(original circuit)"]
    Children --> Device["Execute on device"]
    Single --> Device
    Device --> PostProc["QcxtStep.post_process"]
    PostProc --> Join["JOIN"]
    Join --> Aggregate["QcxtStep.join_jobs<br/>(aggregate results)"]
    Aggregate --> Final["Final estimation result"]
```

### 4.1 Job Hierarchy

qCxT execution creates a multi-level job hierarchy, where $k$ denotes the number
of selected CX gates to cut and $g$ denotes the number of measurement groups
of the Pauli operator terms in the downstream Estimator step:

- **Parent job**: The original estimation job submitted with `mitigation_info.qcxt=True`.

- **Child jobs** (generated by qCxT): Up to $4^k$ child jobs are created by
  `QcxtStep.pre_process`, each representing a subcircuit where the $k$ selected
  CX gates are replaced by Pauli operator terms.

- **Grandchild jobs** (generated by Estimator): For each of the $4^k$ child jobs,
  the downstream Estimator step generates $g$ sampling grandchild jobs (one per
  measurement group). This means each child job is further split
  into $g$ measurement jobs before device execution.

The join operations occur in reverse order: Estimator aggregates grandchild
results per child job, then qCxT aggregates child results to produce the final
parent result.

**Device execution overhead**: The total number of jobs executed on the device
is the product of the number of subcircuits and the number of measurement
groups:

$$\text{Total device jobs} = 4^k \times g$$

This overhead must be weighed against the potential error reduction from avoiding
low-fidelity CX gates.

### 4.2 Pre-process Phase

`QcxtStep.pre_process` performs:

1. **Parse the program**: Load the OpenQASM 3 circuit using `qiskit.qasm3.loads()`.
   If no transpiler is specified, the circuit's classical register declarations
   (e.g., `[0]`, `[1]`, ...) are interpreted as dollar-prefixed identifiers
   (e.g., `$0`, `$1`, ...) following the same convention as the device gateway.
   This allows classical bit addressing to be consistent across the pipeline.
2. **Build circuit graph**: Represent the qubits used by the circuit and the
   observable as nodes and the CX gates of the circuit as edges, annotated
   with device fidelity values.
3. **Solve MIP problem**: Select CX gates to cut based on fidelity and partition
   balance using a mixed-integer linear programming (MILP) formulation.

   **MIP Formulation**: The circuit is represented as a directed multigraph
   $G = (V, E)$ where the nodes $V$ represent qubits and the edges $E$
   represent CX gates. Let $x_i \in \{0, 1\}$
   denote the partition assignment of qubit $i$ (0 or 1), and let $z_e \in \{0, 1\}$
   denote whether edge $e$ (CX gate) is cut. Let $f_i$ denote the fidelity of
   qubit $i$ and $f_e$ denote the fidelity of edge $e$. The problem is formulated as:

   $$
   \begin{aligned}
   \text{minimize} \quad
   & \sum_{e \in E} \frac{f_e}{1 - f_e} z_e \\
   \text{subject to} \quad
   & z_e \geq |x_i - x_j|, \quad \forall e = (i, j) \in E,
     && \text{(cut indicator)} \\
   & \sum_{e \in E} z_e \leq K_{\max},
     && \text{(cut count limit)} \\
   & r_{\min} F \leq \sum_{i \in V} f_i x_i \leq (1 - r_{\min}) F,
     && \text{(partition balance)} \\
   & x_i \in \{0, 1\}, \quad \forall i \in V, \qquad
     z_e \in \{0, 1\}, \quad \forall e \in E,
   \end{aligned}
   $$

   where $F = \sum_{i \in V} f_i$ is the total qubit fidelity,
   $r_{\min} = \text{min\_partition\_ratio}$, and $K_{\max} = \text{max\_cuts}$.

   **Algorithm**: The CutSelector formulates this optimization problem:
   - Assign qubits to two partitions (partition 0 and 1) via binary variables $x_i$.
   - Decide whether each CX gate $e$ crosses the partition boundary (cut = 1) or
     stays within (cut = 0) via binary variables $z_e$.
   - Enforce constraints: (a) Cut indicator: edge $e = (i,j)$ is cut if
     $x_i \neq x_j$ (partition boundary crossing); (b) Cut count: at most
     `max_cuts` edges; (c) Balance: each partition holds fidelity between
     `min_partition_ratio` and `1 - min_partition_ratio` times the total;
     (d) CX gates below
     `fidelity_threshold` are forced to cut by pinning $z_e = 1$.
   - Minimize objective: each cut costs $f_e / (1 - f_e)$, so the solver cuts as
     few CX gates as the constraints allow and prefers low-fidelity edges (high
     error rate).
   - If the MILP solver fails (e.g., no feasible solution), fall back to a
     greedy heuristic: select the `max_cuts` lowest-fidelity CX gates.

4. **Generate subcircuits**: For each combination of Pauli decompositions
   on the selected CX gates, create a subcircuit where the CX gates are
   replaced by the corresponding Pauli operator terms (translated to the
   target basis), and compute the decomposition coefficient for each.
5. **Decide to cut**: Evaluate the job's observable by simulation. Apply the
   cuts only if the noiseless value is the same with and without the cuts, and
   the noisy gate-cut value is closer to the ideal value than the noisy
   standard (non-cut) value.
6. **Create child jobs**: If cuts are beneficial, split the parent job into
   child jobs (one per subcircuit). Otherwise, split it into a single child
   job that holds the original circuit with coefficient 1.

The pre-process also keeps the original circuit, without selecting cuts, when
either of the following holds:

- The circuit contains an instruction other than a basis gate (`basis_gates`)
  or a barrier, a gate with an unbound parameter, or a mid-circuit `measure`
  or `reset`.
- The circuit contains a non-Clifford gate and uses more than
  `max_non_clifford_qubits` qubits.

If `max_cuts=0` or no cuts are selected, the parent job is likewise split into
a single child job that holds the original circuit.

### 4.3 Device Execution

Each child job is executed on the device as a normal
estimation job. The device returns expectation values and standard deviations
for the requested Pauli operators, computed from the measurement results of
the subcircuit.

### 4.4 Post-process and Join Phases

`QcxtStep.post_process` signals the join operation for each child job.

`QcxtStep.join_jobs` aggregates the child results:

1. **Collect child results**: Gather expectation values and standard deviations
   from all child jobs.
2. **Combine with coefficients**: Compute the final expectation value as a
   weighted sum using the decomposition coefficients.
3. **Propagate uncertainty**: Combine standard deviations using coefficient
   magnitudes to reflect the uncertainty in the corrected result.
4. **Store in parent**: Update the parent job's estimation result with the
   aggregated expectation value and standard deviation.

## 5. Shared Processing Components

### 5.1 Cut Selector

The `CutSelector` class analyzes the circuit topology and device fidelities to
choose which CX gates to cut:

- Converts the QuantumCircuit to a directed multigraph (nodes = qubits,
  edges = CX gates).
- Formulates a MIP problem with binary variables for node partition assignment
  and cut selection.
- Enforces constraints on the cut count limit and partition balance.
- Solves using SciPy's `milp` solver; falls back to low-fidelity heuristic if
  the solver fails.

### 5.2 Simulator

The `Simulator` class evaluates the job's observable on the original circuit
and the subcircuits to judge whether cutting reduces error. It uses the Stim
simulator, and the Qiskit Aer statevector simulator for non-Clifford circuits:

- Converts Qiskit circuits to Stim format for fast noiseless and noisy
  simulation.
- Applies device noise models (single-qubit gate, CX gate, and readout
  errors).
- Calculates noiseless expectation values exactly, and noisy expectation
  values by sampling measurement outcomes.
- Compares ideal, standard, and gate-cut expectation values to decide whether
  to apply cuts.

The cuts are rejected if the noiseless expectation value of the gate-cut
circuits differs from that of the original circuit, with a relative tolerance
of $10^{-9}$ of the sum of the absolute observable coefficients. Otherwise,
the comparison is based on:

$$
\text{Apply cut if } |\langle O \rangle_{\text{ideal}} - \langle O \rangle_{\text{cut}}|
                      < |\langle O \rangle_{\text{ideal}} - \langle O \rangle_{\text{std}}|
$$

This ensures cuts are applied only if they improve (reduce error in) the
expectation value estimate.

**Non-Clifford Gate Handling**: Stim cannot simulate non-Clifford gates (e.g.,
arbitrary-angle rotations that are not representable in the Clifford group).
For a circuit that contains a non-Clifford gate, the handling depends on the
number of qubits used by the circuit and the observable:

- If the number exceeds `max_non_clifford_qubits`, qCxT is skipped and the
  original circuit is kept.
- Otherwise, the noiseless expectation values with and without the cuts are
  calculated with the Qiskit Aer statevector simulator, which simulates the
  non-Clifford gates. The noisy comparison still uses Stim, which drops the
  non-Clifford gates during circuit conversion without raising an error. The
  ideal value of that comparison drops them as well.

Because the noisy comparison ignores non-Clifford gates, the error reduction
judgment may not accurately reflect real device behavior for circuits with
significant non-Clifford content.

## 6. Implementation Ownership and External Dependencies

The qCxT implementation depends on external libraries. The Mitigator service
declares these dependencies in
[mitigator/pyproject.toml](../../../../mitigator/pyproject.toml).

| Package | Responsibility in qCxT |
| --- | --- |
| Qiskit | Provides OpenQASM 3 loading, QuantumCircuit manipulation, and basis translation. |
| Qiskit Aer | Provides statevector simulation for the noiseless expectation values of non-Clifford circuits. |
| qiskit-qasm3-import | Provides the importer used by Qiskit's `qasm3.loads()` for the program. |
| NetworkX | Provides graph representation and manipulation for circuit topology. |
| SciPy | Provides the mixed-integer linear programming (MILP) solver for cut selection. |
| NumPy | Represents fidelity matrices and performs numerical operations. |
| Stim | Provides fast noiseless and noisy simulation for error reduction judgment. |

OQTOPUS owns the job splitting/joining orchestration, pre-process/post-process
pipeline placement, child job creation, result aggregation, and integration
with the device topology. The Mitigator service owns the numerical MIP
formulation, circuit analysis, and error reduction judgment.

## 7. Result Contracts

### 7.1 Pre-process Request

| Field | Purpose |
| --- | --- |
| `program` | OpenQASM 3 string of the original circuit. |
| `device_info` | JSON-serialized device topology and fidelity data. |
| `shots` | Number of measurement shots per subcircuit. |
| `basis_gates` | Basis gates for the target device. |
| `operators` | String form of the observable as a list of `(pauli, coefficient)` pairs. |
| `mapping_list` | Physical qubit of each virtual qubit from the transpile result. |

### 7.2 Pre-process Response

| Field | Purpose |
| --- | --- |
| `sub_programs` | List of OpenQASM 3 strings for subcircuits. |
| `coefficients` | List of decomposition coefficients (sum = 1). |
| `virtual_couplings` | JSON-serialized list of selected cuts with control/target qubit, CX fidelity, and `cx_index` (ordinal of the CX gate among the CX gates). |

### 7.3 Post-process Request

| Field | Purpose |
| --- | --- |
| `sub_expvals` | Expectation values from child jobs (one per subcircuit). |
| `sub_stds` | Standard deviations from child jobs. |
| `coefficients` | Decomposition coefficients (from pre-process response). |

### 7.4 Post-process Response

| Field | Purpose |
| --- | --- |
| `exp_val` | Corrected expectation value: $\sum c_i \langle O \rangle_i$. |
| `stds` | Propagated standard deviation: $\sum \lvert c_i \rvert \sigma_i$. |

## 8. Mitigation Details

The parent job's `result.mitigation.details` includes a `qcxt` dictionary with:

| Field | Purpose |
| --- | --- |
| `virtual_couplings` | List of selected CX gates with `control`, `target`, `fidelity`, and `cx_index`. |

This information allows users to track which gates were cut and assess the
mitigation strategy applied.

## 9. Validation and Limits

- The QASM program must parse successfully. A circuit without a CX gate is
  not cut and the original circuit is kept.
- The device topology and fidelity data must be valid and cover all qubits and
  CX pairs used by the circuit and the observable. Otherwise, qCxT is skipped
  and the original circuit is kept.
- The circuit must consist of basis gates (`basis_gates`) with bound
  parameters, barriers, and final measurements. Mid-circuit `measure` and
  `reset` are not supported. Otherwise, qCxT is skipped.
- A circuit that contains a non-Clifford gate is cut only if it uses at most
  `max_non_clifford_qubits` qubits.
- Pauli operators must be valid (containing only `I`, `X`, `Y`, `Z`).
- Estimation expectation value results are required from all child jobs for
  join to succeed.

## 10. Configuration Parameters

| Parameter | Type | Default | Purpose |
| --- | --- | --- | --- |
| `max_cuts` | int | 3 | Maximum number of CX gates to cut. |
| `fidelity_threshold` | float | 0.96 | Minimum CX fidelity; below this, cuts are forced. |
| `min_partition_ratio` | float | 0.0 | Minimum ratio of total node fidelity for each partition; must be ≤ 0.5. |
| `max_non_clifford_qubits` | int | 12 | Maximum number of qubits of a non-Clifford circuit to cut. |

## 11. Interfaces

The source contracts are maintained in the
[Mitigator interface](../../../../spec/mitigator_interface/oqtopus_engine_core/interfaces/mitigator_interface/v1/mitigator.proto).
Generated protobuf and gRPC modules must not be edited manually.
