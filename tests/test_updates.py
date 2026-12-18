# SPDX-License-Identifier: MIT
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from email.message import Message
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tab_companion import updates
from tab_companion.updates import (
    APP_BUILD_ARTIFACTS,
    BuildArtifact,
    UpdateConfig,
    UpdateError,
    asset_supported_by_manager,
    device_id,
    extract_verified_asset,
    fetch_latest_build,
    host_target,
    installed_build_info,
    package_manager,
)
from tab_companion.platform_backend import backend_for_manager


class BuildHistoryComparisonTests(unittest.TestCase):
    def test_reports_latest_selectable_build_without_downloading(self):
        older = (20, 2, "older", "success", True, "", "")
        latest = (30, 3, "latest", "success", True, "", "")
        failed = (40, 4, "failed", "failure", False, "", "")
        runs = [failed, older, latest]
        self.assertEqual(updates.compare_build_history(runs, {"run_id": 20}), (latest, True))
        self.assertEqual(updates.compare_build_history(runs, {"run_id": 30}), (latest, False))
        self.assertEqual(updates.compare_build_history(runs, {"run_id": 31}), (latest, False))
        self.assertEqual(updates.compare_build_history(runs, {}), (latest, None))
        self.assertEqual(updates.compare_build_history([failed], {"run_id": 20}), (None, None))


class MemoryResponse:
    def __init__(self, body, url, content_type="application/json", headers=None):
        self.body = body
        self.url = url
        self.offset = 0
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        for key, value in (headers or {}).items():
            self.headers[key] = str(value)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        if size < 0:
            size = len(self.body) - self.offset
        data = self.body[self.offset:self.offset + size]
        self.offset += len(data)
        return data


