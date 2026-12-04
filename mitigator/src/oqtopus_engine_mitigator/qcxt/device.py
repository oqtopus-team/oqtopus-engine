from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Self


@dataclass(frozen=True)
class DeviceData:
    """Device values used by the MIP solver and simulator.

    Holds every qubit and coupling of the device whose values are valid.

    Attributes:
        one_qubit_fidelities: One-qubit gate fidelities.
        two_qubit_fidelities: Two-qubit gate fidelities.
        readout_errors: Measurement error rates.

    """

    one_qubit_fidelities: dict[int, float]
    two_qubit_fidelities: dict[tuple[int, int], float]
    readout_errors: dict[int, float]

    @classmethod
    def from_dict(cls, device_info: dict[str, Any]) -> Self:
        """Collect the device values of every valid qubit and coupling.

        An entry is dropped if any of its values is missing, not a number, or
        outside [0, 1].

        Returns:
            DeviceData holding the values of the valid entries.

        """
        one_qubit_fidelities: dict[int, float] = {}
        readout_errors: dict[int, float] = {}
        for qubit in device_info.get("qubits") or []:
            try:
                qid = qubit["id"]
                fidelity = float(qubit["fidelity"])
                readout_error = float(qubit["meas_error"]["readout_assignment_error"])
            except (KeyError, TypeError, ValueError):
                # Absent key, null value, or a value that is not a number.
                continue
            # NaN fails this comparison too, so non-finite values are dropped.
            if 0.0 <= fidelity <= 1.0 and 0.0 <= readout_error <= 1.0:
                one_qubit_fidelities[qid] = fidelity
                readout_errors[qid] = readout_error

        two_qubit_fidelities: dict[tuple[int, int], float] = {}
        for coupling in device_info.get("couplings") or []:
            try:
                pair = (coupling["control"], coupling["target"])
                fidelity = float(coupling["fidelity"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0.0 <= fidelity <= 1.0:
                two_qubit_fidelities[pair] = fidelity

        return cls(
            one_qubit_fidelities=one_qubit_fidelities,
            two_qubit_fidelities=two_qubit_fidelities,
            readout_errors=readout_errors,
        )

    def covers(self, qubits: set[int], cx_pairs: set[tuple[int, int]]) -> bool:
        """Check that the device has the values of the given qubits and CX pairs.

        Args:
            qubits: Qubits whose fidelity and readout error are looked up.
            cx_pairs: (control, target) pairs whose fidelity is looked up.

        Returns:
            True if no lookup of the given qubits and CX pairs fails.

        """
        return (
            qubits <= self.one_qubit_fidelities.keys()
            and qubits <= self.readout_errors.keys()
            and cx_pairs <= self.two_qubit_fidelities.keys()
        )
