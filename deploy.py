#!/usr/bin/env python3
"""
Unified deployment script for beta/dev environments.

Usage:
    Interactive:  python deploy.py
    CLI:          python deploy.py --env nova1 --services web_app,react --branch feature-x
    Dry-run:      python deploy.py --env nova1 --services drogon --dry-run

Supports: web_app (PHP), react_web_app, django_app, drogon (celery workers)
"""

import argparse
import getpass
import os
import shlex
import sys
import time
from pathlib import Path

import paramiko
import yaml

# ─── Constants ───────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.yaml"
SERVICES = ["web_app", "react", "django", "drogon"]


# ─── Utilities ───────────────────────────────────────────────────────────────

def git_credential_env(config):
    """Build a shell prefix that sets up git credentials via GIT_ASKPASS.

    Returns a string that creates a temp askpass script and sets env vars,
    or empty string if no credentials configured.
    """
    creds = config.get("git_credentials", {})
    username = creds.get("username", "")
    password = creds.get("password", "")
    if not username or not password:
        return ""
    # Use environment-based auth: set GIT_ASKPASS to a script that returns creds
    return (
        f'export GIT_TERMINAL_PROMPT=0 && '
        f'export GIT_ASKPASS=/tmp/.git_askpass.sh && '
        f'printf "#!/bin/sh\\ncase \\"$1\\" in\\n*sername*) echo \\"{username}\\";;\\n*assword*) echo \\"{password}\\";;\\nesac\\n" > /tmp/.git_askpass.sh && '
        f'chmod +x /tmp/.git_askpass.sh && '
    )


def git_cmd_with_creds(config, git_subcmd):
    """Wrap a git subcommand (pull, fetch, etc.) with credentials if configured.

    Uses GIT_ASKPASS approach which works reliably in all shell contexts.
    Returns the full command prefix + git command.
    """
    creds = config.get("git_credentials", {})
    username = creds.get("username", "")
    password = creds.get("password", "")
    if username and password:
        # Inline: set up askpass then run git
        askpass_setup = (
            f'GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/tmp/.git_askpass.sh '
            f'git {git_subcmd}'
        )
        return askpass_setup
    return f"git {git_subcmd}"


def setup_git_creds_cmd(config):
    """Return a shell command that creates the askpass helper script.
    Call this once before any git operations on a server.
    Returns empty string if no credentials configured.
    """
    creds = config.get("git_credentials", {})
    username = creds.get("username", "")
    password = creds.get("password", "")
    if not username or not password:
        return ""
    return (
        f'printf \'#!/bin/sh\\ncase "$1" in\\n*sername*) echo "{username}";;\\n'
        f'*assword*) echo "{password}";;\\nesac\\n\' > /tmp/.git_askpass.sh && '
        f'chmod +x /tmp/.git_askpass.sh'
    )


# ─── Git Conflict Handler ────────────────────────────────────────────────────

