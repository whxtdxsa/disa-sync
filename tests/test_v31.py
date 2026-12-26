import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch, Mock

from tests import test_remote_speed as base
from disa_sync import ipdisk, registry
from disa_sync.gui import DisaSyncApp
from disa_sync.fs_info import detect_device_identity
from disa_sync.targets import TargetCatalog
from disa_sync.journal import DurableJournal
from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan


class Reconnect(unittest.TestCase):
    tearDown = base.RemoteSpeedTest.tearDown
    plan = base.RemoteSpeedTest.plan

    def setUp(self):
        base.RemoteSpeedTest.setUp(self)
        self.root = str(self.dst)
        self.catalog = TargetCatalog(str(self.tmp / "local" / "targets.json"))
        self.enterContext(patch.object(ipdisk, "default_targets_catalog_path", return_value=self.catalog.path))
        self.share = self.enterContext(patch.object(ipdisk, "share_name", return_value="nas/share"))
        self.reg = registry.register_target(self.root, approved=True)
        self.catalog.upsert_from_registration(self.reg)
        self.file = Path(self.reg.registration_file)
        self.original = self.file.read_bytes()
        self.id = detect_device_identity(self.root)
        self.session = "first"
        def detect(path):
            if Path(path) in (self.dst, self.file.parent.parent):
                return replace(self.id, device_id=self.session, volume_guid=self.session, volume_serial="new")
            return detect_device_identity(path)
        for module in ("ipdisk","registry","storage"):
            self.enterContext(patch("disa_sync."+module+".detect_device_identity",side_effect=detect))

    def pin(self):
        return ipdisk.remember(self.reg, self.root, self.catalog, lambda *_: True)

    def test_preserve_old_cache_and_new_writes(self):
        base._write(self.src/"a", b"123")
        base._write(self.dst/"a", b"123",base.TS+10**12)
        with patch("disa_sync.storage.detect_device_identity",side_effect=detect_device_identity):
            self.plan(remote_mode=True,operation="changes")
        app=Mock(target_catalog=self.catalog)
        app.var_target.get.return_value=self.root
        app.var_target_id.get.return_value=""
        app.var_mgmt_root.get.return_value=""
        app.var_method.get.return_value="remote"
        with patch("disa_sync.gui.messagebox.askyesno", return_value=True) as ask:
            DisaSyncApp._resolve_registration(app)
            self.session="second"
            reg=DisaSyncApp._resolve_registration(app)
            ask.assert_called_once()
        base._write(self.src/"b", b"456")
        plan=self.plan(remote_mode=True,operation="changes",registration=reg)
        self.assertEqual(plan.timing.record_hits,1)
        approved=create_approved_plan(plan,reg,approved=True)
        with DurableJournal(str(self.tmp/"journal.sqlite")) as journal:
            report=execute_approved_plan(approved,reg,journal,record_path=self.db)
            self.assertEqual(report.records_saved,1)
        self.session="third"
        again=self.plan(remote_mode=True,operation="changes")
        self.assertEqual(again.timing.record_hits,2)
        self.assertEqual(again.timing.files_hashed,0)
        self.assertEqual(self.file.read_bytes(),self.original)

    def test_unbound_and_midrun_blocked(self):
        with self.assertRaises(registry.TargetVerificationError):
            registry.verify_target_identity(self.reg,self.root)
        reg=self.pin()
        self.session="other"
        with self.assertRaises(registry.TargetVerificationError):
            registry.verify_target_identity(reg,self.root)

    def missing(self):
        import shutil
        self.pin()
        shutil.rmtree(self.file.parent.parent)
        with self.assertRaises(ipdisk.MissingRegistration) as error:
            registry.find_target_registration(self.root)
        return error.exception

    def recover(self, missing, action):
        return ipdisk.recover_registration(missing, str(self.src), self.catalog, self.db, action)

    def test_restore_missing_registration(self):
        missing = self.missing()
        base._write(self.dst/"user", b"keep")
        restored = self.recover(missing, "restore")
        self.assertEqual(restored.target_id, self.reg.target_id)
        self.assertEqual(registry.load_registration_from_dir(restored.mgmt_dir), self.reg)
        self.assertTrue(Path(restored.archive_root).is_dir())
        self.assertEqual((self.dst/"user").read_bytes(), b"keep")

    def test_restore_keeps_remote_records(self):
        self.pin()
        base._write(self.src/"same", b"123")
        base._write(self.dst/"same", b"123")
        self.plan(remote_mode=True, operation="changes")
        self.file.unlink()
        with self.assertRaises(ipdisk.MissingRegistration) as error:
            registry.find_target_registration(self.root)
        self.recover(error.exception, "restore")
        plan = self.plan(remote_mode=True, operation="changes")
        self.assertEqual(plan.timing.record_hits, 1)
        self.assertEqual(plan.timing.files_hashed, 0)

    def test_new_after_missing(self):
        new = self.recover(self.missing(), "new")
        self.assertNotEqual(new.target_id, self.reg.target_id)
        self.assertEqual(registry.find_target_registration(self.root), new)

    def test_recheck_missing(self):
        missing = self.missing()
        self.share.return_value = "changed"
        with self.assertRaises(registry.TargetVerificationError):
            self.recover(missing, "restore")
        self.assertFalse(self.file.exists())
        self.share.return_value = "nas/share"
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(self.original)
        with self.assertRaises(registry.TargetVerificationError):
            self.recover(missing, "new")
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_changed_share_or_registration(self):
        self.pin()
        self.share.return_value="other"
        with self.assertRaises(registry.TargetVerificationError):
            registry.find_target_registration(self.root)
        self.share.return_value="nas/share"
        self.file.write_bytes(self.original.replace(self.reg.created_at.encode(),b"other"))
        with self.assertRaises(registry.TargetVerificationError):
            registry.find_target_registration(self.root)

    def test_no_server_info_and_no_catalog(self):
        self.share.return_value=""
        self.catalog.remove_target(self.reg.target_id)
        self.pin()
        self.session="next"
        self.assertEqual(registry.find_target_registration(self.root).session_id,"next")
