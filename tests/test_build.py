"""Regression coverage for publishing the portable folder and release ZIP together."""

from pathlib import Path
from unittest import TestCase

from build.build import publish
from pkevents.storage import scratch


class PublishTests(TestCase):
    def test_existing_release_preserves_previous_outputs(self):
        with scratch() as directory:
            root = Path(directory)
            staging, output = root / "staging", root / "output"
            artifacts = [(staging / "helper", output / "helper"),
                         (staging / "PKEvents", output / "PKEvents"),
                         (staging / "release.zip", output / "releases/release.zip")]
            for staged, published in artifacts[:2]:
                staged.mkdir(parents=True)
                published.mkdir(parents=True)
                (staged / "version.txt").write_text("new")
                (published / "version.txt").write_text("previous")
            new_zip, old_zip = artifacts[-1]
            old_zip.parent.mkdir()
            new_zip.write_bytes(b"new ZIP")
            old_zip.write_bytes(b"previous ZIP")

            with self.assertRaises(FileExistsError):
                publish(staging, artifacts)

            self.assertEqual(old_zip.read_bytes(), b"previous ZIP")
            for staged, published in artifacts[:2]:
                self.assertEqual((published / "version.txt").read_text(), "previous")
                self.assertEqual((staged / "version.txt").read_text(), "new")