def handle_git_conflict(exec_fn, repo_path, branch, git_pull_cmd, stderr_output):
    """Handle git checkout/pull failures due to local changes.

    Detects 'local changes would be overwritten' errors and offers:
    1. Force checkout (discard local changes)
    2. Stash → checkout → pull → optionally stash pop (all or select files)
    3. Abort (skip this service)

    Returns: (handled: bool, aborted: bool)
      - handled=True means we dealt with it (either resolved or user aborted)
      - aborted=True means user chose to skip
    """
    # Check if this is a "local changes would be overwritten" error
    if "local changes" not in stderr_output and "overwritten" not in stderr_output:
        return False, False

    # Parse conflicting files from the error output
    files = []
    capture = False
    for line in stderr_output.splitlines():
        stripped = line.strip()
        if "following files would be overwritten" in line:
            capture = True
            continue
        if capture:
            if stripped.startswith("Please commit") or stripped == "Aborting" or stripped == "":
                capture = False
            elif stripped:
                files.append(stripped)

    print(f"\n{Colors.YELLOW}{'─' * 50}")
    print(f"  Git conflict: local changes block checkout")
    print(f"{'─' * 50}{Colors.END}")
    if files:
        print(f"  Conflicting files:")
        for i, f in enumerate(files, 1):
            print(f"    {i}) {f}")
    print()
    print(f"  Options:")
    print(f"    1) Force checkout (discard local changes)")
    print(f"    2) Stash → checkout → pull (preserve changes)")
    print(f"    3) Abort (skip this service)")

    while True:
        choice = input(f"\n  Choose (1/2/3): ").strip()
        if choice in ("1", "2", "3"):
            break
        print("  Invalid choice, try again.")

    if choice == "3":
        log_warn("Aborted by user")
        return True, True

    if choice == "1":
        # Force checkout - discards local changes
        log("Force checking out (discarding local changes)...")
        force_cmd = (
            f"cd {repo_path} && "
            f"git checkout -f {branch} && "
            f"{git_pull_cmd}"
        )
        exit_code, _, _ = exec_fn(force_cmd)
        if exit_code != 0:
            log_error("Force checkout failed")
            return True, True
        log_success("Force checkout successful")
        return True, False

    if choice == "2":
        # Stash → checkout → pull
        log("Stashing local changes...")
        stash_cmd = (
            f"cd {repo_path} && "
            f"git stash && "
            f"git checkout {branch} && "
            f"{git_pull_cmd}"
        )
        exit_code, _, _ = exec_fn(stash_cmd)
        if exit_code != 0:
            log_error("Stash + checkout failed")
            return True, True

        log_success("Stash + checkout + pull successful")

        # Ask about stash pop
        print(f"\n  Stash pop options:")
        print(f"    1) Pop all stashed changes")
        print(f"    2) Pop only selected files")
        print(f"    3) Don't pop (leave stashed)")

        while True:
            pop_choice = input(f"\n  Choose (1/2/3): ").strip()
            if pop_choice in ("1", "2", "3"):
                break
            print("  Invalid choice, try again.")

        if pop_choice == "1":
            log("Popping all stashed changes...")
            exit_code, _, stderr = exec_fn(f"cd {repo_path} && git stash pop")
            if exit_code != 0:
                log_warn("Stash pop had conflicts — resolve manually later")
            else:
                log_success("Stash popped successfully")

        elif pop_choice == "2":
            # Show stashed files and let user pick
            log("Getting stashed file list...")
            exit_code, stash_files_output, _ = exec_fn(
                f"cd {repo_path} && git stash show --name-only",
                stream_output=False,
            )
            stash_files = [f.strip() for f in stash_files_output.splitlines() if f.strip()]

            if not stash_files:
                log_warn("No files found in stash")
            else:
                print(f"\n  Stashed files:")
                for i, f in enumerate(stash_files, 1):
                    print(f"    {i}) {f}")

                file_input = input(
                    f"\n  Select files to restore (comma-separated numbers, e.g. 1,3): "
                ).strip()

                try:
                    indices = [int(x.strip()) for x in file_input.split(",")]
                    selected_files = [stash_files[i - 1] for i in indices]
                except (ValueError, IndexError):
                    log_error("Invalid selection, skipping stash pop")
                    return True, False

                # Restore selected files from stash
                files_str = " ".join(f'"{f}"' for f in selected_files)
                restore_cmd = (
                    f"cd {repo_path} && "
                    f"git checkout stash@{{0}} -- {files_str} && "
                    f"git stash drop"
                )
                log(f"Restoring {len(selected_files)} file(s) from stash...")
                exit_code, _, _ = exec_fn(restore_cmd)
                if exit_code != 0:
                    log_warn("Partial stash restore may have failed — check manually")
                else:
                    log_success("Selected files restored from stash")

        else:
            log("Leaving changes in stash (use 'git stash pop' later)")

        return True, False

    return False, False


# ─── Utilities ───────────────────────────────────────────────────────────────

class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    END = "\033[0m"


def log(msg, color=Colors.CYAN):
    print(f"{color}[deploy]{Colors.END} {msg}")


def log_success(msg):
    log(msg, Colors.GREEN)


def log_warn(msg):
    log(msg, Colors.YELLOW)


def log_error(msg):
    log(msg, Colors.RED)


def log_header(msg):
    print(f"\n{Colors.BOLD}{Colors.HEADER}{'═' * 60}")
    print(f"  {msg}")
    print(f"{'═' * 60}{Colors.END}\n")


# ─── Config Loading ──────────────────────────────────────────────────────────

def load_config():
    if not CONFIG_PATH.exists():
        log_error(f"Config not found at {CONFIG_PATH}")
        log_error("Copy config.example.yaml to config.yaml and fill in your details.")
        sys.exit(1)

    with open(CONFIG_PATH, "r") as f:
        return yaml.safe_load(f)


# ─── SSH Connection ──────────────────────────────────────────────────────────

def confirm_host(host, user, label="server"):
    """Confirm IP before connecting. Returns the (possibly updated) host, or None to abort."""
    while True:
        confirm = input(
            f"\n  Confirm {label}: {Colors.BOLD}{user}@{host}{Colors.END} — correct? (Y/n/new IP): "
        ).strip()
        if confirm == "" or confirm.lower() == "y":
            return host
        elif confirm.lower() == "n":
            log_warn("Connection aborted by user.")
            return None
        else:
            # User typed an alternative IP
            host = confirm
            log(f"Using alternate IP: {host}")
            return host


