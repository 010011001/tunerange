from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_app_unit_has_the_memory_caps_from_the_spec():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "MemoryHigh=4G" in unit
    assert "MemoryMax=6G" in unit
    assert "MemorySwapMax=4G" in unit


def test_app_unit_waits_for_the_external_disk():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "RequiresMountsFor=/mnt/external" in unit


def test_app_unit_binds_only_to_localhost_on_8800():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "127.0.0.1" in unit
    assert "8800" in unit
    assert "0.0.0.0" not in unit


def test_app_unit_keeps_scratch_off_the_nvme():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "TUNERANGE_DATA_DIR=/mnt/external" in unit


def test_app_unit_sets_pythonpath_so_uvicorn_can_import_the_package():
    # There is no editable install: the venv is kept independent of any one
    # checkout, so the unit has to say where the source lives.
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "PYTHONPATH=/mnt/external/Projects/tunerange/src" in unit


def test_app_unit_restarts_on_failure():
    assert "Restart=on-failure" in (DEPLOY / "tunerange.service").read_text()


def test_app_unit_runs_as_the_owner_not_root():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "User=reymarkfallorina" in unit


def test_ngrok_unit_tunnels_8800_and_waits_for_the_app():
    unit = (DEPLOY / "tunerange-ngrok.service").read_text()
    assert "ngrok http 8800" in unit
    assert "ExecStartPre" in unit
    assert "tunerange-wait-app" in unit


def test_ngrok_unit_documents_the_single_agent_constraint():
    unit = (DEPLOY / "tunerange-ngrok.service").read_text()
    assert "ERR_NGROK_334" in unit


def test_wait_script_is_executable_and_polls_the_port():
    script = DEPLOY / "tunerange-wait-app"
    assert script.stat().st_mode & 0o111, "wait script must be executable"
    body = script.read_text()
    assert "8800" in body
    assert body.startswith("#!")


def test_readme_explains_how_to_hand_the_tunnel_back():
    readme = (DEPLOY / "README.md").read_text()
    assert "tradingbot-ngrok" in readme
    assert "singerist" in readme.lower()


def test_app_unit_puts_the_venv_on_PATH_so_yt_dlp_resolves():
    """ingest calls the bare name `yt-dlp`, which lives only in the venv.

    systemd's default PATH is /usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
    :/snap/bin and does not include it, so without this every URL submission
    fails with "yt-dlp is not installed".
    """
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "Environment=PATH=" in unit
    path_line = next(l for l in unit.splitlines() if l.startswith("Environment=PATH="))
    assert "/mnt/external/Projects/tunerange/.venv/bin" in path_line
    assert "/usr/bin" in path_line, "ffmpeg and ffprobe must still resolve"


def test_app_unit_reads_the_owner_key_from_a_root_only_file():
    """The key is a secret: it lives in /etc/tunerange/owner.env (root, 600),
    never in the unit or the repo. Without the file nothing can change."""
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "EnvironmentFile=-/etc/tunerange/owner.env" in unit
    assert "TUNERANGE_OWNER_KEY=" not in unit


def test_app_unit_allows_at_most_two_heavy_jobs():
    unit = (DEPLOY / "tunerange.service").read_text()
    assert "Environment=TUNERANGE_MAX_CONCURRENCY=2" in unit
