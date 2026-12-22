"""The Home Assistant settings page's data rules, without any I/O: the draft made from what the helper holds, and the
arguments of the helper's mqtt_save made from the draft or from a certificate the person confirmed."""
from __future__ import annotations

import dataclasses

from hosepipe.display.ui import HomeAssistantDraft, MqttSave
from hosepipe.mqtt_link import BrokerUrlError, LinkState, LinkStatus, parse_broker_url
from hosepipe.system_protocol import MqttSettings


def draft_from(stored: MqttSettings) -> HomeAssistantDraft:
    # Nothing stored yet: the person came here to connect, so the switch starts on.
    return HomeAssistantDraft(enabled=stored.enabled if stored.configured else True,
                              broker_url=stored.broker_url or '', username=stored.username,
                              pin_certificate=stored.pin_certificate)


def has_password(draft: HomeAssistantDraft, stored: MqttSettings) -> bool:
    """A password is set: the one typed, or, while none was typed, the stored one."""
    return stored.has_password if draft.password is None else bool(draft.password)


def _is_same_broker(url: str, stored: MqttSettings) -> bool:
    if stored.broker_url is None:
        return False
    try:
        return parse_broker_url(stored.broker_url).url == parse_broker_url(url).url
    except BrokerUrlError:
        return False


def save_from(draft: HomeAssistantDraft, stored: MqttSettings) -> MqttSave:
    """Raises BrokerUrlError when the address is not usable."""
    address = parse_broker_url(draft.broker_url)
    pin = draft.pin_certificate and address.tls
    # The confirmed fingerprint belongs to the broker it was confirmed for.
    fingerprint = stored.certificate_fingerprint if pin and _is_same_broker(address.url, stored) else None
    return MqttSave(draft.enabled, address.url, draft.username, draft.password, pin, fingerprint)


def offer_to_confirm(status: LinkStatus | None, stored: MqttSettings | None) -> str | None:
    """The fingerprint the person may confirm: only one the bridge offered for the broker stored now. Right after a
    save to another broker the old status (and its offer) is still there until the restarted bridge replaces it."""
    if status is None or stored is None or status.offered_fingerprint is None or status.broker_url is None:
        return None
    if status.state not in (LinkState.CERTIFICATE_UNCONFIRMED, LinkState.CERTIFICATE_CHANGED):
        return None
    return status.offered_fingerprint if _is_same_broker(status.broker_url, stored) else None


def trust_from(stored: MqttSettings, offered_fingerprint: str) -> MqttSave:
    """The stored settings, unchanged, with the offered certificate confirmed; the stored password stays."""
    return MqttSave(stored.enabled, stored.broker_url or '', stored.username, None, True, offered_fingerprint)


def stored_after(stored: MqttSettings, save: MqttSave) -> MqttSettings:
    """What the helper holds once it has taken `save`."""
    password_is_set = stored.has_password if save.password is None else bool(save.password)
    return dataclasses.replace(stored, configured=True, enabled=save.enabled, broker_url=save.broker_url,
                               username=save.username, has_password=password_is_set,
                               pin_certificate=save.pin_certificate,
                               certificate_fingerprint=save.certificate_fingerprint)