class SSHManager:
    """Manages SSH connections to gateway and internal servers."""

    def __init__(self, gateway_config, sudo_prefix="sudo"):
        self.host = gateway_config["host"]
        self.user = gateway_config["user"]
        self.password = gateway_config.get("password", "")
        self.sudo_prefix = sudo_prefix
        self.client = None

    def connect(self, label="server"):
        """Connect to the server after confirming IP with user."""
        # Confirm IP with user before connecting
        confirmed_host = confirm_host(self.host, self.user, label=label)
        if confirmed_host is None:
            raise RuntimeError("Connection aborted by user")
        self.host = confirmed_host

        if not self.password or self.password == "CHANGE_ME":
            self.password = getpass.getpass(
                f"Password for {self.user}@{self.host}: "
            )

        log(f"Connecting to {self.user}@{self.host}...")
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        try:
            # Try key-based auth first
            self.client.connect(
                self.host,
                username=self.user,
                password=self.password,
                timeout=15,
                look_for_keys=True,
                allow_agent=True,
            )
            log_success(f"Connected to {self.host}")
        except Exception as e:
            log_error(f"Failed to connect to {self.host}: {e}")
            raise

    def exec_cmd(self, cmd, timeout=120, stream_output=True):
        """Execute a command on the gateway. Returns (exit_code, stdout, stderr)."""
        if not self.client:
            raise RuntimeError("Not connected")

        log(f"  $ {cmd[:120]}{'...' if len(cmd) > 120 else ''}")
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)

        output_lines = []
        error_lines = []

        if stream_output:
            for line in stdout:
                line = line.rstrip()
                output_lines.append(line)
                print(f"    {line}")
            for line in stderr:
                line = line.rstrip()
                error_lines.append(line)
                # stderr isn't always errors (git uses it for progress)
                print(f"    {Colors.YELLOW}{line}{Colors.END}")
        else:
            output_lines = stdout.read().decode().splitlines()
            error_lines = stderr.read().decode().splitlines()

        exit_code = stdout.channel.recv_exit_status()
        return exit_code, "\n".join(output_lines), "\n".join(error_lines)

    def exec_on_internal(self, ssh_alias, cmd, timeout=120, stream_output=True):
        """Execute a command on an internal server via the gateway (jump host)."""
        # The gateway has SSH keys to internal servers
        full_cmd = f'ssh -o StrictHostKeyChecking=no {ssh_alias} "{cmd}"'
        return self.exec_cmd(full_cmd, timeout=timeout, stream_output=stream_output)

    def exec_sudo(self, cmd, **kwargs):
        """Execute with sudo prefix if needed."""
        if self.sudo_prefix:
            cmd = f"{self.sudo_prefix} {cmd}"
        return self.exec_cmd(cmd, **kwargs)

    def close(self):
        if self.client:
            self.client.close()
            self.client = None


# ─── Deployment Functions ────────────────────────────────────────────────────

def deploy_web_app(ssh: SSHManager, config: dict, branch: str, dry_run: bool):
    """Deploy web_app (PHP) - git pull + rsync only changed files to /System/.

    Replicates the exact flow from the original get_latest_system.py:
    1. git checkout master && pull, git checkout <branch> && pull
    2. git diff --name-only master <branch> → temp file
    3. sed: strip 'System/' prefix, remove dotfile lines
    4. Build parent folder hierarchy for rsync include list
    5. rsync --dry-run first (shown to user), then actual rsync
    6. Only changed files are synced (--include-from + --exclude='*')
    """
    log_header("Deploying web_app (PHP)")

    repo_path = config["repo_path"]
    rsync_from = config["rsync_from"]
    rsync_to = config["rsync_to"]
    rsync_exclude = config["rsync_exclude_file"]
    date_str = time.strftime("%Y-%m-%d")
    rsync_log = f"/var/log/system_TR_rsync_{date_str}.log"
    git_pull_log = f"/var/log/system_TR_git_pull_{date_str}.log"
    rsync_include_temp = "/repos/changed_files_temp.txt"
    rsync_include_file = "/repos/changed_files.txt"

    # Set up git credential helper on server
    creds_setup = setup_git_creds_cmd(config)
    if creds_setup:
        ssh.exec_cmd(creds_setup, stream_output=False)

    # Step 1: Git checkout master, pull, checkout branch, pull
    git_pull = git_cmd_with_creds(config, "pull")
    git_cmd = (
        f"cd {repo_path} && "
        f"echo '##################### Pulling the latest changes into git repo ###################################' && "
        f"git checkout master && {git_pull} && "
        f"git checkout {branch} && {git_pull} && "
        f"echo '#################### Got latest changes into git repo ################################'"
    )
    exit_code, stdout, stderr = ssh.exec_cmd(git_cmd)
    if exit_code != 0:
        combined_output = f"{stdout}\n{stderr}"
        handled, aborted = handle_git_conflict(
            ssh.exec_cmd, repo_path, branch, git_pull, combined_output
        )
        if not handled:
            log_error("Git pull failed for web_app")
            return False
        if aborted:
            return False

    # Step 2: git diff --name-only → temp file (exactly like the original script)
    log(f"Files changed between master and {branch}:")
    diff_cmd = (
        f'cd {repo_path} && '
        f'echo "############### Modified/New files between master and {branch} ################" | tee -a {git_pull_log} && '
        f'git diff --name-only master {branch} | tee -a {git_pull_log} {rsync_include_temp} && '
        f'echo "############### Modified/New files between master and {branch} ################" | tee -a {git_pull_log}'
    )
    exit_code, diff_output, _ = ssh.exec_cmd(diff_cmd)

    if not diff_output.strip() or diff_output.strip().startswith("###############") and diff_output.strip().endswith("################"):
        log_warn("No file changes detected between master and branch")
        ssh.exec_cmd(f"rm -f {rsync_include_temp}", stream_output=False)
        return True

    # Step 3: sed - strip 'System/' prefix and remove dotfile lines
    # Original: sed -i 's/^System\///g;/^\./d' changed_files_temp.txt
    ssh.exec_cmd(
        rf"""sed -i 's/^System\///g;/^\./d' {rsync_include_temp}""",
        stream_output=False,
    )

    # Step 4: Build parent folder hierarchy for include list
    # Original script reads temp file, builds folder paths, writes final include file
    build_include_cmd = f"""python3 -c "
import sys
with open('{rsync_include_temp}', 'r') as f:
    include_list = f.readlines()
    include_folder_list = []
    for line in include_list:
        idx = line.find('/')
        while idx != -1:
            if line[:idx+1] not in include_folder_list:
                include_folder_list.append(line[:idx+1])
            idx = line.find('/', idx+1)
with open('{rsync_include_file}', 'w') as f:
    folders = chr(10).join(include_folder_list)
    f.write(folders + chr(10))
    f.writelines(include_list)
"
"""
    ssh.exec_cmd(build_include_cmd, stream_output=False)

    # Show the include file contents
    log("Files that will be rsynced:")
    ssh.exec_cmd(f"cat {rsync_include_file}")

    # Step 5: rsync dry-run first (always, so user sees what will be synced)
    log("Showing rsync dry-run...")
    rsync_dry_cmd = (
        f'rsync --dry-run -avz '
        f'--log-file="{rsync_log}" '
        f'--exclude-from="{rsync_exclude}" '
        f'--include-from="{rsync_include_file}" '
        f'--exclude="*" '
        f'{rsync_from} {rsync_to}'
    )
    ssh.exec_cmd(rsync_dry_cmd)

    if dry_run:
        log_warn("Dry run complete. No files were actually synced.")
        ssh.exec_cmd(f"rm -f {rsync_include_temp} {rsync_include_file}", stream_output=False)
        return True

    # Step 6: Actual rsync (only changed files via include-from + exclude='*')
    log("Running actual rsync...")
    rsync_cmd = (
        f'rsync -avz '
        f'--log-file="{rsync_log}" '
        f'--exclude-from="{rsync_exclude}" '
        f'--include-from="{rsync_include_file}" '
        f'--exclude="*" '
        f'{rsync_from} {rsync_to}'
    )
    exit_code, _, _ = ssh.exec_cmd(rsync_cmd)

    if exit_code == 0:
        log_success("web_app deployed successfully")
    else:
        log_error("rsync failed")
        ssh.exec_cmd(f"rm -f {rsync_include_temp} {rsync_include_file}", stream_output=False)
        return False

    # Step 7: Cleanup temp files (exactly like original)
    ssh.exec_cmd(f"rm -f {rsync_include_temp} {rsync_include_file}", stream_output=False)
    return True


