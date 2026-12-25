import copy
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[1] / "scripts/migrate.py"
spec = importlib.util.spec_from_file_location("migration", path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

def container():
    return {
        "Id": "a" * 64, "Name": "/db",
        "State": {"Status": "exited", "Running": False, "FinishedAt": "2026-01-01T00:00:00.123456789Z"},
        "Config": {"Image": "db:1", "Env": ["SECRET=synthetic"], "Cmd": ["run"],
                   "Entrypoint": ["/entry"], "Labels": {"test": "true"}},
        "HostConfig": {"AutoRemove": False, "Binds": [
            "/Users/example/config:/config:ro",
            "/var/lib/postgresql/data",
            "parent-volume:/var/lib/postgresql:rw",
        ], "Mounts": [{"Type": "volume", "Target": "/typed", "Source": "",
                        "VolumeOptions": {"Subpath": "nested"}}],
            "PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]},
            "RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": "netid"},
        "Mounts": [
            {"Type": "bind", "Source": "/Users/example/config", "Destination": "/config", "Mode": "ro",
             "RW": False, "Propagation": "rprivate"},
            {"Type": "volume", "Name": "anonymous-volume", "Destination": "/var/lib/postgresql/data",
             "Mode": "", "RW": True},
            {"Type": "volume", "Name": "parent-volume", "Destination": "/var/lib/postgresql",
             "Mode": "rw", "RW": True},
            {"Type": "volume", "Name": "typed-volume", "Destination": "/typed", "Mode": "", "RW": True}
        ],
        "NetworkSettings": {"Networks": {"app": {"Aliases": ["db"],
                        "IPAMConfig": {"IPv4Address": "172.20.0.2"}, "IPAddress": "172.20.0.2"}}}
    }

def volume(name="v", options=None):
    return {"Name": name, "Driver": "local", "Labels": {}, "Options": options or {}}

class Tests(unittest.TestCase):
    def test_recreate_original_volume_names_and_bind_guard(self):
        src = container()
        before = copy.deepcopy(src)
        body = m.container_payload(src, {"app": {"Id": "netid"}})
        self.assertEqual(src, before)
        self.assertEqual(body["Image"], m.snapshot_tag(src))
        self.assertIn("anonymous-volume:/var/lib/postgresql/data:rw,nocopy", body["HostConfig"]["Binds"])
        self.assertIn("parent-volume:/var/lib/postgresql:rw,nocopy", body["HostConfig"]["Binds"])
        self.assertFalse(any("/Users" in b for b in body["HostConfig"]["Binds"]))
        typed = {x["Target"]: x for x in body["HostConfig"]["Mounts"]}
        self.assertTrue(typed["/typed"]["VolumeOptions"]["NoCopy"])
        self.assertEqual(typed["/typed"]["VolumeOptions"]["Subpath"], "nested")
        self.assertEqual(typed["/typed"]["Source"], "typed-volume")
        self.assertFalse(typed["/config"]["BindOptions"]["CreateMountpoint"])
        self.assertTrue(typed["/config"]["ReadOnly"])
        self.assertEqual(body["HostConfig"]["NetworkMode"], "app")
        self.assertEqual(body["NetworkingConfig"]["EndpointsConfig"]["app"]["IPAMConfig"],
                         {"IPv4Address": "172.20.0.2"})
        self.assertEqual(body["Env"], src["Config"]["Env"])

    def test_reject_auto_remove_and_shared_namespace(self):
        for key, value in [("AutoRemove", True), ("NetworkMode", "container:abc"),
                           ("VolumesFrom", ["abc"]), ("Devices", [{"PathOnHost": "/dev/x"}])]:
            c = container()
            c["HostConfig"][key] = value
            with self.assertRaises(m.MigrationError):
                m.container_payload(c, {})

    def test_custom_bind_does_not_read_contents(self):
        v = volume(options={"type":"none", "o":"bind", "device":"/Users/example/private-data"})
        self.assertTrue(m.custom_bind(v))
        with self.assertRaises(m.MigrationError):
            m.custom_bind(volume(options={"type":"nfs", "o":"addr=1.2.3.4", "device":":/share"}))
        with patch.object(m, "archive_digest") as digest, patch.object(m, "create_volume") as create:
            m.copy_volume(Mock(), Mock(), v, None, "helper", set())
            create.assert_called_once()
            digest.assert_not_called()

    def test_refuse_nonempty_destination(self):
        src, dst = Mock(), Mock()
        with patch.object(m, "archive_digest", side_effect=["a", "b"]), \
             patch.object(m, "volume_empty", return_value=False), patch.object(m, "pipe") as pipe:
            with self.assertRaises(m.MigrationError):
                m.copy_volume(src, dst, volume(), volume(), "helper", set())
            pipe.assert_not_called()
            dst.run.assert_not_called()

    def test_verified_volume_resume_without_overwrite(self):
        with patch.object(m, "archive_digest", return_value="same"), patch.object(m, "pipe") as pipe:
            m.copy_volume(Mock(), Mock(), volume(), volume(), "helper", set())
            pipe.assert_not_called()

    def test_new_volume_copy_hash_check(self):
        with patch.object(m, "archive_digest", side_effect=["src", "empty", "src"]), \
             patch.object(m, "volume_empty", return_value=True), patch.object(m, "pipe", return_value=True) as pipe, \
             patch.object(m, "helper", side_effect=lambda *args: list(args)), \
             patch.object(m, "create_volume") as create:
            m.copy_volume(Mock(), Mock(), volume(), None, "helper", set())
            create.assert_called_once()
            self.assertTrue(pipe.call_args.args[0][3])  # source readonly
            self.assertFalse(pipe.call_args.args[1][3])

    def test_image_export_platform_and_id(self):
        src, dst = Mock(), Mock()
        src.inspect.return_value = {"Id":"sha256:exact", "Os":"linux", "Architecture":"arm64", "Variant":"v8"}
        src.read.return_value = b"--platform linux/arm64"
        src.cmd.side_effect = lambda *args: ["src", *args]
        dst.cmd.side_effect = lambda *args: ["dst", *args]
        # First direct tag transfer fails, then the image ID is imported and retagged.
        with patch.object(m, "pipe", side_effect=[False, True]) as pipe, \
             patch.object(m, "image_id", side_effect=[None, None, "sha256:exact", "sha256:exact"]):
            self.assertTrue(m.transfer_image(src, dst, "private:local"))
            self.assertIn("linux/arm64/v8", pipe.call_args.args[0])
            self.assertIn("sha256:exact", pipe.call_args.args[0])
            dst.run.assert_called_once_with("image", "tag", "sha256:exact", "private:local")

    def test_refuse_running_or_unknown_destination(self):
        src, dst = Mock(), Mock()
        original = container()
        target = copy.deepcopy(original)
        target["State"]["Running"] = True
        args = SimpleNamespace(replace_placeholder=[], replace_empty_volume=[], helper_image="helper", replace_image_tag=[])
        with patch.object(m, "inventory", return_value=({"db":original},{"db":target},{},{},{},{})):
            with self.assertRaises(m.MigrationError):
                m.apply(src,dst,args)
            src.run.assert_not_called()
            dst.run.assert_not_called()

    def test_resume_refuses_stale_snapshot(self):
        original = container()
        src, dst = Mock(), Mock()
        src.maybe_image.return_value = {"Id":"x","Created":"2025-12-31T00:00:00Z"}
        dst.maybe_image.return_value = {"Id":"x"}
        self.assertFalse(m.target_is_snapshot(src,dst,original,{"Image":"x"}))
        src.maybe_image.return_value["Created"] = "2026-01-02T00:00:00Z"
        self.assertTrue(m.target_is_snapshot(src,dst,original,{"Image":"x"}))

    def test_conflicting_image_is_not_overwritten_without_permission(self):
        src, dst = Mock(), Mock()
        src.inspect.return_value = {"Id": "sha256:original", "Os": "linux",
                                    "Architecture": "arm64"}
        with patch.object(m, "image_id", return_value="sha256:existing"), \
             patch.object(m, "pipe") as pipe:
            self.assertFalse(m.transfer_image(src, dst, "existing:latest"))
            pipe.assert_not_called()
            dst.run.assert_not_called()

    def test_restore_placeholder_and_stop_only_source(self):
        src, dst = Mock(), Mock()
        original = container()
        original["State"]["Running"] = True
        stopped = copy.deepcopy(original)
        stopped["State"]["Running"] = False
        target = copy.deepcopy(stopped)
        target["Id"] = "b" * 64
        target["State"]["Status"] = "created"
        target["SizeRw"] = 0
        network = {"Id": "netid", "Driver": "bridge", "IPAM": {}}
        args = SimpleNamespace(replace_placeholder=["db"], replace_empty_volume=[],
                               helper_image="helper", replace_image_tag=[])
        src.containers.return_value = {"db": stopped}
        src.image_tags.return_value = []
        dst.containers.return_value = {}
        dst.inspect.return_value = target
        with patch.object(m, "inventory",
                          return_value=({"db": original}, {"db": target},
                                        {}, {}, {"app": network}, {})), \
             patch.object(m, "transfer_image", return_value=True), \
             patch.object(m, "tar_available"), patch.object(m, "verify") as verify:
            self.assertEqual(m.apply(src, dst, args), 0)
            src.run.assert_any_call("stop", "-t", "60", "db")
            src.run.assert_any_call("commit", "db", m.snapshot_tag(original))
            dst.run.assert_called_once_with("rm", target["Id"])
            routes = [call.args[0] for call in dst.post.call_args_list]
            self.assertEqual(routes, ["/networks/create", "/containers/create?name=db"])
            self.assertEqual(dst.post.call_args.args[1]["Image"], m.snapshot_tag(original))
            self.assertEqual(verify.call_args.kwargs["check_images"], False)
            for call in src.run.call_args_list:
                self.assertNotIn(call.args[0], {"rm", "volume", "start"})

    def test_does_not_modify_volume_used_by_unrelated_container(self):
        src, dst = Mock(), Mock()
        original = container()
        unrelated = copy.deepcopy(original)
        args = SimpleNamespace(replace_placeholder=[], replace_empty_volume=[],
                               helper_image="helper", replace_image_tag=[])
        with patch.object(m, "inventory", return_value=(
            {"db": original}, {"unrelated": unrelated},
            {"anonymous-volume": volume("anonymous-volume")}, {}, {}, {}
        )):
            with self.assertRaisesRegex(m.MigrationError, "unrelated destination"):
                m.apply(src, dst, args)
            src.run.assert_not_called()
            dst.run.assert_not_called()

if __name__ == "__main__":
    unittest.main(verbosity=2)
