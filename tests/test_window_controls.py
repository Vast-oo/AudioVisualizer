import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pygame
import visualizer as app


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "config.json"
        self.config_patch = patch.object(app, "_config_path", return_value=str(self.path))
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def test_old_locked_config_always_starts_unlocked(self):
        self.path.write_text(json.dumps({"click_through": True, "window_opacity": 50}))
        config = app._load_config()
        self.assertFalse(config["click_through"])
        self.assertEqual(config["window_opacity"], 50)

    def test_position_round_trip_preserves_custom_settings(self):
        self.path.write_text(json.dumps({"colors": {"top": [1, 2, 3]}, "custom": 42}))
        self.assertTrue(app._save_window_position((-800, 125)))
        config = app._load_config()
        self.assertEqual(config["window_position"], [-800, 125])
        self.assertEqual(config["colors"]["top"], [1, 2, 3])
        self.assertEqual(config["custom"], 42)
        self.assertFalse(config["click_through"])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_failed_atomic_write_preserves_previous_config(self):
        original = '{"window_position": [10, 20]}'
        self.path.write_text(original)
        with patch.object(app.os, "replace", side_effect=PermissionError):
            self.assertFalse(app._save_window_position((30, 40)))
        self.assertEqual(self.path.read_text(), original)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_missing_and_malformed_configs(self):
        self.assertFalse(app._load_config()["click_through"])
        for text in ("{broken", "[]", "null"):
            self.path.write_text(text)
            self.assertFalse(app._load_config()["click_through"])
            self.assertTrue(app._save_window_position((15, 25)))
            self.assertEqual(app._load_config()["window_position"], [15, 25])


class PositionTests(unittest.TestCase):
    def restore(self, position, work_area):
        def get_info(monitor, info_ptr):
            info_ptr._obj.rcWork = app.wintypes.RECT(*work_area)
            return True

        with patch.dict(app._CFG, window_position=position), \
                patch.object(app._user32, "MonitorFromRect", return_value=1), \
                patch.object(app._user32, "GetMonitorInfoW", side_effect=get_info):
            return app.initial_position()

    def test_restores_negative_secondary_screen_coordinates(self):
        self.assertEqual(self.restore([-900, 100], (-1920, 0, 0, 1080)), (-900, 100))

    def test_disconnected_screen_is_clamped_to_visible_work_area(self):
        self.assertEqual(
            self.restore([9000, 8000], (0, 0, 1920, 1080)),
            (1920 - app.WIDTH, 1080 - app.HEIGHT),
        )

    def test_invalid_position_uses_edge_default(self):
        with patch.dict(app._CFG, window_position=[True, "bad"]), \
                patch.object(app, "screen_work_area", return_value=(0, 0, 1920, 1080)), \
                patch.object(app._user32, "MonitorFromRect") as monitor:
            x, y = app.initial_position()
            monitor.assert_not_called()
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)


class ControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pygame.font.init()

    @classmethod
    def tearDownClass(cls):
        pygame.font.quit()

    def setUp(self):
        self.tray = Mock()
        self.controls = app.WindowControls(123, self.tray)

    def mouse(self, event_type, point):
        self.controls.handle_mouse(pygame.event.Event(event_type, button=1, pos=point))

    def test_lock_activates_on_release_and_never_starts_drag(self):
        point = self.controls.lock_button.center
        with patch.object(self.controls, "begin_drag") as drag, \
                patch.object(self.controls, "set_locked") as lock:
            self.mouse(pygame.MOUSEBUTTONDOWN, point)
            lock.assert_not_called()
            self.mouse(pygame.MOUSEBUTTONUP, point)
            lock.assert_called_once_with(True)
            drag.assert_not_called()

    def test_releasing_outside_button_cancels_lock(self):
        with patch.object(self.controls, "set_locked") as lock:
            self.mouse(pygame.MOUSEBUTTONDOWN, self.controls.lock_button.center)
            self.mouse(pygame.MOUSEBUTTONUP, (10, 100))
            lock.assert_not_called()

    def test_drag_remembers_final_position_and_locked_ignores_mouse(self):
        with patch.object(self.controls, "begin_drag") as drag, \
                patch.object(self.controls, "remember_position") as remember:
            self.mouse(pygame.MOUSEBUTTONDOWN, (10, 100))
            drag.assert_called_once_with()
            remember.assert_not_called()
            self.controls.click_through = True
            drag.reset_mock()
            self.mouse(pygame.MOUSEBUTTONDOWN, (10, 100))
            drag.assert_not_called()

    def test_drag_uses_global_delta_and_saves_on_release(self):
        with patch.object(app, "desktop_cursor", return_value=(130, 250)) as cursor, \
                patch.object(app, "window_position", return_value=(100, 200)), \
                patch.object(app._user32, "SetCapture"), \
                patch.object(app._user32, "GetCapture", return_value=123), \
                patch.object(app._user32, "ReleaseCapture") as release, \
                patch.object(app._user32, "GetAsyncKeyState", return_value=0x8000) as pressed, \
                patch.object(app._user32, "SetWindowPos") as move, \
                patch.object(self.controls, "remember_position") as remember:
            self.mouse(pygame.MOUSEBUTTONDOWN, (30, 50))
            cursor.return_value = (200, 350)
            self.controls.update_drag()
            self.assertEqual(move.call_args.args[2:4], (170, 300))
            remember.assert_not_called()
            pressed.return_value = 0
            self.controls.update_drag()
            remember.assert_called_once()
            release.assert_called_once()
            self.assertIsNone(self.controls.drag_offset)

    def test_hover_reveals_silent_background_and_lock_hides_it(self):
        with patch.object(app, "cursor_in_window", return_value=(10, 100)), \
                patch.object(app._user32, "SetLayeredWindowAttributes"):
            self.controls.update_hover()
            self.assertTrue(self.controls.hovered)
            self.assertNotEqual(self.controls.background, app.BG_COLORKEY)
            surface = pygame.Surface((app.WIDTH, app.HEIGHT))
            surface.fill(self.controls.background)
            self.controls.draw(surface)
            self.assertNotEqual(surface.get_at((0, 0))[:3], self.controls.background)
            self.controls.click_through = True
            self.controls.update_hover()
            self.assertFalse(self.controls.hovered)
            self.assertEqual(self.controls.background, app.BG_COLORKEY)

    def test_lock_and_tray_share_state(self):
        with patch.object(app, "set_window_click_through") as styles, \
                patch.object(self.controls, "remember_position") as remember, \
                patch.object(self.controls, "update_hover"):
            self.controls.set_locked(True)
            styles.assert_called_with(123, True)
            self.tray.set_click_through.assert_called_with(True)
            remember.assert_called_once()
            self.controls.set_locked(False)
            styles.assert_called_with(123, False)
            self.assertFalse(self.controls.click_through)


if __name__ == "__main__":
    unittest.main()