def deploy_drogon(ssh: SSHManager, config: dict, branch: str, dry_run: bool):
    """Deploy Drogon - git pull, rsync full drogon/ folder, push to drogon server, restart celery.

    Replicates the exact flow from the original get_latest_git.sh (option 2):
    1. git checkout master && pull, git checkout <branch> && pull
    2. git diff --name-only master <branch> (show only, no include-file filtering)
    3. rsync full drogon/ folder to /drogon/ (NO --exclude-from, NO --include-from)
    4. drogon_push.sh /drogon → rsyncs /drogon/ to remote drogon server (with --delete)
    5. Restart celeryd on drogon server

    NOTE: Unlike web_app, drogon does NOT use include-file filtering.
    The original bash script has no rsync_exclude_file for the jobs/drogon option.
    It syncs the entire drogon/ folder.
    """
    log_header("Deploying Drogon (Celery Workers)")

    repo_path = config["repo_path"]
    rsync_from = config["rsync_from"]
    rsync_to = config["rsync_to"]
    push_script = config["push_script"]
    drogon_ssh = config["drogon_ssh_alias"]
    restart_cmd = config["restart_cmd"]
    date_str = time.strftime("%Y-%m-%d")
    rsync_log = f"/var/log/jobs_TR_rsync_{date_str}.log"
    git_pull_log = f"/var/log/jobs_TR_git_pull_{date_str}.log"

    # Set up git credential helper on server
    creds_setup = setup_git_creds_cmd(config)
    if creds_setup:
        ssh.exec_cmd(creds_setup, stream_output=False)

    # Step 1: Git checkout master, pull, checkout branch, pull
    git_pull = git_cmd_with_creds(config, "pull")
    git_cmd = (
        f"cd {repo_path} && "
        f"echo '##################### Pulling the latest changes into git repo ###################################' && "
        f"git checkout master && {git_pull} && "
        f"git checkout {branch} && {git_pull} && "
        f"echo '#################### Got latest changes into git repo ################################'"
    )
    exit_code, stdout, stderr = ssh.exec_cmd(git_cmd)
    if exit_code != 0:
        combined_output = f"{stdout}\n{stderr}"
        handled, aborted = handle_git_conflict(
            ssh.exec_cmd, repo_path, branch, git_pull, combined_output
        )
        if not handled:
            log_error("Git pull failed for drogon (jobs repo)")
            return False
        if aborted:
            return False

    # Step 2: Show diff (logged to git_pull_log, same as original)
    log(f"Files changed between master and {branch}:")
    diff_cmd = (
        f'cd {repo_path} && '
        f'echo "############### Modified/New files between master and {branch} ################" | tee -a {git_pull_log} && '
        f'git diff --name-only master {branch} | tee -a {git_pull_log} && '
        f'echo "############### Modified/New files between master and {branch} ################" | tee -a {git_pull_log}'
    )
    ssh.exec_cmd(diff_cmd)

    # Check for sensitive files in the diff that need confirmation
    exit_code, diff_files, _ = ssh.exec_cmd(
        f"cd {repo_path} && git diff --name-only master {branch}",
        stream_output=False,
    )
    if diff_files.strip():
        # Patterns that need explicit confirmation before deploying
        sensitive_patterns = ["configuration/", "library/", "requirements.txt"]
        sensitive_files = []
        for f in diff_files.strip().splitlines():
            f = f.strip()
            for pattern in sensitive_patterns:
                if pattern in f:
                    sensitive_files.append(f)
                    break

        if sensitive_files:
            print(f"\n{Colors.YELLOW}{'─' * 50}")
            print(f"  ⚠ Sensitive files detected in drogon diff:")
            print(f"{'─' * 50}{Colors.END}")
            for i, f in enumerate(sensitive_files, 1):
                print(f"    {i}) {f}")
            print()
            print(f"  Options:")
            print(f"    y) Deploy ALL sensitive files")
            print(f"    n) Abort deploy")
            print(f"    Or enter numbers to INCLUDE (e.g. 3,4,7)")

            choice = input("\n  Choice: ").strip().lower()
            if choice == "n":
                log_warn("Aborted — sensitive files not approved for deploy")
                return False
            elif choice == "y":
                pass  # deploy all, no exclusions
            else:
                # Parse selected numbers — these are the ones TO DEPLOY
                try:
                    include_indices = [int(x.strip()) for x in choice.split(",")]
                    files_to_deploy = [sensitive_files[i - 1] for i in include_indices]
                    files_to_exclude = [f for f in sensitive_files if f not in files_to_deploy]
                except (ValueError, IndexError):
                    log_error("Invalid selection, aborting")
                    return False

                if files_to_exclude:
                    # Exclude files: revert to master version, or delete if new in branch
                    log(f"Excluding {len(files_to_exclude)} file(s) from deploy...")
                    for exc_file in files_to_exclude:
                        # Try checkout from master; if file doesn't exist in master, remove it
                        exit_code, _, _ = ssh.exec_cmd(
                            f'cd {repo_path} && git checkout master -- "{exc_file}" 2>/dev/null || rm -f "{exc_file}"',
                            stream_output=False,
                        )
                    log_success(f"Excluded: {', '.join(files_to_exclude)}")

    # Step 3: rsync dry-run first (always show what will be synced)
    # Original bash script: rsync --dry-run -avz --log-file="$rsync_log" $rsync_from $rsync_to
    # NOTE: No --exclude-from for drogon in the original script
    log("Showing rsync dry-run...")
    rsync_dry_cmd = (
        f'rsync --dry-run -avz '
        f'--log-file="{rsync_log}" '
        f'{rsync_from} {rsync_to}'
    )
    ssh.exec_cmd(rsync_dry_cmd)

    if dry_run:
        log_warn("[DRY-RUN] Would rsync, push to drogon server, and restart celeryd")
        return True

    # Step 4: Actual rsync to local /drogon/ (full folder sync, no filtering)
    log("Syncing to local /drogon/ folder...")
    rsync_cmd = (
        f'rsync -avz '
        f'--log-file="{rsync_log}" '
        f'{rsync_from} {rsync_to}'
    )
    exit_code, _, _ = ssh.exec_cmd(rsync_cmd)
    if exit_code != 0:
        log_error("rsync to /drogon/ failed")
        return False

    # Step 5: Push /drogon to drogon server via drogon_push.sh
    # Original: ./drogon_push.sh /drogon  (uses rsync -av --delete to remote)
    log("Pushing /drogon to drogon server...")
    exit_code, _, _ = ssh.exec_cmd(push_script)
    if exit_code != 0:
        log_error("drogon_push.sh failed")
        return False

    # Step 6: Restart celery on drogon server
    log("Restarting celeryd on drogon server...")
    exit_code, _, _ = ssh.exec_on_internal(drogon_ssh, restart_cmd)
    if exit_code != 0:
        log_error("Failed to restart celeryd")
        return False

    # Step 7: Check celeryd status
    time.sleep(2)
    log("Checking celeryd status...")
    ssh.exec_on_internal(drogon_ssh, "service celeryd status")

    log_success("Drogon deployed and celery restarted")
    return True


