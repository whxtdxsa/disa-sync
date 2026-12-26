import threading
import tempfile
from pathlib import Path
import unittest
from disa_sync.planner import build_plan
from disa_sync.models import CompareMode
from disa_sync.scan_progress import ScanCancelled

class TestProgress(unittest.TestCase):
    def test_progress_and_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); src=root/'src'; dst=root/'dst'; src.mkdir(); dst.mkdir()
            for folder in (src,dst): (folder/'a.bin').write_bytes(b'a'*8192)
            events=[]
            plan=build_plan(str(src),str(dst),mode=CompareMode.ACCURATE, use_cache=False, progress_callback=events.append,chunk_size=1024)
            assert plan.timing.bytes_hashed==16384
            assert any('대상 SHA-256'==e[0] for e in events)
            assert events[-1][5]==16384
            stop=threading.Event()
            def cancel(event):
                if 'SHA-256' in event[0]: stop.set()
            with self.assertRaises(ScanCancelled):
                build_plan(str(src),str(dst),mode=CompareMode.ACCURATE,use_cache=False,progress_callback=cancel,cancel_event=stop)
            assert (src/'a.bin').read_bytes()==(dst/'a.bin').read_bytes()==b'a'*8192
