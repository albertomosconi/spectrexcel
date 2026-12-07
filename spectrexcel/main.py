import importlib.metadata
import queue
import sys
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from collections.abc import Callable
from typing import Any

import dearpygui.dearpygui as dpg

from spectrexcel.assays import BindingTitolazione, Cinetiche, FamigliaDiSpettri
from spectrexcel.assays.view import AssayView
from spectrexcel.appearance import (
    DISABLED_BUTTON_COLORS,
    PLOT_MENU_COLORS,
    SEMANTIC_TEXT_COLORS,
    THEME_COLORS,
    THEME_OPTIONS,
    resolve_theme,
)
from spectrexcel.citation import CONCEPT_DOI, find_version_doi
from spectrexcel.dpi import (
    UI_SCALE_OPTIONS,
    DisplayScale,
    configure_display_scale,
    fit_to_work_area,
    nearest_work_area,
    resolve_ui_scale,
    ui_scale_label,
)
from spectrexcel import native_dialogs
from spectrexcel.dialogs import DialogAction, dialog_window, maintain_dialogs
from spectrexcel.i18n import (
    LANGUAGES,
    _,
    detect_language,
    get_language,
    set_language,
)
from spectrexcel.settings import Settings
from spectrexcel.layouts import LAYOUT_LABELS, PARAMETERS_ONLY, resolve_layout
from spectrexcel.updater import (
    REPOSITORY_URL,
    UpdateRelease,
    aggregate_notes,
    find_update,
    format_notes,
)


@dataclass(frozen=True)
class Assay:
    name: str
    description: str
    view: type[AssayView]


ASSAYS = (
    Assay(
        "binding / titration",
        "Compare absorbance spectra from binding or titration experiments "
        "and export them for further analysis. Select a TXT or SD file and "
        "choose chart axis ranges. SpectrExcel removes the standard-deviation "
        "column, if present, and keeps one copy of identical repeated halves. "
        "Optional correction subtracts absorbance at a reference wavelength "
        "from each spectrum to remove a constant baseline offset. Choose a "
        "wavelength where your sample does not absorb. When correction is "
        "applied, a raw sheet preserves values before subtraction.",
        BindingTitolazione,
    ),
    Assay(
        "kinetics",
        "Export absorbance changes over time from KD files, in your chosen "
        "file order. SpectrExcel subtracts absorbance at a reference wavelength "
        "from absorbance at the reading wavelength to remove a constant "
        "baseline offset. Choose a reference wavelength where your sample "
        "does not absorb. Each trace starts at zero seconds at its first "
        "recorded measurement, not necessarily the start of the reaction. "
        "The Excel file includes a comparison chart and a raw sheet with "
        "values before subtraction. Reaction rates and rate constants "
        "are not calculated.",
        Cinetiche,
    ),
    Assay(
        "spectrum family",
        "Export absorbance spectra recorded over time from one KD file. "
        "Tables include acquisition times, wavelengths, and all spectra; "
        "charts show every second spectrum, starting with the first. "
        "Optional correction subtracts absorbance at a reference wavelength "
        "from each spectrum to remove a constant baseline offset. Choose a "
        "wavelength where your sample does not absorb. When correction is "
        "applied, a raw sheet preserves values before subtraction.",
        FamigliaDiSpettri,
    ),
)

GEAR_ICON = (
    "    #####    ",
    " ##  ###  ## ",
    " ### ### ### ",
    "  #########  ",
    "  ###   ###  ",
    "####     ####",
    "####     ####",
    "####     ####",
    "  ###   ###  ",
    "  #########  ",
    " ### ### ### ",
    " ##  ###  ## ",
    "    #####    ",
)

# U+2764 without the emoji variation selector, which Inter lacks; the font
# draws it monochrome, so the footer tints it like the emoji.
HEART = "❤"
HEART_COLOR = (230, 57, 70)

# Windows parks minimized windows at -32000; such coordinates are never restored.
OFFSCREEN_COORDINATE = -30000


def restorable_position(position: object) -> bool:
    return (
        isinstance(position, (list, tuple))
        and len(position) == 2
        and all(
            isinstance(coordinate, int) and coordinate > OFFSCREEN_COORDINATE
            for coordinate in position
        )
    )


