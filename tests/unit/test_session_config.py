"""The credential chain, profiles, the config file and endpoint resolution."""
from __future__ import annotations

import logging
import os
import pickle

import pytest

import corra
from corra.config import Config
from corra.exceptions import (
    InvalidConfigError,
    InvalidEndpointError,
    InvalidRegionError,
    NoCredentialsError,
    NoRegionError,
    PartialCredentialsError,
    ProfileNotFoundError,
    UnknownServiceError,
)
from tests.conftest import KEY_ID, SECRET

OTHER_ID = "CAKEXAMPLE2EXAMPLE22"


def write(home, name, text):
    path = home / ".corra" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    if name == "credentials":
        path.chmod(0o600)
    return path


def test_no_credentials_lists_where_it_looked(isolated):
    with pytest.raises(NoCredentialsError) as info:
        corra.client("datawarehouse", region_name="ng")
    msg = str(info.value)
    assert "CORRA_ACCESS_KEY_ID" in msg and "credentials" in msg


def test_environment_credentials(monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    creds = corra.Session().get_credentials()
    assert creds.access_key_id == KEY_ID and creds.method == "env"


def test_partial_environment_credentials(monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    with pytest.raises(PartialCredentialsError):
        corra.Session().get_credentials()


def test_explicit_beats_environment(monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    creds = corra.Session(access_key_id=OTHER_ID, secret_access_key="y" * 40).get_credentials()
    assert creds.access_key_id == OTHER_ID and creds.method == "explicit"


def test_shared_credentials_file_and_profiles(isolated, monkeypatch):
    write(isolated, "credentials", f"[default]\ncorra_access_key_id = {KEY_ID}\ncorra_secret_access_key = {SECRET}\n"
                                   f"[uploads]\ncorra_access_key_id = {OTHER_ID}\ncorra_secret_access_key = {'z' * 40}\n")
    write(isolated, "config", "[default]\nregion = ng\n[profile uploads]\nregion = dev\nmax_attempts = 8\n"
                              "datawarehouse =\n    read_timeout = 120\n    max_attempts = 9\n")
    s = corra.Session()
    assert s.get_credentials().access_key_id == KEY_ID and s.region_name == "ng"
    u = corra.Session(profile_name="uploads")
    assert u.get_credentials().access_key_id == OTHER_ID and u.region_name == "dev"
    assert u.available_profiles == ["default", "uploads"]
    monkeypatch.setenv("CORRA_PROFILE", "uploads")
    assert corra.Session().get_credentials().access_key_id == OTHER_ID
    dw = u.client("datawarehouse")
    assert dw.meta.config.read_timeout == 120 and dw.meta.config.max_attempts == 9
    ai = u.client("intelligence")
    assert ai.meta.config.max_attempts == 8 and ai.meta.config.read_timeout == 60
    assert dw.meta.endpoint_url == "https://dev-console.corra.timefiber.co/api/public"
    assert dw.meta.token_url == "https://dev-id.corra.timefiber.co/oauth2/token"
    dw.close()
    ai.close()


def test_explicit_profile_ignores_environment_key(isolated, monkeypatch):
    write(isolated, "credentials", f"[uploads]\ncorra_access_key_id = {OTHER_ID}\ncorra_secret_access_key = {'z' * 40}\n")
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    assert corra.Session(profile_name="uploads").get_credentials().access_key_id == OTHER_ID
    assert corra.Session().get_credentials().access_key_id == KEY_ID


def test_unknown_profile(isolated, monkeypatch):
    with pytest.raises(ProfileNotFoundError):
        corra.Session(profile_name="nope")
    monkeypatch.setenv("CORRA_PROFILE", "nope")
    with pytest.raises(ProfileNotFoundError):
        corra.Session()


def test_exposed_credentials_file_warns(isolated, caplog):
    path = write(isolated, "credentials", f"[default]\ncorra_access_key_id = {KEY_ID}\ncorra_secret_access_key = {SECRET}\n")
    if os.name != "posix":
        pytest.skip("POSIX permissions")
    path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="corra"):
        corra.Session().get_credentials()
    assert "can be read by other users" in caplog.text


def test_credentials_never_show_the_secret():
    creds = corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET).get_credentials()
    assert SECRET not in repr(creds) and SECRET not in str(creds)
    assert "CAKQ…5C7H" in repr(creds)
    with pytest.raises(TypeError):
        pickle.dumps(creds)


def session():
    """A new session reads the environment as it is now (as boto3's does)."""
    return corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET)


