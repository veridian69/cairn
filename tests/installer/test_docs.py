from pathlib import Path

from cairn_install.workflow import STAGES

ROOT = Path(__file__).parents[2]
GUIDE = ROOT / "docs" / "operations" / "guided-installation.md"


def test_installer_docs_say_garden_server_mode_was_removed() -> None:
    """Cairn v3.0.0 removed the installer's garden-server mode; no guide may use it."""
    guide = " ".join(GUIDE.read_text().split())
    assert "## Garden server mode was removed" in GUIDE.read_text()
    assert "Cairn v3.0.0 removed the installer's `garden-server` mode" in guide
    assert "with `mode_removed`" in guide
    # Cairn 2.x had no rollback or blitz for this mode: the remedy says so.
    assert "Cairn 2.x never offered `rollback` or `blitz` for this mode" in guide
    assert "remove its Garden with `garden-remove` from the `cairn-install`" in guide
    assert "guided-installation.md#garden-server-mode-was-removed" in " ".join(
        (ROOT / "docs" / "operations" / "managed-garden.md").read_text().split()
    )
    for relative in (
        "docs/install.md",
        "docs/operations/guided-installation.md",
        "docs/operations/managed-garden.md",
        "docs/garden.md",
        "README.md",
    ):
        text = (ROOT / relative).read_text()
        for removed in (
            "--mode garden-server",
            "install-garden-against-an-existing-cairn-server",
            "upgrade-a-garden-server-installation",
        ):
            assert removed not in text, f"{relative} still mentions {removed}"
    # The record's directory is removed by hand, so the guide must say what
    # goes first: the root-equivalent sudo policy and the cold copies.
    guide = " ".join(GUIDE.read_text().split())
    assert "First remove the sudo policy if you installed it." in guide
    assert "`garden-server.sudoers`" in guide
    assert "root-equivalent" in guide
    assert "`instance/garden-upgrades`" in guide


def test_guided_installation_stage_headings_match_workflow() -> None:
    text = GUIDE.read_text()
    headings = [
        line.removeprefix("### ")
        for line in text.splitlines()
        if line.startswith("### ") and " — " in line
    ]

    assert headings == [f"{key} — {title}" for key, title in STAGES]


def test_install_indexes_link_to_guided_installation() -> None:
    install = " ".join((ROOT / "docs" / "install.md").read_text().split())

    assert "operations/guided-installation.md" in install
    assert "One mode: a persistent Docker Compose project" in install
    assert "Three modes:" not in install
    assert "| `kubernetes` |" not in install
    assert "Its Kubernetes mode was removed in v3.0.0" in install
    assert ("operations/guided-installation.md#kubernetes-mode-was-removed") in install
    assert "docs/operations/guided-installation.md" in (ROOT / "README.md").read_text()


def test_installer_docs_say_disposable_and_native_modes_were_removed() -> None:
    """Cairn v3.0.0 left the installer Docker-only on Linux; no guide may offer more."""
    text = GUIDE.read_text()
    guide = " ".join(text.split())
    assert "## Disposable and native modes were removed" in text
    assert (
        "Cairn v3.0.0 removed the installer's `disposable` and `native` modes" in guide
    )
    assert "`--mode disposable` and `--mode native` are refused" in guide
    assert "with `mode_removed`" in guide
    assert "Roll it back or blitz it with the `cairn-install` from Cairn 2.x." in guide
    # The manual no-Docker procedures went with SQLite in v3.0.0.
    assert "The manual native installation and disposable script were removed" in guide
    for removed in (
        "docs/operations/native-installation.md",
        "docs/operations/manual-disposable-installation.md",
        "scripts/compose-acceptance",
    ):
        assert not (ROOT / removed).exists(), removed
    assert "**The installer supports Linux only.** macOS is not supported." in guide
    assert "### stop " not in text
    quickstart = " ".join((ROOT / "docs" / "quickstart.md").read_text().split())
    assert "./cairn-install --non-interactive --name trial --port" in quickstart
    assert "## Manual disposable script" not in quickstart
    for relative in (
        "docs/install.md",
        "docs/quickstart.md",
        "docs/operations/guided-installation.md",
        "docs/operations/managed-garden.md",
        "docs/operations/deployment.md",
        "docs/garden.md",
        "deploy/compose/README.md",
        "README.md",
    ):
        text = (ROOT / relative).read_text()
        assert "Three modes" not in text, relative
        # The guide's removal section names the refused options; nothing runs them.
        if relative != "docs/operations/guided-installation.md":
            assert "--keep-running" not in text, relative
        for removed in (
            "--mode disposable --",
            "--mode native --",
            "--mode disposable \\",
            "--mode native \\",
            "macos-native.md",
            "macos-foreground.md",
            "LaunchAgent",
            "disposable, native and Docker modes",
        ):
            assert removed not in text, f"{relative} still mentions {removed}"


