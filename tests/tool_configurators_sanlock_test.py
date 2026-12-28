# SPDX-FileCopyrightText: oVirt Developers
# SPDX-License-Identifier: GPL-2.0-or-later

import pytest

from vdsm.tool.configurators import sanlock as sanlock_configurator


@pytest.fixture
def conf(monkeypatch):
    monkeypatch.setattr(sanlock_configurator.host, "uuid", lambda: "uuid")
    return sanlock_configurator._config_for_vdsm()


def test_uses_old_disk_format(conf):
    # Sanlock 5 writes leases in a format older sanlock versions cannot
    # read; vdsm must request the old on-disk format (see sanlock.conf
    # documentation for create_old_paxos_disk_version).
    assert conf["create_old_paxos_disk_version"] == "6.4"
    assert conf["create_old_delta_disk_version"] == "4.0"
    assert conf["use_compare_and_write"] == "no"


def test_restart_needed_sanlock_5(monkeypatch):
    # sanlock >= 5.0 reports the create_old_* entries as boolean flags.
    monkeypatch.setattr(sanlock_configurator, "_daemon_groups", lambda: None)
    monkeypatch.setattr(
        sanlock_configurator,
        "_daemon_options",
        lambda: {
            "our_host_name": "uuid",
            "max_worker_threads": "50",
            "use_compare_and_write": "no",
            "create_paxos_64": "1",
            "create_delta_40": "1",
        },
    )
    monkeypatch.setattr(sanlock_configurator.host, "uuid", lambda: "uuid")
    assert not sanlock_configurator._restart_needed()


def test_restart_needed_sanlock_5_without_old_format(monkeypatch):
    monkeypatch.setattr(sanlock_configurator, "_daemon_groups", lambda: None)
    monkeypatch.setattr(
        sanlock_configurator,
        "_daemon_options",
        lambda: {
            "our_host_name": "uuid",
            "max_worker_threads": "50",
            "use_compare_and_write": "no",
        },
    )
    monkeypatch.setattr(sanlock_configurator.host, "uuid", lambda: "uuid")
    assert sanlock_configurator._restart_needed()


def test_restart_needed_sanlock_4(monkeypatch):
    # sanlock < 5.0 does not know the new options and does not report
    # them; the daemon must not be restarted for them.
    monkeypatch.setattr(sanlock_configurator, "_daemon_groups", lambda: None)
    monkeypatch.setattr(
        sanlock_configurator,
        "_daemon_options",
        lambda: {
            "our_host_name": "uuid",
            "max_worker_threads": "50",
        },
    )
    monkeypatch.setattr(sanlock_configurator.host, "uuid", lambda: "uuid")
    assert not sanlock_configurator._restart_needed()
