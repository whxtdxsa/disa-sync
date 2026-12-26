import os
import unittest
from pathlib import Path
from unittest.mock import patch
from tests import test_v02 as base
from disa_sync.executor import execute_approved_plan
from disa_sync.journal import DurableJournal, JournalState
from disa_sync.recovery import recover_unfinished_jobs


class LocalLogs(unittest.TestCase):
    _approve = base.TestV02ExecutionAndRecovery._approve
    def tearDown(self):
        self.j.close()
        self._tmp.cleanup()

    def setUp(self):
        base.TestV02ExecutionAndRecovery.setUp(self)
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.tmp/"pc")))
        self.j = self.enterContext(DurableJournal(self.journal_db))
        self.marker = Path(self.reg.registration_file)
        self.before = self.marker.read_bytes()
        self.old_logs = Path(self.reg.mgmt_dir)/"logs"
        self.old_logs.mkdir(exist_ok=True)
        (self.old_logs/"old.json").write_bytes(b"old")
        self.dst_file = self.dst/"a"
        (self.src/"a").write_bytes(b"new-data")

    def interrupt(self, stage):
        def crash(at, item):
            if at == stage:
                raise base.SimulatedCrashError()
        ap = self._approve()
        with self.assertRaises(base.SimulatedCrashError):
            execute_approved_plan(ap,self.reg,self.j,fault_hook=crash)
        row = self.j.get_job_items(ap.job_id)[0]
        self.j.update_item_state(row, JournalState.RECOVERY_REQUIRED,
            error_message="[WinError 183] item-000000.json.tmp -> item-000000.json")
        return row

    def test_local_only(self):
        result = execute_approved_plan(self._approve(),self.reg,self.j)
        self.assertTrue(Path(result.manifest_path).is_relative_to(self.tmp/"pc"))
        self.assertTrue((Path(self.reg.logs_root)/("job-"+result.job_id)/"item-000000.json").exists())
        self.assertEqual(self.marker.read_bytes(),self.before)
        self.assertEqual([p.name for p in self.old_logs.iterdir()],["old.json"])

    def test_before_archive(self):
        self.dst_file.write_bytes(b"old")
        row = self.interrupt("after_archive_intent")
        report = recover_unfinished_jobs(self.reg,self.j,apply=True,records_only=True)
        self.assertEqual(report.decisions[0].result_state,"CANCELLED")
        self.assertEqual(Path(row.temp_path).read_bytes(), b"new-data")
        self.assertEqual(self.dst_file.read_bytes(), b"old")

    def test_after_archive(self):
        self.dst_file.write_bytes(b"old")
        row = self.interrupt("after_install_intent")
        report = recover_unfinished_jobs(self.reg,self.j,apply=True,records_only=True)
        self.assertTrue(report.needs_user_confirmation)
        self.assertFalse(self.dst_file.exists())
        self.assertTrue(Path(row.temp_path).exists())
        report = recover_unfinished_jobs(self.reg,self.j,apply=True)
        self.assertEqual(report.decisions[0].result_state,"DONE")
        self.assertEqual(self.dst_file.read_bytes(),b"new-data")
        self.assertEqual(Path(row.archive_path).read_bytes(),b"old")
        self.assertEqual(self.marker.read_bytes(),self.before)

    def test_ambiguous(self):
        row = self.interrupt("after_install_intent")
        self.dst_file.write_bytes(b"unexpected")
        r = recover_unfinished_jobs(self.reg,self.j,apply=True,records_only=True)
        self.assertTrue(r.needs_user_confirmation)
        self.assertEqual(self.dst_file.read_bytes(),b"unexpected")
        self.assertEqual(Path(row.temp_path).read_bytes(), b"new-data")

    def test_old_failed_copy(self):
        row = self.interrupt("after_install_intent")
        outside = self.tmp/"outside"
        outside.write_bytes(b"keep")
        self.j.update_item_state(row,JournalState.FAILED,temp_path=str(outside))
        recover_unfinished_jobs(self.reg,self.j,apply=True,records_only=True)
        self.assertEqual(outside.read_bytes(),b"keep")
        self.assertFalse(self.j.get_unfinished_items(self.reg.target_id))