def test_installer_docs_say_kubernetes_mode_was_removed() -> None:
    """Cairn v3.0.0 removed the installer's Kubernetes mode; no guide may use it."""
    guide = " ".join(GUIDE.read_text().split())
    assert "## Kubernetes mode was removed" in GUIDE.read_text()
    assert "Cairn v3.0.0 removed the installer's `kubernetes` mode" in guide
    assert "with `mode_removed`" in guide
    assert "Roll it back or blitz it with the `cairn-install` from Cairn 2.x." in guide
    for relative in (
        "docs/install.md",
        "docs/operations/guided-installation.md",
        "docs/operations/managed-garden.md",
        "docs/operations/deployment.md",
        "docs/garden.md",
        "README.md",
    ):
        text = (ROOT / relative).read_text()
        assert "Docker and Kubernetes modes" not in " ".join(text.split()), relative
        for removed in (
            "--mode kubernetes",
            "--kube-context",
            "--kube-image",
            "--kube-garden-receipt",
            "install-to-an-existing-kubernetes-namespace",
        ):
            assert removed not in text, f"{relative} still mentions {removed}"


def test_current_docs_offer_no_kubernetes_deployment() -> None:
    """Cairn v3.0.0 removed the Kubernetes deployment path; it ran on SQLite only."""
    install = " ".join((ROOT / "docs" / "install.md").read_text().split())
    assert (
        "## Kubernetes deployment was removed"
        in (ROOT / "docs" / "install.md").read_text()
    )
    assert "was removed in v3.0.0 because it ran on SQLite only" in install
    assert "Cairn v2.0.x keeps that path." in install
    assert "Cairn v3.0.0 runs on Docker Compose." in install
    deployment = " ".join(
        (ROOT / "docs" / "operations" / "deployment.md").read_text().split()
    )
    assert "Kubernetes deployment was removed in v3.0.0." in deployment
    assert "install.md#kubernetes-deployment-was-removed" in " ".join(
        GUIDE.read_text().split()
    )
    assert (
        "install.md#kubernetes-deployment-was-removed"
        in (ROOT / "README.md").read_text()
    )
    for removed in (
        "docs/operations/kubernetes-gateway.md",
        "docs/operations/kubernetes-site.md",
        "docs/operations/kubernetes-preflight.md",
        "deploy/kustomize",
        "scripts/fetch-kubectl",
        "scripts/kind-acceptance",
        "scripts/reference-acceptance",
    ):
        assert not (ROOT / removed).exists(), removed
    for relative in (
        "docs/install.md",
        "docs/operations/guided-installation.md",
        "docs/operations/managed-garden.md",
        "docs/operations/deployment.md",
        "docs/operations/backup-restore.md",
        "deploy/compose/README.md",
        "README.md",
    ):
        text = (ROOT / relative).read_text()
        for removed in (
            "kubernetes-installation",
            "kubernetes-gateway.md",
            "kubernetes-site.md",
            "kubernetes-preflight.md",
            "deploy/kustomize",
            "fetch-kubectl",
            "kubectl apply",
            "make render",
        ):
            assert removed not in text, f"{relative} still mentions {removed}"


def test_installer_docs_say_the_sqlite_store_was_removed() -> None:
    """Cairn v3.0.0 left the installer PostgreSQL-only; no guide may offer SQLite."""
    text = GUIDE.read_text()
    guide = " ".join(text.split())
    assert "## The SQLite store was removed" in text
    assert "Cairn v3.0.0 removed the installer's SQLite store" in guide
    assert "`--store sqlite` is refused as an invalid argument" in guide
    assert "with `store_removed`" in guide
    # The order matters: a 2.x blitz deletes the catalogue volume.
    assert (
        "its `rollback` keeps the catalogue volume and its `blitz` deletes it" in guide
    )
    assert "before any `blitz`" in guide
    assert "move the catalogue to PostgreSQL with `cairn store-move` on v2.0.x" in guide
    assert "Runs for every installation: PostgreSQL is the only store." in guide
    install = " ".join((ROOT / "docs" / "install.md").read_text().split())
    assert "guided-installation.md#the-sqlite-store-was-removed" in install
    for relative in (
        "docs/install.md",
        "docs/quickstart.md",
        "docs/operations/guided-installation.md",
        "docs/operations/managed-garden.md",
        "README.md",
    ):
        text = " ".join((ROOT / relative).read_text().split())
        for removed in (
            "selects the deprecated SQLite catalogue",
            "skipped with `--store sqlite`",
            "install again with `--store sqlite`",
            "installing again with `--store sqlite`",
            "The default PostgreSQL store",
        ):
            assert removed not in text, f"{relative} still says {removed}"
        # Only the guide names the option, to say it is refused.
        if relative != "docs/operations/guided-installation.md":
            assert "--store sqlite" not in text, relative


