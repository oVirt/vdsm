# SPDX-FileCopyrightText: oVirt Developers
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest

from vdsm.tool import config_lvm_filter


@pytest.fixture
def fake_host(monkeypatch):
    """A host without mounted logical volumes that needs configuration."""
    monkeypatch.setattr(
        config_lvm_filter.lvmdevices, "is_configured", lambda: False
    )
    monkeypatch.setattr(
        config_lvm_filter.lvmfilter, "find_lvm_mounts", lambda: []
    )
    monkeypatch.setattr(
        config_lvm_filter.lvmfilter, "find_wwids", lambda mounts: set()
    )
    monkeypatch.setattr(
        config_lvm_filter.mpathconf, "read_blacklist", lambda: set()
    )


def _configure(monkeypatch, missing):
    monkeypatch.setattr(
        config_lvm_filter.lvmdevices, "configure", lambda vgs: missing
    )
    args = config_lvm_filter.parse_args(["config-lvm-filter", "-y"])
    return config_lvm_filter.config_with_devices(args)


def test_devices_success(fake_host, monkeypatch, capsys):
    assert _configure(monkeypatch, missing=[]) is None
    assert "completed successfully" in capsys.readouterr().out


def test_devices_missing(fake_host, monkeypatch, capsys):
    rc = _configure(monkeypatch, missing=["/dev/sdb"])

    assert rc == config_lvm_filter.MISSING_DEVICES
    out = capsys.readouterr().out
    assert "/dev/sdb" in out
    assert "completed successfully" not in out
