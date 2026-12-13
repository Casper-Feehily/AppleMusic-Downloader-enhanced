"""Local wrapper-v2 deployment on supported desktop platforms.

The APK/APKM and extracted Apple libraries stay on the user's machine. This
build uses the release Dockerfile and an isolated package context on the local
Docker daemon.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

import httpx
from gamdl.api import GamdlApiResponseError, WrapperApi

from amdl.dependency_manager import _SUBPROCESS_FLAGS

logger = logging.getLogger("amdl.wrapper_setup")

WRAPPER_COMMIT = "c87379dc611e48d92d7dbd55d70ec337b0b12dab"
WRAPPER_VERSION = "1.0.1"
SOURCE_URL = f"https://codeload.github.com/glomatico/wrapper-v2/tar.gz/{WRAPPER_COMMIT}"
if sys.platform == "win32":
    LOCAL_APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    WRAPPER_DIR = LOCAL_APP_DATA / "AppleMusicDownloader" / "wrapper"
else:
    WRAPPER_DIR = Path.home() / "Library" / "Application Support" / "AppleMusicDownloader" / "wrapper"
SOURCE_DIR = WRAPPER_DIR / WRAPPER_VERSION
LOG_FILE = WRAPPER_DIR / "setup.log"
IMAGE_NAME = f"amdl-wrapper-v2:{WRAPPER_VERSION}"
CONTAINER_NAME = "amdl-wrapper-v2"
LEGACY_CONTAINER_NAME = "wrapper-v2"
HTTP_PORT = 8080
HTTP_URL = f"http://127.0.0.1:{HTTP_PORT}"
# Retain the volume created by 1.0.0 for the compatible 1.x builds.
DATA_VOLUME = "amdl-wrapper-v2-1.0.0-data"
ROOTFS = "/srv/wrapper/rootfs"
APPLE_PACKAGE = "com.apple.android.music"
APPLE_VERSION = "3.6.0-beta"
APPLE_BUILD = "1109"
DOCKER_PLATFORMS = {"arm64-v8a": "linux/arm64", "x86_64": "linux/amd64"}
WINDOWS_DOCKER_HOST = "npipe:////./pipe/dockerDesktopLinuxEngine"
_MAX_ARCHIVE_SIZE = 1_000_000_000


class SetupError(RuntimeError):
    pass


class SetupBusy(SetupError):
    pass


class ReplaceConfirmationRequired(SetupError):
    pass


def _target_architecture() -> str | None:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return "arm64-v8a"
    if system in ("Darwin", "Windows") and machine in ("x86_64", "amd64"):
        return "x86_64"
    return None


def _safe_zip(zf: zipfile.ZipFile) -> None:
    total = 0
    for item in zf.infolist():
        name = item.filename
        path = PurePosixPath(name)
        if "\\" in name or path.is_absolute() or ".." in path.parts:
            raise SetupError("The APK archive contains an unsafe path")
        if item.flag_bits & 1:
            raise SetupError("The APK archive contains an encrypted entry")
        total += item.file_size
        if total > _MAX_ARCHIVE_SIZE:
            raise SetupError("The APK archive is unexpectedly large")


def inspect_bundle(path: Path, architecture: str) -> dict:
    """Screen local candidates. The upstream build verifies manifests and hashes."""
    if not path.is_file() or path.suffix.lower() not in (".apk", ".apkm"):
        raise SetupError("Select an Apple Music .apk or .apkm file")
    try:
        with zipfile.ZipFile(path) as outer:
            _safe_zip(outer)
            names = set(outer.namelist())
            if path.suffix.lower() == ".apk":
                if f"lib/{architecture}/libandroidappmusic.so" not in names:
                    raise SetupError(f"The APK does not contain {architecture} Apple Music libraries")
                return {"filename": path.name, "kind": "apk", "compatible": True}

            split = f"split_config.{architecture.replace('-', '_')}.apk"
            if not {"base.apk", split} <= names:
                raise SetupError(f"The APKM needs base.apk and its {architecture} split")
            if "info.json" not in names:
                return {"filename": path.name, "kind": "apkm", "compatible": True}
            if outer.getinfo("info.json").file_size > 64 * 1024:
                raise SetupError("The APKM has oversized info.json")

            try:
                info = json.loads(outer.read("info.json"))
            except (json.JSONDecodeError, UnicodeDecodeError, NotImplementedError) as exc:
                raise SetupError("The APKM has invalid info.json") from exc
            if not isinstance(info, dict):
                raise SetupError("The APKM has invalid info.json")
            arches = info.get("arches")
            if (
                info.get("pname") != APPLE_PACKAGE
                or info.get("release_version") != APPLE_VERSION
                or str(info.get("versioncode")) != APPLE_BUILD
                or not isinstance(arches, list)
                or architecture not in arches
            ):
                raise SetupError(
                    f"Apple Music {APPLE_VERSION} build {APPLE_BUILD} with {architecture} is required"
                )
            return {
                "filename": path.name,
                "kind": "apkm",
                "compatible": True,
                "version": APPLE_VERSION,
                "build": APPLE_BUILD,
            }
    except zipfile.BadZipFile as exc:
        raise SetupError("The selected APK/APKM is not a valid ZIP archive") from exc


def find_bundles(architecture: str, downloads: Path | None = None) -> list[Path]:
    downloads = downloads or Path.home() / "Downloads"
    matches: list[Path] = []
    try:
        if not downloads.is_dir():
            return matches
        candidates = sorted(downloads.iterdir())
    except OSError:
        # macOS may deny Downloads access while a separately chosen file is usable.
        return matches
    for path in candidates:
        try:
            if path.suffix.lower() in (".apk", ".apkm") and inspect_bundle(path, architecture)["compatible"]:
                matches.append(path)
        except (SetupError, OSError):
            pass
    return matches


def _extract_source(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        top: str | None = None
        for member in members:
            path = PurePosixPath(member.name)
            if ("\\" in member.name or ":" in member.name or path.is_absolute()
                    or ".." in path.parts or not (member.isdir() or member.isfile())):
                raise SetupError("The wrapper source archive contains an unsafe path")
            if path.parts:
                top = top or path.parts[0]
                if path.parts[0] != top:
                    raise SetupError("The wrapper source archive has an unexpected layout")
        if not top:
            raise SetupError("The wrapper source archive is empty")
        destination.mkdir(parents=True)
        for member in members:
            parts = PurePosixPath(member.name).parts[1:]
            if not parts:
                continue
            target = destination.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                source_file = tf.extractfile(member)
                if source_file is None:
                    raise SetupError("The wrapper source archive is incomplete")
                with source_file, target.open("xb") as output:
                    shutil.copyfileobj(source_file, output)
                target.chmod(member.mode & 0o777)


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class WrapperSetupManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._state = self._base_state()

    @staticmethod
    def _base_state() -> dict:
        architecture = _target_architecture()
        return {
            "phase": "idle",
            "progress": 0,
            "message": "",
            "supported": architecture is not None,
            "architecture": architecture,
            "docker": {"installed": False, "running": False},
            "apkm": {"filename": None, "matches": 0, "needs_picker": False},
            "container": {"name": None, "status": "missing", "compatible": False, "playback_ready": False},
            "requires_confirmation": False,
            "error": None,
        }

    def _set(self, phase: str, progress: int, message: str = "", **extra) -> None:
        with self._lock:
            self._state.update({"phase": phase, "progress": progress, "message": message, **extra})
        self._log(f"{phase}: {message}")

    @staticmethod
    def _log(message: str) -> None:
        try:
            WRAPPER_DIR.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a", encoding="utf-8") as file:
                file.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")
        except OSError:
            logger.warning("Could not write Wrapper setup log")

    @staticmethod
    def _windows_docker_roots() -> tuple[Path, Path]:
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        system = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        return local / "Programs" / "DockerDesktop", system / "Docker" / "Docker"

    @staticmethod
    def _docker() -> Path | None:
        found = shutil.which("docker")
        if platform.system() == "Windows":
            candidates = [
                root / "resources" / "bin" / "docker.exe" for root in WrapperSetupManager._windows_docker_roots()
            ]
            if found:
                candidates.append(Path(found))
            return next((path for path in candidates if path.is_file()), None)
        candidates = (
            Path(found) if found else None,
            Path("/usr/local/bin/docker"),
            Path("/Applications/Docker.app/Contents/Resources/bin/docker"),
        )
        return next((p for p in candidates if p and p.is_file()), None)

    @staticmethod
    def _docker_socket() -> Path:
        desktop_socket = Path.home() / ".docker" / "run" / "docker.sock"
        return desktop_socket if desktop_socket.is_socket() else Path("/var/run/docker.sock")

    def _run_docker(self, docker: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
        # Use Docker Engine's bundled builder and a local socket even if the
        # user's shell selects a remote context or Buildx instance.
        env = os.environ.copy()
        for name in ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS", "DOCKER_TLS_VERIFY",
                     "BUILDX_BUILDER", "BUILDKIT_HOST"):
            env.pop(name, None)
        env["DOCKER_BUILDKIT"] = "1"
        result = subprocess.run(
            [str(docker), "--host", self._docker_host(), *args],
            capture_output=True, text=True, timeout=timeout, env=env,
            creationflags=_SUBPROCESS_FLAGS,
        )
        if result.returncode:
            raise SetupError(f"Docker command failed ({args[0]}, exit {result.returncode})")
        return result

    def _docker_host(self) -> str:
        if platform.system() == "Windows":
            return WINDOWS_DOCKER_HOST
        return f"unix://{self._docker_socket()}"

    def _docker_running(self, docker: Path, timeout: int = 5) -> bool:
        try:
            result = self._run_docker(docker, ["info", "--format", "{{.OSType}}"], timeout)
            return result.stdout.strip() == "linux"
        except (SetupError, OSError, subprocess.TimeoutExpired):
            return False

    def _docker_socket_running(self, docker: Path) -> bool:
        if platform.system() == "Windows":
            return self._docker_running(docker, timeout=2)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.5)
            try:
                client.connect(str(self._docker_socket()))
                return True
            except OSError:
                return False

    def _ensure_docker(self) -> Path:
        docker = self._docker()
        if not docker:
            raise SetupError("Docker Desktop is not installed. Install it from docker.com/products/docker-desktop")
        if self._docker_running(docker):
            return docker
        windows = platform.system() == "Windows"
        if windows:
            roots = (docker.parent.parent.parent, *self._windows_docker_roots())
            launcher = next((root / "Docker Desktop.exe" for root in roots
                             if (root / "Docker Desktop.exe").is_file()), None)
            if not launcher:
                raise SetupError("Start Docker Desktop in Linux containers mode and try again")
            subprocess.Popen([str(launcher)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            if not Path("/Applications/Docker.app").exists():
                raise SetupError("Docker Desktop is installed but its daemon is unavailable")
            subprocess.run(["/usr/bin/open", "-a", "Docker"], check=False, creationflags=_SUBPROCESS_FLAGS)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if self._docker_running(docker):
                return docker
            time.sleep(2)
        hint = " Check that Docker Desktop is in Linux containers mode." if windows else ""
        raise SetupError(f"Docker Desktop did not become ready within two minutes.{hint}")

    @staticmethod
    def _probe() -> dict | None:
        with httpx.Client(timeout=3.0, trust_env=False) as client:
            try:
                response = client.get(f"{HTTP_URL}/info")
                response.raise_for_status()
                info = response.json()
            except (httpx.HTTPError, ValueError):
                return None
            version = info.get("version") if isinstance(info, dict) else None
            if not isinstance(version, str):
                return None

            try:
                WrapperApi.validate_info(info)
            except GamdlApiResponseError:
                return {"version": version, "compatible": False, "playback_ready": False}

            ready = False
            try:
                response = client.get(f"{HTTP_URL}/session")
                response.raise_for_status()
                session = response.json()
                ready = isinstance(session, dict) and session.get("state") in (
                    "logged_out", "authenticated", "expired", "awaiting_2fa",
                )
            except (httpx.HTTPError, ValueError):
                pass
            return {"version": version, "compatible": True, "playback_ready": ready}

    def _containers(self, docker: Path) -> list[dict]:
        result = self._run_docker(docker, [
            "ps", "-a", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}\t{{.Image}}",
        ], 15)
        containers = []
        for line in result.stdout.splitlines():
            identifier, name, status, ports, image = line.split("\t", 4)
            containers.append({"id": identifier, "name": name, "status": status, "ports": ports, "image": image})
        return containers

    @staticmethod
    def _replaced_container(containers: list[dict]) -> dict | None:
        candidates = {container["name"]: container for container in containers}
        return candidates.get(CONTAINER_NAME) or candidates.get(LEGACY_CONTAINER_NAME)

    @staticmethod
    def _is_managed(container: dict) -> bool:
        return container["name"] == CONTAINER_NAME and container.get("image", "").startswith("amdl-wrapper-v2:1.")

    @staticmethod
    def _check_port(containers: list[dict], existing: dict | None) -> None:
        published = [
            container for container in containers
            if re.search(rf":{HTTP_PORT}->", container["ports"])
        ]
        if any(container != existing for container in published) or (
            not published and not _port_available(HTTP_PORT)
        ):
            raise SetupError(f"Port {HTTP_PORT} is already in use by another process or container")

    def inspect(self) -> dict:
        with self._lock:
            if self._running or self._state["phase"] != "idle":
                return dict(self._state)
        state = self._base_state()
        architecture = state["architecture"]
        if architecture is None:
            return state
        matches = find_bundles(architecture)
        state["apkm"] = {
            "filename": matches[0].name if len(matches) == 1 else None,
            "matches": len(matches),
            "needs_picker": len(matches) != 1,
        }
        docker = self._docker()
        state["docker"] = {"installed": bool(docker), "running": bool(docker and self._docker_socket_running(docker))}
        probe = self._probe()
        if probe and probe["compatible"] and probe["playback_ready"]:
            state["container"] = {"name": None, "status": "running", **probe}
            state["apkm"]["needs_picker"] = False
        elif docker and state["docker"]["running"]:
            try:
                existing = self._replaced_container(self._containers(docker))
            except (SetupError, OSError, subprocess.TimeoutExpired):
                existing = None
            if existing:
                state["container"] = {
                    **state["container"], "name": existing["name"], "status": existing["status"],
                }
                state["requires_confirmation"] = not self._is_managed(existing)
                if not state["requires_confirmation"]:
                    state["apkm"]["needs_picker"] = False
        with self._lock:
            if not self._running and self._state["phase"] == "idle":
                self._state = state
            return dict(self._state)

    def status(self) -> dict:
        return self.inspect()

    def start(self, apkm_path: str | None = None, replace_existing: bool = False, *, resume_only: bool = False) -> dict:
        with self._lock:
            if self._running:
                raise SetupBusy("Wrapper setup is already running")
            self._running = True
            self._state.update({
                "phase": "checking",
                "progress": 1,
                "error": None,
                "requires_confirmation": False,
            })
            state = dict(self._state)
        thread = threading.Thread(
            target=self._setup, args=(Path(apkm_path).expanduser() if apkm_path else None, replace_existing),
            kwargs={"resume_only": resume_only}, daemon=True,
        )
        thread.start()
        return state

    def _prepare_source(self) -> None:
        marker = SOURCE_DIR / ".amdl-wrapper-commit"
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == WRAPPER_COMMIT:
            return
        self._set("preparing", 20, f"Preparing Wrapper v2 {WRAPPER_VERSION} source")
        WRAPPER_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=WRAPPER_DIR) as temp:
            if getattr(sys, "frozen", False):
                archive = Path(sys._MEIPASS) / "wrapper_v2" / "source.tar.gz"
                if not archive.is_file():
                    raise SetupError("The installed app is missing the bundled Wrapper source. Reinstall the app.")
            else:
                archive = Path(temp) / "source.tar.gz"
                try:
                    with httpx.stream("GET", SOURCE_URL, follow_redirects=True, timeout=120.0) as response:
                        response.raise_for_status()
                        with archive.open("wb") as file:
                            for chunk in response.iter_bytes(128 * 1024):
                                file.write(chunk)
                except httpx.HTTPError as exc:
                    raise SetupError("Could not download the pinned wrapper-v2 source") from exc
            extracted = Path(temp) / "source"
            _extract_source(archive, extracted)
            (extracted / ".amdl-wrapper-commit").write_text(WRAPPER_COMMIT, encoding="utf-8")
            if SOURCE_DIR.exists():
                backup = WRAPPER_DIR / f"{WRAPPER_VERSION}-invalid-{datetime.now():%Y%m%d-%H%M%S-%f}"
                SOURCE_DIR.rename(backup)
            shutil.move(str(extracted), str(SOURCE_DIR))

    def _select_bundle(self, requested: Path | None, architecture: str) -> Path:
        if requested:
            inspect_bundle(requested, architecture)
            return requested
        matches = find_bundles(architecture)
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise SetupError("No compatible APK/APKM was found in Downloads; choose one manually")
        raise SetupError("Multiple compatible APK/APKM files were found; choose one manually")

    def _build_image(self, docker: Path, bundle: Path, architecture: str) -> None:
        with tempfile.TemporaryDirectory(prefix="amdl-wrapper-apk-") as temp:
            private_package = Path(temp) / "AppleMusic.package"
            shutil.copyfile(bundle, private_package)
            digest = hashlib.sha256()
            with private_package.open("rb") as package:
                for chunk in iter(lambda: package.read(128 * 1024), b""):
                    digest.update(chunk)
            try:
                self._run_docker(docker, [
                    "build", "--platform", DOCKER_PLATFORMS[architecture],
                    "--build-context", f"apple_apk={temp}",
                    "--build-arg", f"APPLE_APK_SHA256={digest.hexdigest()}",
                    "--tag", IMAGE_NAME, str(SOURCE_DIR),
                ], 3600)
            except SetupError as exc:
                raise SetupError(
                    f"Wrapper image build failed. Check Docker Desktop and the pinned "
                    f"Apple Music {APPLE_VERSION} build {APPLE_BUILD} {architecture} APK/APKM."
                ) from exc

    def _start_container(self, docker: Path, existing: dict | None) -> dict:
        old_id = existing["id"] if existing else None
        was_running = bool(existing and existing["status"].lower().startswith(("up", "restarting")))
        stopped = backed_up = False
        new_id = None
        try:
            if old_id is not None:
                if was_running:
                    self._run_docker(docker, ["stop", old_id], 60)
                    stopped = True
                backup = f"wrapper-v2-backup-{datetime.now():%Y%m%d-%H%M%S-%f}"
                self._run_docker(docker, ["rename", old_id, backup])
                backed_up = True
            if not _port_available(HTTP_PORT):
                raise SetupError(f"Port {HTTP_PORT} is already in use by another process or container")

            result = self._run_docker(docker, [
                "create", "--pull", "never", "--name", CONTAINER_NAME, "--restart", "unless-stopped", "--init",
                "--user", "1000:1000", "--read-only", "--cap-drop", "ALL",
                "--cap-add", "SYS_ADMIN", "--cap-add", "SYS_CHROOT",
                "--security-opt", "apparmor=unconfined", "--stop-timeout", "15",
                "--tmpfs", f"{ROOTFS}/tmp:rw,nosuid,nodev,mode=1777",
                "-p", f"127.0.0.1:{HTTP_PORT}:80",
                "-v", f"{DATA_VOLUME}:{ROOTFS}/data/data/com.apple.android.music/files",
                IMAGE_NAME,
            ], 60)
            new_id = result.stdout.strip()
            if not new_id:
                raise SetupError("Docker did not return the new Wrapper container ID")
            self._run_docker(docker, ["start", new_id], 60)
            return self._wait_for_worker(WRAPPER_VERSION)
        except (SetupError, OSError, subprocess.TimeoutExpired):
            try:
                if new_id:
                    # Do not remove the named session volume, even on failure.
                    self._run_docker(docker, ["rm", "-f", new_id], 60)
                if backed_up:
                    self._run_docker(docker, ["rename", old_id, existing["name"]])
                if stopped:
                    self._run_docker(docker, ["start", old_id], 60)
            except (SetupError, OSError, subprocess.TimeoutExpired) as exc:
                raise SetupError("Wrapper setup failed and Docker could not finish rollback") from exc
            raise

    def _wait_for_worker(self, version: str | None = None) -> dict:
        deadline = time.monotonic() + 60
        for _ in range(30):
            probe = self._probe()
            if (probe and probe["compatible"] and probe["playback_ready"]
                    and (version is None or version == probe["version"])):
                return probe
            if time.monotonic() >= deadline:
                break
            time.sleep(2)
        raise SetupError("Wrapper started, but its Apple Music session worker is not ready")

    def _has_image(self, docker: Path, architecture: str) -> bool:
        try:
            result = self._run_docker(docker, [
                "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", IMAGE_NAME,
            ])
        except SetupError:
            return False
        return result.stdout.strip() == DOCKER_PLATFORMS[architecture]

    def _ready(self, probe: dict, name: str | None = None) -> None:
        self._set("ready", 100, "Wrapper v2 is ready",
                  apkm={"filename": None, "matches": 0, "needs_picker": False},
                  container={"name": name, "status": "running", **probe})

    def _setup(self, requested: Path | None, replace_existing: bool, *, resume_only: bool = False) -> None:
        try:
            architecture = _target_architecture()
            if architecture is None:
                raise SetupError("Automatic Wrapper setup requires macOS or Windows x64")
            self._set("checking", 5, "Checking for a local Wrapper v2 installation")
            probe = self._probe()
            if probe and probe["compatible"] and probe["playback_ready"]:
                self._ready(probe)
                return

            self._set("checking", 10, "Waiting for the local Docker Desktop Linux engine",
                      docker={"installed": bool(self._docker()), "running": False})
            docker = self._ensure_docker()
            self._set("checking", 15, "Checking for a local Wrapper container",
                      docker={"installed": True, "running": True})
            containers = self._containers(docker)
            existing = self._replaced_container(containers)

            if resume_only:
                # Docker may have restarted the service while its engine was starting.
                probe = self._probe()
                if probe and probe["compatible"] and probe["playback_ready"]:
                    self._ready(probe)
                    return

            if existing and self._is_managed(existing) and not replace_existing:
                self._check_port(containers, existing)
                self._set("starting", 88, "Starting the existing Wrapper container")
                try:
                    if not existing["status"].lower().startswith(("up", "restarting")):
                        self._run_docker(docker, ["start", existing["id"]], 60)
                    self._ready(self._wait_for_worker(), CONTAINER_NAME)
                    return
                except (SetupError, OSError, subprocess.TimeoutExpired) as exc:
                    raise ReplaceConfirmationRequired(
                        "The existing Wrapper did not become ready. Retry or confirm replacement."
                    ) from exc

            if existing and not replace_existing:
                raise ReplaceConfirmationRequired("An existing Wrapper must be backed up before setup")
            self._check_port(containers, existing)

            if requested is None and existing is None and self._has_image(docker, architecture):
                self._set("starting", 88, "Starting Wrapper from its existing local image")
                self._ready(self._start_container(docker, None), CONTAINER_NAME)
                return

            if resume_only:
                self._set("needs_package", 0, "Import an Apple Music APK or APKM to deploy Wrapper",
                          apkm={"filename": None, "matches": 0, "needs_picker": True})
                return

            self._set("checking", 18, "Checking the selected Apple Music package",
                      apkm={"filename": None, "matches": 0, "needs_picker": True})
            bundle = self._select_bundle(requested, architecture)
            self._prepare_source()
            self._set("building", 55, "Building Wrapper and verifying the Apple Music package in Docker",
                      apkm={"filename": bundle.name, "matches": 1, "needs_picker": False})
            self._build_image(docker, bundle, architecture)

            containers = self._containers(docker)
            current = self._replaced_container(containers)
            if current and (not existing or current["id"] != existing["id"]):
                raise ReplaceConfirmationRequired("The existing Wrapper changed during setup. Confirm replacement again.")
            self._check_port(containers, current)

            self._set("starting", 88, "Starting Wrapper and checking its Apple Music session worker")
            self._ready(self._start_container(docker, current), CONTAINER_NAME)
        except ReplaceConfirmationRequired as exc:
            self._set("error", 5, str(exc), error=str(exc), requires_confirmation=True,
                      apkm={"filename": None, "matches": 0, "needs_picker": True})
        except (SetupError, OSError, KeyError, json.JSONDecodeError, tarfile.TarError, zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
            message = str(exc) if isinstance(exc, SetupError) else "Wrapper setup failed; see setup.log"
            self._set("error", 0, message, error=message, requires_confirmation=False,
                      apkm={"filename": None, "matches": 0, "needs_picker": True})
            logger.warning("Wrapper setup failed: %s", type(exc).__name__)
        finally:
            with self._lock:
                self._running = False


_manager = WrapperSetupManager()


def get_wrapper_setup_manager() -> WrapperSetupManager:
    return _manager
