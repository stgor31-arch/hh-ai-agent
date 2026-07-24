import pytest

from ops.hh_auth_runtime.smoke import run_local_tls_smoke


@pytest.mark.asyncio
async def test_local_tls_display_smoke_is_machine_verifiable():
    result = await run_local_tls_smoke()

    assert result == {
        "tls_verified": True,
        "fake_hh_tls": True,
        "top_level_window": True,
        "csp_hardened": True,
        "origin_rejected": True,
        "one_time_redeem": True,
        "opaque_websocket": True,
        "single_lease": True,
        "revoked_socket_closed": True,
        "expired_socket_closed": True,
        "snapshot": True,
        "idempotent_destroy_retry": True,
        "destroy_revoked": True,
    }
