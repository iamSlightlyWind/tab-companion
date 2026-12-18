# SPDX-License-Identifier: MIT
"""Cross-distro app and port updater UI."""

import hashlib
import os
import subprocess
import threading

from gi.repository import Adw, Gdk, GLib, Gtk

from . import VERSION
from .admin_auth import command as admin_command
from .i18n import _
from .platform_backend import detect_backend
from .updates import (
    APP_PROJECT,
    APP_REPO,
    UpdateConfig,
    UpdateError,
    asset_supported_by_manager,
    compare_build_history,
    extract_verified_asset,
    fetch_latest_build,
    get_port_record,
    host_target,
    installed_build_info,
    list_build_runs,
    installed_port_version,
)

INSTALL_HELPER = "/usr/libexec/tab-companion-install-package"


def legacy_update_available():
    """Use the installed port's backend capability for its legacy updater UI."""
    backend = detect_backend()
    return backend.has_legacy_update_ui(get_port_record())


class UpdatesPage(Adw.PreferencesPage):
    """Independent latest-successful-build channels for app and port."""

    def __init__(self, _window):
        super().__init__()
        self.set_title(_("Updates"))
        self.set_margin_top(18)
        self.set_margin_bottom(18)
        self.config = UpdateConfig()
        self.record = get_port_record()
        self.target = host_target()
        self.backend = detect_backend()
        self.manager = self.backend.package_manager
        self.sources = {}
        # Keep these secondary actions visually compact without shrinking
        # the surrounding preference rows or changing their labels.
        self._button_css = Gtk.CssProvider()
        self._button_css.load_from_data(
            b"button.update-action { min-height: 28px; padding-top: 1px; padding-bottom: 1px; padding-left: 10px; padding-right: 10px; }"
        )
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, self._button_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        self._build_source(
            key="app",
            title=_("Tab Companion"),
            project=APP_PROJECT,
            default_repo=APP_REPO,
            workflow_file="build-updates.yml",
            branch="main",
            artifact_name=self.backend.app_artifact or "tab-companion-fedora",
            public_release=True,
            release_tag_prefix="tab-companion-build",
            build_info_path="/usr/share/tab-companion/app-build.json",
            version=VERSION,
            description=_("Update the companion app without changing the installed Linux port."),
        )
        has_port_updater = self.backend.has_port_update(self.record)
        has_x810_kernel_updater = self.backend.has_kernel_update(self.target, self.record)
        if has_port_updater:
            port_id = self.record.get("port_id") or ""
            port_repo = self.record.get("repo_url") or ""
            self._build_source(
                key="port",
                title=self.record.get("name", _("Linux port")),
                project=port_id,
                default_repo=port_repo,
                workflow_file=self.record.get("workflow_file", "build-updates.yml"),
                branch=self.record.get("branch", "main"),
                artifact_name=self.record.get("artifact_name", "port-build"),
                public_release=self.record.get("public_release") is True,
                release_tag_prefix=self.record.get(
                    "release_tag_prefix", f"{port_id}-build"
                ),
                build_info_path=self.record.get("build_info_path", "/usr/share/tab-companion/port-build.json"),
                version=installed_port_version(self.record),
                description=(
                    _("Update the Linux port support package. Kernel and boot-image updates use the guarded X810 updater below.")
                    if has_x810_kernel_updater
                    else _("Update Arch port support, kernel modules, and boot images together. Reboot after installation.")
                    if port_id == "x810-arch"
                    else _("Update the Linux port packages.")
                ),
            )
        if has_x810_kernel_updater:
            from .x810_kernel_update_page import X810KernelUpdateSection
            self.add(X810KernelUpdateSection(self.target))
        if not self.manager:
            self._set_status("app", _("No supported package manager was detected."))

    def _build_source(self, *, key, title, project, default_repo, workflow_file, branch,
                      artifact_name, build_info_path, version, description, public_release=False,
                      release_tag_prefix="tab-companion-build"):
        group = Adw.PreferencesGroup(title=title, description=description)
        self.add(group)
        if default_repo:
            repo = self.config.get(key + "_repo", default_repo)
        else:
            saved_repo = self.config.values.get(key + "_repo", "")
            repo = saved_repo if isinstance(saved_repo, str) else ""
        repo_row = Adw.ActionRow(title=_("Build repository"), subtitle=_("Public GitHub repository; recent workflow runs"))
        repo_entry = Gtk.Entry(text=repo, hexpand=True, width_chars=42, valign=Gtk.Align.CENTER,
                               placeholder_text="https://github.com/owner/repository")
        repo_entry.set_tooltip_text(repo)
        repo_entry.connect("changed", lambda entry: entry.set_tooltip_text(entry.get_text()))
        repo_row.add_suffix(repo_entry)
        group.add(repo_row)

        status = Adw.ActionRow(title=_("Not checked"), subtitle=_("Installed app version: {version}").format(version=version))
        status_icon = Gtk.Image(icon_name="software-update-available-symbolic")
        status.add_prefix(status_icon)
        group.add(status)
        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
            valign=Gtk.Align.CENTER, vexpand=False,
        )
        check = Gtk.Button(
            label=_("Check"), css_classes=["pill", "update-action"],
            valign=Gtk.Align.CENTER, vexpand=False,
        )
        install = Gtk.Button(
            label=_("Install update"),
            css_classes=["pill", "suggested-action", "update-action"],
            sensitive=False, valign=Gtk.Align.CENTER, vexpand=False,
        )
        buttons.append(check)
        buttons.append(install)
        actions = Adw.ActionRow(title=_("Build actions"))
        actions.add_suffix(buttons)
        group.add(actions)
        history = Adw.ExpanderRow(title=_("Recent GitHub Actions runs"))
        history.set_visible(False)
        group.add(history)

        state = {"project": project, "workflow_file": workflow_file, "branch": branch,
                 "artifact_name": artifact_name, "build_info_path": build_info_path,
                 "public_release": public_release, "release_tag_prefix": release_tag_prefix,
                 "version": version,
                 "repo_entry": repo_entry, "status": status, "check": check,
                 "status_icon": status_icon, "install": install, "build": None, "latest_candidate": None,
                 "default_repo": default_repo, "history": history, "rows": [], "selectors": []}
        self.sources[key] = state
        check.connect("clicked", self._check, key)
        install.connect("clicked", self._confirm_install, key)
        repo_entry.connect("activate", self._check, key)
        repo_entry.connect("changed", lambda *_: self._clear_history(key))

    def _set_status(self, key, message, detail=None, icon="software-update-available-symbolic"):
        state = self.sources.get(key)
        if not state:
            return
        state["status"].set_title(message)
        state["status"].set_subtitle(detail or "")
        state["status"].set_tooltip_text(detail or message)
        state["status_icon"].set_from_icon_name(icon)

    def _repo_url(self, key):
        state = self.sources[key]
        repo = state["repo_entry"].get_text().strip().rstrip("/")
        self.config.set(key + "_repo", repo)
        return repo

    def _clear_history(self, key):
        state = self.sources[key]
        state["build"] = None
        state["latest_candidate"] = None
        state["install"].set_sensitive(False)
        for row in state["rows"]:
            state["history"].remove(row)
        state["rows"].clear()
        state["selectors"].clear()
        state["history"].set_expanded(False)
        state["history"].set_visible(False)

    def _busy(self, state, busy):
        for widget in [state["check"], state["repo_entry"], *state["selectors"]]:
            widget.set_sensitive(not busy)

    def _check(self, _button, key):
        state = self.sources[key]
        if not state["project"] or not self.manager or not state["check"].get_sensitive():
            return
        repo_url = self._repo_url(key)
        self._clear_history(key)
        self._busy(state, True)
        self._set_status(key, _("Checking recent workflow runs…"), icon="content-loading-symbolic")

        def work():
            try:
                runs = list_build_runs(
                    repo_url, workflow_file=state["workflow_file"], branch=state["branch"],
                    public_release=state["public_release"], artifact_name=state["artifact_name"],
                    release_tag_prefix=state["release_tag_prefix"], expected_project=state["project"],
                )
                error = None
            except Exception as exc:
                runs, error = [], str(exc)
            GLib.idle_add(self._show_runs, key, repo_url, runs, error)

        threading.Thread(target=work, daemon=True).start()

    def _show_runs(self, key, repo_url, runs, error):
        state = self.sources[key]
        self._busy(state, False)
        if error or not runs:
            self._set_status(key, _("Couldn't list workflow runs.") if error else _("No workflow runs found."),
                             error, "dialog-warning-symbolic")
            return GLib.SOURCE_REMOVE
        latest, newer = compare_build_history(runs, installed_build_info(state["build_info_path"]))
        if latest is None:
            self._set_status(key, _("No published build available."), icon="dialog-warning-symbolic")
        else:
            title = (
                _("Update available.") if newer is True
                else _("Up to date.") if newer is False
                else _("Installed build could not be identified.")
            )
            if newer is not False:
                state["latest_candidate"] = (repo_url, latest[0])
                state["install"].set_sensitive(True)
            detail = (
                _("Latest selectable build: #{number} ({commit}). Install it now or expand the build history to choose another.")
                if newer is not False else
                _("Latest selectable build: #{number} ({commit}). Expand the build history to choose another.")
            )
            self._set_status(
                key, title,
                detail.format(
                    number=latest[1], commit=latest[2]),
                "emblem-ok-symbolic" if newer is False else "software-update-available-symbolic",
            )
        status_labels = {
            "action_required": _("Action required"),
            "cancelled": _("Canceled"),
            "failure": _("Failed"),
            "in_progress": _("Running"),
            "neutral": _("Neutral"),
            "pending": _("Pending"),
            "queued": _("Queued"),
            "skipped": _("Skipped"),
            "stale": _("Stale"),
            "startup_failure": _("Startup failed"),
            "timed_out": _("Timed out"),
            "unknown": _("Unknown"),
            "waiting": _("Waiting"),
        }
        for run_id, number, commit, result, selectable, date, message in runs:
            if result == "success · no published package":
                result = _("Succeeded · package unavailable or pruned")
                button_label = _("No package")
            elif result == "success":
                button_label = _("Select")
            else:
                button_label = status_labels.get(result, result.replace("_", " ").capitalize())
            details = " · ".join(part for part in (commit, result, date) if part)
            subject = message.splitlines()[0] if message else ""
            row = Adw.ActionRow(use_markup=False)
            row.set_title(_("Build #{number}").format(number=number))
            row.set_subtitle(f"{details}\n{subject}" if subject else details)
            row.set_tooltip_text(f"{details}\n{message}" if message else details)
            button = Gtk.Button(label=button_label, valign=Gtk.Align.CENTER, sensitive=selectable)
            row.add_suffix(button)
            state["history"].add_row(row)
            state["rows"].append(row)
            if selectable:
                state["selectors"].append(button)
                button.connect("clicked", self._select_run, key, repo_url, run_id)
        state["history"].set_visible(True)
        return GLib.SOURCE_REMOVE

    def _select_run(self, _button, key, repo_url, run_id, *, confirm=False):
        state = self.sources[key]
        self._busy(state, True)
        state["install"].set_sensitive(False)
        state["build"] = None
        self._set_status(key, _("Checking selected build…"), icon="content-loading-symbolic")

        def work():
            try:
                build = fetch_latest_build(
                    repo_url, expected_project=state["project"], target=self.target,
                    workflow_file=state["workflow_file"], branch=state["branch"],
                    artifact_name=state["artifact_name"],
                    public_release=state["public_release"],
                    release_tag_prefix=state["release_tag_prefix"], run_id=run_id,
                )
                asset = build.asset
                if state["project"] == "x810-arch" and asset.format != "x810-arch-transaction":
                    raise UpdateError(_("This older Arch build has no kernel bundle. Select a newer combined build."))
                if not asset_supported_by_manager(asset, self.manager):
                    raise UpdateError(f"This build asset ({asset.format}) does not match package manager {self.manager}")
                local = installed_build_info(state["build_info_path"])
                try:
                    local_run_id = int(local.get("run_id", 0))
                except (TypeError, ValueError):
                    local_run_id = 0
                comparison = (0 if local_run_id == build.run_id else
                              -1 if local_run_id > build.run_id else 1)
                result = (build, comparison, None)
            except Exception as exc:
                result = (None, None, str(exc))
            GLib.idle_add(self._checked, key, *result, confirm)
        threading.Thread(target=work, daemon=True).start()

    def _checked(self, key, build, comparison, error, confirm=False):
        state = self.sources[key]
        self._busy(state, False)
        if error:
            self._set_status(key, _("Couldn't check the selected build."), error, "dialog-warning-symbolic")
            state["install"].set_sensitive(state["latest_candidate"] is not None)
        elif comparison == 0:
            state["build"] = None
            self._set_status(key, _("Up to date."),
                             _("Already running successful build #{number} ({commit}).").format(
                                 number=build.run_number, commit=build.head_sha[:8]), "emblem-ok-symbolic")
            if confirm:
                state["latest_candidate"] = None
            state["install"].set_sensitive(state["latest_candidate"] is not None)
        else:
            state["build"] = build
            title = _("Older successful build #{number}") if comparison < 0 else _("Successful build #{number}")
            self._set_status(key, title.format(number=build.run_number),
                             _("{name} · {format} · commit {commit}").format(
                                 name=build.asset.name, format=build.asset.format,
                                 commit=build.head_sha[:8]), "software-update-available-symbolic")
            state["install"].set_sensitive(True)
            if confirm:
                self._confirm_install(None, key)
        return GLib.SOURCE_REMOVE

    def _confirm_install(self, _button, key):
        state = self.sources[key]
        build = state["build"]
        if build is None:
            candidate = state["latest_candidate"]
            if candidate is not None and state["install"].get_sensitive():
                self._select_run(None, key, *candidate, confirm=True)
            return
        asset = build.asset
        body = _("Tab Companion will download the package from successful build #{number}, verify its SHA-256, then ask the system package manager to install it.").format(number=build.run_number)
        if asset.format == "x810-arch-transaction":
            body = _("This installs the Arch port support package, matching kernel modules, and four Linux boot images together. Existing boot images are backed up. The tablet is not rebooted automatically.")
        if asset.format == "rpm-transaction":
            body = _("Tab Companion will download the X810 Fedora update from successful build #{number}, verify the bundle and each RPM, then install the port and compositor packages in one DNF transaction. WARNING: the Mutter compositor update is experimental for HDR testing; it may affect your GNOME session and does not yet establish working HDR.").format(number=build.run_number)
        local = installed_build_info(self.sources[key]["build_info_path"])
        if isinstance(local.get("run_id"), int) and local["run_id"] > build.run_id:
            body += "\n\n" + _("This is an older build and will downgrade the installed package.")
        install_notice = self.backend.install_notice()
        if install_notice:
            body += "\n\n" + _(install_notice)
        dialog = Adw.AlertDialog(heading=_("Install build #{number}?").format(number=build.run_number), body=body)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("install", _("Install"))
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _dialog, response: self._install(key, build) if response == "install" else None)
        dialog.present(self.get_root())

    def _install(self, key, build):
        state = self.sources[key]
        if state["build"] is not build or not state["install"].get_sensitive():
            return
        asset = build.asset
        self._busy(state, True)
        state["install"].set_sensitive(False)
        self._set_status(key, _("Downloading and verifying build…"), asset.name, "content-loading-symbolic")

        def work():
            try:
                package = extract_verified_asset(build)
                fmt = asset.format
                if not os.path.isfile(INSTALL_HELPER):
                    raise UpdateError(_("The privileged package installer is not installed in this build."))
                digest_obj = hashlib.sha256()
                with package.open("rb") as package_file:
                    for block in iter(lambda: package_file.read(1024 * 1024), b""):
                        digest_obj.update(block)
                digest = digest_obj.hexdigest()
                command = admin_command(
                    "install-package", INSTALL_HELPER, "--path", str(package), "--sha256", digest,
                    "--format", fmt, "--package-name", asset.package_name,
                    "--package-version", asset.package_version,
                    "--expected-arch", self.target["arch"],
                )
                result = subprocess.run(command, check=False, text=True, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, env={**os.environ, "LC_ALL": "C"})
                if result.returncode:
                    raise UpdateError((result.stdout or _("Package manager failed."))[-4000:])
                outcome = (True, result.stdout.strip())
            except Exception as exc:
                outcome = (False, str(exc))
            GLib.idle_add(self._installed, key, *outcome)
        threading.Thread(target=work, daemon=True).start()

    def _installed(self, key, success, detail):
        state = self.sources[key]
        self._busy(state, False)
        if success:
            state["build"] = None
            if key == "port":
                # A port RPM/DEB owns port.json, so read back what the package
                # manager actually installed. This keeps another Check in the
                # same app session from offering the just-installed version.
                refreshed = get_port_record()
                if refreshed.get("port_id") == state["project"]:
                    self.record = refreshed
                    state["version"] = installed_port_version(refreshed)
                    self._set_status(key, _("Port package update completed."),
                                     _("Installed version: {version}. Restart may be required for updated services and device settings.").format(
                                         version=state["version"]), "emblem-ok-symbolic")
                else:
                    self._set_status(key, _("Package update completed."),
                                     _("Restart Tab Companion to reload port metadata. A system restart may be required."),
                                     "emblem-ok-symbolic")
            else:
                self._set_status(key, _("Package update completed."),
                                 _("Restart Tab Companion to load this build."),
                                 "emblem-ok-symbolic")
        else:
            self._set_status(key, _("Update not applied."), detail, "dialog-warning-symbolic")
            state["install"].set_sensitive(True)
        return GLib.SOURCE_REMOVE
