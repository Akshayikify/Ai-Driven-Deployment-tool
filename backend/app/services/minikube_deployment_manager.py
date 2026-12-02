import asyncio
import os
import re
import json
import datetime
import subprocess
import socket
import secrets
import stat
import tempfile
from typing import Optional, Dict, Any
from loguru import logger
import httpx
import yaml

from app.db.mongodb import db
from app.services.task_manager import task_manager
from app.services.k8s_generator import (
    generate_deployment_yaml,
    generate_service_yaml,
    make_resource_name,
    ownership_labels,
    save_yaml_files,
)
from app.services.deployment_base import BaseDeploymentManager

import shutil

# ---------------------------------------------------------------------------
# Global registry of live port-forward tunnel processes.
# Key: service_name (str), Value: subprocess.Popen handle
# ---------------------------------------------------------------------------
_tunnel_processes: Dict[str, subprocess.Popen] = {}

def slugify(name: str) -> str:
    """Converts a name to a Kubernetes-compliant DNS-1123 subdomain name."""
    s = name.lower()
    s = re.sub(r'[^a-z0-9\-]', '-', s)
    s = re.sub(r'-+', '-', s)
    return s.strip('-')

def _find_executable(name: str) -> Optional[str]:
    """
    Finds all occurrences of an executable on PATH using shutil.which,
    and prefers paths that do NOT contain spaces (avoids Windows CreateProcess issues).
    Falls back to the first result if none are space-free.
    """
    # Collect all matches
    candidates = []
    found = shutil.which(name)
    if found:
        candidates.append(found)
    
    # Walk through PATH entries manually to find all candidates
    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    
    # Include standard Windows install locations (handles stale PATH in running servers)
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    user_profile = os.environ.get("USERPROFILE", "")
    common_dirs = [
        os.path.join(local_app_data, r"Microsoft\WinGet\Links"),
        r"C:\minikube",
        r"C:\Program Files\Kubernetes\Minikube",
        r"C:\Program Files\Docker\Docker\resources\bin",
        r"C:\Program Files\Kubernetes\kubectl",
        r"C:\Program Files\kubectl",                              # FIX-8: extra install location
        os.path.join(user_profile, r".minikube\bin"),
        os.path.join(user_profile, r".local\bin"),                # FIX-8: Linux-style ~/.local/bin
        os.path.join(user_profile, "bin"),                        # FIX-8: ~/bin
        os.path.join(user_profile, r"AppData\Local\Microsoft\WinGet\Links"),  # FIX-8: per-user WinGet
    ]
    for cd in common_dirs:
        if cd and cd not in path_dirs:
            path_dirs.append(cd)

    seen = set(candidates)
    for d in path_dirs:
        for ext in ["", ".exe", ".EXE", ".cmd", ".CMD", ".bat", ".BAT"]:
            candidate = os.path.join(d, name + ext)
            if os.path.isfile(candidate) and candidate not in seen:
                candidates.append(candidate)
                seen.add(candidate)
    
    if not candidates:
        return None
    
    # Prefer executables whose full path contains no spaces
    for c in candidates:
        if " " not in c:
            return c
    
    # Fallback: return first found
    return candidates[0]


def _run_subprocess(command: list, stdin_data: Optional[str] = None) -> tuple:
    """Runs a command synchronously using subprocess.run (thread-safe, Windows-compatible)."""
    input_bytes = stdin_data.encode("utf-8") if stdin_data is not None else None
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        input=input_bytes,
        text=False,
    )
    stdout = result.stdout.decode("utf-8", errors="ignore").strip()
    stderr = result.stderr.decode("utf-8", errors="ignore").strip()
    return result.returncode, stdout, stderr


class _SecureTemporaryDirectory:
    """Create and remove a private directory for short-lived GHCR credentials."""

    def __init__(self):
        self.path: Optional[str] = None
        self.files: list[str] = []

    def __enter__(self):
        if os.name == "nt":
            self.path = self._create_windows_directory()
        else:
            self.path = tempfile.mkdtemp(prefix="autodeploy-ghcr-")
            directory_stat = os.stat(self.path)
            if (
                stat.S_IMODE(directory_stat.st_mode) != 0o700
                or directory_stat.st_uid != os.getuid()
            ):
                cleanup_failed = False
                try:
                    os.rmdir(self.path)
                except OSError:
                    cleanup_failed = True
                    logger.critical(
                        "Unverified private GHCR temporary directory may remain."
                    )
                self.path = None
                message = "Unable to create a private GHCR temporary directory."
                if cleanup_failed:
                    message += " The temporary directory may remain."
                raise RuntimeError(message)
        return self

    def _create_windows_directory(self) -> str:
        import ctypes
        import ctypes.wintypes

        base = tempfile.gettempdir()
        for _ in range(5):
            path = os.path.join(base, "autodeploy-ghcr-" + secrets.token_hex(16))
            with _windows_security_attributes() as security:
                attributes, _, _ = security
                create_directory = ctypes.WinDLL("kernel32", use_last_error=True).CreateDirectoryW
                create_directory.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.c_void_p]
                create_directory.restype = ctypes.wintypes.BOOL
                if not create_directory(path, ctypes.byref(attributes)):
                    if ctypes.get_last_error() == 183:
                        continue
                    raise RuntimeError(
                        "Unable to create a private GHCR temporary directory."
                    )
            if not _verify_windows_acl(path):
                cleanup_failed = False
                try:
                    os.rmdir(path)
                except OSError:
                    cleanup_failed = True
                    logger.critical(
                        "Unverified private GHCR temporary directory may remain."
                    )
                message = "Unable to verify private GHCR temporary directory permissions."
                if cleanup_failed:
                    message += " The temporary directory may remain."
                raise RuntimeError(message)
            return path
        raise RuntimeError("Unable to create a private GHCR temporary directory.")

    def create_file(self, suffix: str):
        if not self.path:
            raise RuntimeError("Private GHCR temporary directory is unavailable.")
        if suffix not in {".json", ".yaml"}:
            raise ValueError("Unsupported temporary GHCR file type.")

        if os.name == "nt":
            stream = self._create_windows_file(suffix)
        else:
            descriptor, path = tempfile.mkstemp(
                prefix="credential-", suffix=suffix, dir=self.path
            )
            self.files.append(path)
            try:
                file_stat = os.fstat(descriptor)
                if (
                    stat.S_IMODE(file_stat.st_mode) != 0o600
                    or file_stat.st_uid != os.getuid()
                ):
                    os.close(descriptor)
                    raise RuntimeError(
                        "Unable to verify private GHCR temporary file permissions."
                    )
                stream = os.fdopen(descriptor, "w", encoding="utf-8")
            except Exception:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                raise
        return stream

    def _create_windows_file(self, suffix: str):
        import ctypes
        import ctypes.wintypes
        import msvcrt

        path = os.path.join(self.path or "", "credential-" + secrets.token_hex(16) + suffix)
        self.files.append(path)
        with _windows_security_attributes() as security:
            attributes, _, _ = security
            create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
            create_file.argtypes = [
                ctypes.wintypes.LPCWSTR,
                ctypes.wintypes.DWORD,
                ctypes.wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.wintypes.DWORD,
                ctypes.wintypes.DWORD,
                ctypes.wintypes.HANDLE,
            ]
            create_file.restype = ctypes.wintypes.HANDLE
            handle = create_file(
                path,
                0xC0000000,
                0,
                ctypes.byref(attributes),
                1,
                0x80,
                None,
            )
        if handle == ctypes.wintypes.HANDLE(-1).value:
            raise RuntimeError("Unable to create a private GHCR temporary file.")
        try:
            if not _verify_windows_acl(path):
                raise RuntimeError(
                    "Unable to verify private GHCR temporary file permissions."
                )
            descriptor = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            handle = None
            try:
                return os.fdopen(descriptor, "w", encoding="utf-8")
            except Exception:
                os.close(descriptor)
                raise RuntimeError(
                    "Unable to open a private GHCR temporary file."
                ) from None
        finally:
            if handle is not None:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(handle)

    def __exit__(self, exc_type, exc_value, traceback):
        cleanup_failed = False
        for path in reversed(self.files):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_failed = True
        if self.path:
            try:
                os.rmdir(self.path)
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_failed = True
        if cleanup_failed:
            logger.critical(
                "Sensitive GHCR temporary material may remain after cleanup failure."
            )
            raise RuntimeError(
                "Unable to clean up sensitive GHCR temporary material; manual cleanup is required."
            ) from None
        return False


