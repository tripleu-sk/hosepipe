"""How the Home Assistant link is doing, in words and colour: shared by the Settings row and the Home Assistant page."""
from __future__ import annotations

from hosepipe.display import theme
from hosepipe.display.theme import Colour
from hosepipe.i18n import Translator
from hosepipe.mqtt_link import LinkState, LinkStatus

NO_VALUE = '–'  # the system helper does not answer

# Why the link is not up, per state (the translation key of the reason).
REASON_KEYS = {
    LinkState.CONNECTING: 'ha.why.connecting',
    LinkState.UNREACHABLE: 'ha.why.unreachable',
    LinkState.LOGIN_REFUSED: 'ha.why.login',
    LinkState.CERTIFICATE_INVALID: 'ha.why.cert',
    LinkState.CERTIFICATE_UNCONFIRMED: 'ha.why.certNew',
    LinkState.CERTIFICATE_CHANGED: 'ha.why.certChanged',
    LinkState.CONFIG_ERROR: 'ha.why.config',
}
_OFF_STATES = {LinkState.DISABLED: 'ha.off', LinkState.NOT_CONFIGURED: 'ha.notSet'}


def status_text(status: LinkStatus | None, translator: Translator) -> str:
    """The short state, for the Settings row and this page's first line."""
    if status is None:
        return NO_VALUE
    if status.state is LinkState.CONNECTED:
        return translator.text('ha.connected')
    if status.state in _OFF_STATES:
        return translator.text(_OFF_STATES[status.state])
    return translator.text('ha.notConnected', reason=translator.text(REASON_KEYS[status.state]))


def status_colour(status: LinkStatus | None) -> Colour:
    if status is None or status.state in _OFF_STATES:
        return theme.TEXT_DIM
    if status.state is LinkState.CONNECTED:
        return theme.OK
    return theme.TEXT if status.state is LinkState.CONNECTING else theme.WARN
