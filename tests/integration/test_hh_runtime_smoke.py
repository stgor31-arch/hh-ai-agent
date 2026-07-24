import pytest

from ops.hh_auth_runtime.smoke import run_local_tls_smoke


@pytest.mark.asyncio
async def test_local_tls_display_smoke_is_machine_verifiable():
    result = await run_local_tls_smoke()

    assert result == {
        "fake_hh_tls": True,
        "display_tls": True,
        "one_time_redeem": True,
        "opaque_websocket": True,
        "snapshot": True,
        "destroy_revoked": True,
    }