def _windows_account_sid():
    import ctypes
    import ctypes.wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    username = ctypes.create_unicode_buffer(256)
    username_length = ctypes.wintypes.DWORD(len(username))
    get_username = advapi32.GetUserNameW
    get_username.argtypes = [ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]
    get_username.restype = ctypes.wintypes.BOOL
    if not get_username(username, ctypes.byref(username_length)):
        raise RuntimeError("Unable to identify the current Windows user.")

    sid_length = ctypes.wintypes.DWORD(0)
    domain_length = ctypes.wintypes.DWORD(0)
    use = ctypes.wintypes.DWORD(0)
    lookup = advapi32.LookupAccountNameW
    lookup.argtypes = [
        ctypes.wintypes.LPCWSTR,
        ctypes.wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.wintypes.DWORD),
        ctypes.wintypes.LPWSTR,
        ctypes.POINTER(ctypes.wintypes.DWORD),
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    lookup.restype = ctypes.wintypes.BOOL
    lookup(None, username.value, None, ctypes.byref(sid_length), None,
           ctypes.byref(domain_length), ctypes.byref(use))
    if ctypes.get_last_error() != 122:
        raise RuntimeError("Unable to identify the current Windows user.")
    sid = ctypes.create_string_buffer(sid_length.value)
    domain = ctypes.create_unicode_buffer(max(domain_length.value, 1))
    if not lookup(
        None, username.value, sid, ctypes.byref(sid_length), domain,
        ctypes.byref(domain_length), ctypes.byref(use),
    ):
        raise RuntimeError("Unable to identify the current Windows user.")
    return sid


def _windows_security_attributes():
    import contextlib
    import ctypes
    import ctypes.wintypes

    @contextlib.contextmanager
    def build():
        class SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("nLength", ctypes.wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", ctypes.wintypes.BOOL),
            ]

        user_sid = _windows_account_sid()
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        sid_text = ctypes.wintypes.LPWSTR()
        advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.wintypes.LPWSTR),
        ]
        advapi32.ConvertSidToStringSidW.restype = ctypes.wintypes.BOOL
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.wintypes.DWORD),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
            ctypes.wintypes.BOOL
        )
        if not advapi32.ConvertSidToStringSidW(
            ctypes.cast(user_sid, ctypes.c_void_p), ctypes.byref(sid_text)
        ):
            raise RuntimeError("Unable to configure private Windows permissions.")
        descriptor = ctypes.c_void_p()
        try:
            sddl = f"D:P(A;;FA;;;{sid_text.value})(A;;FA;;;SY)"
            if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None
            ):
                raise RuntimeError("Unable to configure private Windows permissions.")
            attributes = SecurityAttributes(
                ctypes.sizeof(SecurityAttributes), descriptor, False
            )
            yield attributes, user_sid, sddl
        finally:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.LocalFree(sid_text)
            if descriptor:
                kernel32.LocalFree(descriptor)

    return build()


def _verify_windows_acl(path: str) -> bool:
    import ctypes
    import ctypes.wintypes

    class AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.wintypes.BYTE),
            ("AceFlags", ctypes.wintypes.BYTE),
            ("AceSize", ctypes.wintypes.WORD),
        ]

    class AccessAllowedAce(ctypes.Structure):
        _fields_ = [
            ("Header", AceHeader),
            ("Mask", ctypes.wintypes.DWORD),
            ("SidStart", ctypes.wintypes.DWORD),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.argtypes = [
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = ctypes.wintypes.BOOL
    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.wintypes.WORD),
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = ctypes.wintypes.BOOL
    advapi32.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorOwner.restype = ctypes.wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = ctypes.wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
    ]
    advapi32.GetAclInformation.restype = ctypes.wintypes.BOOL
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = ctypes.wintypes.BOOL
    descriptor = ctypes.c_void_p()
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    user_sid = None
    system_sid = ctypes.c_void_p()
    try:
        user_sid = _windows_account_sid()
        if not advapi32.ConvertStringSidToSidW(
            "S-1-5-18", ctypes.byref(system_sid)
        ):
            return False
        get_security = advapi32.GetNamedSecurityInfoW
        get_security.argtypes = [
            ctypes.wintypes.LPWSTR,
            ctypes.wintypes.DWORD,
            ctypes.wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        get_security.restype = ctypes.wintypes.DWORD
        result = get_security(
            path, 1, 0x5, ctypes.byref(owner), None,
            ctypes.byref(dacl), None, ctypes.byref(descriptor),
        )
        if result != 0:
            return False

        control = ctypes.wintypes.WORD()
        revision = ctypes.wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        ) or not (control.value & 0x1000):
            return False
        owner_sid = ctypes.c_void_p()
        owner_defaulted = ctypes.wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorOwner(
            descriptor, ctypes.byref(owner_sid), ctypes.byref(owner_defaulted)
        ) or not advapi32.EqualSid(owner_sid, user_sid):
            return False
        dacl_present = ctypes.wintypes.BOOL()
        dacl_defaulted = ctypes.wintypes.BOOL()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(dacl_present), ctypes.byref(dacl),
            ctypes.byref(dacl_defaulted),
        ) or not dacl_present.value:
            return False
        class AclSizeInformation(ctypes.Structure):
            _fields_ = [
                ("AceCount", ctypes.wintypes.DWORD),
                ("AclBytesInUse", ctypes.wintypes.DWORD),
                ("AclBytesFree", ctypes.wintypes.DWORD),
            ]

        acl_info = AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), 2
        ) or acl_info.AceCount != 2:
            return False
        found = []
        for index in range(acl_info.AceCount):
            ace_pointer = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace_pointer)):
                return False
            ace = ctypes.cast(ace_pointer, ctypes.POINTER(AccessAllowedAce)).contents
            if (
                ace.Header.AceType != 0
                or ace.Header.AceFlags != 0
                or ace.Mask != 0x001F01FF
            ):
                return False
            sid_pointer = ctypes.c_void_p(
                ace_pointer.value + AccessAllowedAce.SidStart.offset
            )
            if advapi32.EqualSid(sid_pointer, user_sid):
                found.append(0)
            elif advapi32.EqualSid(sid_pointer, system_sid):
                found.append(1)
            else:
                return False
        return sorted(found) == [0, 1]
    except (OSError, AttributeError, RuntimeError, TypeError, ValueError):
        return False
    finally:
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        if descriptor:
            kernel32.LocalFree(descriptor)
        if system_sid:
            kernel32.LocalFree(system_sid)


