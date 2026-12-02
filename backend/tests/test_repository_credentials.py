import base64
import io
import os
from pathlib import Path
import stat
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid

import pytest
from git import Repo
from loguru import logger

from app.services import repository as repository_module
from app.services.repository import RepositoryService


_TEST_TOKEN = "test-github-oauth-token-never-use-in-production"


def _create_repository(path: Path, readme: str = "initial\n", marker: str = "") -> Repo:
    path.parent.mkdir(parents=True, exist_ok=True)
    repo = Repo.init(path)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Repository credential test")
        config.set_value("user", "email", "repo-test@example.invalid")
    (path / "README.md").write_text(readme, encoding="utf-8")
    files = ["README.md"]
    if marker:
        (path / marker).write_text(marker, encoding="utf-8")
        files.append(marker)
    repo.index.add(files)
    repo.index.commit("Initial commit")
    repo.git.branch("-M", "main")
    return repo


def _parallel_local_clones(service, monkeypatch, sources, owner_ids):
    real_run = subprocess.run
    barrier = threading.Barrier(len(owner_ids))

    def clone_local_sources(command, **kwargs):
        command = list(command)
        if command[0] == "git" and "clone" in command:
            separator_index = command.index("--")
            source_url = command[separator_index + 1]
            command[separator_index + 1] = str(sources[source_url])
            barrier.wait(timeout=15)
        return real_run(command, **kwargs)

    monkeypatch.setattr(repository_module.subprocess, "run", clone_local_sources)
    source_urls = list(sources)
    if len(source_urls) == 1 and len(owner_ids) > 1:
        source_urls *= len(owner_ids)
    with ThreadPoolExecutor(max_workers=len(owner_ids)) as executor:
        futures = [
            executor.submit(
                service.clone_repository,
                source_url,
                token=None,
                owner_id=owner_id,
            )
            for source_url, owner_id in zip(source_urls, owner_ids)
        ]
        return [future.result(timeout=30) for future in futures]


def _capture_logs():
    output = io.StringIO()
    sink_id = logger.add(output, format="{message}")
    return output, sink_id


def test_clone_keeps_oauth_token_out_of_git_config_and_remote(tmp_path, monkeypatch):
    source_path = tmp_path / "source"
    source_repo = _create_repository(source_path)
    source_repo.close()
    real_run = subprocess.run
    captured = {}

    def clone_local_source(command, **kwargs):
        command = list(command)
        if command[0] != "git" or "clone" not in command:
            return real_run(command, **kwargs)
        separator_index = command.index("--")
        clone_url = command[separator_index + 1]
        captured["command_url"] = clone_url
        captured["command"] = command
        captured["env"] = dict(kwargs.get("env") or {})
        captured["timeout"] = kwargs.get("timeout")
        captured["auth_config"] = Path(
            captured["env"]["GIT_CONFIG_GLOBAL"]
        ).read_text(encoding="utf-8")
        captured["auth_config_mode"] = stat.S_IMODE(
            Path(captured["env"]["GIT_CONFIG_GLOBAL"]).stat().st_mode
        )
        captured["auth_directory_mode"] = stat.S_IMODE(
            Path(captured["env"]["GIT_CONFIG_GLOBAL"]).parent.stat().st_mode
        )
        command[separator_index + 1] = str(source_path)
        return real_run(command, **kwargs)

    service = RepositoryService(str(tmp_path / "workspaces"))
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "99")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "inherited-test-setting")
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.setattr(repository_module.subprocess, "run", clone_local_source)

    workspace = service.clone_repository(
        "https://github.com/example/private-repo.git",
        token=_TEST_TOKEN,
        owner_id="task-credential-clone",
    )

    assert workspace is not None
    assert captured["command_url"] == "https://github.com/example/private-repo.git"
    assert _TEST_TOKEN not in captured["command_url"]
    assert _TEST_TOKEN not in " ".join(captured["command"])
    assert captured["command"][-2:] == [str(source_path), workspace]
    assert 0 < captured["timeout"] <= 300
    environment = captured["env"]
    assert environment is not None
    assert "GIT_CONFIG_COUNT" not in environment
    assert "GIT_TRACE_CURL" not in environment
    assert _TEST_TOKEN not in repr(environment)
    auth_config_path = Path(environment["GIT_CONFIG_GLOBAL"])
    auth_config = captured["auth_config"]
    expected_header = "Authorization: Basic " + base64.b64encode(
        f"{_TEST_TOKEN}:".encode("utf-8")
    ).decode("ascii")
    assert expected_header in auth_config
    if os.name != "nt":
        assert captured["auth_config_mode"] == 0o600
        assert captured["auth_directory_mode"] == 0o700
    assert not auth_config_path.parent.exists()

    cloned_repo = Repo(workspace)
    assert cloned_repo.remote("origin").url == captured["command_url"]
    config_text = Path(workspace, ".git", "config").read_text(encoding="utf-8")
    assert _TEST_TOKEN not in config_text
    assert "extraHeader" not in config_text
    cloned_repo.close()