def test_region_resolution_and_validation(monkeypatch):
    s = session()
    with pytest.raises(NoRegionError):
        s.client("datawarehouse")
    # Same settings as the Java and .NET SDKs: CORRA_REGION only (no CORRA_CELL alias).
    monkeypatch.setenv("CORRA_CELL", "stg")
    with pytest.raises(NoRegionError):
        session().client("datawarehouse")
    monkeypatch.setenv("CORRA_REGION", "stg")
    s = session()
    c = s.client("datawarehouse")
    assert c.meta.region_name == "stg"
    c.close()
    monkeypatch.setenv("CORRA_REGION", "ng")
    s = session()
    c = s.client("datawarehouse")
    assert c.meta.region_name == "ng"
    assert c.meta.endpoint_url == "https://ng-console.corra.timefiber.co/api/public"
    c.close()
    c = s.client("dbaas", cell="dev")
    assert c.meta.endpoint_url == "https://dev-dbaas-api.corra.timefiber.co"
    c.close()
    with pytest.raises(InvalidRegionError):
        s.client("datawarehouse", region_name="NG/evil")


def test_endpoint_overrides(monkeypatch):
    monkeypatch.setenv("CORRA_ENDPOINT_URL_DATAWAREHOUSE", "https://dw.private.example/api/public/")
    monkeypatch.setenv("CORRA_ENDPOINT_URL_ACCOUNT", "https://id.private.example/oauth2/token")
    s = corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET, region_name="ng")
    c = s.client("datawarehouse")
    assert c.meta.endpoint_url == "https://dw.private.example/api/public"
    assert c.meta.token_url == "https://id.private.example/oauth2/token"
    c.close()
    c = s.client("intelligence")
    assert c.meta.endpoint_url == "https://ng.corra.timefiber.co/v1/analytics"
    c.close()
    c = s.client("datawarehouse", endpoint_url="http://127.0.0.1:8080/api/public")
    assert c.meta.endpoint_url.startswith("http://127.0.0.1")
    c.close()
    for bad in ("http://dw.example.com", "ftp://x", "https://user:pw@x.example", "https://x.example/?a=1"):
        with pytest.raises(InvalidEndpointError):
            s.client("datawarehouse", endpoint_url=bad)


def test_config_resolution_order(isolated, monkeypatch):
    write(isolated, "config", "[default]\nregion = ng\nmax_attempts = 7\nretry_mode = adaptive\n")
    s = corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET)
    c = s.client("datawarehouse")
    assert (c.meta.config.max_attempts, c.meta.config.retry_mode) == (7, "adaptive")
    c.close()
    monkeypatch.setenv("CORRA_MAX_ATTEMPTS", "6")
    s = corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET)
    c = s.client("datawarehouse")
    assert c.meta.config.max_attempts == 6
    c.close()
    c = s.client("datawarehouse", config=Config(retries={"max_attempts": 2, "mode": "standard"}))
    assert (c.meta.config.max_attempts, c.meta.config.retry_mode) == (2, "standard")
    assert c.meta.config.sources["max_attempts"] == "code"
    c.close()


def test_invalid_config_values(isolated, monkeypatch):
    def s():
        return corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET, region_name="ng")

    monkeypatch.setenv("CORRA_RETRY_MODE", "legacy")
    with pytest.raises(InvalidConfigError):
        s().client("datawarehouse")
    monkeypatch.delenv("CORRA_RETRY_MODE")
    monkeypatch.setenv("CORRA_CA_BUNDLE", "/nonexistent/ca.pem")
    with pytest.raises(InvalidConfigError):
        s().client("datawarehouse")
    with pytest.raises(TypeError):
        Config(region="ng")
    with pytest.raises(InvalidConfigError):
        Config(retries={"mode": "turbo"})


def test_ca_bundle_and_proxy(tmp_path):
    import certifi

    ca = tmp_path / "corp-ca.pem"
    ca.write_text(open(certifi.where()).read())
    s = corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET, region_name="ng")
    c = s.client("datawarehouse", config=Config(ca_bundle=str(ca), proxies={"https": "http://proxy.internal:3128"}))
    assert c.meta.config.ca_bundle == str(ca)
    assert any("proxy.internal" in repr(t) or getattr(getattr(t, "_pool", None), "_proxy_url", None)
               for t in c._http._mounts.values())
    c.close()


def test_unknown_service():
    with pytest.raises(UnknownServiceError):
        corra.Session(access_key_id=KEY_ID, secret_access_key=SECRET, region_name="ng").client("s3")


def test_config_merge():
    a = Config(region_name="ng", retries={"mode": "adaptive"})
    b = a.merge(Config(retries={"max_attempts": 3}, read_timeout=5))
    assert b.region_name == "ng" and b.retries == {"mode": "adaptive", "max_attempts": 3} and b.read_timeout == 5


def test_default_session_and_setup(monkeypatch):
    monkeypatch.setenv("CORRA_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("CORRA_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("CORRA_REGION", "ng")
    c = corra.client("datawarehouse")
    assert c.meta.region_name == "ng"
    c.close()
    corra.setup_default_session(region_name="dev")
    c = corra.client("datawarehouse")
    assert c.meta.region_name == "dev"
    c.close()
    assert sorted(corra.Session().get_available_services()) == ["datawarehouse", "dbaas", "intelligence"]
