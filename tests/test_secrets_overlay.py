"""Credentials come from secrets.toml / env, never from committed config."""
from pathlib import Path
from backend.settings import _overlay_secrets


def test_secrets_file_and_env_override(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    (tmp_path / "secrets.toml").write_text('[broker]\ndhan_access_token = "filetok"\ndhan_client_id = "c1"\n')
    monkeypatch.delenv("IRONDESK_DHAN_ACCESS_TOKEN", raising=False)
    out = _overlay_secrets({"broker": {"primary": "nse_scrape", "dhan_access_token": ""}}, cfg)
    assert out["broker"]["dhan_access_token"] == "filetok"
    assert out["broker"]["dhan_client_id"] == "c1"
    assert out["broker"]["primary"] == "nse_scrape"
    monkeypatch.setenv("IRONDESK_DHAN_ACCESS_TOKEN", "envtok")
    out = _overlay_secrets({"broker": {}}, cfg)
    assert out["broker"]["dhan_access_token"] == "envtok"


def test_no_secrets_is_a_noop(tmp_path, monkeypatch):
    for k in ("DHAN_ACCESS_TOKEN", "DHAN_CLIENT_ID", "UPSTOX_ACCESS_TOKEN"):
        monkeypatch.delenv(f"IRONDESK_{k}", raising=False)
    cfg = tmp_path / "config.toml"; cfg.write_text("")
    assert _overlay_secrets({"broker": {"primary": "x"}}, cfg)["broker"] == {"primary": "x"}


def test_secrets_file_is_gitignored():
    gi = (Path(__file__).resolve().parents[1] / ".gitignore").read_text().split()
    assert "secrets.toml" in gi
