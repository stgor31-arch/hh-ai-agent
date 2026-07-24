import pytest

from ops.hh_auth_runtime.smoke import run_local_tls_smoke


@pytest.mark.asyncio
async def test_local_tls_display_smoke_is_machine_verifiable():
    result = await run_local_tls_smoke()

    assert result == {
        "http_client_ca_verified": True,
        "browser_spki_pinned": True,
        "fake_hh_tls": True,
        "top_level_window": True,
        "csp_hardened": True,
        "origin_rejected": True,
        "app_login_token_single_use": True,
        "access_token_replay_rejected": True,
        "opaque_websocket": True,
        "single_lease": True,
        "reload_resume": True,
        "reopen_resume": True,
        "spent_original_link_resume": True,
        "dropped_browser_reconnect": True,
        "stale_lease_recovered": True,
        "revoked_socket_closed": True,
        "expired_socket_closed": True,
        "snapshot": True,
        "idempotent_destroy_retry": True,
        "destroy_revoked": True,
    }
