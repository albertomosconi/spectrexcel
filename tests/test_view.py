from pathlib import Path
from unittest.mock import Mock

import dearpygui.dearpygui as dpg
import pandas as pd
import pytest

from spectrexcel import i18n
from spectrexcel.assays.cinetiche import Cinetiche
from spectrexcel.assays.famiglia_di_spettri import FamigliaDiSpettri
from spectrexcel.assays.titolazione import BindingTitolazione
from spectrexcel.assays.view import AssayView, WorkflowControls, green_shades
from spectrexcel.assays.workbook_merge import WorkbookPasswordError
from spectrexcel.dpi import DisplayScale
from spectrexcel.settings import Settings


class WorkflowView(AssayView):
    workflow_controls = WorkflowControls(
        upload="test.upload",
        export="test.export",
        status="test.status",
        load_extras=("test.reorder",),
        export_extras=("test.upload",),
    )


def workflow_view():
    submitted = {}
    messages = []

    def submit(task, on_success, on_error):
        submitted.update(
            task=task,
            on_success=on_success,
            on_error=on_error,
        )

    view = WorkflowView(messages.append, submit, Mock(spec=Settings), DisplayScale())
    return view, submitted, messages


def assay_view():
    return AssayView(lambda _message: None, lambda *_args: None, Mock(spec=Settings), DisplayScale())


def test_assays_declare_workflow_controls():
    assert Cinetiche.workflow_controls == WorkflowControls(
        upload="kinetics.upload",
        export="kinetics.export",
        status="kinetics.files",
        preview="kinetics.preview",
        append="kinetics.append",
        load_extras=("kinetics.reorder",),
    )
    assert BindingTitolazione.workflow_controls == WorkflowControls(
        upload="binding.upload",
        export="binding.export",
        status="binding.file",
        preview="binding.preview",
        append="binding.append",
        export_extras=("binding.upload",),
    )
    assert FamigliaDiSpettri.workflow_controls == WorkflowControls(
        upload="spectra.upload",
        export="spectra.export",
        status="spectra.file",
        preview="spectra.preview",
        append="spectra.append",
    )


def test_green_shades_spans_light_to_dark():
    assert green_shades(0) == [(112, 173, 71, 255)]
    assert green_shades(1) == [(112, 173, 71, 255)]
    shades = green_shades(4)
    assert shades[0] == (197, 224, 180, 255)
    assert shades[-1] == (56, 87, 35, 255)
    assert all(
        earlier[channel] >= later[channel]
        for earlier, later in zip(shades, shades[1:])
        for channel in range(3)
    )


def test_open_file_dialog_returns_native_selections(monkeypatch, tmp_path):
    selected = [str(tmp_path / "one.KD"), "", str(tmp_path / "two.KD")]
    monkeypatch.setattr(
        "spectrexcel.native_dialogs.open_files", lambda *_args: selected
    )
    monkeypatch.setattr("spectrexcel.native_dialogs.runs_in_background", lambda: False)
    received = []

    assay_view().open_file_dialog(
        title="Open",
        callback=received.extend,
        filters={"Kinetic data files": ["*.KD", "*.kd"]},
        default_path=str(tmp_path),
        multiple=True,
    )

    assert received == [Path(selected[0]), Path(selected[2])]


@pytest.mark.parametrize("typed,saved", [
    ("result", "result.xlsx"),
    ("result.XLSX", "result.XLSX"),
    ("run 0.5 mM", "run 0.5 mM.xlsx"),
    ("sample.v2", "sample.v2.xlsx"),
])
def test_save_file_dialog_adds_xlsx_suffix(monkeypatch, tmp_path, typed, saved):
    monkeypatch.setattr(
        "spectrexcel.native_dialogs.save_file", lambda *_args: str(tmp_path / typed)
    )
    monkeypatch.setattr("spectrexcel.native_dialogs.runs_in_background", lambda: False)
    received = []

    assay_view().save_file_dialog(
        title="Save",
        callback=received.append,
        default_path=str(tmp_path),
        default_filename="result.xlsx",
    )

    assert received == [tmp_path / saved]


def test_submit_load_applies_busy_state_and_restores_standard_controls(monkeypatch):
    configured = []
    values = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.set_value",
        lambda tag, value: values.append((tag, value)),
    )
    view, submitted, _messages = workflow_view()
    received = []

    view.submit_load(
        lambda: "parsed",
        received.append,
        loading_text="Loading files...",
        failure_text="Failed to load files",
    )

    assert configured == [
        ("test.upload", {"enabled": False}),
        ("test.export", {"enabled": False}),
        ("test.reorder", {"enabled": False}),
    ]
    assert values == [("test.status", "Loading files...")]

    submitted["on_success"]("parsed")

    assert received == ["parsed"]
    assert configured[-2:] == [
        ("test.upload", {"enabled": True}),
        ("test.export", {"enabled": True}),
    ]
    assert ("test.reorder", {"enabled": True}) not in configured


