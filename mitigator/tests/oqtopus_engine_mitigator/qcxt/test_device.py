from oqtopus_engine_mitigator.qcxt.device import DeviceData


def make_device_info() -> dict:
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
            {"fidelity": None},  # Invalid: no ID and no values.
        ],
        "couplings": [
            {"control": 0, "target": 1, "fidelity": 0.98},
            {"fidelity": 0.97},  # Invalid: no control or target.
        ],
    }


def test_from_dict_collects_values_of_valid_entries():
    device = DeviceData.from_dict(make_device_info())

    assert device == DeviceData(
        one_qubit_fidelities={0: 0.999, 1: 0.998},
        two_qubit_fidelities={(0, 1): 0.98},
        readout_errors={0: 0.01, 1: 0.02},
    )


def test_from_dict_drops_qubit_with_out_of_range_value():
    device_info = make_device_info()
    device_info["qubits"][0]["fidelity"] = 1.5

    device = DeviceData.from_dict(device_info)

    assert device.one_qubit_fidelities == {1: 0.998}
    assert device.readout_errors == {1: 0.02}
