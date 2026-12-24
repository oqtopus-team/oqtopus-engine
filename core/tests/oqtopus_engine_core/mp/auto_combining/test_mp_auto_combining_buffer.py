import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from oqtopus_engine_core.framework.context import GlobalContext, JobContext
from oqtopus_engine_core.framework.model import Device, Job, TranspileResult
from oqtopus_engine_core.mp.auto_combining.mp_auto_combining_buffer import (
    MpAutoCombiningBuffer,
    _exceeds_circuit_limits,  # noqa: PLC2701
    _group_by_pipeline_name,  # noqa: PLC2701
    create_combined_job,
    filter_combinable_jobs,
)

SAMPLE_PROGRAM = """OPENQASM 3;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""


def make_test_job(job_id: str, job_type: str = "sampling") -> Job:
    """Create a minimal but valid Job instance for combining-buffer tests."""
    return Job(
        job_id=job_id,
        job_type=job_type,
        device_id="test-device",
        shots=100,
        input="test-input",
        program=[],
        transpiler_info={},
        simulator_info={},
        mitigation_info={},
        status="CREATED",
    )


def make_test_global_context() -> GlobalContext:
    """Create a minimal GlobalContext instance for combining-buffer tests."""
    return GlobalContext(
        config={},
        device=Device(
            device_id="test-device",
            device_type="simulator",
            status="available",
            n_qubits=4,
            basis_gates=[],
            instructions=[],
            description="",
        ),
    )


def test_group_by_pipeline_name_groups_and_preserves_order():
    """
    Jobs are grouped by their jctx's pipeline_name, preserving relative order
    within each group, so combining never mixes jobs across pipelines.
    """
    gctx = make_test_global_context()
    job_a = make_test_job("a")
    job_b = make_test_job("b")
    job_c = make_test_job("c")
    jctx_a = JobContext()
    jctx_a["pipeline_name"] = "estimation"
    jctx_b = JobContext()
    jctx_b["pipeline_name"] = "sampling"
    jctx_c = JobContext()
    jctx_c["pipeline_name"] = "estimation"

    groups = _group_by_pipeline_name([
        (gctx, jctx_a, job_a),
        (gctx, jctx_b, job_b),
        (gctx, jctx_c, job_c),
    ])

    assert set(groups.keys()) == {"estimation", "sampling"}
    assert [item[2].job_id for item in groups["estimation"]] == ["a", "c"]
    assert [item[2].job_id for item in groups["sampling"]] == ["b"]


def test_group_by_pipeline_name_missing_pipeline_name_groups_under_none():
    """Jobs with no pipeline_name set are grouped together under the None key."""
    gctx = make_test_global_context()
    job = make_test_job("solo")
    jctx = JobContext()

    groups = _group_by_pipeline_name([(gctx, jctx, job)])

    assert list(groups.keys()) == [None]


def test_create_combined_job_inherits_shared_pipeline_name():
    """
    The combined job's pipeline_name is taken directly from its constituent
    jobs (all sharing one pipeline_name, since combining is grouped by
    pipeline_name before this is called) rather than being re-derived from
    job_type, which would be wrong for e.g. estimation sub-circuits whose
    job_type ("sampling") does not match their real pipeline_name.
    """
    gctx = make_test_global_context()
    job_a = make_test_job("a")
    job_b = make_test_job("b")
    jctx_a = JobContext()
    jctx_a["pipeline_name"] = "estimation"
    jctx_b = JobContext()
    jctx_b["pipeline_name"] = "estimation"

    original_jobs = {
        "a": (gctx, jctx_a, job_a),
        "b": (gctx, jctx_b, job_b),
    }
    combine_info = {"n_total_qubits": 4, "combined_qubits_list": [2, 2]}

    _, combined_jctx, combined_job = create_combined_job(
        combined_program="OPENQASM 3;",
        combine_info=combine_info,
        original_jobs=original_jobs,
    )

    assert combined_jctx.get("pipeline_name") == "estimation"
    assert combined_job.children == [job_a, job_b]
    # The combined job has no Cloud entity of its own; repository updates
    # must resolve to its children instead (see resolve_repository_jobs).
    assert combined_job.repository_job_id is None


def _combine_response(job_id: str) -> SimpleNamespace:
    """Build a fake OptimalCombine gRPC response combining a single job."""
    combine_result = {
        "combined_groups": [
            {
                "combine_info": {
                    "assigned_ids": [job_id],
                    "assigned_group": [
                        {"job_id": job_id, "qubit_mapping": {"0": 2, "1": 3}}
                    ],
                    "n_total_qubits": 4,
                    "combined_qubits_list": [2, 2],
                },
                "combined_program": "OPENQASM 3;",
            }
        ],
        "assigned_ids": [job_id],
    }
    return SimpleNamespace(combine_result=json.dumps(combine_result))


def _make_combinable_job(job_id: str, repository_job_id: str) -> Job:
    return Job(
        job_id=job_id,
        repository_job_id=repository_job_id,
        job_type="sampling",
        device_id="test-device",
        shots=100,
        input="test-input",
        program=[],
        transpiler_info={},
        simulator_info={},
        mitigation_info={},
        status="ready",
        transpile_result=TranspileResult(
            transpiled_program=SAMPLE_PROGRAM,
            stats={},
            virtual_physical_mapping={"qubit_mapping": {"0": 0, "1": 1}},
        ),
    )


@pytest.mark.asyncio
async def test_combine_jobs_uploads_transpile_result_when_job_owns_its_own_record() -> (
    None
):
    """sampling + mp: the original job's repository_job_id == job_id (it
    owns its own Cloud record), so the remapped transpile_result is still
    uploaded under its own ID after combining. This is the regression case
    for the _upload_transpile_result guard: it must not break the existing
    sampling + mp upload behavior.
    """
    buffer = MpAutoCombiningBuffer(monitor_interval_seconds=0.01)
    try:
        buffer._stub.OptimalCombine = AsyncMock(return_value=_combine_response("a"))  # noqa: SLF001
        gctx = make_test_global_context()
        gctx.job_repository = MagicMock()
        gctx.job_repository.upload_job_outputs_nowait = AsyncMock()
        job = _make_combinable_job("a", repository_job_id="a")

        await buffer._combine_jobs([(gctx, JobContext(), job)])  # noqa: SLF001

        gctx.job_repository.upload_job_outputs_nowait.assert_awaited_once()
        assert (
            gctx.job_repository.upload_job_outputs_nowait.await_args.kwargs["job"]
            is job
        )
    finally:
        await buffer.stop()


@pytest.mark.asyncio
async def test_combine_jobs_skips_upload_when_job_is_estimation_child() -> None:
    """estimation + mp: the child's repository_job_id names its parent, not
    itself, so the remapped transpile_result must NOT be uploaded under the
    child's internal job_id; only the parent (pre-combining) transpile_result
    is reported (see docs/features/estimation/overview.md). The in-memory
    remap of the child's own transpile_result still happens; only the
    upload is skipped.
    """
    buffer = MpAutoCombiningBuffer(monitor_interval_seconds=0.01)
    try:
        buffer._stub.OptimalCombine = AsyncMock(  # noqa: SLF001
            return_value=_combine_response("P-estimation-0")
        )
        gctx = make_test_global_context()
        gctx.job_repository = MagicMock()
        gctx.job_repository.upload_job_outputs_nowait = AsyncMock()
        job = _make_combinable_job("P-estimation-0", repository_job_id="P")

        await buffer._combine_jobs([(gctx, JobContext(), job)])  # noqa: SLF001

        gctx.job_repository.upload_job_outputs_nowait.assert_not_awaited()
        assert job.transpile_result.virtual_physical_mapping["qubit_mapping"] == {
            "0": 2,
            "1": 3,
        }
    finally:
        await buffer.stop()


def _make_job_with_stats(stats: dict | None, job_id: str = "j") -> Job:
    """Create a job whose transpile_result has the given stats.

    None means the job has no transpile_result at all. The transpiler_lib is
    set so that only the circuit limits decide whether the job is combinable.
    """
    job = make_test_job(job_id)
    job.transpiler_info = {"transpiler_lib": "qiskit"}
    if stats is not None:
        job.transpile_result = TranspileResult(
            transpiled_program=SAMPLE_PROGRAM,
            stats=stats,
            virtual_physical_mapping={},
        )
    return job


def _after(**after_stats: int) -> dict:
    """Build transpile stats with the given values under "after"."""
    return {"after": after_stats}


@pytest.mark.parametrize(
    ("stats", "max_width", "max_depth", "expected"),
    [
        # No limits: never exceeds, even without stats.
        pytest.param(None, None, None, False, id="no-limits-no-transpile-result"),
        pytest.param(
            _after(n_used_qubits=100, depth=1000),
            None,
            None,
            False,
            id="no-limits-large-circuit",
        ),
        # Width limit only.
        pytest.param(_after(n_used_qubits=4), 5, None, False, id="width-below"),
        pytest.param(_after(n_used_qubits=5), 5, None, False, id="width-equal"),
        pytest.param(_after(n_used_qubits=6), 5, None, True, id="width-above"),
        pytest.param(
            _after(n_used_qubits=4, depth=1000),
            5,
            None,
            False,
            id="width-only-ignores-depth",
        ),
        # Depth limit only.
        pytest.param(_after(depth=9), None, 10, False, id="depth-below"),
        pytest.param(_after(depth=10), None, 10, False, id="depth-equal"),
        pytest.param(_after(depth=11), None, 10, True, id="depth-above"),
        pytest.param(
            _after(n_used_qubits=100, depth=9),
            None,
            10,
            False,
            id="depth-only-ignores-width",
        ),
        # Both limits: exceeding either one is enough.
        pytest.param(
            _after(n_used_qubits=5, depth=10), 5, 10, False, id="both-within"
        ),
        pytest.param(
            _after(n_used_qubits=6, depth=10), 5, 10, True, id="both-width-above"
        ),
        pytest.param(
            _after(n_used_qubits=5, depth=11), 5, 10, True, id="both-depth-above"
        ),
        # A limit is set but its value is unavailable: treated as exceeding.
        pytest.param(None, 5, None, True, id="width-no-transpile-result"),
        pytest.param(None, None, 10, True, id="depth-no-transpile-result"),
        pytest.param({"after": None}, 5, None, True, id="width-after-is-none"),
        pytest.param(_after(depth=1), 5, None, True, id="width-key-missing"),
        pytest.param(_after(n_used_qubits=1), None, 10, True, id="depth-key-missing"),
    ],
)
def test_exceeds_circuit_limits(
    stats: dict | None,
    max_width: int | None,
    max_depth: int | None,
    expected: bool,  # noqa: FBT001
) -> None:
    """A job exceeds the limits when a set limit is passed or its value is
    missing; a None limit means no limit, and a value equal to the limit is
    within it.
    """
    job = _make_job_with_stats(stats)

    assert _exceeds_circuit_limits(job, max_width, max_depth) is expected


def test_filter_combinable_jobs_applies_circuit_limits() -> None:
    """Jobs within both limits are combinable; exceeding either one is not."""
    gctx = make_test_global_context()
    jobs = [
        _make_job_with_stats(_after(n_used_qubits=5, depth=10), job_id="within"),
        _make_job_with_stats(_after(n_used_qubits=6, depth=10), job_id="too-wide"),
        _make_job_with_stats(_after(n_used_qubits=5, depth=11), job_id="too-deep"),
    ]

    combinable, uncombinable = filter_combinable_jobs(
        [(gctx, JobContext(), job) for job in jobs],
        max_circuit_width=5,
        max_circuit_depth=10,
    )

    assert [item[2].job_id for item in combinable] == ["within"]
    assert [item[2].job_id for item in uncombinable] == ["too-wide", "too-deep"]


@pytest.mark.parametrize("name", ["max_circuit_width", "max_circuit_depth"])
def test_buffer_rejects_negative_circuit_limit(name: str) -> None:
    """A negative limit is a configuration error, not "no limit"."""
    with pytest.raises(ValueError, match=f"{name} must be None or >= 0"):
        MpAutoCombiningBuffer(**{name: -1})