class UpdatesTests(unittest.TestCase):
    target = {"os_id": "fedora", "os_version": "44", "arch": "aarch64", "device": "SM-X810"}
    repo = "https://github.com/example/tab-companion"
    workflow_url = "https://api.github.com/repos/example/tab-companion/actions/workflows/build-updates.yml/runs?branch=main&event=push&status=completed&per_page=100"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache_home = Path(self.temp.name) / "cache-home"
        self.cache_home.mkdir(mode=0o700)
        self.run = self._run(run_id=101, run_number=7)
        self.package = b"native package bytes"
        self.manifest = self._manifest(self.run, self.package)
        self.archive = self._zip(self.manifest, {"tab-companion.rpm": self.package})
        self.artifact_url = "https://api.github.com/repos/example/tab-companion/actions/artifacts/9001/zip"
        self.release_url = "https://api.github.com/repos/example/tab-companion/releases/tags/tab-companion-build-101"
        self.release_asset_url = "https://github.com/example/tab-companion/releases/download/tab-companion-build-101/tab-companion-build.zip"

    @staticmethod
    def _run(*, run_id, run_number, conclusion="success", event="push", branch="main", status="completed", commit=None):
        return {
            "id": run_id,
            "run_number": run_number,
            "run_attempt": 1,
            "event": event,
            "status": status,
            "conclusion": conclusion,
            "head_branch": branch,
            "head_sha": commit or (format(run_id, "040x")),
            "path": ".github/workflows/build-updates.yml",
        }

    @staticmethod
    def _manifest(run, package, *, project="tab-companion", target=None, sha=None, size=None):
        return {
            "schema_version": 1,
            "project": project,
            "version": "1.5.0+ci",
            "run_id": run["id"],
            "run_number": run["run_number"],
            "commit": run["head_sha"],
            "branch": run["head_branch"],
            "assets": [{
                "name": "tab-companion.rpm",
                "sha256": sha or hashlib.sha256(package).hexdigest(),
                "size": len(package) if size is None else size,
                "format": "rpm",
                "package_name": "tab-companion",
                "package_version": "1.5.0-7.fc44",
                "target": target or UpdatesTests.target,
            }],
        }

    @staticmethod
    def _zip(manifest, files, extra_members=()):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("tab-companion-update.json", json.dumps(manifest).encode())
            for name, body in files.items():
                archive.writestr(name, body)
            for name, body in extra_members:
                archive.writestr(name, body)
        return stream.getvalue()

    def _release_record(self, archive, *, tag="tab-companion-build-101",
                        asset_name="tab-companion-build.zip", asset_url=None, asset_size=None):
        return {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "assets": [{
                "name": asset_name,
                "size": len(archive) if asset_size is None else asset_size,
                "browser_download_url": asset_url or self.release_asset_url,
            }],
        }

    def _responses(self, runs=None, archive=None, download_size=None, asset_name="tab-companion-build.zip",
                   asset_size=None, tag_prefix="tab-companion-build"):
        runs = [self.run] if runs is None else runs
        archive = self.archive if archive is None else archive
        tag = f"{tag_prefix}-101"
        release_url = f"https://api.github.com/repos/example/tab-companion/releases/tags/{tag}"
        asset_url = f"https://github.com/example/tab-companion/releases/download/{tag}/{asset_name}"
        release = self._release_record(archive, tag=tag, asset_name=asset_name,
                                       asset_url=asset_url, asset_size=asset_size)

        def open_url(request, timeout=None):
            url = request.full_url
            if url.startswith(self.workflow_url.split("?", 1)[0]):
                return MemoryResponse(json.dumps({"workflow_runs": runs}).encode(), url)
            if url == release_url:
                return MemoryResponse(json.dumps(release).encode(), url)
            if url == asset_url:
                headers = {"Content-Length": len(archive) if download_size is None else download_size}
                return MemoryResponse(archive, "https://release-assets.githubusercontent.com/secure-release.zip?sig=x",
                                      "application/zip", headers)
            raise AssertionError(f"Unexpected URL: {url}")

        return open_url

    def _fetch(self, **kwargs):
        expected_project = kwargs.pop("expected_project", "tab-companion")
        response_options = {key: kwargs.pop(key) for key in tuple(kwargs)
                            if key in {"tag_prefix", "asset_name", "asset_size", "download_size", "runs", "archive"}}
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}), \
                patch("urllib.request.urlopen", side_effect=self._responses(**response_options)):
            return fetch_latest_build(self.repo, expected_project=expected_project, target=self.target,
                                      public_release=True, **kwargs)

    def test_fetch_selects_latest_successful_exact_push_build(self):
        older = self._run(run_id=99, run_number=6)
        newer_failed = self._run(run_id=102, run_number=8, conclusion="failure")
        wrong_event = self._run(run_id=103, run_number=9, event="workflow_dispatch")
        wrong_branch = self._run(run_id=104, run_number=10, branch="dev")
        build = self._fetch(runs=[newer_failed, wrong_event, wrong_branch, older, self.run])
        self.assertIsInstance(build, BuildArtifact)
        self.assertEqual(build.run_id, 101)
        self.assertEqual(build.run_number, 7)
        self.assertEqual(build.commit, self.run["head_sha"])
        self.assertEqual(build.asset.name, "tab-companion.rpm")
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}):
            self.assertEqual(extract_verified_asset(build).read_bytes(), self.package)

    def test_arch_arm_without_version_matches_rolling_port_asset(self):
        with patch.object(updates, "parse_os_release", return_value={"ID": "archarm"}), \
                patch.object(updates, "device_id", return_value="SM-X810"), \
                patch.object(updates.platform, "machine", return_value="aarch64"):
            target = host_target()
        expected = {"os_id": "archarm", "os_version": "rolling", "arch": "aarch64", "device": "SM-X810"}
        self.assertEqual(target, expected)
        self.assertTrue(updates._asset_matches({"target": expected}, target))

    def test_history_lists_failed_pending_and_manual_without_selecting_them(self):
        failed = self._run(run_id=102, run_number=8, conclusion="failure")
        pending = dict(self._run(run_id=103, run_number=9), status="in_progress", conclusion=None)
        manual = self._run(run_id=104, run_number=10, event="workflow_dispatch")
        manual.update(run_started_at="2026-12-04T02:00:00Z",
                      head_commit={"message": "Display handover <test>\n\nFull details"})
        wrong = self._run(run_id=105, run_number=11, branch="other")
        with patch.object(updates, "_api_json", return_value={"workflow_runs": [self.run, failed, pending, manual, wrong]}) as api:
            rows = updates.list_build_runs(self.repo, workflow_file="build-updates.yml", branch="main")
        self.assertEqual([(r[0], r[3], r[4]) for r in rows],
                         [(104, "success", False), (103, "in_progress", False),
                          (102, "failure", False), (101, "success", True)])
        self.assertNotIn("status=completed", api.call_args.args[0])
        self.assertEqual(rows[0][6], "Display handover <test>\n\nFull details")
        self.assertRegex(rows[0][5], r"^2026-12-0[34] \d{2}:\d{2}:\d{2} ")
        self.assertEqual(rows[-1][5:], ("", ""))

    def test_public_history_disables_pruned_and_incomplete_successful_builds(self):
        pruned = self._run(run_id=99, run_number=6)
        incomplete = self._run(run_id=102, run_number=8)
        failed = self._run(run_id=103, run_number=9, conclusion="failure")
        releases = [self._release_record(self.archive),
                    dict(self._release_record(self.archive, tag="tab-companion-build-102"), assets=[]),
                    self._release_record(self.archive, tag="tab-companion-build-103")]
        with patch.object(updates, "_api_json", side_effect=[
                {"workflow_runs": [pruned, self.run, incomplete, failed]}, releases]) as api:
            rows = updates.list_build_runs(self.repo, workflow_file="build-updates.yml", branch="main",
                                           public_release=True)
        self.assertEqual([(r[0], r[4]) for r in rows],
                         [(103, False), (102, False), (101, True), (99, False)])
        self.assertEqual(rows[-1][3], "success · no published package")
        self.assertEqual(api.call_count, 2)
        self.assertTrue(api.call_args.args[0].endswith("/releases?per_page=100"))

    def test_selected_run_resolves_only_the_selected_artifact(self):
        with patch.object(updates, "_api_json", return_value=self.run) as api:
            result = updates._selected_successful_run("example", "tab-companion", 101,
                                                      workflow_file="build-updates.yml", branch="main")
        self.assertEqual(result, self.run)
        self.assertTrue(api.call_args.args[0].endswith("/actions/runs/101"))
        for candidate in (dict(self.run, conclusion="failure"), dict(self.run, head_branch="dev"),
                          dict(self.run, event="workflow_dispatch"), dict(self.run, id=108),
                          dict(self.run, path=".github/workflows/other.yml")):
            with patch.object(updates, "_api_json", return_value=candidate):
                with self.assertRaises(UpdateError):
                    updates._selected_successful_run("example", "tab-companion", 101,
                                                     workflow_file="build-updates.yml", branch="main")

    def test_public_api_and_release_asset_requests_need_no_authentication(self):
        seen = []
        response = self._responses()

        def inspect(request, timeout=None):
            seen.append(request)
            return response(request, timeout)

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}), \
                patch("urllib.request.urlopen", side_effect=inspect):
            fetch_latest_build(self.repo, expected_project="tab-companion", target=self.target,
                               public_release=True)
        requests = [request for request in seen if "api.github.com" in request.full_url]
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request.get_header("Authorization") is None for request in seen))

    def test_public_release_tag_prefix_is_configurable_for_port_feeds(self):
        manifest = self._manifest(self.run, self.package, project="x810-fedora")
        manifest["assets"][0].update({
            "name": "x810-fedora-port-0.1.0-1000000.42.fc44.noarch.rpm",
            "package_name": "x810-fedora-port",
            "package_version": "0.1.0-1000000.42.fc44",
        })
        build = self._fetch(expected_project="x810-fedora", release_tag_prefix="x810-fedora-port-build",
                            tag_prefix="x810-fedora-port-build",
                            artifact_name="x810-fedora-port", asset_name="x810-fedora-port.zip",
                            archive=self._zip(manifest, {manifest["assets"][0]["name"]: self.package}))
        self.assertEqual(build.asset.project, "x810-fedora")
        self.assertEqual(build.run_id, 101)
        self.assertEqual(build.asset.package_name, "x810-fedora-port")

    def test_legacy_x810_port_config_accepts_concise_update_zip_name(self):
        manifest = self._manifest(self.run, self.package, project="x810-fedora")
        manifest["assets"][0].update({
            "name": "x810-fedora-port-0.1.0-1000000.42.fc44.noarch.rpm",
            "package_name": "x810-fedora-port",
            "package_version": "0.1.0-1000000.42.fc44",
        })
        build = self._fetch(expected_project="x810-fedora", release_tag_prefix="x810-fedora-port-build",
                            tag_prefix="x810-fedora-port-build", artifact_name="x810-fedora-port",
                            asset_name="update.zip",
                            archive=self._zip(manifest, {manifest["assets"][0]["name"]: self.package}))
        self.assertEqual(build.asset.project, "x810-fedora")
        self.assertEqual(build.asset.package_name, "x810-fedora-port")

    def test_legacy_x810_port_config_resolves_to_combined_workflow(self):
        self.assertEqual(
            updates._effective_workflow_file("iamSlightlyWind", "x810-fedroid", "port-updates.yml"),
            "x810-fedora.yml",
        )
        self.assertEqual(
            updates._effective_workflow_file("example", "x810-fedroid", "port-updates.yml"),
            "port-updates.yml",
        )

    def test_rejects_unsafe_public_release_prefix(self):
        with self.assertRaisesRegex(UpdateError, "Invalid public build release tag prefix"):
            self._fetch(release_tag_prefix="../bad")

    def test_action_artifact_mode_remains_available_for_port_feeds(self):
        archive_path = self.cache_home / "test-action-artifact.zip"
        archive_path.write_bytes(self.archive)
        record = {"id": 9001, "archive_download_url": self.artifact_url}
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}), \
                patch.object(updates, "_latest_successful_run", return_value=self.run), \
                patch.object(updates, "_artifact_for_run", return_value=(record, len(self.archive))), \
                patch.object(updates, "_download_action_artifact", return_value=archive_path) as download:
            result = fetch_latest_build(self.repo, expected_project="tab-companion", target=self.target)
            cache = updates._cache_dir()
        self.assertEqual(result.asset.name, "tab-companion.rpm")
        download.assert_called_once_with(self.artifact_url, len(self.archive), run_id=101,
                                         artifact_id=9001, cache=cache)

    def test_rejects_when_no_successful_push_run_exists(self):
        failed = self._run(run_id=102, run_number=8, conclusion="failure")
        with self.assertRaisesRegex(UpdateError, "No successful push build"):
            self._fetch(runs=[failed])

    def test_rejects_build_for_mismatched_target(self):
        wrong_target = dict(self.target, device="SM-X910")
        manifest = self._manifest(self.run, self.package, target=wrong_target)
        archive = self._zip(manifest, {"tab-companion.rpm": self.package})
        with self.assertRaisesRegex(UpdateError, "No build asset matches"):
            self._fetch(archive=archive)

    def test_release_asset_name_is_selected_exactly(self):
        with self.assertRaisesRegex(UpdateError, "does not contain exactly one tab-companion-build.zip"):
            self._fetch(asset_name="tab-companion-fedora.zip")

    def test_rejects_artifact_with_wrong_project_or_run_identity(self):
        mismatched = self._manifest(self.run, self.package, project="another-project")
        with self.assertRaisesRegex(UpdateError, "different project"):
            self._fetch(archive=self._zip(mismatched, {"tab-companion.rpm": self.package}))
        wrong_run = dict(self.manifest, run_id=555)
        with self.assertRaisesRegex(UpdateError, "does not match the workflow run"):
            self._fetch(archive=self._zip(wrong_run, {"tab-companion.rpm": self.package}))

    def test_rejects_path_traversal_or_nested_zip_members(self):
        archive = self._zip(self.manifest, {"tab-companion.rpm": self.package}, [("../escape", b"x")])
        with self.assertRaisesRegex(UpdateError, "unsafe or duplicate"):
            self._fetch(archive=archive)
        nested = self._zip(self.manifest, {"subdir/tab-companion.rpm": self.package})
        with self.assertRaisesRegex(UpdateError, "unsafe or duplicate"):
            self._fetch(archive=nested)

    def test_extract_verifies_digest_and_size(self):
        bad_digest = self._manifest(self.run, self.package, sha="0" * 64)
        build = self._fetch(archive=self._zip(bad_digest, {"tab-companion.rpm": self.package}))
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}):
            with self.assertRaisesRegex(UpdateError, "SHA-256"):
                extract_verified_asset(build)

        bad_size = self._manifest(self.run, self.package, size=len(self.package) + 2)
        build = self._fetch(archive=self._zip(bad_size, {"tab-companion.rpm": self.package}))
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}):
            with self.assertRaisesRegex(UpdateError, "size does not match"):
                extract_verified_asset(build)

    def test_rejects_release_asset_size_mismatch_and_over_limit(self):
        with self.assertRaisesRegex(UpdateError, "size differs from GitHub metadata"):
            self._fetch(download_size=len(self.archive) + 1)
        oversized = updates.MAX_BUILD_ARCHIVE_BYTES + 1
        with self.assertRaisesRegex(UpdateError, "exceeds the size limit"):
            self._fetch(asset_size=oversized)

    def test_config_persists_only_github_repositories(self):
        with tempfile.TemporaryDirectory() as temp:
            config = UpdateConfig(Path(temp) / "updates.json")
            config.set("app_repo", "https://github.com/example/app")
            config.set("port_repo", "https://github.com/example/port.git/")
            again = UpdateConfig(Path(temp) / "updates.json")
            self.assertEqual(again.get("app_repo", ""), "https://github.com/example/app")
            self.assertEqual(again.get("port_repo", ""), "https://github.com/example/port.git")
            self.assertEqual(Path(temp, "updates.json").stat().st_mode & 0o777, 0o600)
            with self.assertRaises(UpdateError):
                config.set("bad", "https://example.invalid/owner/repo")

    def test_installed_build_info_is_bounded_and_safe(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "app-build.json"
            self.assertEqual(installed_build_info(path), {})
            expected = {"project": "tab-companion", "run_id": 51, "commit": "a" * 40}
            path.write_text(json.dumps(expected), encoding="utf-8")
            self.assertEqual(installed_build_info(path), expected)
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(installed_build_info(path), {})
            path.write_text("{" + (" " * updates.MAX_INSTALLED_BUILD_INFO_BYTES) + "}", encoding="utf-8")
            self.assertEqual(installed_build_info(path), {})
            link = Path(temp) / "link.json"
            link.symlink_to(path)
            self.assertEqual(installed_build_info(link), {})

    def test_build_versions_are_informational_not_ordered(self):
        # Freshness is identified by the workflow run/commit, not a release-version comparator.
        self.assertFalse(hasattr(updates, "compare_versions"))
        self.assertEqual(self._fetch().asset.version, "1.5.0+ci")

    def test_device_target_and_package_manager_utilities(self):
        self.assertEqual(APP_BUILD_ARTIFACTS, {
            "deb": "tab-companion-ubuntu",
            "rpm": "tab-companion-fedora",
            "pacman": "tab-companion-arch",
        })
        with tempfile.TemporaryDirectory() as temp:
            port_file = Path(temp) / "port.json"
            port_file.write_text(json.dumps({"device_id": "SM-X810"}), encoding="utf-8")
            self.assertEqual(device_id(port_file), "SM-X810")
            model_file = Path(temp) / "model"
            model_file.write_bytes(b"Samsung GTS9PWIFI PROJECT (board-id,04)\0")
            self.assertEqual(device_id(str(Path(temp) / "missing.json"), str(model_file)), "SM-X810")
        with patch("tab_companion.updates.parse_os_release", return_value={"ID": "fedora", "VERSION_ID": "44"}), \
                patch("tab_companion.updates.device_id", return_value="SM-X810"), \
                patch("tab_companion.updates.platform.machine", return_value="aarch64"):
            self.assertEqual(host_target(), self.target)
        for expected in ("deb", "rpm", "pacman"):
            with self.subTest(manager=expected), \
                    patch("tab_companion.updates.detect_backend",
                          return_value=backend_for_manager(expected)):
                self.assertEqual(package_manager(), expected)
        self.assertTrue(asset_supported_by_manager(type("Asset", (), {"format": "rpm"})(), "rpm"))
        self.assertTrue(asset_supported_by_manager(
            type("Asset", (), {"format": "rpm-transaction"})(), "rpm"))

    def test_repository_and_workflow_inputs_are_restricted(self):
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache_home)}), \
                patch("urllib.request.urlopen", side_effect=self._responses()):
            with self.assertRaisesRegex(UpdateError, "public github.com"):
                fetch_latest_build("https://example.invalid/o/r", expected_project="tab-companion", target=self.target)
            with self.assertRaisesRegex(UpdateError, "YAML filename"):
                fetch_latest_build(self.repo, expected_project="tab-companion", target=self.target,
                                   workflow_file="../not-safe.yml")


if __name__ == "__main__":
    unittest.main()