def deploy_react(ssh: SSHManager, config: dict, branch: str, dry_run: bool):
    """Deploy react_web_app - git pull, build, restart in tmux/pm2.

    Supports three modes:
    - Gateway jump (nova): ssh via gateway to react-beta/react-internal
    - Direct SSH (legacy): connect directly to react/django server
    - pm2 (internal): restart via pm2 instead of tmux

    Legacy uses shared tmux session with separate windows for react + django.
    """
    log_header("Deploying react_web_app")

    repo_path = config["repo_path"]
    port = config["port"]
    use_pm2 = config.get("use_pm2", False)
    direct_ssh_mode = config.get("direct_ssh", False)

    # Determine how to run commands on the target server
    target_ssh = None
    if direct_ssh_mode:
        target_ssh = SSHManager({
            "host": config["host"],
            "user": config["user"],
            "password": config.get("password", ""),
        })
        try:
            target_ssh.connect(label="react/django server")
        except Exception:
            log_error("Cannot connect directly to react/django server.")
            return False
        # Wrap in login shell so PATH is loaded (git, npm, etc.)
        def exec_fn(cmd, **kwargs):
            return target_ssh.exec_cmd(f"/bin/bash -l -c {shlex.quote(cmd)}", **kwargs)
    else:
        ssh_alias = config["ssh_alias"]
        exec_fn = lambda cmd, **kwargs: ssh.exec_on_internal(ssh_alias, cmd, **kwargs)

    try:
        # Set up git credential helper on target server
        creds_setup = setup_git_creds_cmd(config)
        if creds_setup:
            exec_fn(creds_setup, stream_output=False)

        # Git operations
        git_fetch = git_cmd_with_creds(config, "fetch origin")
        git_pull = git_cmd_with_creds(config, f"pull origin {branch}")
        git_cmd = (
            f"cd {repo_path} && "
            f"{git_fetch} && "
            f"git checkout {branch} && "
            f"{git_pull}"
        )
        log(f"Pulling branch '{branch}' on react server...")
        exit_code, stdout, stderr = exec_fn(git_cmd)
        if exit_code != 0:
            # Check if it's a local-changes conflict we can handle
            combined_output = f"{stdout}\n{stderr}"
            handled, aborted = handle_git_conflict(
                exec_fn, repo_path, branch, git_pull, combined_output
            )
            if not handled:
                log_error("Git pull failed for react_web_app")
                return False
            if aborted:
                return False

        if dry_run:
            log_warn(f"[DRY-RUN] Would build and start react on port {port}")
            return True

        if use_pm2:
            # Internal server uses pm2
            pm2_cmd = config["pm2_restart_cmd"]
            log("Restarting via pm2...")
            exit_code, _, _ = exec_fn(pm2_cmd)
        elif config.get("shared_tmux_session"):
            # Shared tmux session with separate windows (legacy pattern)
            shared_session = config["shared_tmux_session"]
            window_name = config["tmux_window"]
            build_cmd = config["build_cmd"]

            # All in one command: kill window, create session/window, send command
            tmux_cmd = (
                f"tmux kill-window -t {shared_session}:{window_name} 2>/dev/null; "
                f"if tmux has-session -t {shared_session} 2>/dev/null; then "
                f"tmux new-window -t {shared_session} -n {window_name}; "
                f"else "
                f"tmux new-session -d -s {shared_session} -n {window_name}; "
                f"fi && "
                f"sleep 0.5 && "
                f'tmux send-keys -t {shared_session}:{window_name} "cd {repo_path} && {build_cmd}" Enter'
            )
            log(f"Starting react in tmux window '{window_name}' (session '{shared_session}') on port {port}...")
            exit_code, _, _ = exec_fn(tmux_cmd)
        else:
            # Dedicated tmux session (nova pattern)
            tmux_session = config["tmux_session"]
            build_cmd = config["build_cmd"]

            # All in one command: kill, create, send
            tmux_cmd = (
                f"tmux kill-session -t {tmux_session} 2>/dev/null; "
                f"tmux new-session -d -s {tmux_session} && "
                f"sleep 0.5 && "
                f'tmux send-keys -t {tmux_session} "cd {repo_path} && {build_cmd}" Enter'
            )
            log(f"Starting react in tmux session '{tmux_session}' on port {port}...")
            exit_code, _, _ = exec_fn(tmux_cmd)

        if exit_code == 0:
            log_success(f"react_web_app deployed on port {port}")
        else:
            log_error("Failed to start react_web_app")
            return False

        return True
    finally:
        if target_ssh:
            target_ssh.close()