class SpectrExcelApp:
    def __init__(self, version: str, display_scale: DisplayScale) -> None:
        self.version = version
        self.settings = Settings()
        self.ui_scale = resolve_ui_scale(self.settings.get("main/ui_scale", 1.0))
        # The window position follows the monitor scale only: the interface
        # scale resizes the window but must not move it.
        self.monitor_scale = display_scale
        self.display_scale = display_scale.scaled(self.ui_scale)
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="spectrexcel")
        # Slow or hanging network lookups must never queue ahead of file work.
        self.network_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="spectrexcel-network"
        )
        self.results: queue.SimpleQueue[
            tuple[Callable[[Any], None], Any, Exception | None]
        ] = queue.SimpleQueue()
        self.futures: set[Future[Any]] = set()
        self.futures_lock = Lock()
        self.latest_release: UpdateRelease | None = None
        self.citation_doi = CONCEPT_DOI
        self.assay_view: AssayView | None = None
        self.selected_assay_index = 0
        self.log_scroll_pending = 0
        set_language(self.settings.get("main/language", detect_language()))
        self.language = get_language()
        self.theme_preference = self.settings.get("main/theme", "System")
        if self.theme_preference not in THEME_OPTIONS:
            self.theme_preference = "System"
        self.active_theme = "Dark"
        self.layout_preference = resolve_layout(self.settings.get("main/layout", PARAMETERS_ONLY))

    def build(self) -> None:
        px = self.display_scale.pixels
        font_path = Path(__file__).parent / "fonts" / "InterVariable.ttf"
        log_font_path = Path(__file__).parent / "fonts" / "JetBrainsMono-Regular.ttf"
        with dpg.font_registry():
            default_font = dpg.add_font(str(font_path), px(16), tag="main.font")
            dpg.add_font(str(log_font_path), px(16), tag="main.log_font")
        dpg.bind_font(default_font)

        for name, colors in THEME_COLORS.items():
            with dpg.theme(tag=f"theme.{name.lower()}"):
                with dpg.theme_component(dpg.mvAll):
                    dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, px(18), px(16))
                    dpg.add_theme_style(dpg.mvStyleVar_FramePadding, px(10), px(6))
                    dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, px(8), px(7))
                    dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, px(4))
                    for color, value in colors.items():
                        dpg.add_theme_color(getattr(dpg, f"mvThemeCol_{color}"), value)
                with dpg.theme_component(dpg.mvButton):
                    dpg.add_theme_color(dpg.mvThemeCol_Text, (255, 255, 255))
                    dpg.add_theme_color(
                        dpg.mvThemeCol_TextDisabled,
                        (205, 215, 222) if name == "Light" else (135, 135, 135),
                    )
                with dpg.theme_component(dpg.mvButton, enabled_state=False):
                    for color, value in DISABLED_BUTTON_COLORS[name].items():
                        dpg.add_theme_color(getattr(dpg, f"mvThemeCol_{color}"), value)
                for control in (
                    dpg.mvCombo,
                    dpg.mvInputText,
                    dpg.mvInputInt,
                    dpg.mvInputFloat,
                    dpg.mvInputDouble,
                ):
                    with dpg.theme_component(control):
                        dpg.add_theme_color(dpg.mvThemeCol_Text, (255, 255, 255))
                        dpg.add_theme_color(
                            dpg.mvThemeCol_TextDisabled,
                            (205, 215, 222) if name == "Light" else (135, 135, 135),
                        )
                        if control == dpg.mvCombo:
                            dpg.add_theme_color(
                                dpg.mvThemeCol_PopupBg, (36, 91, 130)
                            )
                for control in (dpg.mvText, dpg.mvCheckbox):
                    with dpg.theme_component(control):
                        dpg.add_theme_color(
                            dpg.mvThemeCol_Text,
                            (30, 34, 40) if name == "Light" else (235, 235, 235),
                        )
                with dpg.theme_component(dpg.mvPlot):
                    for color, value in PLOT_MENU_COLORS.get(name, {}).items():
                        dpg.add_theme_color(getattr(dpg, f"mvThemeCol_{color}"), value)
                    for color in (
                        dpg.mvPlotCol_TitleText,
                        dpg.mvPlotCol_AxisText,
                        dpg.mvPlotCol_LegendText,
                        dpg.mvPlotCol_InlayText,
                    ):
                        dpg.add_theme_color(
                            color,
                            (30, 34, 40) if name == "Light" else (235, 235, 235),
                            category=dpg.mvThemeCat_Plots,
                        )

        with dpg.theme(tag="theme.accent"):
            with dpg.theme_component(dpg.mvText):
                dpg.add_theme_color(
                    dpg.mvThemeCol_Text,
                    SEMANTIC_TEXT_COLORS["Dark"]["accent"],
                    tag="theme.accent.color",
                )
        with dpg.theme(tag="theme.muted"):
            with dpg.theme_component(dpg.mvText):
                dpg.add_theme_color(
                    dpg.mvThemeCol_Text,
                    SEMANTIC_TEXT_COLORS["Dark"]["muted"],
                    tag="theme.muted.color",
                )
        with dpg.theme(tag="theme.heart"):
            with dpg.theme_component(dpg.mvText):
                dpg.add_theme_color(dpg.mvThemeCol_Text, HEART_COLOR)
        self._apply_theme()

        gear_pixels = [
            channel
            for row in GEAR_ICON
            for pixel in row
            for channel in ((1.0, 1.0, 1.0, 1.0) if pixel == "#" else (0.0,) * 4)
        ]
        with dpg.texture_registry():
            dpg.add_static_texture(13, 13, gear_pixels, tag="main.gear.texture")

        with dpg.theme() as header_theme:
            with dpg.theme_component(dpg.mvTable):
                dpg.add_theme_style(dpg.mvStyleVar_CellPadding, 0, px(4))

        with dpg.theme() as log_theme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, px(8), 0)
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, px(8), px(4))

        with dpg.theme() as footer_theme:
            # Text lines are padded by FramePadding.y; a smaller value keeps the
            # two footer lines close and the source button level with its text.
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, px(10), px(2))
            with dpg.theme_component(dpg.mvTable):
                dpg.add_theme_style(dpg.mvStyleVar_CellPadding, 0, 0)

        with dpg.window(
            tag="main.window",
            no_title_bar=True,
            no_move=True,
            no_resize=True,
            no_collapse=True,
        ):
            with dpg.table(
                tag="main.header",
                header_row=False,
                policy=dpg.mvTable_SizingStretchProp,
                no_pad_outerX=True,
            ):
                dpg.add_table_column(width_stretch=True, init_width_or_weight=1)
                dpg.add_table_column(width_fixed=True)
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    with dpg.group(horizontal=True):
                        dpg.add_text(_("ASSAY"))
                        selected_index = self.settings.get("main/selected_assay", 0)
                        if not 0 <= selected_index < len(ASSAYS):
                            selected_index = 0
                        dpg.add_combo(
                            items=[_(assay.name) for assay in ASSAYS],
                            default_value=_(ASSAYS[selected_index].name),
                            tag="main.assay",
                            callback=self._assay_changed,
                            width=px(250),
                        )
                        dpg.add_button(
                            label="?",
                            tag="main.assay_info",
                            callback=self._show_assay_info,
                            width=px(30),
                        )
                        with dpg.tooltip("main.assay_info"):
                            dpg.add_text(
                                _("About assay"),
                                tag="main.assay_info.tooltip.text",
                            )
                    version_text = dpg.add_text(f"v{self.version}")
                    dpg.bind_item_theme(version_text, "theme.muted")
                    with dpg.group(horizontal=True, horizontal_spacing=0):
                        dpg.add_spacer(width=px(4))
                        dpg.add_button(
                            label=_("Check updates"),
                            tag="main.update",
                            callback=self._check_for_update,
                        )
                        dpg.add_spacer(width=px(4))
                        dpg.add_image_button(
                            "main.gear.texture",
                            tag="main.settings",
                            callback=self._show_settings,
                            width=px(16),
                            height=px(16),
                            tint_color=(235, 235, 235),
                        )
                        with dpg.tooltip("main.settings"):
                            dpg.add_text(_("App settings"))
            dpg.bind_item_theme("main.header", header_theme)

            dpg.add_separator()
            with dpg.child_window(tag="assay.content", height=px(-194), border=False):
                pass

            activity_title = dpg.add_text(_("ACTIVITY"))
            dpg.bind_item_theme(activity_title, "theme.accent")
            dpg.add_child_window(
                tag="main.log",
                height=px(105),
                width=-1,
                horizontal_scrollbar=True,
            )
            dpg.bind_item_theme("main.log", log_theme)
            dpg.add_text("", tag="main.log.text", parent="main.log")
            dpg.bind_item_font("main.log.text", "main.log_font")
            # The log adds no spacing below itself; this restores the default gap.
            dpg.add_spacer(height=0)
            with dpg.table(
                tag="main.footer",
                header_row=False,
                policy=dpg.mvTable_SizingStretchProp,
                no_pad_outerX=True,
            ):
                dpg.add_table_column(width_stretch=True, init_width_or_weight=1)
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    with dpg.group(horizontal=True):
                        dpg.add_button(label=_("Source code"), callback=self._open_source)
                        license_text = dpg.add_text(_("GPLv3 or later"))
                        dpg.bind_item_theme(license_text, "theme.muted")
                    with dpg.group(horizontal=True, horizontal_spacing=0):
                        dpg.add_text(_("DOI: "), tag="main.citation.prefix")
                        dpg.add_text(self.citation_doi, tag="main.citation")
                        dpg.bind_item_theme("main.citation", "theme.accent")
                    with dpg.tooltip("main.citation"):
                        dpg.add_text(
                            _("All versions; resolves to latest release."),
                            tag="main.citation.tooltip.text",
                        )
                with dpg.table_row():
                    with dpg.group(horizontal=True, horizontal_spacing=px(4)):
                        developer_text = dpg.add_text(_("Developed by Alberto Mosconi"))
                        dpg.bind_item_theme(developer_text, "theme.muted")
                        dpg.add_text(_("for Agnese with"), tag="main.dedication")
                        dpg.bind_item_theme("main.dedication", "theme.muted")
                        dpg.add_text(HEART, tag="main.dedication.heart")
                        dpg.bind_item_theme("main.dedication.heart", "theme.heart")
            dpg.bind_item_theme("main.footer", footer_theme)

        with dpg.viewport_drawlist(front=True):
            dpg.draw_line((0, 0), (0, 0), tag="main.citation.underline")
        with dpg.item_handler_registry(tag="main.citation.handlers"):
            dpg.add_item_clicked_handler(
                button=dpg.mvMouseButton_Left,
                callback=self._open_citation,
                tag="main.citation.click",
            )
            dpg.add_item_visible_handler(callback=self._draw_citation_underline)
        dpg.bind_item_handler_registry("main.citation", "main.citation.handlers")

        dpg.set_primary_window("main.window", True)
        dpg.configure_item(
            "main.window", no_scrollbar=True, no_scroll_with_mouse=True
        )
        self._load_assay(selected_index)
        self.submit(
            self._find_update, self._update_check_finished, self._update_check_failed,
            self.network_executor,
        )
        self.submit(
            self._find_citation, self._citation_lookup_finished, self._citation_lookup_failed,
            self.network_executor,
        )

    def _apply_theme(self) -> None:
        self.active_theme = resolve_theme(self.theme_preference)
        dpg.bind_theme(f"theme.{self.active_theme.lower()}")
        semantic_colors = SEMANTIC_TEXT_COLORS[self.active_theme]
        dpg.set_value("theme.accent.color", semantic_colors["accent"])
        dpg.set_value("theme.muted.color", semantic_colors["muted"])
        if dpg.does_item_exist("chrome.tabs.accent.color"):
            dpg.set_value("chrome.tabs.accent.color", semantic_colors["accent"])

    def _show_settings(self) -> None:
        px = self.display_scale.pixels
        width, height = px(470), px(360)
        if dpg.does_item_exist("settings.modal"):
            dpg.delete_item("settings.modal")
        with dialog_window(
            label=_("App settings"),
            tag="settings.modal",
            width=width,
            height=height,
            scale=self.display_scale,
            actions=(DialogAction(_("Close"), lambda: dpg.delete_item("settings.modal")),),
        ):
            with dpg.table(header_row=False, no_pad_outerX=True):
                dpg.add_table_column(width_fixed=True, init_width_or_weight=px(90))
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    dpg.add_text(_("Layout:"))
                    dpg.add_combo(
                        items=[_(label) for label in LAYOUT_LABELS.values()],
                        default_value=_(LAYOUT_LABELS[self.layout_preference]),
                        tag="settings.layout",
                        callback=self._layout_changed,
                        width=px(240),
                    )
            with dpg.table(header_row=False, no_pad_outerX=True):
                dpg.add_table_column(width_fixed=True, init_width_or_weight=px(90))
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    dpg.add_text(_("Theme:"))
                    dpg.add_combo(
                        items=[_(option) for option in THEME_OPTIONS],
                        default_value=_(self.theme_preference),
                        callback=self._theme_changed,
                        width=px(180),
                    )
            dpg.add_text(
                _(
                    "System is detected now. Restart or reselect System after changing your OS theme."
                ),
                tag="settings.system_note",
                show=self.theme_preference == "System",
                wrap=px(390),
            )
            with dpg.table(header_row=False, no_pad_outerX=True):
                dpg.add_table_column(width_fixed=True, init_width_or_weight=px(90))
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    dpg.add_text(_("Language:"))
                    dpg.add_combo(
                        items=list(LANGUAGES.values()),
                        default_value=LANGUAGES[self.language],
                        callback=self._language_changed,
                        width=px(180),
                    )
            dpg.add_text(
                _("Restart SpectrExcel to apply the language."),
                tag="settings.language_note",
                show=False,
                wrap=px(390),
            )
            with dpg.table(header_row=False, no_pad_outerX=True):
                dpg.add_table_column(width_fixed=True, init_width_or_weight=px(90))
                dpg.add_table_column(width_fixed=True)
                with dpg.table_row():
                    dpg.add_text(_("UI scale:"))
                    dpg.add_combo(
                        items=[ui_scale_label(option) for option in UI_SCALE_OPTIONS],
                        default_value=ui_scale_label(self.ui_scale),
                        tag="settings.ui_scale",
                        callback=self._ui_scale_changed,
                        width=px(180),
                    )
            dpg.add_text(
                _("Restart SpectrExcel to apply the interface scale."),
                tag="settings.ui_scale_note",
                show=False,
                wrap=px(390),
            )

    def _show_assay_info(self) -> None:
        px = self.display_scale.pixels
        width, height = px(560), px(300)
        tag = "assay.info.modal"
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)
        assay = ASSAYS[self.selected_assay_index]
        with dialog_window(
            label=_(assay.name),
            tag=tag,
            width=width,
            height=height,
            scale=self.display_scale,
            actions=(DialogAction(
                _("Close"), lambda: dpg.delete_item(tag), tag="assay.info.close",
            ),),
        ):
            dpg.add_text(
                _(assay.description),
                tag="assay.info.description",
                wrap=px(520),
            )

    def _theme_changed(self, _sender: Any, preference: str) -> None:
        preference = next(
            (option for option in THEME_OPTIONS if _(option) == preference),
            "",
        )
        if preference not in THEME_OPTIONS:
            return
        self.theme_preference = preference
        if not self.settings.set("main/theme", preference):
            self.log(_("ERROR: unable to save the theme preference"))
        self._apply_theme()
        dpg.configure_item("settings.system_note", show=preference == "System")

    def _language_changed(self, _sender: Any, label: str) -> None:
        code = next(
            (code for code, name in LANGUAGES.items() if name == label),
            None,
        )
        if code is None:
            return
        if not self.settings.set("main/language", code):
            self.log(_("ERROR: unable to save the language preference"))
            return
        dpg.configure_item("settings.language_note", show=code != self.language)

    def _ui_scale_changed(self, _sender: Any, label: str) -> None:
        scale = next(
            (option for option in UI_SCALE_OPTIONS if ui_scale_label(option) == label),
            None,
        )
        if scale is None:
            return
        if not self.settings.set("main/ui_scale", scale):
            self.log(_("ERROR: unable to save the interface scale preference"))
            return
        dpg.configure_item("settings.ui_scale_note", show=scale != self.ui_scale)

    def _layout_changed(self, _sender: Any, label: str) -> None:
        layout = next((key for key, name in LAYOUT_LABELS.items() if _(name) == label), None)
        if layout is None or layout == self.layout_preference:
            return
        self.layout_preference = layout
        if not self.settings.set("main/layout", layout):
            self.log(_("ERROR: unable to save the layout preference"))
        if self.assay_view is not None:
            self.assay_view.apply_layout(layout)

    def maintain_assay(self) -> None:
        if self.assay_view is not None:
            self.assay_view.maintain_layout()
            self.assay_view.process_preview()

    def maintain_charts(self) -> None:
        if self.assay_view is not None:
            self.assay_view.maintain_charts()

    def submit(
        self,
        task: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[Exception], None],
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        future = (executor or self.executor).submit(task)
        if executor is None:
            # Only file work counts as a running operation.
            with self.futures_lock:
                self.futures.add(future)

        def completed(done: Future[Any]) -> None:
            with self.futures_lock:
                self.futures.discard(done)
            try:
                self.results.put((on_success, done.result(), None))
            except Exception as error:
                self.results.put((on_error, None, error))

        future.add_done_callback(completed)

    def has_running_tasks(self) -> bool:
        with self.futures_lock:
            return any(not future.done() for future in self.futures)

    def process_results(self) -> None:
        while True:
            try:
                callback, value, error = self.results.get_nowait()
            except queue.Empty:
                return
            if error is None:
                try:
                    callback(value)
                except Exception as callback_error:
                    self.log(_("ERROR: {error}").format(error=callback_error))
            else:
                try:
                    callback(error)
                except Exception as callback_error:
                    self.log(_("ERROR: {error}").format(error=callback_error))

    def log(self, text: str | list[str]) -> None:
        messages = [text] if isinstance(text, str) else text
        at_bottom = (
            dpg.get_y_scroll_max("main.log") - dpg.get_y_scroll("main.log") <= 2
            or self.log_scroll_pending > 0
        )
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        new_lines = "\n".join(f"[ {timestamp} ] {message}" for message in messages)
        current = dpg.get_value("main.log.text")
        dpg.set_value("main.log.text", f"{current}\n{new_lines}" if current else new_lines)
        if at_bottom:
            # The new scroll maximum is available after the next rendered frame.
            self.log_scroll_pending = 2

    def maintain_log_scroll(self) -> None:
        if self.log_scroll_pending == 0:
            return
        dpg.set_y_scroll("main.log", dpg.get_y_scroll_max("main.log"))
        self.log_scroll_pending -= 1

    def _assay_changed(self, _sender: Any, assay_name: str) -> None:
        index = next(
            index for index, assay in enumerate(ASSAYS) if _(assay.name) == assay_name
        )
        self._load_assay(index)

    def _load_assay(self, index: int) -> None:
        assay = ASSAYS[index]
        self.selected_assay_index = index
        if self.assay_view is not None:
            self.assay_view.dispose()
        dpg.delete_item("assay.content", children_only=True)
        self.assay_view = assay.view(
            self.log, self.submit, self.settings, self.display_scale
        )
        self.assay_view.mount("assay.content", self.layout_preference)
        self.settings.set("main/selected_assay", index)
        self.log(_("LOADED ASSAY: {name}").format(name=_(assay.name)))

    def _find_update(self) -> UpdateRelease | None:
        return find_update(self.version)

    def _update_check_finished(self, release: UpdateRelease | None) -> None:
        self.latest_release = release
        if release is not None:
            dpg.configure_item(
                "main.update", label=_("Update {tag}").format(tag=release.tag)
            )

    def _update_check_failed(self, _error: Exception) -> None:
        # Startup update checks are intentionally silent.
        pass

    def _check_for_update(self) -> None:
        dpg.configure_item("main.update", enabled=False, label=_("Checking..."))
        self.log(_("checking for updates..."))
        self.submit(
            self._find_update, self._manual_update_finished, self._manual_update_failed,
            self.network_executor,
        )

    def _manual_update_finished(self, release: UpdateRelease | None) -> None:
        dpg.configure_item("main.update", enabled=True)
        self.latest_release = release
        if release is None:
            dpg.configure_item("main.update", label=_("Check updates"))
            self.log(_("no updates found"))
            return
        dpg.configure_item(
            "main.update", label=_("Update {tag}").format(tag=release.tag)
        )
        self.log(_("NEW APP VERSION FOUND: {tag}").format(tag=release.tag))
        self._show_update_confirmation(release)

    def _manual_update_failed(self, error: Exception) -> None:
        dpg.configure_item("main.update", enabled=True, label=_("Check updates"))
        self.log(_("ERROR: unable to check for updates: {error}").format(error=error))

    def _show_update_confirmation(self, release: UpdateRelease) -> None:
        px = self.display_scale.pixels
        if release.previous_notes:
            notes, has_hidden = aggregate_notes(
                (note.tag, note.body) for note in release.all_notes
            )
            header = _("What's new since {version}:").format(version=self.version)
            changelog_url = f"{REPOSITORY_URL}/releases"
        else:
            notes, has_hidden = format_notes(release.notes)
            header = _("What's new in {tag}:").format(tag=release.tag)
            changelog_url = f"{REPOSITORY_URL}/releases/tag/{release.tag}"
        height = 180
        if release.previous_notes and notes:
            # One release section of room per release keeps every section
            # plus the changelog button inside the dialog without an outer
            # scrollbar; dialog_window clamps the result to the viewport.
            height = 300 + 159 * len(release.all_notes)
            if has_hidden:
                height += 38
        elif notes:
            height = 360
            if has_hidden:
                height += 40
        elif has_hidden:
            height += 40
        if dpg.does_item_exist("settings.modal"):
            dpg.delete_item("settings.modal")
        if dpg.does_item_exist("update.modal"):
            dpg.delete_item("update.modal")
        with dialog_window(
            label=_("Update available"),
            tag="update.modal",
            width=px(470),
            height=px(height),
            scale=self.display_scale,
            actions=(
                DialogAction(_("Download and close"), lambda: self._open_update_download(release), 180),
                DialogAction(_("Not now"), lambda: dpg.delete_item("update.modal"), 100),
            ),
        ):
            dpg.add_text(
                _(
                    "Version {tag} is available. Open the download in your "
                    "browser and close SpectrExcel? Replace the old application "
                    "file with the downloaded one."
                ).format(tag=release.tag),
                wrap=px(430),
            )
            if notes:
                dpg.add_spacer(height=px(12))
                dpg.add_text(header, tag="update.modal.header")
                # Aggregated changelogs stretch to every leftover pixel of
                # the dialog; -56 reserves the space below for the button row.
                with dpg.child_window(
                    width=-1,
                    height=-px(56) if release.previous_notes else px(150),
                    border=True,
                ):
                    dpg.add_text(notes, wrap=px(410), tag="update.modal.notes")
            if has_hidden:
                dpg.add_spacer(height=px(12))
                dpg.add_button(
                    label=_("View full changelog"),
                    callback=lambda: webbrowser.open(changelog_url),
                    width=px(240),
                    tag="update.modal.more",
                )

    def _open_update_download(self, release: UpdateRelease) -> None:
        if self.has_running_tasks():
            self.log(_("finish the current operation before downloading the update"))
            return
        try:
            opened = webbrowser.open(release.asset.download_url)
        except Exception as error:
            self.log(
                _("ERROR: unable to open update download: {error}").format(error=error)
            )
            return
        if not opened:
            self.log(_("ERROR: unable to open update download in the browser"))
            return
        self.log(_("update opened in the browser; closing SpectrExcel..."))
        dpg.stop_dearpygui()

    @staticmethod
    def _open_source() -> None:
        webbrowser.open(REPOSITORY_URL)

    def _find_citation(self) -> str | None:
        return find_version_doi(self.version)

    def _citation_lookup_finished(self, doi: str | None) -> None:
        if doi is None:
            return
        self.citation_doi = doi
        dpg.set_value("main.citation", doi)
        dpg.set_value(
            "main.citation.tooltip.text",
            _("Cite SpectrExcel version {version}.").format(version=self.version),
        )

    def _citation_lookup_failed(self, _error: Exception) -> None:
        # Offline or unavailable Zenodo: keep the all-versions DOI.
        pass

    def _open_citation(self) -> None:
        webbrowser.open(f"https://doi.org/{self.citation_doi}")

    def _draw_citation_underline(self) -> None:
        left, _top = dpg.get_item_rect_min("main.citation")
        right, bottom = dpg.get_item_rect_max("main.citation")
        dpg.configure_item(
            "main.citation.underline",
            p1=(left, bottom),
            p2=(right, bottom),
            color=SEMANTIC_TEXT_COLORS[self.active_theme]["accent"],
            thickness=self.display_scale.pixels(1),
        )

    def save_viewport(self) -> None:
        position = [int(value) for value in dpg.get_viewport_pos()]
        if not restorable_position(position):
            # Minimized: keep the geometry saved by the previous session.
            return
        logical = self.display_scale.logical_pixels
        self.settings.set_many({
            "window/width": logical(dpg.get_viewport_width()),
            "window/height": logical(dpg.get_viewport_height()),
            "window/position": [
                self.monitor_scale.logical_pixels(value) for value in position
            ],
        })

    def shutdown(self) -> None:
        # Pending lookups are abandoned so closing never waits on the network.
        self.network_executor.shutdown(wait=False, cancel_futures=True)
        # A picker left open would keep its worker, and the shutdown, waiting.
        native_dialogs.cancel()
        self.executor.shutdown(wait=True, cancel_futures=True)


