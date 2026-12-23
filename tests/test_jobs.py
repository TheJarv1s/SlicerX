import tempfile
import unittest
from pathlib import Path
from slicerx.jobs import Workspace, Jobs
from unittest.mock import patch

class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.w=Workspace(self.root)
    def tearDown(self): self.temp.cleanup()
    def test_allowed_relative_file(self):
        f=self.root/"project.3mf";f.write_bytes(b"fixture")
        self.assertEqual(self.w.file("project.3mf",{".3mf"}),f.resolve())
    def test_reject_outside_file(self):
        with self.assertRaises(ValueError):self.w.file("../private.3mf",{".3mf"})
    def test_forbid_absolute_path(self):
        f=self.root/"project.3mf";f.write_bytes(b"fixture")
        with self.assertRaises(ValueError):self.w.file(str(f),{".3mf"})
    def test_job_submission_and_status(self):
        f=self.root/"project.3mf";f.write_bytes(b"fixture")
        def fake(source,output,exe,**kwargs):
            output.mkdir()
            return {"winner":"original","best_3mf":"test","candidates":[]}
        with patch("slicerx.jobs.optimize",fake):
            with Jobs(self.root,self.root/"orca.exe") as jobs:
                id=jobs.submit("project.3mf",orientations=["original"])["job_id"]
                result=jobs.wait(id,3)
                self.assertEqual(result["status"],"complete")
                self.assertEqual(result["report"]["winner"],"original")
    def test_invalid_orientation_rejected_before_queue(self):
        f=self.root/"project.3mf";f.write_bytes(b"fixture")
        with Jobs(self.root,self.root/"orca.exe") as jobs:
            with self.assertRaises(ValueError):jobs.submit("project.3mf",orientations=["fake"])
