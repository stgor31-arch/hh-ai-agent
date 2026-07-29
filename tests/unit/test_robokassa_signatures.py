from decimal import Decimal

import pytest

from app.services.robokassa import (
    InvalidRobokassaSignature,
    RobokassaClient,
    RobokassaConfig,
)


@pytest.fixture
def robokassa():
    return RobokassaClient(
        RobokassaConfig(
            merchant_login="hh-service",
            password1="prod-one",
            password2="prod-two",
            test_password1="test-one",
            test_password2="test-two",
            test_mode=True,
            payment_method="full_payment",
        )
    )


def test_checkout_signature_sorts_custom_parameters_and_uses_test_password(robokassa):
    checkout = robokassa.build_checkout(
        inv_id=42,
        order_id="ord_A1xx",
        description="Доступ",
        receipt={"sno": "npat", "items": []},
    )

    assert checkout["OutSum"] == "290.00"
    assert checkout["IsTest"] == "1"
    assert checkout["Shp_order"] == "ord_A1xx"
    assert checkout["SignatureValue"] == (
        "9d4e37df801078013e7ec9688ebb7f889cbe9dc233dc9da6276710d7fae9caa5"
    )


def test_result_signature_rejects_changed_amount(robokassa):
    form = {
        "OutSum": "290.00",
        "InvId": "42",
        "Shp_order": "ord_A1xx",
        "SignatureValue": (
            "2cb770e10ac132f75519fb6886b44cbd8a1a5956c34b09cce0e1e9502591b62a"
        ),
    }
    form["OutSum"] = "291.00"

    with pytest.raises(InvalidRobokassaSignature):
        robokassa.verify_result_notification(form)


def test_result_verification_returns_decimal_and_rejects_mixed_credentials(robokassa):
    signed = robokassa.sign_result_fixture(
        out_sum="290.00", inv_id=42, order_id="ord_A1xx"
    )
    verified = robokassa.verify_result_notification(signed)
    assert verified.amount == Decimal("290.00")
    assert verified.inv_id == 42
    assert verified.order_id == "ord_A1xx"

    signed["SignatureValue"] = RobokassaClient.signature(
        "290.00:42:prod-two:Shp_order=ord_A1xx"
    )
    with pytest.raises(InvalidRobokassaSignature):
        robokassa.verify_result_notification(signed)


def test_result_rejects_unexpected_custom_parameter(robokassa):
    signed = robokassa.sign_result_fixture(
        out_sum="290.00", inv_id=42, order_id="ord_A1xx"
    )
    signed["Shp_owner"] = "another-tenant"

    with pytest.raises(InvalidRobokassaSignature):
        robokassa.verify_result_notification(signed)


def test_result_accepts_provider_decimal_scale_but_signs_raw_value(robokassa):
    signed = robokassa.sign_result_fixture(
        out_sum="290.000000", inv_id=42, order_id="ord_A1xx"
    )
    assert robokassa.verify_result_notification(signed).amount == Decimal("290.000000")
    signed["OutSum"] = "290.00"
    with pytest.raises(InvalidRobokassaSignature):
        robokassa.verify_result_notification(signed)