def application_version() -> str:
    try:
        return importlib.metadata.version("spectrexcel")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def main() -> None:
    display_scale = configure_display_scale()
    dpg.create_context()
    dpg.configure_app(manual_callback_management=True)
    app = SpectrExcelApp(application_version(), display_scale)
    width = app.settings.get("window/width", 800)
    height = app.settings.get("window/height", 560)
    position = app.settings.get("window/position", [100, 100])
    if width < 1:
        width = 800
    if height < 1:
        height = 560
    if not restorable_position(position):
        position = [100, 100]
    icon_path = Path(__file__).with_name("icon.ico")
    px = app.display_scale.pixels
    viewport_size = (px(max(width, 720)), px(max(height, 520)))
    viewport_position = app.monitor_scale.position(position)
    # A monitor disconnected or rearranged since the last session would
    # otherwise leave the window open but unreachable.
    title_bar = (viewport_position[0], viewport_position[1],
                 viewport_position[0] + viewport_size[0],
                 viewport_position[1] + app.monitor_scale.pixels(32))
    work_area = nearest_work_area(title_bar)
    if work_area is not None:
        viewport_position = fit_to_work_area(
            viewport_position,
            viewport_size,
            work_area,
            (app.monitor_scale.pixels(120), app.monitor_scale.pixels(32)),
        )

    try:
        dpg.create_viewport(
            title="SpectrExcel",
            width=viewport_size[0],
            height=viewport_size[1],
            x_pos=viewport_position[0],
            y_pos=viewport_position[1],
            min_width=px(720),
            min_height=px(520),
        )
        if icon_path.exists():
            dpg.set_viewport_large_icon(str(icon_path))
            dpg.set_viewport_small_icon(str(icon_path))
        app.build()
        dpg.setup_dearpygui()
        dpg.show_viewport()
        while dpg.is_dearpygui_running():
            dpg.run_callbacks(dpg.get_callback_queue())
            app.process_results()
            app.maintain_assay()
            maintain_dialogs()
            dpg.render_dearpygui_frame()
            app.maintain_charts()
            app.maintain_log_scroll()
        app.save_viewport()
    finally:
        app.shutdown()
        dpg.destroy_context()


if __name__ == "__main__":
    main()