def deploy_django(ssh: SSHManager, config: dict, branch: str, dry_run: bool):
    """Deploy django_app - git pull, restart in tmux.

    Legacy uses direct SSH + shared tmux session with separate windows.
    """
    log_header("Deploying django_app")

    repo_path = config["repo_path"]
    port = config["port"]
    run_cmd = config["run_cmd"]
    direct_ssh_mode = config.get("direct_ssh", False)

    # Determine how to run commands on the target server
    target_ssh = None
    if direct_ssh_mode:
        target_ssh = SSHManager({
            "host": config["host"],
            "user": config["user"],
            "password": config.get("password", ""),
        })
        try:
            target_ssh.connect(label="react/django server")
        except Exception:
            log_error("Cannot connect directly to react/django server.")
            return False
        # Wrap in login shell so PATH is loaded (git, python3, etc.)
        def exec_fn(cmd, **kwargs):
            return target_ssh.exec_cmd(f"/bin/bash -l -c {shlex.quote(cmd)}", **kwargs)
    else:
        ssh_alias = config["ssh_alias"]
        exec_fn = lambda cmd, **kwargs: ssh.exec_on_internal(ssh_alias, cmd, **kwargs)

    try:
        # Set up git credential helper on target server
        creds_setup = setup_git_creds_cmd(config)
        if creds_setup:
            exec_fn(creds_setup, stream_output=False)

        # Git operations
        git_fetch = git_cmd_with_creds(config, "fetch origin")
        git_pull = git_cmd_with_creds(config, f"pull origin {branch}")
        git_cmd = (
            f"cd {repo_path} && "
            f"{git_fetch} && "
            f"git checkout {branch} && "
            f"{git_pull}"
        )
        log(f"Pulling branch '{branch}' on django server...")
        exit_code, stdout, stderr = exec_fn(git_cmd)
        if exit_code != 0:
            combined_output = f"{stdout}\n{stderr}"
            handled, aborted = handle_git_conflict(
                exec_fn, repo_path, branch, git_pull, combined_output
            )
            if not handled:
                log_error("Git pull failed for django_app")
                return False
            if aborted:
                return False

        if dry_run:
            log_warn(f"[DRY-RUN] Would start django on port {port}")
            return True

        if config.get("shared_tmux_session"):
            # Shared tmux session with separate windows (legacy pattern)
            shared_session = config["shared_tmux_session"]
            window_name = config["tmux_window"]

            # All in one command: kill window, create session/window, send command
            tmux_cmd = (
                f"tmux kill-window -t {shared_session}:{window_name} 2>/dev/null; "
                f"if tmux has-session -t {shared_session} 2>/dev/null; then "
                f"tmux new-window -t {shared_session} -n {window_name}; "
                f"else "
                f"tmux new-session -d -s {shared_session} -n {window_name}; "
                f"fi && "
                f"sleep 0.5 && "
                f'tmux send-keys -t {shared_session}:{window_name} "cd {repo_path} && {run_cmd}" Enter'
            )
            log(f"Starting django in tmux window '{window_name}' (session '{shared_session}') on port {port}...")
            exit_code, _, _ = exec_fn(tmux_cmd)
        else:
            # Dedicated tmux session (nova pattern)
            tmux_session = config["tmux_session"]

            # All in one command: kill, create, send
            tmux_cmd = (
                f"tmux kill-session -t {tmux_session} 2>/dev/null; "
                f"tmux new-session -d -s {tmux_session} && "
                f"sleep 0.5 && "
                f'tmux send-keys -t {tmux_session} "cd {repo_path} && {run_cmd}" Enter'
            )
            log(f"Starting django in tmux session '{tmux_session}' on port {port}...")
            exit_code, _, _ = exec_fn(tmux_cmd)

        if exit_code == 0:
            log_success(f"django_app deployed on port {port}")
        else:
            log_error("Failed to start django_app")
            return False

        return True
    finally:
        if target_ssh:
            target_ssh.close()