async def run_command(
    command: list[str],
    stdin_data: Optional[str] = None,
    *,
    redact_command: bool = False,
) -> tuple:
    """
    Runs a command asynchronously using subprocess.run in a thread executor.
    Uses explicit executable path resolution and handles Windows paths with spaces.
    Returns (exit_code, stdout, stderr).

    Args:
        command: The command and its arguments.
        stdin_data: Optional string to pipe to the process's stdin (e.g. for
                    ``docker login --password-stdin``).
    """
    try:
        executable = _find_executable(command[0])
        if executable is None:
            raise RuntimeError(f"{command[0]} executable not found on PATH.")
        
        command = [executable] + command[1:]
        if redact_command:
            logger.info("Executing secured Kubernetes credential operation.")
        else:
            logger.info("Executing: {}", " ".join(command))
        
        # Use asyncio.to_thread so we don't block the event loop.
        # subprocess.run handles Windows paths-with-spaces correctly unlike
        # asyncio.create_subprocess_exec which can fail on such paths.
        return await asyncio.to_thread(_run_subprocess, command, stdin_data)
    except Exception as e:
        if redact_command:
            logger.error("Secured Kubernetes credential operation failed ({}).", type(e).__name__)
            return -1, "", "Secured Kubernetes operation failed."
        logger.error(f"Failed to execute command '{' '.join(command)}': {e}")
        return -1, "", str(e)