def test_installation_docs_make_external_inputs_explicit() -> None:
    guide = " ".join(GUIDE.read_text().split())
    garden = " ".join(
        (ROOT / "docs" / "operations" / "managed-garden.md").read_text().split()
    )
    public_readme_path = ROOT / "public-release" / "overlay" / "README.md"
    if not public_readme_path.exists():
        public_readme_path = ROOT / "README.md"
    public_readme = " ".join(public_readme_path.read_text().split())

    assert "scripts/generate-garden-tls" in garden
    assert "Stop Garden and preserve its data" in guide
    assert "managed Garden is appended as `; Garden`" in guide
    # The public repository on GitHub is the distribution source for the
    # public README (Operator, 20 September 2026); the private tree keeps the
    # distributor placeholder in install.md.
    assert "git clone https://github.com/veridian69/cairn.git" in public_readme
    assert "REPLACE_WITH_TRUSTED_REPOSITORY_URL" not in public_readme


def test_managed_garden_documents_recovery_and_docker_only_build() -> None:
    garden = " ".join(
        (ROOT / "docs" / "operations" / "managed-garden.md").read_text().split()
    )

    assert "### Recovery" in garden
    assert "Garden authority has expired; explicit recovery is required" in garden
    assert "needs_credential_recovery" in garden
    assert "There is no in-place re-issue path" in garden
    # The native Garden build went with the installer's native mode.
    assert "## Docker installation" in garden
    assert "builds a separate Garden image" in garden
    assert "instance/garden/go-build" not in garden
    assert "instance/garden/bin/garden" not in garden
    assert "`garden/scripts/install-user`" in garden


def test_installer_docs_offer_no_semantic_installation() -> None:
    """Cairn 3 removed Graphiti and FalkorDB; no guide may still install them."""
    for relative in (
        "docs/install.md",
        "docs/operations/guided-installation.md",
    ):
        text = (ROOT / relative).read_text()
        for removed in (
            "--semantic",
            "--falkordb-runtime",
            "--kube-falkordb-receipt",
            "--provider-key-file",
            "deploy/falkordb",
            "kubernetes-retrieval",
            "openai-api-key",
        ):
            assert removed not in text, f"{relative} still mentions {removed}"
    guide = " ".join(GUIDE.read_text().split())
    assert (
        "refuses every operation that would change it, with `semantic_removed`" in guide
    )


def _recovery_section(path: Path) -> str:
    text = path.read_text()
    return text[text.index("## Recover a lost administrator token\n") :]


def test_lost_token_recovery_runs_the_tested_script() -> None:
    """The recovery procedure is a script with tests, not a README block."""
    section = _recovery_section(ROOT / "deploy" / "compose" / "README.md")
    overlay = ROOT / "public-release" / "overlay" / "deploy" / "compose" / "README.md"
    if overlay.exists():
        assert _recovery_section(overlay) == section
    assert (ROOT / "scripts" / "recover-admin-token").exists()
    assert "scripts/recover-admin-token --realm REALM" in section
    assert "--from-result FILE --realm REALM" in section
    assert "jq 'del(.token)' FILE" in section
    assert "set -eu" not in section
    flat = " ".join(section.split())
    assert "recorded recovery realm shown by `cairn-install status`" in flat
    assert "-p cairn-install-NAME" in flat
    assert "`jq -r .credential_id FILE`" in flat
    guide = " ".join(GUIDE.read_text().split())
    assert "README.md#recover-a-lost-administrator-token" in guide
    assert "runs `scripts/recover-admin-token`" in guide
    assert "not yet supported by a scripted procedure" in guide
    assert "not yet supported by a scripted procedure" in flat
    assert "without Docker logging" in flat
    assert "The installer does not adopt a manually recovered credential" in guide