# ─── Interactive Mode ────────────────────────────────────────────────────────

def interactive_select_services(config, env_name, default_branch):
    """Select services, branch, and dry-run for a deployment round."""
    print(f"\n{Colors.BOLD}Available services:{Colors.END}")
    for i, svc in enumerate(SERVICES, 1):
        print(f"  {i}) {svc}")
    print(f"  a) ALL")

    while True:
        choice = input("\nSelect services (comma-separated, e.g. 1,3 or 'a' for all): ").strip()
        if choice.lower() == "a":
            selected_services = SERVICES[:]
            break
        try:
            indices = [int(x.strip()) for x in choice.split(",")]
            selected_services = [SERVICES[i - 1] for i in indices]
            break
        except (ValueError, IndexError):
            print("Invalid choice, try again.")

    branch_input = input(
        f"\nBranch name [{default_branch}]: "
    ).strip()
    branch = branch_input if branch_input else default_branch

    # Per-service branch override
    branch_overrides = {}
    if len(selected_services) > 1:
        override = input("Override branch per service? (y/N): ").strip().lower()
        if override == "y":
            for svc in selected_services:
                svc_branch = input(f"  Branch for {svc} [{branch}]: ").strip()
                if svc_branch:
                    branch_overrides[svc] = svc_branch

    dry_run_input = input("\nDry run? (y/N): ").strip().lower()
    dry_run = dry_run_input == "y"

    return selected_services, branch, branch_overrides, dry_run


