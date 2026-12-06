"""Scene mappings retain OBS identity when a scene is renamed."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from director import ConfigStore, Controller


CAMERA = "60519cdf-e982-4d64-9099-f1b560c8014a"
DECOY = "a03b2a0c-c868-4386-b400-e8994c3daad2"
BACKUP_CAMERA = "bbaa8820-f293-44e7-ab8c-4253d477f345"
STARTING = "bcb94735-f016-422e-b6ea-72142a36ef1f"


class SceneRenameTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"
        store = ConfigStore(self.path)
        store.save({"mappings": [{"phrase": "camera", "scene": "Camera"}], "cooldown_seconds": 0})
        self.controller = self.connect()

    def connect(self):
        controller = Controller(ConfigStore(self.path))
        controller.obs = Mock()

        def send(name, data, callback=None, *, admit=None):
            if admit:
                self.assertTrue(admit())
            return "test-obs-request"

        controller.obs.send_request.side_effect = send
        controller.connection(True, "")
        controller.event("initial", {"currentProgramSceneName": "Starting", "currentProgramSceneUuid": STARTING})
        self.addCleanup(controller.set_enabled, False)
        return controller

    def inventory(self, collection, *scenes):
        self.controller.event("SceneListChanged", {
            "collectionName": collection,
            "scenes": [{"sceneName": name, "sceneUuid": identity} for name, identity in scenes],
        })

    def recall(self):
        self.controller.obs.send_request.reset_mock()
        self.controller.set_enabled(True)
        self.controller.process("director camera", self.controller.generation, time.monotonic())

    def switch_collection(self, name):
        self.controller.event("CurrentSceneCollectionChanging", {})
        self.controller.event("CurrentSceneCollectionChanged", {
            "collectionName": name, "currentProgramSceneName": "Starting",
            "currentProgramSceneUuid": STARTING,
        })

    def assert_target(self, name, identity):
        request = self.controller.obs.send_request
        request.assert_called_once()
        self.assertEqual(request.call_args.args[:2], (
            "SetCurrentProgramScene", {"sceneName": name, "sceneUuid": identity},
        ))

    def test_live_rename_keeps_pending_confirmation_and_program_display(self):
        self.inventory("Studio", ("Starting", STARTING), ("Camera", CAMERA))
        self.recall()
        self.assert_target("Camera", CAMERA)
        callback = self.controller.obs.send_request.call_args.args[2]
        callback({"requestStatus": {"result": True}})

        self.controller.event("SceneNameChanged", {
            "oldSceneName": "Camera", "sceneName": "Wide", "sceneUuid": CAMERA,
        })
        self.inventory("Studio", ("Starting", STARTING), ("Wide", CAMERA), ("Camera", DECOY))
        self.controller.event("CurrentProgramSceneChanged", {"sceneName": "Wide", "sceneUuid": CAMERA})
        self.assertIsNone(self.controller.pending_scene)
        self.assertEqual(self.controller.last_event, "OBS switched to Wide")
        self.assertIsNotNone(self.controller.latency_ms)
        self.assertEqual(self.controller.settings()["mappings"][0]["scene"], "Wide")

        self.controller.event("SceneNameChanged", {
            "oldSceneName": "Wide", "sceneName": "Main", "sceneUuid": CAMERA,
        })
        self.assertEqual(self.controller.status()["scene"], "Main")

    def test_name_only_editor_open_before_rename_does_not_rebind_to_decoy(self):
        legacy_form = self.controller.settings()
        self.inventory("Studio", ("Camera", CAMERA))
        self.inventory("Studio", ("Main", CAMERA), ("Camera", DECOY))
        self.controller.save_config(legacy_form)
        self.recall()
        self.assert_target("Main", CAMERA)

    def test_explicit_repair_can_choose_replacement_with_same_name(self):
        self.inventory("Studio", ("Camera", CAMERA))
        self.inventory("Studio", ("Camera", DECOY))
        form = self.controller.settings()
        self.assertFalse(self.controller.scene_available(self.controller.store.data["mappings"][0]))
        form["mappings"][0]["scene_uuid"] = DECOY
        self.controller.save_config(form)
        self.recall()
        self.assert_target("Camera", DECOY)

    def test_legacy_name_only_peer_still_tracks_observed_renames(self):
        self.controller.event("SceneListChanged", {"scenes": [{"sceneName": "Camera"}]})
        self.controller.event("SceneNameChanged", {"oldSceneName": "Camera", "sceneName": "Wide"})
        self.assertEqual(ConfigStore(self.path).data["mappings"][0]["scene"], "Wide")

    def test_reload_recovers_offline_rename_and_stops_after_deletion(self):
        self.inventory("Studio", ("Starting", STARTING), ("Camera", CAMERA))
        self.controller = self.connect()
        self.inventory("Studio", ("Starting", STARTING), ("Wide", CAMERA), ("Camera", DECOY))
        mapping = self.controller.settings()["mappings"][0]
        self.assertEqual((mapping["scene"], mapping["scene_uuid"]), ("Wide", CAMERA))
        self.recall()
        self.assert_target("Wide", CAMERA)

        self.controller = self.connect()
        self.inventory("Studio", ("Starting", STARTING), ("Camera", DECOY))
        self.recall()
        self.controller.obs.send_request.assert_not_called()

    def test_legacy_name_binds_separately_in_each_collection(self):
        self.inventory("Studio", ("Starting", STARTING), ("Camera", CAMERA))
        self.inventory("Studio", ("Starting", STARTING), ("Wide", CAMERA))
        self.switch_collection("Backup")
        self.inventory("Backup", ("Starting", STARTING), ("Camera", BACKUP_CAMERA), ("Wide", DECOY))
        self.recall()
        self.assert_target("Camera", BACKUP_CAMERA)

        self.switch_collection("Studio")
        self.inventory("Studio", ("Starting", STARTING), ("Wide", CAMERA), ("Camera", DECOY))
        self.recall()
        self.assert_target("Wide", CAMERA)

    def test_stale_editor_save_cannot_rebind_same_name_to_new_scene(self):
        self.inventory("Studio", ("Starting", STARTING), ("Camera", CAMERA))
        stale = self.controller.settings()
        self.assertEqual(stale["mappings"][0]["scene_uuid"], CAMERA)
        self.inventory("Studio", ("Starting", STARTING), ("Camera", DECOY))
        try:
            self.controller.save_config(stale)
        except ValueError:
            # Rejecting the stale edit and preserving its original binding are both safe.
            pass

        self.controller = self.connect()
        self.inventory("Studio", ("Starting", STARTING), ("Camera", DECOY))
        self.recall()
        self.controller.obs.send_request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