def test_submit_load_failure_preserves_disabled_export(monkeypatch):
    configured = []
    values = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.set_value",
        lambda tag, value: values.append((tag, value)),
    )
    view, submitted, messages = workflow_view()

    view.submit_load(
        lambda: None,
        lambda _result: None,
        loading_text="Loading files...",
        failure_text="Failed to load files",
    )
    submitted["on_error"](ValueError("bad file"))

    assert configured[-1] == ("test.upload", {"enabled": True})
    assert ("test.export", {"enabled": True}) not in configured
    assert ("test.reorder", {"enabled": True}) not in configured
    assert values[-1] == ("test.status", "Failed to load files")
    assert messages == ["ERROR: bad file"]


def test_submit_export_restores_controls_and_logs_success(monkeypatch):
    configured = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    view, submitted, messages = workflow_view()

    view.submit_export(lambda: None)

    assert configured == [
        ("test.export", {"enabled": False}),
        ("test.upload", {"enabled": False}),
    ]
    assert messages == ["generating excel file..."]

    submitted["on_success"](None)

    assert configured[-2:] == [
        ("test.export", {"enabled": True}),
        ("test.upload", {"enabled": True}),
    ]
    assert messages[-1] == "excel file saved successfully"


def test_submit_export_restores_controls_and_logs_error(monkeypatch):
    configured = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    view, submitted, messages = workflow_view()

    view.submit_export(lambda: None)
    submitted["on_error"](OSError("disk full"))

    assert configured[-2:] == [
        ("test.export", {"enabled": True}),
        ("test.upload", {"enabled": True}),
    ]
    assert messages[-1] == "ERROR: disk full"


def test_submit_suppresses_callbacks_after_dispose():
    submitted = {}
    received = []

    def submit(_task, on_success, on_error):
        submitted.update(on_success=on_success, on_error=on_error)

    view = AssayView(lambda _message: None, submit, Mock(spec=Settings), DisplayScale())
    view.submit(lambda: None, received.append, received.append)
    view.dispose()

    submitted["on_success"]("result")
    submitted["on_error"](ValueError("failure"))

    assert received == []


def test_submit_load_suppresses_lifecycle_effects_after_dispose(monkeypatch):
    configured = []
    values = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.set_value",
        lambda tag, value: values.append((tag, value)),
    )
    view, submitted, messages = workflow_view()
    received = []

    view.submit_load(
        lambda: "parsed",
        received.append,
        loading_text="Loading files...",
        failure_text="Failed to load files",
    )
    view.dispose()
    configured.clear()
    values.clear()
    messages.clear()

    submitted["on_success"]("parsed")
    submitted["on_error"](ValueError("bad file"))

    assert received == []
    assert configured == []
    assert values == []
    assert messages == []


def test_submit_load_callback_failure_reenables_upload(monkeypatch):
    configured = []
    values = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.set_value",
        lambda tag, value: values.append((tag, value)),
    )
    view, submitted, messages = workflow_view()

    def broken(_result):
        raise KeyError("#Sample")

    view.submit_load(
        lambda: None,
        broken,
        loading_text="Loading files...",
        failure_text="Failed to load files",
    )
    submitted["on_success"]("parsed")

    assert not view._input_loading
    assert configured[-1] == ("test.upload", {"enabled": True})
    assert ("test.export", {"enabled": True}) not in configured
    assert values[-1] == ("test.status", "Failed to load files")
    assert messages == ["ERROR: '#Sample'"]


@pytest.mark.parametrize("outcome,expected", [
    ("on_success", "excel file saved successfully"),
    ("on_error", "ERROR: disk full"),
])
def test_submit_export_logs_outcome_after_view_is_disposed(monkeypatch, outcome, expected):
    configured = []
    monkeypatch.setattr(
        "spectrexcel.assays.view.dpg.configure_item",
        lambda tag, **values: configured.append((tag, values)),
    )
    view, submitted, messages = workflow_view()
    view.submit_export(lambda: None)
    view.dispose()
    configured.clear()

    submitted[outcome](OSError("disk full") if outcome == "on_error" else None)

    assert configured == []
    assert messages[-1] == expected


@pytest.fixture
def dpg_context():
    dpg.create_context()
    dpg.create_viewport(width=800, height=520)
    try:
        yield
    finally:
        dpg.destroy_context()


@pytest.mark.parametrize("picker_fails", [False, True])
def test_background_picker_waits_behind_modal(dpg_context, monkeypatch, tmp_path, picker_fails):
    selected = [str(tmp_path / "one.KD")]

    def open_files(*_args):
        if picker_fails:
            raise RuntimeError("no picker")
        return selected

    monkeypatch.setattr("spectrexcel.native_dialogs.open_files", open_files)
    monkeypatch.setattr("spectrexcel.native_dialogs.runs_in_background", lambda: True)
    view, submitted, messages = workflow_view()
    received = []

    view.open_file_dialog(
        title="Open",
        callback=received.extend,
        filters={"Kinetic data files": ["*.KD"]},
        default_path=str(tmp_path),
    )

    # The picker runs on a worker; the render thread only shows the modal.
    assert dpg.get_item_configuration("picker.waiting")["modal"]
    assert received == [] and messages == []
    try:
        result = submitted["task"]()
    except RuntimeError as error:
        submitted["on_error"](error)
    else:
        submitted["on_success"](result)

    assert not dpg.does_item_exist("picker.waiting")
    if picker_fails:
        assert received == []
        assert messages == ["ERROR: unable to open the system file picker: no picker"]
    else:
        assert received == [Path(selected[0])]
        assert messages == []


