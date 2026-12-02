from __future__ import annotations

from pathlib import Path

import pytest

from gcc_env.config import Config
from gcc_env.errors import UsageError


def test_config_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GE_ROOT", str(tmp_path / "root"))
    config = Config.load()
    assert config.root == (tmp_path / "root").resolve()
    assert config.platform.conda_subdir
    assert config.defaults.python == "3.12"
    assert config.defaults.runtime == "static"
    assert config.channels == ("conda-forge",)


def test_config_file_and_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text(
        """
[defaults]
gcc = "13.3"
sysroot = "2.28"
python = "3.11"
runtime = "bundle"
tools = ["cmake"]
channels = ["https://example.invalid/conda"]
download_timeout = 12
""",
        encoding="utf-8",
    )
    config = Config.load(root)
    assert config.defaults.gcc == "13.3"
    assert config.defaults.sysroot == "2.28"
    assert config.defaults.python == "3.11"
    assert config.defaults.runtime == "bundle"
    assert config.defaults.tools == ("cmake",)
    assert config.channels == ("https://example.invalid/conda",)
    assert config.download_timeout == 12

    monkeypatch.setenv("GE_GCC", "15")
    monkeypatch.setenv("GE_CONDA_CHANNELS", "conda-forge,https://mirror.invalid")
    config = Config.load(root)
    assert config.defaults.gcc == "15"
    assert config.channels == ("conda-forge", "https://mirror.invalid")


def test_invalid_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text("[defaults]\nruntime = 'broken'\n", encoding="utf-8")
    with pytest.raises(UsageError):
        Config.load(root)


def test_invalid_toml(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text("[defaults\n", encoding="utf-8")
    with pytest.raises(UsageError):
        Config.load(root)


# ---------------------------------------------------------------------------
# TLS policy: GE_SSL_VERIFY / GE_CA_BUNDLE and their config.toml twins
# ---------------------------------------------------------------------------


def test_tls_verification_is_on_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = Config.load(tmp_path)
    assert config.ssl_verify is True
    assert config.ca_bundle is None
    assert config.as_dict()["ssl_verify"] is True
    assert config.as_dict()["ca_bundle"] is None


@pytest.mark.parametrize("value", ["0", "false", "FALSE", " no ", "off"])
def test_ssl_verify_false_disables_verification_and_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys, value: str
) -> None:
    monkeypatch.setenv("GE_SSL_VERIFY", value)

    assert Config.load(tmp_path).ssl_verify is False

    err = capsys.readouterr().err
    assert "TLS certificate verification is disabled" in err
    assert "GE_SSL_VERIFY=false" in err


@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_ssl_verify_true_keeps_verification_silently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys, value: str
) -> None:
    monkeypatch.setenv("GE_SSL_VERIFY", value)

    assert Config.load(tmp_path).ssl_verify is True

    assert "TLS" not in capsys.readouterr().err


@pytest.mark.parametrize("value", ["flase", "maybe", "2"])
def test_invalid_ssl_verify_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    monkeypatch.setenv("GE_SSL_VERIFY", value)
    with pytest.raises(UsageError, match="true or false") as info:
        Config.load(tmp_path)
    assert "GE_SSL_VERIFY" in info.value.hint


def test_ssl_verify_reads_config_toml_and_the_environment_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text("[defaults]\nssl_verify = false\n", encoding="utf-8")

    assert Config.load(root).ssl_verify is False
    assert "TLS certificate verification is disabled" in capsys.readouterr().err

    monkeypatch.setenv("GE_SSL_VERIFY", "true")
    assert Config.load(root).ssl_verify is True
    assert "TLS" not in capsys.readouterr().err


@pytest.mark.parametrize("toml_value", ["0", "2", "'nope'"])
def test_invalid_ssl_verify_in_config_toml_is_a_usage_error(
    tmp_path: Path, toml_value: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text(f"[defaults]\nssl_verify = {toml_value}\n", encoding="utf-8")
    with pytest.raises(UsageError, match="true or false"):
        Config.load(root)


def test_ca_bundle_is_resolved_to_an_absolute_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundle = tmp_path / "corp-ca.pem"
    bundle.write_text("", encoding="utf-8")
    monkeypatch.setenv("GE_CA_BUNDLE", str(bundle))

    config = Config.load(tmp_path)

    assert config.ca_bundle == str(bundle.resolve())
    assert config.ssl_verify is True


def test_ca_bundle_reads_config_toml_and_the_environment_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = tmp_path / "first.pem", tmp_path / "second.pem"
    for path in (first, second):
        path.write_text("", encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text(
        f'[defaults]\nca_bundle = "{first.as_posix()}"\n', encoding="utf-8"
    )

    assert Config.load(root).ca_bundle == str(first.resolve())

    monkeypatch.setenv("GE_CA_BUNDLE", str(second))
    assert Config.load(root).ca_bundle == str(second.resolve())


def test_missing_ca_bundle_is_a_usage_error_before_any_network_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GE_CA_BUNDLE", str(tmp_path / "nowhere.pem"))

    with pytest.raises(UsageError, match="does not point to a file") as info:
        Config.load(tmp_path)
    assert "GE_CA_BUNDLE" in info.value.hint


def test_non_string_ca_bundle_in_config_toml_is_a_usage_error(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "config.toml").write_text("[defaults]\nca_bundle = 42\n", encoding="utf-8")
    with pytest.raises(UsageError, match="PEM file"):
        Config.load(root)