@pytest.mark.parametrize(
    "failure_type",
    [RuntimeError, subprocess.TimeoutExpired],
)
def test_clone_failure_removes_partial_workspace_and_redacts_logs(
    tmp_path,
    monkeypatch,
    failure_type,
):
    service = RepositoryService(str(tmp_path / "workspaces"))
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)
    real_run = subprocess.run
    captured = {}
    output, sink_id = _capture_logs()

    def fail_after_partial_clone(command, **kwargs):
        if command[0] != "git" or "clone" not in command:
            return real_run(command, **kwargs)
        captured_path = kwargs["env"]["GIT_CONFIG_GLOBAL"]
        captured["auth_config_path"] = Path(captured_path)
        assert captured["auth_config_path"].is_file()
        target_dir = command[-1]
        Path(target_dir, ".git").mkdir(parents=True, exist_ok=True)
        if failure_type is subprocess.TimeoutExpired:
            raise failure_type(
                command,
                kwargs["timeout"],
                stderr=f"clone timed out: {_TEST_TOKEN}",
            )
        raise failure_type(f"clone failed: {_TEST_TOKEN}")

    monkeypatch.setattr(
        repository_module.subprocess,
        "run",
        fail_after_partial_clone,
    )
    try:
        result = service.clone_repository(
            "https://github.com/example/private-repo.git",
            token=_TEST_TOKEN,
            owner_id="task-failed-clone",
        )
    finally:
        logger.remove(sink_id)

    assert result is None
    assert not list(Path(service.base_temp_dir).iterdir())
    assert _TEST_TOKEN not in output.getvalue()
    assert not captured["auth_config_path"].parent.exists()


def test_failed_clone_reports_cleanup_failure_without_credentials(tmp_path, monkeypatch):
    service = RepositoryService(str(tmp_path / "workspaces"))
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)
    real_run = subprocess.run

    def fail_after_partial_clone(command, **kwargs):
        if command[0] != "git" or "clone" not in command:
            return real_run(command, **kwargs)
        target_dir = command[-1]
        Path(target_dir, ".git").mkdir(parents=True, exist_ok=True)
        raise RuntimeError(_TEST_TOKEN)

    monkeypatch.setattr(
        repository_module.subprocess,
        "run",
        fail_after_partial_clone,
    )

    def fail_cleanup(_path):
        raise OSError(_TEST_TOKEN)

    monkeypatch.setattr(service, "_rmtree", fail_cleanup)

    with pytest.raises(RuntimeError) as error:
        service.clone_repository(
            "https://github.com/example/private-repo.git",
            token=_TEST_TOKEN,
            owner_id="task-cleanup-failure-clone",
        )

    assert _TEST_TOKEN not in str(error.value)


