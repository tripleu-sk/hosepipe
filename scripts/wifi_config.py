"""Turn the Android wpa_supplicant.conf copy into a minimal Debian wpa_supplicant-wlan0.conf.

Keeps only the network block of the requested SSID. Never prints the passphrase.
Usage: wifi_config.py <android conf> <output conf> <ssid> [<country>]
The country is the two-letter code of the regulatory domain (e.g. DE); without the argument it is taken from
the environment variable HOSEPIPE_WIFI_COUNTRY.
"""
import os
import re
import sys

COUNTRY_ENVIRONMENT_VARIABLE = 'HOSEPIPE_WIFI_COUNTRY'
COUNTRY_PATTERN = re.compile(r'[A-Z]{2}')
KEPT_KEYS = ('ssid', 'psk', 'key_mgmt', 'scan_ssid')
REQUIRED_ARGUMENT_COUNT = 3
OPTIONAL_ARGUMENT_COUNT = 1


def header(country: str) -> str:
    # update_config=1: the display's SAVE_CONFIG (through hosepipe-system) must be able to store a network the
    # person chose on the screen; wpa_supplicant rewrites this file itself.
    # No GROUP= after ctrl_interface=: a group-accessible control directory would let its members plant a socket
    # there and receive the key.
    return f'ctrl_interface=/run/wpa_supplicant\nupdate_config=1\ncountry={country}\n\n'


def network_block(conf_text: str, ssid: str) -> str:
    for block in re.findall(r'network=\{(.*?)\}', conf_text, flags=re.S):
        settings = dict(line.strip().split('=', 1) for line in block.strip().splitlines() if '=' in line)
        if settings.get('ssid') == f'"{ssid}"':
            kept = [f'\t{key}={settings[key]}' for key in KEPT_KEYS if key in settings]
            return 'network={\n' + '\n'.join(kept) + '\n}\n'
    raise SystemExit(f'SSID {ssid!r} not found in the Android configuration')


def chosen_country(arguments: list[str], environment: dict) -> str:
    """The optional country argument, else the environment variable; it must be a two-letter code."""
    country = arguments[0] if arguments else environment.get(COUNTRY_ENVIRONMENT_VARIABLE, '')
    if not country:
        raise SystemExit(f'give the Wi-Fi country as the fourth argument or in {COUNTRY_ENVIRONMENT_VARIABLE}')
    if not COUNTRY_PATTERN.fullmatch(country):
        raise SystemExit(f'the Wi-Fi country must be two capital letters such as DE, got {country!r}')
    return country


def self_check() -> None:
    sample = ('ctrl_interface=wlan0\nnetwork={\n\tssid="other"\n\tpsk="x"\n}\n'
              'network={\n\tssid="example"\n\tpsk="secret"\n\tkey_mgmt=WPA-PSK\n\tpriority=3\n}\n')
    assert network_block(sample, 'example') == 'network={\n\tssid="example"\n\tpsk="secret"\n\tkey_mgmt=WPA-PSK\n}\n'
    assert chosen_country(['DE'], {COUNTRY_ENVIRONMENT_VARIABLE: 'AT'}) == 'DE'
    assert chosen_country([], {COUNTRY_ENVIRONMENT_VARIABLE: 'AT'}) == 'AT'
    for arguments, environment in (([], {}), (['de'], {}), (['DEU'], {})):
        try:
            chosen_country(arguments, environment)
        except SystemExit:
            continue
        raise AssertionError(f'country {arguments} {environment} was accepted')
    assert 'country=DE\n' in header('DE')
    assert 'GROUP=' not in header('DE')
    assert 'update_config=1\n' in header('DE') and 'update_config=0' not in header('DE')


if __name__ == '__main__':
    self_check()
    arguments = sys.argv[1:]
    if not REQUIRED_ARGUMENT_COUNT <= len(arguments) <= REQUIRED_ARGUMENT_COUNT + OPTIONAL_ARGUMENT_COUNT:
        raise SystemExit(__doc__)
    source, target, ssid = arguments[:REQUIRED_ARGUMENT_COUNT]
    wifi_country = chosen_country(arguments[REQUIRED_ARGUMENT_COUNT:], dict(os.environ))
    with open(source) as android_conf:
        block = network_block(android_conf.read(), ssid)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        output.write(header(wifi_country) + block)
    print(f'{target}: network {ssid!r} written (passphrase not shown)')