def interactive_mode(config):
    """Interactive loop — keeps running until user quits."""
    envs = list(config["environments"].keys())

    print(f"\n{Colors.BOLD}Available environments:{Colors.END}")
    for i, env in enumerate(envs, 1):
        print(f"  {i}) {env}")

    while True:
        choice = input(f"\nSelect environment (1-{len(envs)}): ").strip()
        try:
            env_name = envs[int(choice) - 1]
            break
        except (ValueError, IndexError):
            print("Invalid choice, try again.")

    default_branch = config.get("default_branch", "master")

    while True:
        services, branch, branch_overrides, dry_run = interactive_select_services(
            config, env_name, default_branch
        )

        run_deployment(env_name, services, branch, branch_overrides, dry_run, config)

        # Post-deploy menu
        print(f"\n{Colors.BOLD}What next?{Colors.END}")
        print(f"  1) Deploy more services (same env: {env_name})")
        print(f"  2) Switch environment")
        print(f"  3) Quit")

        while True:
            next_choice = input("\nChoice (1/2/3): ").strip()
            if next_choice in ("1", "2", "3"):
                break
            print("Invalid choice, try again.")

        if next_choice == "3":
            log_success("Goodbye!")
            return None  # signal to main() that we're done
        elif next_choice == "2":
            print(f"\n{Colors.BOLD}Available environments:{Colors.END}")
            for i, env in enumerate(envs, 1):
                print(f"  {i}) {env}")
            while True:
                choice = input(f"\nSelect environment (1-{len(envs)}): ").strip()
                try:
                    env_name = envs[int(choice) - 1]
                    break
                except (ValueError, IndexError):
                    print("Invalid choice, try again.")
        # next_choice == "1": loop continues with same env


# ─── Main Execution ─────────────────────────────────────────────────────────

def run_deployment(env_name, services, branch, branch_overrides, dry_run, config):
    """Execute the deployment for selected services."""
    env_config = config["environments"][env_name]

    log_header(f"Deploying to: {env_name} | Branch: {branch} | Dry-run: {dry_run}")
    log(f"Services: {', '.join(services)}")

    ssh = SSHManager(
        env_config["gateway"],
        sudo_prefix=env_config.get("sudo_prefix", "sudo"),
    )

    try:
        ssh.connect(label="gateway")
    except Exception:
        log_error("Cannot proceed without SSH connection.")
        return False

    results = {}
    deploy_map = {
        "web_app": (deploy_web_app, env_config.get("web_app", {})),
        "react": (deploy_react, env_config.get("react", {})),
        "django": (deploy_django, env_config.get("django", {})),
        "drogon": (deploy_drogon, env_config.get("drogon", {})),
    }

    # Inject git_credentials into each service config so deploy functions can use them
    git_creds = config.get("git_credentials", {})
    if git_creds:
        for _, svc_config in deploy_map.values():
            svc_config["git_credentials"] = git_creds

    try:
        for service in services:
            if service not in deploy_map:
                log_warn(f"Unknown service: {service}, skipping")
                continue

            deploy_fn, svc_config = deploy_map[service]
            svc_branch = branch_overrides.get(service, branch)

            try:
                success = deploy_fn(ssh, svc_config, svc_branch, dry_run)
                results[service] = success
            except Exception as e:
                log_error(f"Error deploying {service}: {e}")
                results[service] = False
    finally:
        ssh.close()

    # Summary
    log_header("Deployment Summary")
    for service, success in results.items():
        status = f"{Colors.GREEN}SUCCESS{Colors.END}" if success else f"{Colors.RED}FAILED{Colors.END}"
        print(f"  {service:12s} : {status}")

    all_success = all(results.values())
    if all_success:
        log_success("\nAll deployments completed successfully!")
    else:
        log_error("\nSome deployments failed. Check output above.")

    return all_success


def parse_args():
    parser = argparse.ArgumentParser(
        description="Unified deployment script for beta/dev environments",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python deploy.py                                          # Interactive mode
  python deploy.py --env nova1 --services web_app,react     # Deploy specific services
  python deploy.py --env nova1 --services all --dry-run     # Dry-run all services
  python deploy.py --env internal --services react --branch main
        """,
    )
    parser.add_argument("--env", "-e", help="Environment (nova1, nova2, nova3, internal, legacy1)")
    parser.add_argument(
        "--services", "-s",
        help="Comma-separated services (web_app, react, django, drogon) or 'all'",
    )
    parser.add_argument("--branch", "-b", help="Git branch to deploy")
    parser.add_argument(
        "--branch-override",
        help="Per-service branch override (format: service=branch,service=branch)",
    )
    parser.add_argument("--dry-run", "-d", action="store_true", help="Show what would happen without making changes")
    parser.add_argument("--list-envs", action="store_true", help="List available environments")
    return parser.parse_args()


def main():
    config = load_config()
    args = parse_args()

    if args.list_envs:
        print("Available environments:")
        for env in config["environments"]:
            print(f"  - {env}")
        return

    if args.env and args.services:
        # CLI mode - single run
        env_name = args.env
        if env_name not in config["environments"]:
            log_error(f"Unknown environment: {env_name}")
            log_error(f"Available: {', '.join(config['environments'].keys())}")
            sys.exit(1)

        if args.services.lower() == "all":
            services = SERVICES[:]
        else:
            services = [s.strip() for s in args.services.split(",")]

        branch = args.branch or config.get("default_branch", "master")
        dry_run = args.dry_run

        branch_overrides = {}
        if args.branch_override:
            for pair in args.branch_override.split(","):
                svc, br = pair.split("=")
                branch_overrides[svc.strip()] = br.strip()

        success = run_deployment(env_name, services, branch, branch_overrides, dry_run, config)
        sys.exit(0 if success else 1)
    else:
        # Interactive mode - loops until user quits
        interactive_mode(config)


if __name__ == "__main__":
    main()
