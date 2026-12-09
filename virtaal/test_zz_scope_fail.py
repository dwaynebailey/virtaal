import sys


def test_fails_on_macos():
    assert sys.platform != 'darwin', 'deliberate macOS failure'