async def detect_expose_port(owner: str, repo: str, token: Optional[str] = None) -> int:
    """
    Attempts to fetch the Dockerfile from GitHub and parse the EXPOSE port.
    If it fails, searches MongoDB for the task's language configuration, and defaults to 8000.
    """
    # 1. Fetch from GitHub
    url = f"https://api.github.com/repos/{owner}/{repo}/contents/Dockerfile"
    headers = {"Accept": "application/vnd.github.raw"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                content = resp.text
                match = re.search(r'(?i)^\s*EXPOSE\s+(\d+)', content, re.MULTILINE)
                if match:
                    port = int(match.group(1))
                    logger.info(f"Detected EXPOSE port {port} from GitHub Dockerfile.")
                    return port
    except Exception as e:
        logger.warning(f"Could not fetch or parse Dockerfile from GitHub for port detection: {e}")
        
    # 2. Fetch from MongoDB previous task language
    try:
        task = await db.db.deployments.find_one(
            {"repo_url": {"$regex": f"/{repo}(\\.git)?$", "$options": "i"}},
            sort=[("created_at", -1)]
        )
        if task and "language" in task:
            lang = task["language"]
            if lang == "Java":
                return 8080
            elif lang == "Go":
                return 8080
            elif lang == "PHP":
                return 80
            elif lang in ["JavaScript/TypeScript", "Node.js"]:
                return 3000
    except Exception as db_err:
        logger.warning(f"Database lookup for port detection failed: {db_err}")
        
    # Default fallback
    return 8000

async def delete_previous_deployment(
    repo_name: str,
    app_id: str,
    owner_id: str,
):
    """Deletes only resources whose ownership labels match this application."""
    expected_labels = ownership_labels(owner_id, app_id)
    names = (
        ("deployment", make_resource_name(repo_name, app_id)),
        ("service", make_resource_name(repo_name, app_id, suffix="service")),
    )
    existing_resources = []
    for kind, name in names:
        resource = await _read_owned_kubectl_resource(kind, name, expected_labels)
        if resource is not None:
            metadata = resource.get("metadata", {})
            uid = metadata.get("uid")
            resource_version = metadata.get("resourceVersion")
            if (
                not isinstance(uid, str)
                or not uid
                or not isinstance(resource_version, str)
                or not resource_version
            ):
                raise ValueError(
                    "Cannot safely delete a Kubernetes resource without its UID and resource version."
                )
            existing_resources.append((kind, name, uid, resource_version))

    for kind, name, uid, resource_version in existing_resources:
        code, _, _ = await run_command(
            [
                "kubectl",
                "delete",
                kind,
                name,
                f"--preconditions=uid={uid},resourceVersion={resource_version}",
            ]
        )
        if code != 0:
            raise RuntimeError(f"Unable to delete owned Kubernetes {kind}.")


def _ghcr_pull_secret_name(app_id: str) -> str:
    return make_resource_name("ghcr-pull", app_id, suffix="image-pull")


async def _read_ghcr_secret_metadata(
    secret_name: str,
    expected_labels: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    label_keys = (
        "app.kubernetes.io/managed-by",
        "autodeploy.ai/owner",
        "autodeploy.ai/application-id",
    )
    template = "|".join(
        [
            "{{.metadata.resourceVersion}}",
            "{{.metadata.uid}}",
            *(
                f'{{{{index .metadata.labels "{label_key}"}}}}'
                for label_key in label_keys
            ),
        ]
    )
    try:
        code, stdout, stderr = await run_command(
            ["kubectl", "get", "secret", secret_name, "-o", f"go-template={template}"],
            redact_command=True,
        )
    except Exception:
        raise RuntimeError("Unable to verify GHCR pull Secret metadata.") from None

    if code != 0:
        if "not found" in stderr.lower() or "notfound" in stderr.lower():
            return None
        raise RuntimeError("Unable to verify GHCR pull Secret metadata.")

    values = stdout.strip().split("|")
    if len(values) != 2 + len(label_keys):
        raise RuntimeError("Unable to parse GHCR pull Secret metadata.")
    return {
        "resourceVersion": values[0],
        "uid": values[1],
        "labels": dict(zip(label_keys, values[2:])),
    }


def _require_owned_ghcr_secret(
    metadata: Dict[str, Any],
    expected_labels: Dict[str, str],
) -> tuple[str, str]:
    labels = metadata.get("labels")
    if not isinstance(labels, dict) or any(
        labels.get(key) != value for key, value in expected_labels.items()
    ):
        raise ValueError(
            "Existing GHCR pull Secret has missing or mismatched ownership labels."
        )
    resource_version = metadata.get("resourceVersion")
    uid = metadata.get("uid")
    if not isinstance(resource_version, str) or not resource_version:
        raise RuntimeError("GHCR pull Secret is missing its resource version.")
    if not isinstance(uid, str) or not uid:
        raise RuntimeError("GHCR pull Secret is missing its UID.")
    return resource_version, uid


async def ensure_ghcr_pull_secret(
    token: str,
    github_username: str,
    owner_id: str,
    app_id: str,
) -> str:
    """Create or safely update an application-scoped Minikube GHCR pull Secret."""
    import base64
    import json as _json

    expected_labels = ownership_labels(owner_id, app_id)
    secret_name = _ghcr_pull_secret_name(app_id)
    with _SecureTemporaryDirectory() as secure_directory:
        with secure_directory.create_file(".json") as credential_file:
            # Permission setup and verification precede every kubectl invocation.
            existing = await _read_ghcr_secret_metadata(secret_name, expected_labels)
            resource_version = None
            if existing is not None:
                resource_version, _ = _require_owned_ghcr_secret(
                    existing, expected_labels
                )

            auth_str = base64.b64encode(
                f"{github_username}:{token}".encode()
            ).decode()
            docker_config = {
                "auths": {
                    "ghcr.io": {
                        "username": github_username,
                        "password": token,
                        "auth": auth_str,
                    }
                }
            }
            try:
                _json.dump(docker_config, credential_file)
                credential_file.flush()
            except Exception as error:
                logger.error(
                    "Unable to write secure GHCR credentials ({}).",
                    type(error).__name__,
                )
                raise RuntimeError(
                    "Unable to securely prepare GHCR credentials."
                ) from None
            credential_path = secure_directory.files[-1]

        try:
            code, generated_yaml, _ = await run_command(
                [
                    "kubectl",
                    "create",
                    "secret",
                    "generic",
                    secret_name,
                    f"--from-file=.dockerconfigjson={credential_path}",
                    "--type=kubernetes.io/dockerconfigjson",
                    "--dry-run=client",
                    "-o",
                    "yaml",
                ],
                redact_command=True,
            )
        except Exception:
            raise RuntimeError("Unable to prepare GHCR pull Secret.") from None
        if code != 0:
            raise RuntimeError("Unable to prepare GHCR pull Secret.")

        try:
            manifest = yaml.safe_load(generated_yaml)
        except yaml.YAMLError:
            raise RuntimeError("Unable to prepare GHCR pull Secret.") from None
        metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
        if (
            not isinstance(metadata, dict)
            or metadata.get("name") != secret_name
            or not isinstance(manifest.get("data"), dict)
        ):
            raise RuntimeError("Unable to prepare GHCR pull Secret.")
        metadata["labels"] = expected_labels
        manifest["type"] = "kubernetes.io/dockerconfigjson"
        if resource_version is not None:
            metadata["resourceVersion"] = resource_version

        with secure_directory.create_file(".yaml") as manifest_file:
            try:
                yaml.safe_dump(manifest, manifest_file, sort_keys=False)
                manifest_file.flush()
            except Exception as error:
                logger.error(
                    "Unable to write secure GHCR manifest ({}).",
                    type(error).__name__,
                )
                raise RuntimeError(
                    "Unable to securely prepare GHCR pull Secret."
                ) from None
            manifest_path = secure_directory.files[-1]

        operation = "replace" if existing is not None else "create"
        try:
            code, _, stderr = await run_command(
                ["kubectl", operation, "-f", manifest_path],
                redact_command=True,
            )
        except Exception:
            raise RuntimeError("Unable to safely create or update GHCR pull Secret.") from None
        if code != 0:
            if existing is None and (
                "alreadyexists" in stderr.lower() or "already exists" in stderr.lower()
            ):
                raise RuntimeError(
                    "GHCR pull Secret was concurrently created; refusing to overwrite it."
                )
            if existing is not None and "conflict" in stderr.lower():
                raise RuntimeError(
                    "GHCR pull Secret changed during update; refusing to overwrite it."
                )
            raise RuntimeError("Unable to safely create or update GHCR pull Secret.")
        return secret_name


async def delete_owned_ghcr_pull_secret(owner_id: str, app_id: str) -> None:
    expected_labels = ownership_labels(owner_id, app_id)
    secret_name = _ghcr_pull_secret_name(app_id)
    metadata = await _read_ghcr_secret_metadata(secret_name, expected_labels)
    if metadata is None:
        return
    _, uid = _require_owned_ghcr_secret(metadata, expected_labels)
    resource_version = metadata["resourceVersion"]
    try:
        code, _, _ = await run_command(
            [
                "kubectl",
                "delete",
                "secret",
                secret_name,
                f"--preconditions=uid={uid},resourceVersion={resource_version}",
            ]
        )
    except Exception:
        raise RuntimeError("Unable to safely delete owned GHCR pull Secret.") from None
    if code != 0:
        raise RuntimeError("Unable to safely delete owned GHCR pull Secret.")


async def _apply_owned_manifest(
    manifest_path: str,
    resource_type: str,
    owner_id: str,
    app_id: str,
) -> None:
    """Create missing resources or replace owned ones with an optimistic-lock precondition."""
    try:
        with open(manifest_path, "r", encoding="utf-8") as manifest_file:
            manifest = yaml.safe_load(manifest_file)
    except (OSError, yaml.YAMLError):
        raise RuntimeError(f"Unable to read the Kubernetes {resource_type} manifest.") from None

    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not isinstance(name, str) or not name:
        raise RuntimeError(f"Kubernetes {resource_type} manifest has no resource name.")
    expected_labels = ownership_labels(owner_id, app_id)
    manifest_labels = metadata.get("labels")
    if not isinstance(manifest_labels, dict) or any(
        manifest_labels.get(key) != value for key, value in expected_labels.items()
    ):
        raise ValueError(
            f"Kubernetes {resource_type} manifest has missing or inconsistent ownership labels."
        )

    existing = await _read_owned_kubectl_resource(
        resource_type,
        name,
        expected_labels,
    )
    if existing is None:
        command = ["kubectl", "create", "-f", manifest_path, "--validate=false"]
    else:
        existing_metadata = existing.get("metadata", {})
        resource_version = existing_metadata.get("resourceVersion")
        if not isinstance(resource_version, str) or not resource_version:
            raise RuntimeError(
                f"Cannot safely update Kubernetes {resource_type} without its resource version."
            )
        metadata["resourceVersion"] = resource_version

        if resource_type == "service":
            existing_spec = existing.get("spec", {})
            manifest_spec = manifest.setdefault("spec", {})
            for field in ("clusterIP", "clusterIPs", "ipFamilies", "ipFamilyPolicy"):
                if field in existing_spec:
                    manifest_spec[field] = existing_spec[field]

        with open(manifest_path, "w", encoding="utf-8") as manifest_file:
            yaml.safe_dump(manifest, manifest_file, sort_keys=False)
        command = ["kubectl", "replace", "-f", manifest_path, "--validate=false"]

    code, _, stderr = await run_command(command)
    if code != 0:
        if existing is not None and "conflict" in stderr.lower():
            raise RuntimeError(
                f"Kubernetes {resource_type} changed after ownership verification; update was rejected."
            )
        raise RuntimeError(f"Unable to create or update owned Kubernetes {resource_type}.")


async def _read_owned_kubectl_resource(
    kind: str,
    name: str,
    expected_labels: Dict[str, str],
) -> Optional[dict]:
    code, stdout, stderr = await run_command(
        ["kubectl", "get", kind, name, "-o", "json"]
    )
    if code != 0:
        if "notfound" in stderr.lower() or "not found" in stderr.lower():
            return None
        raise RuntimeError(f"Unable to verify existing Kubernetes {kind} ownership.")

    try:
        resource = json.loads(stdout)
        labels = resource.get("metadata", {}).get("labels") or {}
    except (AttributeError, TypeError, ValueError):
        raise RuntimeError(f"Unable to parse existing Kubernetes {kind} metadata.") from None

    if any(labels.get(key) != value for key, value in expected_labels.items()):
        raise ValueError(
            f"Existing Kubernetes {kind} has missing or mismatched ownership labels."
        )
    return resource


async def _get_current_rs_hash(
    repo_name_slug: str,
    app_id: Optional[str] = None,
    deployment_name: Optional[str] = None,
) -> Optional[str]:
    """
    Returns the pod-template-hash of the ReplicaSet currently owned by the
    named Deployment, or None if it cannot be determined.
    """
    selector = f"app={repo_name_slug}"
    if app_id:
        selector += f",app.kubernetes.io/instance={app_id}"
    code, stdout, _ = await run_command(
        ["kubectl", "get", "replicasets", "-l", selector, "-o", "json"]
    )
    if code != 0 or not stdout:
        return None
    try:
        data = json.loads(stdout)
        # Find the RS whose ownerReference is our deployment AND which has desired replicas > 0
        for rs in data.get("items", []):
            desired = rs.get("spec", {}).get("replicas", 0)
            owners = rs.get("metadata", {}).get("ownerReferences", [])
            is_owned_by_deployment = any(
                o.get("kind") == "Deployment"
                and o.get("name") == (deployment_name or repo_name_slug)
                for o in owners
            )
            if is_owned_by_deployment and desired > 0:
                labels = rs.get("metadata", {}).get("labels", {})
                return labels.get("pod-template-hash")
    except Exception:
        pass
    return None


async def wait_for_pods(
    repo_name_slug: str,
    timeout: int = 300,
    app_id: Optional[str] = None,
    deployment_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Health check loop that polls kubectl get pods.
    Only watches pods owned by the *current* deployment's ReplicaSet so that
    stale pods from previous (failed) deployments don't cause a false failure.
    Waits until the pod status is 'Running' and handles crash/pull errors.
    """
    start_time = datetime.datetime.now()
    logger.info(f"Starting health check loop for {repo_name_slug} (timeout={timeout}s)...")

    # Resolve the current ReplicaSet's pod-template-hash so we only watch
    # pods belonging to the newly applied deployment — not stale leftover pods.
    current_rs_hash: Optional[str] = None
    for _ in range(5):          # up to 5 attempts with a short back-off
        current_rs_hash = await _get_current_rs_hash(
            repo_name_slug,
            app_id=app_id,
            deployment_name=deployment_name,
        )
        if current_rs_hash:
            logger.info(f"Resolved current RS hash for {repo_name_slug}: {current_rs_hash}")
            break
        await asyncio.sleep(2)

    if not current_rs_hash:
        logger.warning(
            f"Could not resolve RS hash for {repo_name_slug} — will watch ALL pods "
            f"(may include stale pods from previous deployments)."
        )

    # Track consecutive image-pull failures before declaring them fatal.
    # A single occurrence can be transient (the runtime is still trying).
    pull_error_streak: Dict[str, int] = {}
    # FIX-6: Raised from 3 → 6 so transient registry hiccups don't kill the deployment.
    PULL_ERROR_THRESHOLD = 6
    # Pods stuck in Pending have no containerStatuses; fail after ~3 min (60 polls × 3 s).
    PENDING_THRESHOLD = 60

    while (datetime.datetime.now() - start_time).total_seconds() < timeout:
        # Build label selector: prefer the RS-specific hash so we skip stale pods
        selector = f"app={repo_name_slug}"
        if app_id:
            selector += f",app.kubernetes.io/instance={app_id}"
        if current_rs_hash:
            label_selector = f"{selector},pod-template-hash={current_rs_hash}"
        else:
            label_selector = selector

        code, stdout, stderr = await run_command(
            ["kubectl", "get", "pods", "-l", label_selector, "-o", "json"]
        )
        if code != 0 or not stdout:
            await asyncio.sleep(2)
            continue

        try:
            data = json.loads(stdout)
            items = data.get("items", [])
            if not items:
                await asyncio.sleep(2)
                continue

            for pod in items:
                pod_name = pod["metadata"]["name"]
                status_phase = pod.get("status", {}).get("phase", "Unknown")

                logger.info(f"Pod {pod_name} status: {status_phase}")

                # ── Pending-phase diagnostics ─────────────────────────────────
                # containerStatuses are absent while Pending, so the waiting-reason
                # check below is never reached. Inspect pod conditions + events instead.
                if status_phase == "Pending":
                    # 1. Fail immediately if the pod is Unschedulable.
                    conditions = pod.get("status", {}).get("conditions") or []
                    for cond in conditions:
                        if (
                            cond.get("type") == "PodScheduled"
                            and cond.get("status") == "False"
                            and cond.get("reason") == "Unschedulable"
                        ):
                            msg = cond.get("message", "Pod is Unschedulable")
                            logger.error(f"Pod {pod_name} is Unschedulable: {msg}")
                            return {
                                "status": "failed",
                                "pod_name": pod_name,
                                "deployment_status": "Unschedulable",
                                "error": f"Pod cannot be scheduled: {msg}",
                                "crash_logs": "",
                            }

                    # 2. Track consecutive Pending polls.
                    pending_key = f"__pending_{pod_name}"
                    pending_streak = pull_error_streak.get(pending_key, 0) + 1
                    pull_error_streak[pending_key] = pending_streak

                    # After ~30 s surface kubectl describe events for diagnostics.
                    if pending_streak == 10:
                        logger.warning(
                            f"Pod {pod_name} still Pending after {pending_streak} polls "
                            f"— fetching describe output for diagnostics..."
                        )
                        _, desc_out, _ = await run_command(
                            ["kubectl", "describe", "pod", pod_name]
                        )
                        if desc_out:
                            ev_idx = desc_out.find("Events:")
                            events_section = desc_out[ev_idx:] if ev_idx != -1 else desc_out
                            logger.warning(
                                f"[Pending Diagnostics] kubectl describe pod {pod_name}:\n"
                                f"{'='*60}\n{events_section}\n{'='*60}"
                            )

                    # 3. Hard-fail after PENDING_THRESHOLD consecutive Pending polls.
                    if pending_streak >= PENDING_THRESHOLD:
                        _, desc_out, _ = await run_command(
                            ["kubectl", "describe", "pod", pod_name]
                        )
                        ev_idx = desc_out.find("Events:") if desc_out else -1
                        events_detail = (
                            desc_out[ev_idx:] if ev_idx != -1
                            else (desc_out or "(no events)")
                        )
                        logger.error(
                            f"Pod {pod_name} stuck in Pending for {pending_streak} polls — giving up.\n"
                            f"{events_detail}"
                        )
                        return {
                            "status": "failed",
                            "pod_name": pod_name,
                            "deployment_status": "StuckPending",
                            "error": (
                                f"Pod stuck in Pending state for ~{pending_streak * 3}s. "
                                f"Likely cause: image pull failure or insufficient cluster resources.\n\n"
                                f"Events:\n{events_detail}"
                            ),
                            "crash_logs": "",
                        }

                    # Still Pending — skip container-status checks this poll cycle.
                    continue

                # Reset pending streak once the pod leaves Pending phase.
                pull_error_streak.pop(f"__pending_{pod_name}", None)
                # ── end Pending diagnostics ───────────────────────────────────

                # Inspect container statuses for waiting reasons
                container_statuses = pod.get("status", {}).get("containerStatuses") or []
                for cs in container_statuses:
                    state = cs.get("state", {})
                    waiting = state.get("waiting", {})
                    if waiting:
                        reason = waiting.get("reason", "")
                        logger.warning(f"Pod {pod_name} container state waiting reason: {reason}")

                        if reason in ["CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"]:
                            # Only fail after consecutive occurrences — transient on first pull attempt
                            pull_error_streak[pod_name] = pull_error_streak.get(pod_name, 0) + 1
                            if pull_error_streak[pod_name] >= PULL_ERROR_THRESHOLD:
                                # --- Fetch crash logs BEFORE returning ---
                                crash_logs = ""
                                if reason == "CrashLoopBackOff":
                                    logger.info(f"[Crash Diagnostics] Fetching crash logs for pod {pod_name}...")
                                    # Try --previous first (logs from the last crashed container)
                                    log_code, log_out, _ = await run_command(
                                        ["kubectl", "logs", pod_name, "--previous", "--tail=80"]
                                    )
                                    if log_code != 0 or not log_out:
                                        # Fallback: current container logs (may still have useful output)
                                        log_code, log_out, _ = await run_command(
                                            ["kubectl", "logs", pod_name, "--tail=80"]
                                        )
                                    crash_logs = log_out.strip() if log_out else "(no logs available)"
                                    logger.error(
                                        f"[Crash Diagnostics] 🔴 Pod {pod_name} crash logs:\n"
                                        f"{'='*60}\n{crash_logs}\n{'='*60}"
                                    )

                                error_detail = f"Pod container failed to start: {reason}"
                                if crash_logs:
                                    error_detail += f"\n\nCrash Logs:\n{crash_logs}"

                                return {
                                    "status": "failed",
                                    "pod_name": pod_name,
                                    "deployment_status": reason,
                                    "error": error_detail,
                                    "crash_logs": crash_logs,
                                }
                        else:
                            pull_error_streak.pop(pod_name, None)

                if status_phase == "Running":
                    # Ensure the container is actually ready
                    if container_statuses and container_statuses[0].get("ready"):
                        return {
                            "status": "success",
                            "pod_name": pod_name,
                            "deployment_status": "Running",
                        }
                elif status_phase == "Failed":
                    return {
                        "status": "failed",
                        "pod_name": pod_name,
                        "deployment_status": status_phase,
                        "error": f"Pod entered failure state: {status_phase}",
                    }

        except Exception as e:
            logger.error(f"Error parsing pod JSON output: {e}")

        await asyncio.sleep(3)

    return {
        "status": "timeout",
        "pod_name": "N/A",
        "deployment_status": "Timeout",
        "error": "Pod failed to reach running status within 300 seconds",
    }


async def verify_http(url: str, attempts: int = 15, delay: float = 2.0) -> tuple[bool, str]:
    """
    Sends real HTTP requests to the deployed app through the tunnel.
    Any response below 500 proves the app is serving; connection errors and
    5xx responses are retried, then reported as a failure.
    """
    last = "no response"
    async with httpx.AsyncClient(timeout=5.0) as client:
        for _ in range(attempts):
            try:
                resp = await client.get(url)
                if resp.status_code < 500:
                    return True, f"HTTP {resp.status_code}"
                last = f"HTTP {resp.status_code}"
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
            await asyncio.sleep(delay)
    return False, last


def _find_free_port() -> int:
    """Finds a free local TCP port by binding to port 0 and releasing it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _kill_tunnel(service_name: str):
    """Terminates any existing port-forward tunnel for the given service."""
    proc = _tunnel_processes.pop(service_name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
            logger.info(f"Terminated existing tunnel for {service_name}.")
        except Exception as e:
            logger.warning(f"Could not cleanly terminate tunnel for {service_name}: {e}")


async def get_application_url(
    repo_name_slug: str,
    service_name: Optional[str] = None,
) -> Optional[str]:
    """
    Creates a persistent `kubectl port-forward` tunnel to the Minikube service
    and returns a stable `http://127.0.0.1:<port>` URL.

    Unlike `minikube service --url` (which exits immediately on the Docker driver
    and kills the tunnel), `kubectl port-forward` runs as a long-lived background
    process — keeping the URL alive for as long as the backend server is running.
    """
    service_name = service_name or f"{repo_name_slug}-service"
    logger.info(f"Setting up persistent port-forward tunnel for service: {service_name}...")

    # Resolve kubectl executable path
    kubectl = _find_executable("kubectl")
    if not kubectl:
        logger.error("kubectl not found — cannot set up port-forward tunnel.")
        return None

    # --- Determine the NodePort exposed by the service ---
    code, svc_json, _ = await run_command(
        ["kubectl", "get", "service", service_name, "-o", "json"]
    )
    if code != 0 or not svc_json:
        logger.error(f"Could not fetch service JSON for {service_name}.")
        return None

    try:
        svc_data = json.loads(svc_json)
        ports = svc_data.get("spec", {}).get("ports", [])
        if not ports:
            logger.error(f"No ports defined on service {service_name}.")
            return None
        target_port = ports[0].get("port", 80)   # use the service's cluster port
    except Exception as e:
        logger.error(f"Failed to parse service JSON: {e}")
        return None

    # --- Kill any previous tunnel for this service ---
    _kill_tunnel(service_name)

    # --- Pick a free local port and start the tunnel ---
    local_port = _find_free_port()
    cmd = [kubectl, "port-forward",
           f"service/{service_name}",
           f"{local_port}:{target_port}",
           "--address=127.0.0.1"]

    logger.info(f"Starting kubectl port-forward: {' '.join(cmd)}")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _tunnel_processes[service_name] = proc
    except Exception as e:
        logger.error(f"Failed to start port-forward process: {e}")
        return None

    # --- Wait briefly for the tunnel to become ready ---
    deadline = asyncio.get_event_loop().time() + 15   # up to 15 s
    url = f"http://127.0.0.1:{local_port}"
    while asyncio.get_event_loop().time() < deadline:
        # Check if the process died early
        if proc.poll() is not None:
            stderr_out = proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else ""
            logger.error(f"port-forward process exited unexpectedly: {stderr_out}")
            return None
        # Try connecting to the tunnel
        try:
            with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                logger.info(f"Tunnel is live at {url}")
                return url
        except (ConnectionRefusedError, OSError):
            pass
        await asyncio.sleep(0.5)

    # Timeout — kill the process and give up
    logger.error(f"Timed out waiting for port-forward tunnel to become ready on port {local_port}.")
    _kill_tunnel(service_name)
    return None


async def check_kubernetes_readiness() -> tuple[bool, str]:
    """
    Directly queries the Kubernetes API via `kubectl get nodes -o json`.
    Does NOT rely on Minikube SSH or internal VM status checks.
    
    Verifies that:
      1. The Kubernetes API server accepts requests.
      2. At least one node is registered and in the 'Ready' condition.
    Returns (is_ready, details_string).
    """
    code, stdout, stderr = await run_command(
        ["kubectl", "get", "nodes", "-o", "json"]
    )
    if code != 0 or not stdout:
        return False, f"Kubernetes API unreachable or rejecting requests: {stderr or 'no response'}"

    try:
        data = json.loads(stdout)
        items = data.get("items", [])
        if not items:
            return False, "Kubernetes API responded, but 0 nodes found in cluster"

        ready_nodes = []
        not_ready_nodes = []
        for node in items:
            node_name = node.get("metadata", {}).get("name", "unknown")
            conditions = node.get("status", {}).get("conditions") or []
            is_ready = any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in conditions
            )
            if is_ready:
                ready_nodes.append(node_name)
            else:
                not_ready_nodes.append(node_name)

        if ready_nodes:
            return True, f"Node(s) Ready: {', '.join(ready_nodes)}"
        else:
            return False, f"Node(s) registered but not Ready: {', '.join(not_ready_nodes)}"
    except Exception as e:
        return False, f"Failed to parse Kubernetes node status: {e}"


async def ensure_kubernetes_ready(task_id: str, recovery_timeout: int = 90) -> tuple[bool, str]:
    """
    Ensures Kubernetes is ready to accept deployments following the decision tree:
    
        Check Kubernetes API (kubectl get nodes)
                     ↓
                Node Ready?
                   /   \
                 Yes    No
                  ↓      ↓
              Continue  Is API responding? (node just reconciling?)
                         ├── Yes -> Quick wait (up to 15s) -> Ready? -> Continue
                         └── No  -> Attempt recovery ('minikube start')
                                    ↓
                                    Poll until Node Ready or timeout
    """
    logger.info("Checking Kubernetes API and Node Ready status...")
    is_ready, detail = await check_kubernetes_readiness()
    if is_ready:
        logger.info(f"Kubernetes cluster is ready: {detail}")
        return True, detail

    # If the API server responded, the cluster is already running!
    # Nodes often take 5-10s to post Ready after heavy Docker I/O.
    # Give it a short 15s grace window before launching a full `minikube start`.
    if "unreachable" not in detail.lower() and "rejecting" not in detail.lower():
        logger.info(f"Kubernetes API is responding, but {detail}. Waiting up to 15s for node heartbeat...")
        for _ in range(4):
            await asyncio.sleep(4)
            is_ready, detail = await check_kubernetes_readiness()
            if is_ready:
                logger.info(f"Node transitioned to Ready! {detail}")
                return True, detail

    # Node is still not ready or API is unreachable — trigger recovery
    logger.warning(
        f"Kubernetes cluster not ready ({detail}). Attempting recovery via 'minikube start'..."
    )
    task_manager.update_task(
        task_id, "deploying_to_minikube",
        message="Kubernetes cluster not ready — attempting auto-recovery, please wait..."
    )

    # Attempt recovery (e.g. start minikube if stopped/paused)
    start_code, start_out, start_err = await run_command(
        ["minikube", "start", "--driver=docker"]
    )
    if start_code != 0:
        logger.warning(
            f"Recovery command 'minikube start' returned {start_code}: {start_err or start_out}. "
            "Will still poll Kubernetes API in case it recovers..."
        )

    # Poll Kubernetes API until at least one node is Ready or timeout expires
    deadline = asyncio.get_event_loop().time() + recovery_timeout
    last_poll_detail = detail
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(4)
        is_ready, last_poll_detail = await check_kubernetes_readiness()
        if is_ready:
            logger.info(f"Kubernetes cluster recovered successfully! {last_poll_detail}")
            return True, last_poll_detail
        logger.info(f"[Cluster Recovery] Waiting for node to become Ready... ({last_poll_detail})")

    final_err = (
        f"Kubernetes cluster failed to become Ready within {recovery_timeout}s. "
        f"Last status: {last_poll_detail}"
    )
    logger.error(final_err)
    return False, final_err


async def deploy_to_minikube(
    task_id: str,
    repo_name: str,
    ghcr_image: str,
    token: Optional[str] = None,
    app_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Main deployment orchestrator workflow.
    """
    logger.info(f"Starting Minikube deployment workflow for task {task_id}...")
    if not isinstance(app_id, str) or not app_id.strip():
        return {"deployment_status": "failed", "error": "A server-generated application ID is required."}
    if not isinstance(owner_id, str) or not owner_id.strip():
        return {"deployment_status": "failed", "error": "A verified application owner is required."}

    app_id = app_id.strip()
    owner_id = owner_id.strip()
    
    # Check if kubectl is available
    try:
        k_code, _, _ = await run_command(["kubectl", "version", "--client"])
        if k_code != 0:
            raise RuntimeError("kubectl returned a non-zero exit code")
    except Exception as err:
        err_msg = f"kubectl is unavailable on this system: {err}"
        logger.error(err_msg)
        task_manager.update_task(task_id, "failed", message=err_msg)
        return {"deployment_status": "failed", "error": err_msg}
        
    # Check Kubernetes API & Node readiness (no heavy SSH-based minikube status)
    k8s_ready, k8s_detail = await ensure_kubernetes_ready(task_id, recovery_timeout=90)
    if not k8s_ready:
        task_manager.update_task(task_id, "failed", message=k8s_detail)
        return {"deployment_status": "failed", "error": k8s_detail}

    repo_name_slug = slugify(repo_name)
    deployment_name = make_resource_name(repo_name, app_id)
    service_name = make_resource_name(repo_name, app_id, suffix="service")
    # 0. Update state
    task_manager.update_task(
        task_id,
        "deploying_to_minikube",
        user_id=owner_id,
        app_id=app_id,
    )
    
    # Detect port
    # Extract owner and repo from image URL if possible
    # e.g., ghcr.io/owner/repo:latest
    owner = "Unknown"
    repo = repo_name
    match = re.search(r'ghcr\.io/([^/]+)/([^:]+)', ghcr_image)
    if match:
        owner = match.group(1)
        repo = match.group(2).split("/")[-1] # Handle nested service paths
        
    port = await detect_expose_port(owner, repo, token)
    
    try:
        # 0a. Ensure GHCR pull secret exists so Minikube can pull private images
        pull_secret_name = None
        if token:
            pull_secret_name = await ensure_ghcr_pull_secret(
                token,
                github_username=owner,
                owner_id=owner_id,
                app_id=app_id,
            )
        else:
            logger.warning("No GitHub token available — skipping GHCR pull secret creation. Image pull may fail for private registries.")

        # 0b. Pre-load image into Minikube.
        # Strategy:
        #   Phase 1 – Pull from GHCR on the host Docker daemon and load into Minikube
        #             (2 quick attempts; works when network / GHCR is reachable).
        #   Phase 2 – Local build fallback: re-clone the repo and build the image
        #             directly inside Minikube's Docker daemon using `minikube image build`.
        #             This fully bypasses GHCR and works even when the registry is
        #             unreachable (DNS failure, "denied", etc.).
        image_pull_policy = "Always"   # default: pull from registry
        image_loaded = False

        logger.info(f"Attempting to pre-load {ghcr_image} into Minikube via host Docker...")

        # ── Phase 1: docker login → docker pull → minikube image load ──────────────
        if token and owner and owner != "Unknown":
            logger.info(f"Logging host Docker into ghcr.io as {owner}...")
            login_code, _, login_err = await run_command(
                ["docker", "login", "ghcr.io", "-u", owner, "--password-stdin"],
                stdin_data=token,
            )
            if login_code == 0:
                logger.info("docker login ghcr.io succeeded.")
            else:
                logger.warning(
                    f"docker login ghcr.io failed ({login_err}). "
                    "Will attempt pull anyway, then fall back to local build."
                )
        else:
            logger.warning("No token/owner available — skipping docker login.")

        # Try pulling from GHCR (2 attempts, 30 s apart)
        pull_code = -1
        pull_err = ""
        for pull_attempt in range(2):
            pull_code, _, pull_err = await run_command(["docker", "pull", ghcr_image])
            if pull_code == 0:
                break
            logger.warning(
                f"[Image Pull] Attempt {pull_attempt + 1}/2 failed: {pull_err}. "
                + ("Retrying in 30 s..." if pull_attempt == 0 else "Switching to local build fallback.")
            )
            if pull_attempt == 0:
                await asyncio.sleep(30)

        if pull_code == 0:
            # Load the pulled image into Minikube (retry up to 3×)
            for load_attempt in range(3):
                load_code, _, load_err = await run_command(["minikube", "image", "load", ghcr_image])
                if load_code == 0:
                    image_loaded = True
                    image_pull_policy = "IfNotPresent"
                    logger.info(
                        f"Image {ghcr_image} pre-loaded into Minikube successfully "
                        f"(attempt {load_attempt + 1}). Using IfNotPresent pull policy."
                    )
                    await asyncio.sleep(3)
                    break
                logger.warning(f"[Image Load] Attempt {load_attempt + 1}/3 failed: {load_err}. Retrying...")
                await asyncio.sleep(5)
            if not image_loaded:
                logger.warning("minikube image load failed after 3 attempts — trying local build fallback.")

        # ── Phase 2: Local build fallback (when pull/load failed) ──────────────────
        if not image_loaded:
            logger.info(
                "[Local Build Fallback] GHCR pull unavailable. "
                "Cloning repo and building image inside Minikube's Docker daemon..."
            )
            build_tmp = None
            build_svc = None
            workspace = None
            try:
                import tempfile as _tempfile
                from app.services.repository import RepositoryService

                repo_url = f"https://github.com/{owner}/{repo}.git"
                build_tmp = _tempfile.mkdtemp(prefix="minikube_build_")
                build_svc = RepositoryService(base_temp_dir=build_tmp)
                workspace = build_svc.clone_repository(
                    repo_url,
                    branch="main",
                    token=token,
                    owner_id=task_id,
                )

                if not workspace:
                    # Try 'master' branch as fallback
                    workspace = build_svc.clone_repository(
                        repo_url,
                        branch="master",
                        token=token,
                        owner_id=task_id,
                    )

                if workspace and os.path.exists(os.path.join(workspace, "Dockerfile")):
                    logger.info(f"Building image {ghcr_image} with 'minikube image build'...")
                    build_code, build_out, build_err = await run_command(
                        ["minikube", "image", "build", "-t", ghcr_image, workspace]
                    )
                    if build_code == 0:
                        image_loaded = True
                        image_pull_policy = "IfNotPresent"
                        logger.info(
                            f"[Local Build Fallback] Successfully built {ghcr_image} "
                            "inside Minikube. Using IfNotPresent pull policy."
                        )
                    else:
                        logger.warning(
                            f"[Local Build Fallback] 'minikube image build' failed: {build_err}. "
                            "Will rely on imagePullSecret inside Minikube."
                        )
                else:
                    logger.warning(
                        "[Local Build Fallback] Could not clone repo or Dockerfile missing. "
                        "Will rely on imagePullSecret inside Minikube."
                    )
            except Exception as build_exc:
                logger.warning(
                    "[Local Build Fallback] Unexpected error ({}). Proceeding with imagePullSecret.",
                    type(build_exc).__name__,
                )
            finally:
                if build_tmp:
                    try:
                        if build_svc and workspace:
                            build_svc.cleanup_workspace(workspace, owner_id=task_id)
                        os.rmdir(build_tmp)
                    except Exception as cleanup_error:
                        logger.critical(
                            "[Local Build Fallback] Temporary workspace cleanup failed ({}).",
                            type(cleanup_error).__name__,
                        )
                        raise RuntimeError(
                            "Unable to clean the local build workspace."
                        ) from None

        # 1. Generate manifests
        task_manager.update_task(task_id, "creating_deployment")
        deployment_content = generate_deployment_yaml(
            repo_name_slug, ghcr_image, port,
            pull_secret_name=pull_secret_name,
            image_pull_policy=image_pull_policy,
            app_id=app_id,
            owner_id=owner_id,
        )
        
        task_manager.update_task(task_id, "creating_service")
        service_content = generate_service_yaml(
            repo_name_slug,
            port,
            app_id=app_id,
            owner_id=owner_id,
        )

        # Save manifests
        import tempfile
        base_k8s = os.environ.get("TEMP_K8S_DIR") or os.path.join(tempfile.gettempdir(), "auto_deploy_k8s")
        temp_dir = os.path.abspath(os.path.join(base_k8s, deployment_name))
        paths = save_yaml_files(repo_name_slug, deployment_content, service_content, temp_dir)

        
        # 2. Apply with create/replace semantics so an existing resource's
        # resourceVersion is checked by the API server.
        logger.info(f"Applying deployment manifest to Minikube...")
        await _apply_owned_manifest(
            paths["deployment_path"],
            "deployment",
            owner_id,
            app_id,
        )
            
        logger.info(f"Applying service manifest to Minikube...")
        await _apply_owned_manifest(
            paths["service_path"],
            "service",
            owner_id,
            app_id,
        )

            
        # 3. Wait for pods to be Running
        task_manager.update_task(task_id, "waiting_for_pods")
        status_res = await wait_for_pods(
            repo_name_slug,
            timeout=300,
            app_id=app_id,
            deployment_name=deployment_name,
        )
        
        if status_res["status"] != "success":
            error_msg = status_res.get("error", "Failed waiting for pods")
            # FIX-5: On CrashLoopBackOff, run one auto-fix attempt via AI then re-deploy.
            # This handles Dockerfile CMD syntax errors and similar container boot failures.
            crash_logs = status_res.get("crash_logs", "")
            deployment_status = status_res.get("deployment_status", "")
            if (
                deployment_status == "CrashLoopBackOff"
                and crash_logs
                and not repo_name.endswith("_retry")  # guard: don't retry a retry
            ):
                logger.warning(
                    f"[FIX-5] CrashLoopBackOff detected. Attempting AI-driven Dockerfile fix..."
                )
                try:
                    from app.services.ai_service import ai_service
                    from app.services.github_actions import github_actions_service

                    file_contexts = {}
                    if token:
                        current_df = await github_actions_service.get_file_content(owner, repo, "Dockerfile", token)
                        if current_df:
                            file_contexts["Dockerfile"] = current_df
                        current_reqs = await github_actions_service.get_file_content(owner, repo, "requirements.txt", token)
                        if current_reqs:
                            file_contexts["requirements.txt"] = current_reqs

                    pod_hint = "\nNote: Container crashed on startup (CrashLoopBackOff). Retain python:3.11-slim and existing WSGI module. Ensure all required packages (such as gunicorn, django) are installed via requirements.txt or pip in Dockerfile."

                    diagnosis_json = await ai_service.analyze_build_failure(
                        crash_logs, f"https://github.com/{owner}/{repo}",
                        file_contexts=file_contexts, context_hint=pod_hint
                    )
                    if diagnosis_json:
                        import json as _json
                        fix_data = _json.loads(diagnosis_json)
                        fix_actions = fix_data.get("actions", [])
                        if fix_actions and token:
                            applied = await github_actions_service.apply_auto_fix(
                                owner, repo, token, fix_actions
                            )
                            if applied:
                                logger.info("[FIX-5] CrashLoopBackOff auto-fix applied. Re-triggering pipeline monitor.")
                                task_manager.update_task(
                                    task_id, "building",
                                    message="Pod crash auto-fix applied. Waiting for new pipeline run..."
                                )
                                await asyncio.sleep(15)
                                asyncio.create_task(
                                    github_actions_service.monitor_workflow(
                                        f"https://github.com/{owner}/{repo}",
                                        token, task_id=task_id, is_retry=True
                                    )
                                )
                                return {"deployment_status": "retrying", "pod_name": "N/A"}
                except Exception as fix_err:
                    logger.warning(
                        "[FIX-5] CrashLoopBackOff auto-fix attempt failed ({}).",
                        type(fix_err).__name__,
                    )

            raise Exception(error_msg)
            
        pod_name = status_res["pod_name"]
        
        # 4. Retrieve application URL
        app_url = await get_application_url(repo_name_slug, service_name=service_name)
        if not app_url:
            raise Exception("Failed to retrieve service NodePort URL from Minikube")
            
        http_ok, http_detail = await verify_http(app_url)
        if not http_ok:
            raise Exception(f"Pod is Running but the application did not answer HTTP requests ({http_detail}).")
        logger.info(f"HTTP check passed for {app_url}: {http_detail}")

        # 5. Store deployment metadata and mark application live
        logger.info("Storing Minikube deployment metadata...")
        task_manager.update_task(
            task_id,
            "application_live",
            deployment_url=app_url,
            pod_name=pod_name,
            ghcr_image=ghcr_image,
            repo_name=repo_name
        )
        logger.info(f"Minikube deployment completed successfully! App Live: {app_url}")
        
        return {
            "deployment_status": "success",
            "pod_name": pod_name,
            "application_url": app_url
        }
        
    except Exception as err:
        logger.error(f"Minikube deployment failed: {err}")
        task_manager.update_task(task_id, "failed", message=str(err))
        return {
            "deployment_status": "failed",
            "error": str(err)
        }

async def deploy_to_minikube_bg(
    task_id: str,
    repo_name: str,
    ghcr_image: str,
    token: Optional[str] = None,
    app_id: Optional[str] = None,
    owner_id: Optional[str] = None,
):
    """Background wrapper task to deploy without blocking."""
    await deploy_to_minikube(
        task_id,
        repo_name,
        ghcr_image,
        token,
        app_id=app_id,
        owner_id=owner_id,
    )

class MinikubeDeploymentManager(BaseDeploymentManager):
    """
    Local development deployment manager targeting Minikube.
    Preserves existing development workflows using local Minikube and kubectl CLI.
    """

    async def deploy(
        self,
        task_id: str,
        repo_name: str,
        ghcr_image: str,
        token: Optional[str] = None,
        app_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        return await deploy_to_minikube(
            task_id,
            repo_name,
            ghcr_image,
            token,
            app_id=app_id,
            owner_id=owner_id,
        )

    async def delete_application(
        self,
        repo_name: str,
        app_id: Optional[str] = None,
        namespace: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> bool:
        if namespace is not None:
            raise ValueError("Minikube namespace overrides are not supported.")
        if not isinstance(app_id, str) or not app_id.strip():
            raise ValueError("A server-generated application ID is required for deletion.")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("A verified application owner is required for deletion.")
        await delete_previous_deployment(repo_name, app_id.strip(), owner_id.strip())
        await delete_owned_ghcr_pull_secret(owner_id.strip(), app_id.strip())
        return True

    async def check_readiness(self) -> tuple[bool, str]:
        return await check_kubernetes_readiness()