def test_push_sanitizes_legacy_remote_and_uses_transient_auth(tmp_path, monkeypatch):
    repo_path = tmp_path / "working-copy"
    repo = _create_repository(repo_path)
    repo.create_remote(
        "origin",
        f"https://{_TEST_TOKEN}@github.com/example/private-repo.git",
    )
    (repo_path / "README.md").write_text("updated\n", encoding="utf-8")
    repo.close()

    captured = {}
    real_run = subprocess.run

    def successful_push(command, **kwargs):
        if command[0] != "git":
            return real_run(command, **kwargs)
        captured["environment"] = dict(kwargs.get("env") or {})
        captured["command"] = list(command)
        captured["timeout"] = kwargs.get("timeout")
        captured["auth_config_path"] = Path(
            kwargs["env"]["GIT_CONFIG_GLOBAL"]
        )
        assert captured["auth_config_path"].is_file()
        captured["auth_config"] = captured["auth_config_path"].read_text(
            encoding="utf-8"
        )
        captured["stdio_is_suppressed"] = all(
            kwargs.get(stream) == subprocess.DEVNULL
            for stream in ("stdin", "stdout", "stderr")
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(repository_module.subprocess, "run", successful_push)
    service = RepositoryService(str(tmp_path / "workspaces"))
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)

    result = service.push_changes(str(repo_path), token=_TEST_TOKEN)

    assert result is not None
    assert captured["command"] == ["git", "push", "origin"]
    assert captured["timeout"] == 300
    assert captured["stdio_is_suppressed"]
    assert captured["environment"] is not None
    assert _TEST_TOKEN not in repr(captured["environment"])
    expected_header = "Authorization: Basic " + base64.b64encode(
        f"{_TEST_TOKEN}:".encode("utf-8")
    ).decode("ascii")
    assert expected_header in captured["auth_config"]
    assert not captured["auth_config_path"].parent.exists()
    updated_repo = Repo(repo_path)
    assert updated_repo.remote("origin").url == "https://github.com/example/private-repo.git"
    config_text = (repo_path / ".git" / "config").read_text(encoding="utf-8")
    assert _TEST_TOKEN not in config_text
    assert "extraHeader" not in config_text
    updated_repo.close()


def test_push_sanitizes_legacy_remote_when_there_are_no_changes(tmp_path):
    repo_path = tmp_path / "working-copy"
    repo = _create_repository(repo_path)
    repo.create_remote(
        "origin",
        f"https://{_TEST_TOKEN}@github.com/example/private-repo.git",
    )
    expected_sha = repo.head.commit.hexsha
    repo.close()

    service = RepositoryService(str(tmp_path / "workspaces"))
    result = service.push_changes(str(repo_path), token=_TEST_TOKEN)

    assert result == expected_sha
    updated_repo = Repo(repo_path)
    assert updated_repo.remote("origin").url == "https://github.com/example/private-repo.git"
    config_text = (repo_path / ".git" / "config").read_text(encoding="utf-8")
    assert _TEST_TOKEN not in config_text
    updated_repo.close()


def test_failed_push_does_not_log_token_or_keep_it_in_remote(tmp_path, monkeypatch):
    repo_path = tmp_path / "working-copy"
    repo = _create_repository(repo_path)
    repo.create_remote(
        "origin",
        f"https://{_TEST_TOKEN}@github.com/example/private-repo.git",
    )
    (repo_path / "README.md").write_text("updated\n", encoding="utf-8")
    repo.close()
    real_run = subprocess.run

    def failed_push(command, **kwargs):
        if command[0] != "git":
            return real_run(command, **kwargs)
        raise subprocess.CalledProcessError(
            1,
            command,
            stderr=f"remote failure: {_TEST_TOKEN}",
        )

    monkeypatch.setattr(repository_module.subprocess, "run", failed_push)
    service = RepositoryService(str(tmp_path / "workspaces"))
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)
    output, sink_id = _capture_logs()
    try:
        result = service.push_changes(str(repo_path), token=_TEST_TOKEN)
    finally:
        logger.remove(sink_id)

    assert result is None
    assert _TEST_TOKEN not in output.getvalue()
    updated_repo = Repo(repo_path)
    assert _TEST_TOKEN not in updated_repo.remote("origin").url
    updated_repo.close()


