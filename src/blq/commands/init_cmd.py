"""
Initialization command for blq CLI.

Handles project initialization, extension installation, and command detection.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from importlib import resources
from pathlib import Path

from blq.bird import BirdStore
from blq.commands.core import (
    COMMANDS_FILE,
    DB_FILE,
    LOGS_DIR,
    LQ_DIR,
    PARQUET_SCHEMA,
    PRIVATE_GITIGNORE,
    RAW_DIR,
    SCHEMA_FILE,
    BlqConfig,
    ConnectionFactory,
    RegisteredCommand,
    detect_project_info,
)
from blq.ownership import is_ours, make_private_dir

# Detection mode constants
DETECT_NONE = "none"
DETECT_SIMPLE = "simple"
DETECT_INSPECT = "inspect"
DETECT_AUTO = "auto"

MCP_CONFIG_FILE = ".mcp.json"
GITIGNORE_FILE = ".gitignore"
GITIGNORE_ENTRY = ".bird/"  # Single-line entry
LEGACY_GITIGNORE_ENTRY = ".lq/"  # Legacy single-line entry

# New multi-line gitignore pattern that tracks hooks and config
GITIGNORE_PATTERN = """# blq
.bird/*
!.bird/hooks/
!.bird/config.toml
!.bird/commands.toml"""

# Default sandbox presets for detected command types
_DEFAULT_SANDBOX_PRESETS: dict[str, str] = {
    "test": "test",  # readonly, no network, 60s, 512m
    "build": "build",  # workspace_only, no network, 5m, 2g
    "lint": "readonly",  # readonly, no network, 30s, 256m
    "clean": "build",  # workspace_only (needs to delete files)
    "format": "build",  # workspace_only (modifies files)
}

# Build system detection rules
# Each entry: (file_to_check, [(command_name, command, description), ...])
BUILD_SYSTEM_DETECTORS: list[tuple[str, list[tuple[str, str, str]]]] = [
    (
        "Makefile",
        [
            ("build", "make", "Build the project"),
            ("test", "make test", "Run tests"),
            ("clean", "make clean", "Clean build artifacts"),
        ],
    ),
    # Yarn takes precedence over npm if yarn.lock exists
    (
        "yarn.lock",
        [
            ("build", "yarn build", "Build the project"),
            ("test", "yarn test", "Run tests"),
            ("lint", "yarn lint", "Run linter"),
        ],
    ),
    (
        "package.json",
        [
            ("build", "npm run build", "Build the project"),
            ("test", "npm test", "Run tests"),
            ("lint", "npm run lint", "Run linter"),
        ],
    ),
    (
        "pyproject.toml",
        [
            ("test", "pytest", "Run tests"),
            ("lint", "ruff check .", "Run linter"),
        ],
    ),
    (
        "Cargo.toml",
        [
            ("build", "cargo build", "Build the project"),
            ("test", "cargo test", "Run tests"),
        ],
    ),
    (
        "go.mod",
        [
            ("build", "go build ./...", "Build the project"),
            ("test", "go test ./...", "Run tests"),
        ],
    ),
    (
        "CMakeLists.txt",
        [
            ("build", "cmake --build .", "Build the project"),
            ("test", "ctest", "Run tests"),
        ],
    ),
    # Autotools
    (
        "configure",
        [
            ("configure", "./configure", "Configure the build"),
        ],
    ),
    (
        "configure.ac",
        [
            ("autoreconf", "autoreconf -i", "Generate configure script"),
        ],
    ),
    # Java build systems
    (
        "build.gradle",
        [
            ("build", "./gradlew build", "Build the project"),
            ("test", "./gradlew test", "Run tests"),
            ("clean", "./gradlew clean", "Clean build artifacts"),
        ],
    ),
    (
        "build.gradle.kts",
        [
            ("build", "./gradlew build", "Build the project"),
            ("test", "./gradlew test", "Run tests"),
            ("clean", "./gradlew clean", "Clean build artifacts"),
        ],
    ),
    (
        "pom.xml",
        [
            ("build", "mvn package", "Build the project"),
            ("test", "mvn test", "Run tests"),
            ("clean", "mvn clean", "Clean build artifacts"),
        ],
    ),
    # Docker
    (
        "Dockerfile",
        [
            ("docker-build", "docker build -t app .", "Build Docker image"),
        ],
    ),
    (
        "docker-compose.yml",
        [
            ("docker-up", "docker-compose up", "Start Docker services"),
            ("docker-build", "docker-compose build", "Build Docker services"),
        ],
    ),
    (
        "docker-compose.yaml",
        [
            ("docker-up", "docker-compose up", "Start Docker services"),
            ("docker-build", "docker-compose build", "Build Docker services"),
        ],
    ),
    (
        "compose.yml",
        [
            ("docker-up", "docker compose up", "Start Docker services"),
            ("docker-build", "docker compose build", "Build Docker services"),
        ],
    ),
    (
        "compose.yaml",
        [
            ("docker-up", "docker compose up", "Start Docker services"),
            ("docker-build", "docker compose build", "Build Docker services"),
        ],
    ),
]


def _to_slug(name: str, prefix: str = "") -> str:
    """Convert a name to a CLI-friendly slug.

    Examples:
        "Build package" -> "build-package"
        "Run tests" with prefix "github" -> "github-run-tests"
    """
    # Convert to lowercase and replace spaces/underscores with hyphens
    slug = re.sub(r"[\s_]+", "-", name.lower())
    # Remove non-alphanumeric characters except hyphens
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    # Collapse multiple hyphens
    slug = re.sub(r"-+", "-", slug)
    # Strip leading/trailing hyphens
    slug = slug.strip("-")

    if prefix:
        return f"{prefix}-{slug}"
    return slug


def _contains_blq_reference(text: str) -> bool:
    """Check if text contains a reference to blq as a command (not just mentioned).

    We want to detect:
    - "blq run ..." - blq used as a command
    - "| blq" - blq in a pipeline
    - "./blq" - blq as executable

    But NOT:
    - "pip install blq-cli" or "pip install -e .[dev]" - installing blq-cli
    - Comments mentioning blq
    """
    # Skip lines that are just installing packages
    lines = text.split("\n")
    for line in lines:
        line = line.strip()
        # Skip install commands and comments
        if line.startswith("#") or "pip install" in line or "npm install" in line:
            continue
        # Check if blq is used as a command on this line
        # Patterns: starts with "blq ", "| blq", "./blq"
        if re.search(r"(^|\|)\s*blq\s", line) or re.search(r"\./blq\b", line):
            return True
    return False


def _is_setup_command(cmd: str) -> bool:
    """Check if a command is a setup/install command that should be skipped."""
    setup_patterns = [
        r"^\s*pip\s+install",
        r"^\s*python\s+-m\s+pip\s+install",
        r"^\s*npm\s+install",
        r"^\s*yarn\s+install",
        r"^\s*apt-get\s+install",
        r"^\s*brew\s+install",
        r"^\s*conda\s+install",
    ]
    for pattern in setup_patterns:
        if re.search(pattern, cmd, re.IGNORECASE):
            return True
    return False


def _extract_primary_command(run_commands: list[str]) -> str | None:
    """Extract the primary (non-setup) command from a list of run commands."""
    # Filter out setup commands and find the actual work
    primary_commands = []
    for cmd in run_commands:
        # Handle multiline commands - check each line
        lines = [line.strip() for line in cmd.split("\n") if line.strip()]
        for line in lines:
            if not _is_setup_command(line) and not line.startswith("#"):
                primary_commands.append(line)

    if not primary_commands:
        return None

    # Return the first primary command
    return primary_commands[0]


def _parse_github_workflows(cwd: Path) -> list[tuple[str, str, str, str]]:
    """Parse GitHub Actions workflows to extract jobs.

    Returns list of (slug, command, description, source_file) tuples.
    """
    workflows_dir = cwd / ".github" / "workflows"
    if not workflows_dir.exists():
        return []

    detected: list[tuple[str, str, str, str]] = []

    # Check both .yml and .yaml extensions
    workflow_files = list(workflows_dir.glob("*.yml")) + list(workflows_dir.glob("*.yaml"))

    for workflow_file in workflow_files:
        try:
            content = workflow_file.read_text()

            # Check if workflow references lq as a command
            if _contains_blq_reference(content):
                print(f"  Note: Skipping {workflow_file.name} (uses lq)")
                continue

            import yaml  # type: ignore[import-untyped]  # slow to import; used here only

            data = yaml.safe_load(content)
            if not data or "jobs" not in data:
                continue

            workflow_name = data.get("name", workflow_file.stem)

            for job_name, job_config in data.get("jobs", {}).items():
                if not isinstance(job_config, dict):
                    continue

                # Extract steps to build the command
                steps = job_config.get("steps", [])
                run_commands = []

                for step in steps:
                    if not isinstance(step, dict):
                        continue

                    # Skip checkout and setup steps (uses: actions/...)
                    if "uses" in step:
                        continue

                    run_cmd = step.get("run")
                    if run_cmd:
                        # Skip if this step references lq
                        if _contains_blq_reference(run_cmd):
                            continue
                        run_cmd = run_cmd.strip()
                        if run_cmd:
                            run_commands.append(run_cmd)

                # Extract the primary command (skip setup commands)
                cmd = _extract_primary_command(run_commands)
                if cmd:
                    # Include workflow file stem in slug for uniqueness
                    # e.g., "github-ci-build" instead of just "github-build"
                    workflow_stem = workflow_file.stem  # "ci", "docs", "publish"
                    slug = _to_slug(f"{workflow_stem}-{job_name}", "github")
                    desc = f"GitHub Actions: {workflow_name} / {job_name}"
                    detected.append((slug, cmd, desc, str(workflow_file.relative_to(cwd))))

        except Exception as e:
            print(f"  Warning: Could not parse {workflow_file.name}: {e}", file=sys.stderr)

    return detected


def _parse_makefile_targets(cwd: Path) -> list[tuple[str, str, str, str]]:
    """Parse Makefile to extract targets.

    Returns list of (slug, command, description, source_file) tuples.
    """
    makefile = cwd / "Makefile"
    if not makefile.exists():
        return []

    detected: list[tuple[str, str, str, str]] = []

    try:
        content = makefile.read_text()

        # Check if Makefile references lq
        if _contains_blq_reference(content):
            print("  Note: Makefile references lq, checking individual targets")

        # Find targets: lines starting with word followed by colon (not indented)
        # Pattern: target: [dependencies]
        target_pattern = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_-]*)\s*:", re.MULTILINE)

        # Skip common internal/phony targets
        skip_targets = {
            "all",
            ".PHONY",
            ".DEFAULT",
            ".SUFFIXES",
            ".PRECIOUS",
            ".INTERMEDIATE",
            ".SECONDARY",
            ".DELETE_ON_ERROR",
        }

        for match in target_pattern.finditer(content):
            target = match.group(1)

            if target in skip_targets or target.startswith("."):
                continue

            # Find the recipe (indented lines after target)
            target_pos = match.end()
            recipe_lines = []

            # Look for recipe lines (tab-indented)
            remaining = content[target_pos:]
            for line in remaining.split("\n"):
                if line.startswith("\t"):
                    recipe_lines.append(line[1:].strip())
                elif line.strip() and not line.startswith("#"):
                    # Non-recipe line (next target or variable)
                    break

            if recipe_lines:
                # Check if recipe references lq
                recipe_text = "\n".join(recipe_lines)
                if _contains_blq_reference(recipe_text):
                    continue

            # Generate command as "make <target>"
            cmd = f"make {target}"
            slug = _to_slug(target, "make")
            desc = f"Makefile target: {target}"
            detected.append((slug, cmd, desc, "Makefile"))

    except Exception as e:
        print(f"  Warning: Could not parse Makefile: {e}", file=sys.stderr)

    return detected


def _detect_commands_simple(cwd: Path) -> list[tuple[str, str, str]]:
    """Simple detection based on build system files.

    Returns list of (name, command, description) tuples.
    """
    detected: list[tuple[str, str, str]] = []
    seen_names: set[str] = set()

    for build_file, commands in BUILD_SYSTEM_DETECTORS:
        if (cwd / build_file).exists():
            for name, cmd, desc in commands:
                if name not in seen_names:
                    if build_file in ("package.json", "yarn.lock"):
                        if not _package_json_has_script(cwd / "package.json", name):
                            continue
                    detected.append((name, cmd, desc))
                    seen_names.add(name)

    return detected


def _detect_commands_inspect(cwd: Path) -> list[tuple[str, str, str]]:
    """Inspect mode: parse CI files and Makefiles for actual commands.

    Returns list of (name, command, description) tuples.
    """
    detected: list[tuple[str, str, str]] = []
    seen_slugs: set[str] = set()

    # Parse GitHub Actions workflows
    github_commands = _parse_github_workflows(cwd)
    for slug, cmd, desc, source in github_commands:
        if slug not in seen_slugs:
            detected.append((slug, cmd, desc))
            seen_slugs.add(slug)

    # Parse Makefile targets
    make_commands = _parse_makefile_targets(cwd)
    for slug, cmd, desc, source in make_commands:
        if slug not in seen_slugs:
            detected.append((slug, cmd, desc))
            seen_slugs.add(slug)

    # Also include simple detection for non-CI build systems
    simple_commands = _detect_commands_simple(cwd)
    for name, cmd, desc in simple_commands:
        if name not in seen_slugs:
            detected.append((name, cmd, desc))
            seen_slugs.add(name)

    return detected


def _write_mcp_config(mcp_file: Path) -> None:
    """Create or update MCP configuration file (merges into existing)."""
    from blq.commands.mcp_cmd import ensure_mcp_config

    if ensure_mcp_config(mcp_file):
        print(f"  {mcp_file.name}   - MCP server configuration")
    else:
        print(f"  {mcp_file.name}   - MCP server already configured")


def _write_claude_md(cwd: Path) -> None:
    """Create or update CLAUDE.md with blq agent instructions."""
    from blq.commands.mcp_cmd import ensure_claude_md

    if ensure_claude_md(cwd):
        print("  CLAUDE.md - blq agent instructions")


def _add_to_gitignore(cwd: Path) -> bool:
    """Add .bird/ pattern to .gitignore if not already present.

    The pattern ignores .bird/* but tracks:
    - .bird/hooks/ (portable hook scripts)
    - .bird/config.toml (project configuration)
    - .bird/commands.toml (registered commands)

    Args:
        cwd: Current working directory

    Returns:
        True if .gitignore was modified, False otherwise
    """
    gitignore_path = cwd / GITIGNORE_FILE

    # Check if .gitignore exists and already has .bird (or legacy .lq)
    if gitignore_path.exists():
        content = gitignore_path.read_text()
        lines = content.splitlines()

        # Check for existing .bird or legacy .lq entry
        for line in lines:
            stripped = line.strip()
            if stripped in (
                ".bird",
                ".bird/",
                "/.bird",
                "/.bird/",
                ".bird/*",
                ".lq",
                ".lq/",
                "/.lq",
                "/.lq/",
                ".lq/*",
            ):
                # Already has some form of ignore entry
                # Check if it's the new pattern with exceptions
                if "!.bird/hooks/" in content or "!.lq/hooks/" in content:
                    return False  # Already has new pattern
                # Has legacy pattern - could upgrade, but leave as-is for now
                return False

        # Add new pattern to the end
        if content and not content.endswith("\n"):
            content += "\n"
        content += f"\n{GITIGNORE_PATTERN}\n"
        gitignore_path.write_text(content)
        print(f"  Added .bird/ pattern to {GITIGNORE_FILE}")
        return True
    else:
        # Create new .gitignore with pattern
        gitignore_path.write_text(f"{GITIGNORE_PATTERN}\n")
        print(f"  Created {GITIGNORE_FILE} with .bird/ pattern")
        return True


def _install_extensions() -> None:
    """Install required DuckDB extensions."""
    import duckdb

    conn = duckdb.connect(":memory:")

    # Install duck_hunt
    try:
        conn.execute("LOAD duck_hunt")
        print("  duck_hunt  - Already installed")
    except duckdb.Error:
        print("  duck_hunt  - Installing from community repo...")
        if ConnectionFactory.install_duck_hunt(conn):
            print("  duck_hunt  - Installed successfully")
        else:
            print("  duck_hunt  - Installation failed (some features unavailable)", file=sys.stderr)
            print("             Run manually: INSTALL duck_hunt FROM community", file=sys.stderr)

    # Install scalarfs for data: URL support (BIRD-compliant inline content)
    try:
        conn.execute("LOAD scalarfs")
        print("  scalarfs   - Already installed")
    except duckdb.Error:
        try:
            conn.execute("INSTALL scalarfs FROM community")
            conn.execute("LOAD scalarfs")
            print("  scalarfs   - Installed successfully")
        except duckdb.Error:
            print("  scalarfs   - Installation failed (data: URLs unavailable)", file=sys.stderr)

    # Install read_lines for line selection and grep features
    try:
        conn.execute("LOAD read_lines")
        print("  read_lines - Already installed")
    except duckdb.Error:
        try:
            conn.execute("INSTALL read_lines FROM community")
            conn.execute("LOAD read_lines")
            print("  read_lines - Installed successfully")
        except duckdb.Error:
            print("  read_lines - Installation failed (optional)", file=sys.stderr)


def _detect_commands(mode: str = DETECT_AUTO) -> list[tuple[str, str, str]]:
    """Detect available build/test commands based on project files.

    Args:
        mode: Detection mode (none, simple, inspect, auto)

    Returns list of (name, command, description) tuples.
    """
    cwd = Path.cwd()

    if mode == DETECT_NONE:
        return []

    if mode == DETECT_SIMPLE:
        return _detect_commands_simple(cwd)

    if mode == DETECT_INSPECT:
        return _detect_commands_inspect(cwd)

    # Auto mode: use inspect if CI files exist, otherwise simple
    if mode == DETECT_AUTO:
        has_ci = (cwd / ".github" / "workflows").exists() or (cwd / "Makefile").exists()
        if has_ci:
            return _detect_commands_inspect(cwd)
        return _detect_commands_simple(cwd)

    # Fallback to simple
    return _detect_commands_simple(cwd)


def _package_json_has_script(path: Path, script_name: str) -> bool:
    """Check if package.json has a specific script defined."""
    try:
        data = json.loads(path.read_text())
        scripts = data.get("scripts", {})
        # Map our command names to npm script names
        script_map = {"build": "build", "test": "test", "lint": "lint"}
        npm_script = script_map.get(script_name, script_name)
        return npm_script in scripts
    except Exception:
        return False


def _detect_and_register_commands(lq_dir: Path, auto_yes: bool, mode: str = DETECT_AUTO) -> None:
    """Detect and optionally register build/test commands.

    Args:
        lq_dir: Path to .bird directory
        auto_yes: If True, register without prompting
        mode: Detection mode (none, simple, inspect, auto)
    """
    if mode == DETECT_NONE:
        return

    detected = _detect_commands(mode)

    if not detected:
        print("\n  No build systems detected.")
        return

    # Check if CI files exist (for hooks warning)
    cwd = Path.cwd()
    has_ci_files = (
        (cwd / ".github" / "workflows").exists()
        or (cwd / ".gitlab-ci.yml").exists()
        or (cwd / ".circleci").exists()
        or (cwd / "Jenkinsfile").exists()
    )

    # Load existing config to avoid duplicates
    config = BlqConfig.load(lq_dir)
    existing = config.commands
    new_commands = [(n, c, d) for n, c, d in detected if n not in existing]

    if not new_commands:
        print("\n  All detected commands already registered.")
        return

    print(f"\n  Detected {len(new_commands)} command(s):")
    for name, cmd, desc in new_commands:
        print(f"    {name}: {cmd}")

    # Warn about hooks if CI files detected
    if has_ci_files:
        print(
            "\n  Note: Some commands may have been detected from CI config files."
            "\n        Adding these to git hooks could duplicate CI checks."
            "\n        See 'blq hooks --help' for more information."
        )

    if auto_yes:
        # Auto-register all
        for name, cmd, desc in new_commands:
            reg_cmd = RegisteredCommand(
                name=name,
                cmd=cmd,
                description=desc,
            )
            # Add default sandbox preset based on command type
            preset = _DEFAULT_SANDBOX_PRESETS.get(name)
            if preset:
                reg_cmd._extra["sandbox"] = preset
            existing[name] = reg_cmd
        config.save_commands()
        print(f"  Registered {len(new_commands)} command(s).")
    else:
        # Prompt user
        try:
            response = input("\n  Register these commands? [Y/n] ").strip().lower()
            if response in ("", "y", "yes"):
                for name, cmd, desc in new_commands:
                    reg_cmd = RegisteredCommand(
                        name=name,
                        cmd=cmd,
                        description=desc,
                    )
                    # Add default sandbox preset based on command type
                    preset = _DEFAULT_SANDBOX_PRESETS.get(name)
                    if preset:
                        reg_cmd._extra["sandbox"] = preset
                    existing[name] = reg_cmd
                config.save_commands()
                print(f"  Registered {len(new_commands)} command(s).")
            else:
                print("  Skipped command registration.")
        except (EOFError, KeyboardInterrupt):
            print("\n  Skipped command registration.")


def _ensure_commands_file(lq_dir: Path, verbose: bool = False) -> None:
    """Ensure commands.toml exists, creating empty one if needed."""
    commands_path = lq_dir / COMMANDS_FILE
    if not commands_path.exists():
        commands_path.write_text("# blq registered commands\n[commands]\n")
        if verbose:
            print(f"  Created {COMMANDS_FILE}")


def create_private_workspace(repo: Path) -> None:
    """Create a self-ignoring .bird/ in `repo`, touching nothing outside it.

    For the MCP server: unlike `blq init` it edits no tracked file, installs no
    extension, and prints nothing (stdout carries the protocol).
    """
    lq_dir = repo / LQ_DIR
    make_private_dir(lq_dir)
    # First, so that even a half-made workspace stays out of `git status`.
    (lq_dir / GITIGNORE_FILE).write_text(PRIVATE_GITIGNORE)
    (lq_dir / LOGS_DIR).mkdir(exist_ok=True)
    (lq_dir / RAW_DIR).mkdir(exist_ok=True)
    schema = resources.files("blq").joinpath("bird_schema.sql").read_text()
    (lq_dir / SCHEMA_FILE).write_text(schema)
    BirdStore.open_with_retry(lq_dir).close()
    info = detect_project_info(repo)
    BlqConfig(lq_dir=lq_dir, namespace=info.namespace, project=info.project).save()
    _ensure_commands_file(lq_dir)


def ensure_workspace(start: Path) -> tuple[bool, str | None]:
    """Give a command that records a run a workspace.

    Returns (created, refusal line). A new workspace is private: at the git
    toplevel in a repo, so that one repo does not collect several, and in
    `start` outside git. None is made in the home folder, `/`, a git folder, or
    a folder that holds git repos.
    """
    if BlqConfig.find(start_dir=start) is not None:
        return False, None
    toplevel = _git_toplevel(start)
    target = (toplevel or start).resolve()
    refused = "no .bird workspace, and blq will not make one"
    if target in (Path.home().resolve(), Path("/")):
        return False, (
            f"{refused} in {target}: cd to a project folder, pass cwd=, "
            "or run `blq init` in the folder you mean"
        )
    if toplevel is None and _git_output(start, "rev-parse", "--is-inside-git-dir") == "true":
        return False, f"{refused} inside a git folder ({target}): cd to a work tree, or pass cwd="
    if toplevel is None and _holds_repos(target):
        return False, (
            f"{refused} in {target}, which holds projects: "
            "cd into one, pass cwd=, or run `blq init` here to mean it"
        )
    try:
        create_private_workspace(target)
    except OSError as e:
        return False, (
            f"cannot make a .bird workspace in {target} ({e.strerror or e}): "
            "run in a writable folder, or pass -C (CLI) or cwd= (MCP)"
        )
    if toplevel is not None:
        _exclude_from_git(target)
    return True, None


def _holds_repos(folder: Path) -> bool:
    """True if a direct child of `folder` is a git repo."""
    try:
        return any(os.path.exists(child / ".git") for child in folder.iterdir())
    except OSError:
        return False


def _git_output(cwd: Path, *args: str) -> str | None:
    """Return one line of `git` output, or None outside git or without git."""
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10)
    except OSError:
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def _git_toplevel(start: Path) -> Path | None:
    toplevel = _git_output(start, "rev-parse", "--show-toplevel")
    return Path(toplevel) if toplevel else None


def _exclude_from_git(repo: Path) -> None:
    """List the private workspace in .git/info/exclude, which git never commits.

    `.bird/*` and not `.bird/`, so that a later `blq init` can still un-ignore
    the files it tracks.
    """
    name = _git_output(repo, "rev-parse", "--git-path", "info/exclude")
    if name is None:
        return
    path = repo / name
    line = f"/{LQ_DIR}/*"
    try:
        text = path.read_text() if path.exists() else ""
        if line not in text.splitlines():
            path.parent.mkdir(parents=True, exist_ok=True)
            gap = "\n" if text and not text.endswith("\n") else ""
            path.write_text(f"{text}{gap}{line}\n")
    except OSError:
        pass  # .bird/.gitignore hides the workspace on its own


def _split_sql_statements(sql: str) -> list[str]:
    """Split SQL into individual statements, handling comments and semicolons.

    Simple parser that handles:
    - Line comments (--)
    - Block comments (/* */)
    - Semicolons inside comments

    Returns list of non-empty statements.
    """
    statements = []
    current = []
    in_line_comment = False
    in_block_comment = False
    i = 0

    while i < len(sql):
        c = sql[i]

        # Check for comment start
        if not in_line_comment and not in_block_comment:
            if c == "-" and i + 1 < len(sql) and sql[i + 1] == "-":
                in_line_comment = True
                current.append(c)
                i += 1
                current.append(sql[i])
            elif c == "/" and i + 1 < len(sql) and sql[i + 1] == "*":
                in_block_comment = True
                current.append(c)
                i += 1
                current.append(sql[i])
            elif c == ";":
                # End of statement
                stmt = "".join(current).strip()
                if stmt:
                    statements.append(stmt)
                current = []
            else:
                current.append(c)
        elif in_line_comment:
            current.append(c)
            if c == "\n":
                in_line_comment = False
        elif in_block_comment:
            current.append(c)
            if c == "*" and i + 1 < len(sql) and sql[i + 1] == "/":
                i += 1
                current.append(sql[i])
                in_block_comment = False

        i += 1

    # Add final statement if any
    stmt = "".join(current).strip()
    if stmt:
        statements.append(stmt)

    return statements


def _create_placeholder_parquet(lq_dir: Path) -> None:
    """Create an empty placeholder parquet file with the correct schema.

    This ensures the logs directory has at least one parquet file, which allows
    DuckDB's read_parquet() glob to succeed during schema loading.
    """
    import duckdb

    # Create placeholder directory with hive partitioning
    placeholder_dir = lq_dir / LOGS_DIR / "date=1970-01-01" / "source=_placeholder"
    placeholder_dir.mkdir(parents=True, exist_ok=True)
    placeholder_file = placeholder_dir / "000_placeholder.parquet"

    if placeholder_file.exists():
        return  # Already exists

    # Build SELECT with NULL columns matching our schema
    null_cols = ", ".join(f"NULL::{dtype} AS {col}" for col, dtype in PARQUET_SCHEMA)

    conn = duckdb.connect(":memory:")
    conn.execute(f"""
        COPY (SELECT {null_cols} WHERE false)
        TO '{placeholder_file}'
        (FORMAT PARQUET, COMPRESSION 'zstd', COMPRESSION_LEVEL 3)
    """)
    conn.close()


def _create_database(lq_dir: Path, use_bird: bool = False, force: bool = False) -> bool:
    """Create blq.duckdb with schema macros.

    The schema uses table-returning macros (e.g., blq_load_events()) which
    are defined at creation time but only evaluated at query time. This means
    all macros can be created even when no data exists yet.

    Args:
        lq_dir: Path to .bird directory
        use_bird: If True, create BIRD schema instead of parquet schema
        force: If True, reload schema even if it exists (for reinit)

    Returns:
        True if database was created/updated successfully
    """
    import duckdb

    db_path = lq_dir / DB_FILE

    try:
        if use_bird:
            # BIRD mode: use BirdStore to create schema
            BirdStore._ensure_schema(duckdb.connect(str(db_path)), lq_dir, force=force)
            return True

        # Legacy parquet mode: Load schema SQL
        schema_content = resources.files("blq").joinpath("schema.sql").read_text()

        # Split into individual statements
        statements = _split_sql_statements(schema_content)

        # Create/update database with schema
        conn = duckdb.connect(str(db_path))
        for stmt in statements:
            conn.execute(stmt)
        conn.close()

        return True
    except Exception as e:
        print(f"  Warning: Could not create database: {e}", file=sys.stderr)
        return False


def _reinit_config_files(lq_dir: Path, args: argparse.Namespace) -> None:
    """Reinitialize configuration files (schema, config, commands, database)."""
    import duckdb

    # Detect storage mode from existing database
    db_path = lq_dir / DB_FILE
    use_bird = False
    if db_path.exists():
        try:
            conn = duckdb.connect(str(db_path), read_only=True)
            result = conn.execute(
                "SELECT value FROM blq_metadata WHERE key = 'storage_mode'"
            ).fetchone()
            use_bird = bool(result and result[0] == "duckdb")
            conn.close()
        except Exception:
            # Check for blobs directory as fallback
            use_bird = (lq_dir / "blobs").exists()

    # Update schema file (human-readable reference)
    try:
        schema_file = "bird_schema.sql" if use_bird else "schema.sql"
        schema_content = resources.files("blq").joinpath(schema_file).read_text()
        (lq_dir / SCHEMA_FILE).write_text(schema_content)
        print(f"  Updated {SCHEMA_FILE}")
    except Exception as e:
        print(f"  Warning: Could not update schema.sql: {e}", file=sys.stderr)

    # Update database with schema (force=True to reload macros)
    if use_bird:
        if _create_database(lq_dir, use_bird=True, force=True):
            print(f"  Updated {DB_FILE}")
    else:
        # Ensure placeholder parquet exists (required for schema macros)
        _create_placeholder_parquet(lq_dir)
        if _create_database(lq_dir, force=True):
            print(f"  Updated {DB_FILE}")

    # Update config with project info
    project_info = detect_project_info()
    namespace = getattr(args, "namespace", None) or project_info.namespace
    project = getattr(args, "project", None) or project_info.project

    config = BlqConfig(lq_dir=lq_dir, namespace=namespace, project=project)
    config.save()
    print(f"  Updated config.toml (project: {namespace}/{project})")

    # Ensure commands.toml exists
    _ensure_commands_file(lq_dir, verbose=True)


def cmd_init(args: argparse.Namespace) -> None:
    """Initialize .bird directory and install required extensions."""
    from blq.user_config import UserConfig

    # Load user config for defaults
    user_config = UserConfig.load()

    cwd = Path.cwd()
    lq_dir = cwd / LQ_DIR
    mcp_config_path = cwd / MCP_CONFIG_FILE

    # Determine MCP behavior:
    # --mcp explicitly enables, --no-mcp explicitly disables
    # Otherwise use user config default (which checks if fastmcp available)
    explicit_mcp = getattr(args, "mcp", False)
    explicit_no_mcp = getattr(args, "no_mcp", False)
    if explicit_mcp:
        create_mcp = True
    elif explicit_no_mcp:
        create_mcp = False
    else:
        create_mcp = user_config.auto_mcp

    # Detect: explicit --detect flag or user config default
    explicit_detect = getattr(args, "detect", False)
    detect_commands = explicit_detect or user_config.auto_detect
    detect_mode = getattr(args, "detect_mode", DETECT_AUTO)
    auto_yes = getattr(args, "yes", False)
    force_reinit = getattr(args, "force", False)
    use_parquet = getattr(args, "parquet", False)

    # Gitignore: explicit flag takes precedence, else user config default
    gitignore_arg = getattr(args, "gitignore", None)
    if gitignore_arg is None:
        add_gitignore = user_config.auto_gitignore
    else:
        add_gitignore = gitignore_arg

    if lq_dir.exists() and not is_ours(lq_dir):
        print(
            f"Error: {lq_dir} belongs to another user; not using it. "
            "Run blq as its owner, or change the owner of the folder.",
            file=sys.stderr,
        )
        sys.exit(1)

    if lq_dir.exists():
        if force_reinit:
            print(f"Reinitializing .bird at {lq_dir}")
            _reinit_config_files(lq_dir, args)
        else:
            print(f".bird already exists at {lq_dir}")
            print("  Use --force to reinitialize config files")

        # Always ensure commands.toml exists
        _ensure_commands_file(lq_dir)

        # An auto-created workspace ignores itself. An explicit init replaces
        # that with the tracked pattern. With gitignore edits turned off it
        # still ignores itself, but no longer reads as automatic.
        private = lq_dir / GITIGNORE_FILE
        if private.is_file() and private.read_text() == PRIVATE_GITIGNORE:
            if add_gitignore:
                _add_to_gitignore(cwd)
                private.unlink()
            else:
                private.write_text(f"# kept by blq init\n{PRIVATE_GITIGNORE}")

        # Still try to install extensions if they're missing
        _install_extensions()

        # Check if user wants to add MCP config
        if create_mcp:
            _write_mcp_config(mcp_config_path)
            _write_claude_md(cwd)

        # Still allow command detection on existing projects
        if detect_commands:
            _detect_and_register_commands(lq_dir, auto_yes, detect_mode)
        return

    # Create directories
    make_private_dir(lq_dir)
    (lq_dir / LOGS_DIR).mkdir(parents=True)
    (lq_dir / RAW_DIR).mkdir(parents=True)

    # Storage mode - BIRD is default, parquet is legacy
    use_bird = not use_parquet
    storage_mode = "parquet" if use_parquet else "bird"

    if use_bird:
        # BIRD mode: create blob directory instead of parquet structure
        (lq_dir / "blobs" / "content").mkdir(parents=True)
        # Copy BIRD schema file
        try:
            schema_content = resources.files("blq").joinpath("bird_schema.sql").read_text()
            (lq_dir / SCHEMA_FILE).write_text(schema_content)
        except Exception as e:
            print(f"Warning: Could not copy bird_schema.sql: {e}", file=sys.stderr)
    else:
        # Legacy parquet mode
        # Copy schema file from package (human-readable reference)
        try:
            schema_content = resources.files("blq").joinpath("schema.sql").read_text()
            (lq_dir / SCHEMA_FILE).write_text(schema_content)
        except Exception as e:
            print(f"Warning: Could not copy schema.sql: {e}", file=sys.stderr)

        # Create placeholder parquet file (required for schema macros to validate)
        _create_placeholder_parquet(lq_dir)

    # Create database with schema (views and macros pre-loaded)
    _create_database(lq_dir, use_bird=use_bird)

    # Detect project info from git remote (can be overridden)
    project_info = detect_project_info()

    # Apply overrides from command line
    namespace = getattr(args, "namespace", None) or project_info.namespace
    project = getattr(args, "project", None) or project_info.project

    config = BlqConfig(
        lq_dir=lq_dir,
        namespace=namespace,
        project=project,
        storage_mode=storage_mode,
    )
    config.save()

    # Create empty commands.toml
    _ensure_commands_file(lq_dir)

    print(f"Initialized .bird at {lq_dir}")
    if use_bird:
        print("  blobs/        - Content-addressed blob storage")
        print("  blq.duckdb    - BIRD database (invocations, events)")
    else:
        print("  logs/         - Hive-partitioned parquet files")
        print("  blq.duckdb    - Database with views and macros")
    print("  raw/          - Raw log files (optional)")
    print("  schema.sql    - SQL schema (reference)")
    print("  commands.toml - Registered commands")
    if namespace and project:
        print(f"  project       - {namespace}/{project}")
    if use_bird:
        print("  storage       - BIRD (DuckDB tables)")
    else:
        print("  storage       - Parquet (legacy)")

    # Install required extensions
    _install_extensions()

    # Add .bird/ to .gitignore (default behavior)
    if add_gitignore:
        _add_to_gitignore(cwd)

    # Create MCP config if requested or auto-enabled
    if create_mcp:
        _write_mcp_config(mcp_config_path)
        _write_claude_md(cwd)
        # Print notice if this was auto-enabled (not explicitly requested)
        if not explicit_mcp and user_config.auto_mcp:
            print("  (auto-created via user config)")

    # Detect and register commands if requested
    if detect_commands:
        _detect_and_register_commands(lq_dir, auto_yes, detect_mode)
