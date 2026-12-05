"""Store rules as plain code. No model decides any of this."""
from __future__ import annotations

from dataclasses import asdict, dataclass

REFUNDABLE_CHARGES = {"express_shipping", "standard_shipping", "restocking", "late_return", "gift_wrap",
                      "international_shipping"}
YEARLY_REFUNDS = {"standard": 1, "plus": 3}
MIN_TENURE_MONTHS = 3
ID_DOCUMENTS = {"passport", "drivers_license", "state_id", "utility_bill"}


@dataclass
class Decision:
    allowed: bool
    needs_human: bool
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def charge_refund(*, charge_type: str, amount: float, charge_status: str, tier: str, tenure_months: int,
                  refunds_last_12m: int, auto_limit: float) -> Decision:
    if charge_status == "refunded":
        return Decision(False, False, "That charge was already refunded.")
    if charge_type not in REFUNDABLE_CHARGES:
        return Decision(False, False, f"{charge_type.replace('_', ' ')} charges are not refundable.")
    if tenure_months < MIN_TENURE_MONTHS:
        return Decision(False, False, f"Courtesy refunds start after {MIN_TENURE_MONTHS} months as a customer.")
    if refunds_last_12m >= YEARLY_REFUNDS.get(tier, 1):
        return Decision(False, False, "This year's courtesy refund allowance is already used.")
    if charge_type == "international_shipping":
        return Decision(True, True, "International shipping refunds need a specialist's sign-off.")
    if amount > auto_limit:
        return Decision(True, True, f"Refunds over ${auto_limit:.0f} need a specialist's sign-off.")
    return Decision(True, False, "Courtesy refund approved.")


def address_change(new_address: str) -> Decision:
    if len(new_address.strip()) < 10 or not any(ch.isdigit() for ch in new_address):
        return Decision(False, False, "Please give the full new address, including the street number.")
    return Decision(True, True, "Address changes are checked by a specialist before they take effect.")


def return_label(open_requests_this_month: int, verification_status: str) -> Decision:
    if verification_status == "pending":
        return Decision(False, False, "Return labels are available once identity verification is complete.")
    if open_requests_this_month:
        return Decision(False, False, "A return label was already sent this month.")
    return Decision(True, False, "Prepaid return label emailed; drop the parcel off within 14 days.")


def id_verification(document_type: str) -> Decision:
    if document_type not in ID_DOCUMENTS:
        return Decision(False, False, "We accept a passport, driver's license, state ID or a recent utility bill.")
    return Decision(True, True, "Documents are checked by our verification team, usually within 2 business days.")
