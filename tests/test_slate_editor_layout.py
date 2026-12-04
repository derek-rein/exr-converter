"""Slate editor on Card / FormGrid: switch cards keep the checkable-group behaviour."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtGui import QStatusTipEvent
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QPushButton

from src.services.slate_model import SlateModel


def _model(tmp_path: Path) -> SlateModel:
    settings = QSettings(str(tmp_path / "slate.ini"), QSettings.Format.IniFormat)
    return SlateModel(settings, "exr2video")


@pytest.fixture
def panel(tmp_path, qapp):
    from src.gui.slate_widgets import SlateFormPanel

    model = _model(tmp_path)
    form = SlateFormPanel(model)
    yield form, model
    form.deleteLater()


def test_cards_replace_group_boxes(panel) -> None:
    from src.gui.components import Card

    form, _model = panel
    for card in (form._slate_group, form._burnin_group, form._watermark_group):
        assert isinstance(card, Card)
    assert [c.title() for c in form.overlay_groups()] == ["Burn-in", "Watermark"]


@pytest.mark.parametrize(
    ("card_attr", "flag", "field_attr"),
    [
        ("_slate_group", "slate_enabled", "show_edit"),
        ("_burnin_group", "burnin_enabled", "burnin_top_left"),
        ("_watermark_group", "watermark_enabled", "watermark_text_edit"),
    ],
)
def test_switch_enables_body_and_writes_the_model(panel, card_attr, flag, field_attr) -> None:
    form, model = panel
    card = getattr(form, card_attr)
    field = getattr(form, field_attr)
    start = getattr(model, flag)
    assert card.isChecked() is start
    assert field.isEnabled() is start

    card._switch.click()
    assert getattr(model, flag) is (not start)
    assert field.isEnabled() is (not start)
    # The toggle is one undoable document step, as with the group box.
    model.undo_stack.undo()
    assert getattr(model, flag) is start
    assert card.isChecked() is start


def test_model_change_updates_switch(panel) -> None:
    form, model = panel
    model.set_burnin_enabled(not model.burnin_enabled)
    assert form._burnin_group.isChecked() is model.burnin_enabled
    assert form.burnin_top_left.isEnabled() is model.burnin_enabled


def test_fill_button_is_ghost(panel) -> None:
    form, _model = panel
    assert form._fill_burnin_btn.property("variant") == "ghost"


def test_dialog_bottom_row_shows_status_tips(tmp_path, qapp: QApplication) -> None:
    from src.gui.slate_widgets import SlateDialog

    dlg = SlateDialog(_model(tmp_path), mode="exr2video")
    try:
        assert dlg.minimumWidth() >= 1100 and dlg.minimumHeight() >= 600
        QApplication.sendEvent(dlg, QStatusTipEvent("Shot name"))
        assert dlg._status_bar.currentMessage() == "Shot name"
        assert dlg._status_bar.property("role") == "hint"
        box = dlg.findChild(QDialogButtonBox)
        ok = box.button(QDialogButtonBox.StandardButton.Ok)
        assert isinstance(ok, QPushButton) and ok.property("variant") == "primary"
    finally:
        dlg.reject()
        dlg.deleteLater()


def test_burnin_and_watermark_toggles_clear_overlay_layers(tmp_path, qapp: QApplication) -> None:
    """Toggling Burn-in / Watermark off must clear the cached overlay (and undo restores it)."""
    from unittest.mock import patch

    from src.gui.slate_widgets import SlateDialog

    model = _model(tmp_path)
    model.set_burnin_fields({"top_left": "ACME"})
    model.set_burnin_enabled(True)
    model.set_watermark_params({"text": "REVIEW", "opacity": 40})
    model.set_watermark_enabled(True)

    dlg = SlateDialog(model, mode="exr2video")
    try:
        assert dlg._cached_burnin_lin_rgba(320, 180) is not None
        assert dlg._cached_watermark_lin_rgba(320, 180) is not None
        assert dlg._gpu_overlay_layer(320, 180)[0] is not None

        dlg._form._burnin_group._switch.click()
        assert model.burnin_enabled is False
        assert dlg._cached_burnin_lin_rgba(320, 180) is None
        # Watermark is still on, so the combined layer is still present.
        assert dlg._gpu_overlay_layer(320, 180)[0] is not None

        dlg._form._watermark_group._switch.click()
        assert model.watermark_enabled is False
        assert dlg._cached_watermark_lin_rgba(320, 180) is None
        assert dlg._gpu_overlay_layer(320, 180)[0] is None

        # Undo must refresh the preview and restore both overlays.
        with patch.object(dlg._player, "refresh") as mock_refresh:
            model.undo_stack.undo()  # watermark back on
            assert model.watermark_enabled is True
            assert mock_refresh.called
            assert dlg._cached_watermark_lin_rgba(320, 180) is not None

            mock_refresh.reset_mock()
            model.undo_stack.undo()  # burn-in back on
            assert model.burnin_enabled is True
            assert mock_refresh.called
            assert dlg._cached_burnin_lin_rgba(320, 180) is not None
    finally:
        dlg.reject()
        dlg.deleteLater()


def test_gpu_overlay_preserves_straight_alpha(tmp_path, qapp: QApplication) -> None:
    """GPU overlay texture must stay straight RGBA (shader multiplies by ov.a)."""
    import numpy as np

    from src.gui.slate_widgets import SlateDialog

    model = _model(tmp_path)
    model.set_watermark_params({"text": "DRAFT", "opacity": 40})
    model.set_watermark_enabled(True)
    model.set_burnin_enabled(False)

    dlg = SlateDialog(model, mode="exr2video")
    try:
        wm = dlg._cached_watermark_lin_rgba(160, 90)
        comb, _key = dlg._gpu_overlay_layer(160, 90)
        assert wm is not None and comb is not None
        np.testing.assert_allclose(comb, wm)

        # Combining straight fg over transparent bg must not premultiply fg.rgb.
        bg = np.zeros((4, 4, 4), dtype=np.float32)
        fg = np.zeros((4, 4, 4), dtype=np.float32)
        fg[..., :3] = 1.0
        fg[..., 3] = 0.4
        out = dlg._alpha_over_rgba(bg, fg)
        np.testing.assert_allclose(out[..., :3], 1.0, atol=1e-5)
        np.testing.assert_allclose(out[..., 3], 0.4, atol=1e-5)
    finally:
        dlg.reject()
        dlg.deleteLater()


def test_slate_preview_passes_dst_colorspace(tmp_path, qapp: QApplication) -> None:
    """Slate preview must pass dst_colorspace so Media Color is shown, not an em dash."""
    from unittest.mock import patch

    import numpy as np

    from src.gui.slate_widgets import SlateDialog

    model = _model(tmp_path)
    dlg = SlateDialog(model, mode="exr2video", dst_colorspace="Output - Rec.709")
    try:
        captured: dict = {}

        def _fake_render(data, w, h, **_kw):
            captured.update(data)
            return np.zeros((h, w, 4), dtype=np.float32)

        with patch("src.gui.slate_widgets.render_slate_frame", side_effect=_fake_render):
            dlg._render_slate_pixels()
        assert captured.get("colorspace") == "Output - Rec.709"
    finally:
        dlg.reject()
        dlg.deleteLater()


def test_closed_dialog_ignores_subsequent_model_changes(tmp_path, qapp: QApplication) -> None:
    """Closing the editor disconnects model signals so closed dialogs never refresh."""
    from unittest.mock import patch

    from src.gui.slate_widgets import SlateDialog

    model = _model(tmp_path)
    dlg = SlateDialog(model, mode="exr2video")
    dlg.reject()
    try:
        with patch.object(dlg._player, "refresh") as mock_refresh:
            model.set_burnin_enabled(True)
            model.set_slate_enabled(True)
            assert not mock_refresh.called
            assert not dlg._refresh_timer.isActive()
    finally:
        dlg.deleteLater()