@pytest.fixture
def english():
    previous = i18n.get_language()
    i18n.set_language("en")
    yield
    i18n.set_language(previous)


def password_view(monkeypatch):
    """A view whose export failed because its workbook needs a password."""
    view, submitted, messages = workflow_view()
    exports = []
    monkeypatch.setattr(
        view, "_export",
        lambda path, append=False, password=None: exports.append((path, append, password)),
    )
    with dpg.window():
        dpg.add_button(tag="test.export")
        dpg.add_button(tag="test.upload")
    return view, submitted, messages, exports


def press(tag: str, *args) -> None:
    callback = dpg.get_item_callback(tag)
    assert callback is not None
    callback(*args)


def dialog_texts() -> list[str]:
    return [
        dpg.get_value(item)
        for item in dpg.get_item_children("append.password.body", 1) or ()
        if dpg.get_item_type(item) == "mvAppItemType::mvText"
    ]


def test_export_asks_for_the_password_of_a_protected_workbook(dpg_context, english, monkeypatch, tmp_path):
    view, submitted, messages, exports = password_view(monkeypatch)
    target = tmp_path / "results.xlsx"

    view.submit_export(lambda: None)
    submitted["on_error"](WorkbookPasswordError(target, wrong=False))

    assert dpg.get_item_configuration("append.password")["modal"]
    assert dpg.get_item_configuration("append.password.input")["password"]
    assert dialog_texts() == [
        "results.xlsx is protected by a password. The exported sheets are added "
        "and the workbook stays protected with the same password."
    ]
    assert dpg.get_item_configuration("test.export")["enabled"]
    assert messages == ["generating excel file..."]

    dpg.set_value("append.password.input", "s3cret")
    press("append.password.add")

    assert not dpg.does_item_exist("append.password")
    assert exports == [(target, True, "s3cret")]


def test_export_asks_again_after_a_wrong_password(dpg_context, english, monkeypatch, tmp_path):
    view, submitted, messages, exports = password_view(monkeypatch)
    target = tmp_path / "results.xlsx"

    view.submit_export(lambda: None)
    submitted["on_error"](WorkbookPasswordError(target, wrong=True))

    assert dialog_texts()[0] == "Incorrect password, try again."
    assert dpg.get_value("append.password.input") == ""
    # Enter in the password field adds the sheets, like the Add button.
    dpg.set_value("append.password.input", "again")
    press("append.password.input", "append.password.input", "again", None)

    assert not dpg.does_item_exist("append.password")
    assert exports == [(target, True, "again")]
    assert messages == ["generating excel file..."]


def test_cancelling_the_password_leaves_the_workbook_alone(dpg_context, english, monkeypatch, tmp_path):
    view, submitted, messages, exports = password_view(monkeypatch)

    view.submit_export(lambda: None)
    submitted["on_error"](WorkbookPasswordError(tmp_path / "results.xlsx", wrong=False))
    press("append.password.cancel")

    assert not dpg.does_item_exist("append.password")
    assert exports == []
    assert messages == ["generating excel file...", "results.xlsx was not changed"]


def test_password_error_after_dispose_is_only_logged(dpg_context, english, monkeypatch, tmp_path):
    view, submitted, messages, exports = password_view(monkeypatch)

    view.submit_export(lambda: None)
    view.dispose()
    submitted["on_error"](WorkbookPasswordError(tmp_path / "results.xlsx", wrong=False))

    assert not dpg.does_item_exist("append.password")
    assert exports == []
    assert messages[-1] == "ERROR: results.xlsx is protected by a password"


@pytest.mark.parametrize("assay,module", [
    (Cinetiche, "cinetiche"),
    (FamigliaDiSpettri, "famiglia_di_spettri"),
    (BindingTitolazione, "titolazione"),
])
def test_assays_pass_the_password_on_without_storing_it(monkeypatch, tmp_path, assay, module):
    saved = []
    monkeypatch.setattr(
        f"spectrexcel.assays.{module}.save_export",
        lambda _write, path, **options: saved.append((path, options)),
    )
    # Valid parameters: every axis maximum is above its minimum.
    monkeypatch.setattr(dpg, "get_value", lambda tag: 1 if tag.endswith("_max") else 0)
    settings = Mock(spec=Settings)
    view = assay(lambda _message: None, lambda *_args: None, settings, DisplayScale())
    view.dataframe = pd.DataFrame()
    view.input_path = tmp_path / "input.SD"
    monkeypatch.setattr(view, "submit_export", lambda task: task())
    target = tmp_path / "results.xlsx"

    view._export(target, append=True, password="s3cret")

    assert saved == [(target, {"append": True, "password": "s3cret"})]
    assert settings.set.called
    assert "s3cret" not in repr(settings.mock_calls)
