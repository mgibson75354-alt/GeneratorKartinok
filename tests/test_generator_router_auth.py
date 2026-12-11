"""Offline only. No API calls to MAX, YDB or the image provider."""
import hashlib
import hmac
import json
import time
from importlib import import_module
from urllib.parse import urlencode
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import auth

module = import_module("backend.app")
OLD, ROUTER = "local-test-old", "local-test-router"

def signed(key, *, timestamp=None):
    fields = {
        "auth_date": str(int(time.time()) if timestamp is None else timestamp),
        "user": json.dumps({"id":12345, "first_name":"Sample"}),
        "start_param":"generator",
    }
    secret = hmac.new(b"WebAppData", key.encode(), hashlib.sha256).digest()
    check = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)

@pytest.fixture
def both_keys(monkeypatch):
    monkeypatch.setenv("MAX_BOT_TOKEN", OLD)
    monkeypatch.setenv("MAX_ROUTER_BOT_TOKEN", ROUTER)
    monkeypatch.setenv("SESSION_SECRET", "local-test-session-not-a-secret")

@pytest.mark.parametrize("key", (OLD, ROUTER))
def test_both_bots_share_user_and_still_require_subscription(key, both_keys, monkeypatch):
    calls, registrations = [], []
    monkeypatch.setenv("MAX_CHANNEL_ID","-1")
    monkeypatch.setenv("REQUIRE_CHANNEL_SUBSCRIPTION","1")
    monkeypatch.setattr(module, "db", lambda: SimpleNamespace(register=lambda *x: registrations.append(x)))
    monkeypatch.setattr(auth,"is_subscriber",lambda *x: calls.append(x) or True)
    result = module.signin(module.SignIn(init_data=signed(key)))
    assert result["user_id"] == auth.verify(result["token"]) == "12345"
    assert calls == [("12345",OLD,"-1")]
    assert len(registrations)==1
    monkeypatch.setattr(auth,"is_subscriber",lambda *x: False)
    with pytest.raises(HTTPException) as exc:
        module.signin(module.SignIn(init_data=signed(key)))
    assert exc.value.status_code == 403
    assert len(registrations)==1

def test_signature_gate_and_old_only_mode(both_keys, monkeypatch):
    expired=signed(ROUTER,timestamp=int(time.time())-3601)
    for invalid in (signed("other"),signed(ROUTER).replace("12345","54321"),expired,signed(ROUTER)+"&flag"):
        with pytest.raises(auth.AuthError):
            auth.validate_generator_launch(invalid)
    monkeypatch.delenv("MAX_ROUTER_BOT_TOKEN")
    assert auth.validate_generator_launch(signed(OLD))["user_id"] == "12345"
    with pytest.raises(auth.AuthError):
        auth.validate_generator_launch(signed(ROUTER))

def test_no_consent_field_required_for_generation(both_keys,monkeypatch):
    # Stop at the local ledger mock, before a provider call.
    monkeypatch.setenv("GENERATION_ENABLED","1")
    monkeypatch.setenv("REAPI_API_KEY","local-placeholder")
    called=[]
    monkeypatch.setattr(module,"db",lambda: SimpleNamespace(reserve=lambda *args: called.append(args) or ({"job_id":"job","status":"completed"},False)))
    p=module.Generate(request_id="12345678",prompt="  Кот  ")
    assert module.generate(p,"12345")["status"]=="completed"
    assert called[0][3].startswith("Кот\n")
