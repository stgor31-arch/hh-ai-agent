"""Fail-closed Robokassa SHA-256 signing and notification verification."""

import hashlib
import hmac
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping
from urllib.parse import quote


PRICE = Decimal("290.00")
ITEM_NAME = "Доступ к сервису поиска вакансий на 30 дней"


class InvalidRobokassaSignature(ValueError):
    pass


@dataclass(frozen=True)
class RobokassaConfig:
    merchant_login: str
    password1: str
    password2: str
    test_password1: str
    test_password2: str
    test_mode: bool
    payment_method: str


@dataclass(frozen=True)
class VerifiedRobokassaPayment:
    inv_id: int
    amount: Decimal
    order_id: str
    receipt_reference: str = ""
    test_mode: bool = False


class RobokassaClient:
    checkout_url = "https://auth.robokassa.ru/Merchant/Index.aspx"

    def __init__(self, config: RobokassaConfig):
        self.config = config

    @staticmethod
    def signature(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _custom(parameters: Mapping[str, str]) -> str:
        return ":".join(
            "%s=%s" % (key, parameters[key])
            for key in sorted(parameters)
            if key.startswith("Shp_")
        )

    def build_checkout(self, *, inv_id, order_id, description, receipt):
        out_sum = format(PRICE, ".2f")
        custom = {"Shp_order": order_id}
        password = (
            self.config.test_password1
            if self.config.test_mode
            else self.config.password1
        )
        receipt_json = json.dumps(
            receipt, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        base = "%s:%s:%d:%s:%s:%s" % (
            self.config.merchant_login,
            out_sum,
            inv_id,
            receipt_json,
            password,
            self._custom(custom),
        )
        result = {
            "MerchantLogin": self.config.merchant_login,
            "OutSum": out_sum,
            "InvId": str(inv_id),
            "Description": description[:100],
            "Receipt": receipt_json,
            "SignatureValue": self.signature(base),
            **custom,
        }
        if self.config.test_mode:
            result["IsTest"] = "1"
        return result

    def checkout_link(self, parameters):
        return self.checkout_url + "?" + "&".join(
            "%s=%s" % (quote(str(key), safe=""), quote(str(value), safe=""))
            for key, value in parameters.items()
        )

    def _result_signature(self, *, out_sum, inv_id, order_id):
        password = (
            self.config.test_password2
            if self.config.test_mode
            else self.config.password2
        )
        return self.signature(
            "%s:%s:%s:Shp_order=%s" % (out_sum, inv_id, password, order_id)
        )

    def sign_result_fixture(self, *, out_sum, inv_id, order_id):
        return {
            "OutSum": out_sum,
            "InvId": str(inv_id),
            "Shp_order": order_id,
            "SignatureValue": self._result_signature(
                out_sum=out_sum, inv_id=inv_id, order_id=order_id
            ),
        }

    def verify_result_notification(self, form):
        try:
            if {key for key in form if key.startswith("Shp_")} != {"Shp_order"}:
                raise ValueError
            out_sum = str(form["OutSum"])
            inv_text = str(form["InvId"])
            order_id = str(form["Shp_order"])
            supplied = str(form["SignatureValue"]).lower()
            inv_id = int(inv_text)
            amount = Decimal(out_sum)
            if (
                inv_id <= 0
                or not amount.is_finite()
                or amount != PRICE
                or not (8 <= len(order_id) <= 64)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise InvalidRobokassaSignature("invalid result notification") from exc
        expected = self._result_signature(
            out_sum=out_sum, inv_id=inv_text, order_id=order_id
        )
        if not hmac.compare_digest(supplied, expected):
            raise InvalidRobokassaSignature("invalid result notification")
        return VerifiedRobokassaPayment(
            inv_id=inv_id,
            amount=amount,
            order_id=order_id,
            receipt_reference=str(form.get("ReceiptId", ""))[:255],
            test_mode=self.config.test_mode,
        )