def test_workspace_cleanup_failure_is_explicit(tmp_path, monkeypatch):
    service = RepositoryService(str(tmp_path / "workspaces"))
    owner_id = "task-cleanup-failure"
    workspace = Path(service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
    workspace.mkdir()
    (workspace / ".git").mkdir()
    service._write_workspace_owner(str(workspace), owner_id)

    def fail_cleanup(_path):
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(service, "_rmtree", fail_cleanup)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        service.cleanup_workspace(str(workspace), owner_id=owner_id)


def test_concurrent_same_basename_clones_keep_analysis_isolated(
    tmp_path,
    monkeypatch,
):
    first_source = tmp_path / "first" / "shared-repo"
    second_source = tmp_path / "second" / "shared-repo"
    first_repo = _create_repository(first_source, "first repository\n", "first.py")
    second_repo = _create_repository(second_source, "second repository\n", "second.js")
    first_repo.close()
    second_repo.close()
    sources = {
        "https://github.com/first/shared-repo.git": first_source,
        "https://github.com/second/shared-repo.git": second_source,
    }
    service = RepositoryService(str(tmp_path / "workspaces"))
    workspaces = _parallel_local_clones(
        service,
        monkeypatch,
        sources,
        ["task-first", "task-second"],
    )

    assert all(workspaces)
    first_workspace, second_workspace = map(Path, workspaces)
    assert first_workspace != second_workspace
    assert (first_workspace / "README.md").read_text(encoding="utf-8") == "first repository\n"
    assert (second_workspace / "README.md").read_text(encoding="utf-8") == "second repository\n"

    from app.services.analysis import AnalysisEngine

    first_findings = AnalysisEngine().analyze_directory(str(first_workspace))
    second_findings = AnalysisEngine().analyze_directory(str(second_workspace))
    assert "first.py" in first_findings["file_index"]["all_files"]
    assert "second.py" not in first_findings["file_index"]["all_files"]
    assert "second.js" in second_findings["file_index"]["all_files"]
    assert "first.py" not in second_findings["file_index"]["all_files"]

    service.cleanup_workspace(str(first_workspace), owner_id="task-first")
    assert not first_workspace.exists()
    assert second_workspace.is_dir()
    assert (second_workspace / "README.md").read_text(encoding="utf-8") == "second repository\n"
    service.cleanup_workspace(str(second_workspace), owner_id="task-second")


def test_concurrent_clones_of_same_repository_are_independent(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "source" / "same-repo"
    source_repo = _create_repository(source)
    source_repo.close()
    source_url = "https://github.com/example/same-repo.git"
    service = RepositoryService(str(tmp_path / "workspaces"))
    workspaces = _parallel_local_clones(
        service,
        monkeypatch,
        {source_url: source},
        ["task-one", "task-two"],
    )

    first_workspace, second_workspace = map(Path, workspaces)
    assert first_workspace != second_workspace
    assert first_workspace.is_dir()
    assert second_workspace.is_dir()
    assert Repo(first_workspace).remote("origin").url == source_url
    assert Repo(second_workspace).remote("origin").url == source_url

    service.cleanup_workspace(str(first_workspace), owner_id="task-one")
    assert not first_workspace.exists()
    assert second_workspace.is_dir()
    service.cleanup_workspace(str(second_workspace), owner_id="task-two")


def test_workspace_cleanup_rejects_another_owner_and_path_traversal(tmp_path):
    service = RepositoryService(str(tmp_path / "workspaces"))
    owner_id = "task-owner"
    workspace = Path(service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
    workspace.mkdir()
    (workspace / ".git").mkdir()
    service._write_workspace_owner(str(workspace), owner_id)

    with pytest.raises(PermissionError):
        service.cleanup_workspace(str(workspace), owner_id="different-task")
    assert workspace.is_dir()

    traversal = os.path.join(service.base_temp_dir, "..", "outside")
    with pytest.raises(ValueError):
        service.cleanup_workspace(traversal, owner_id=owner_id)
    assert workspace.is_dir()

    with pytest.raises(PermissionError):
        service.push_changes(str(workspace), owner_id="different-task")
    assert workspace.is_dir()

def test_workspace_recovery_uses_owner_marker_not_repository_name(tmp_path):
    root = tmp_path / "workspaces"
    original_service = RepositoryService(str(root))
    owner_id = "task-recovery"
    workspace = Path(original_service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
    workspace.mkdir()
    (workspace / ".git").mkdir()
    original_service._write_workspace_owner(str(workspace), owner_id)

    restarted_service = RepositoryService(str(root))
    assert restarted_service.find_workspace_for_owner(owner_id) == str(workspace)
    assert restarted_service.find_workspace_for_owner("different-task") is None


def test_workspace_recovery_fails_closed_when_owner_has_multiple_workspaces(tmp_path):
    service = RepositoryService(str(tmp_path / "workspaces"))
    owner_id = "task-ambiguous"
    for _ in range(2):
        workspace = Path(service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
        workspace.mkdir()
        (workspace / ".git").mkdir()
        service._write_workspace_owner(str(workspace), owner_id)

    assert service.find_workspace_for_owner(owner_id) is None


def test_concurrent_cleanup_is_safe_and_idempotent(tmp_path):
    service = RepositoryService(str(tmp_path / "workspaces"))
    workspace = Path(service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
    workspace.mkdir()
    (workspace / ".git").mkdir()
    service._write_workspace_owner(str(workspace), "task-cleanup")

    with ThreadPoolExecutor(max_workers=2) as executor:
        cleanups = [
            executor.submit(
                service.cleanup_workspace,
                str(workspace),
                owner_id="task-cleanup",
            )
            for _ in range(2)
        ]
        for cleanup in cleanups:
            cleanup.result(timeout=10)

    assert not workspace.exists()


def test_workspace_cleanup_rejects_symlink_escape_when_supported(tmp_path):
    service = RepositoryService(str(tmp_path / "workspaces"))
    outside = tmp_path / "outside"
    outside.mkdir()
    link = Path(service.base_temp_dir) / ("workspace-" + uuid.uuid4().hex)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable on this platform.")

    with pytest.raises(ValueError):
        service.cleanup_workspace(str(link), owner_id="task-owner")
    assert outside.is_dir()


def test_push_uses_the_owned_workspace_and_its_remote(tmp_path, monkeypatch):
    first_source = tmp_path / "first" / "same-name"
    second_source = tmp_path / "second" / "same-name"
    first_repo = _create_repository(first_source)
    second_repo = _create_repository(second_source)
    first_repo.close()
    second_repo.close()
    sources = {
        "https://github.com/first/same-name.git": first_source,
        "https://github.com/second/same-name.git": second_source,
    }
    service = RepositoryService(str(tmp_path / "workspaces"))
    workspaces = _parallel_local_clones(
        service,
        monkeypatch,
        sources,
        ["task-first-push", "task-second-push"],
    )
    expected_repositories = {}
    for workspace in workspaces:
        repo = Repo(workspace)
        with repo.config_writer() as config:
            config.set_value("user", "name", "Repository credential test")
            config.set_value("user", "email", "repo-test@example.invalid")
        (Path(workspace) / "generated.txt").write_text(workspace, encoding="utf-8")
        expected_repositories[workspace] = repo.remote("origin").url
        repo.close()

    pushed = []
    real_run = subprocess.run

    def successful_push(command, **kwargs):
        command = list(command)
        if command[0] == "git" and command[1:] == ["push", "origin"]:
            cwd = kwargs["cwd"]
            repo = Repo(cwd)
            pushed.append((cwd, repo.remote("origin").url))
            repo.close()
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(repository_module.subprocess, "run", successful_push)
    monkeypatch.setattr(service, "_dns_override", lambda _host: None)
    for workspace, owner_id in zip(
        workspaces,
        ["task-first-push", "task-second-push"],
    ):
        assert service.push_changes(
            workspace,
            owner_id=owner_id,
        )

    assert pushed == [
        (workspace, expected_repositories[workspace])
        for workspace in workspaces
    ]
