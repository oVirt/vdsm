# SPDX-FileCopyrightText: oVirt Developers
# SPDX-License-Identifier: GPL-2.0-or-later

import grp
import os
import re
import sys

from vdsm import constants
from vdsm import host
from vdsm.common import cmdutils
from vdsm.common import commands
from vdsm.storage import sanlockconf

from . import YES, NO

PID_FILE = "/run/sanlock/sanlock.pid"
REQUIRED_GROUPS = {constants.QEMU_PROCESS_GROUP, constants.VDSM_GROUP}

# Options that only sanlock >= 5.0 understands; older versions ignore them
# when parsing sanlock.conf, and never report them in "client status -D".
# The presence of "use_compare_and_write" in the daemon status identifies
# sanlock >= 5.0.
_SANLOCK_5_OPTIONS = frozenset(
    {
        "use_compare_and_write",
        "create_old_paxos_disk_version",
        "create_old_delta_disk_version",
    }
)

# Sanlock >= 5.0 reports these config entries as separate boolean flags in
# "client status -D".
_SANLOCK_STATUS_FLAGS = {
    "create_old_paxos_disk_version": "create_paxos_64",
    "create_old_delta_disk_version": "create_delta_40",
}

# Configuring requires stopping sanlock.
services = ('sanlock',)


def isconfigured():
    """
    Return YES if sanlock is configured, NO if sanlock need to be configured or
    restarted to pick up the currrent configuration.
    """
    groups = _groups_issues()
    if groups:
        _log("sanlock user needs groups: %s", ", ".join(groups))
        return NO

    options = _config_file_issues()
    if options:
        _log("sanlock config file needs options: %s", options)
        return NO

    if _restart_needed():
        _log("sanlock daemon needs restart")
        return NO

    _log("sanlock is configured for vdsm")
    return YES


def configure():
    """
    Configure sanlock for vdsm. The new configuration will be applied when
    sanlock is started after configuration.
    """
    if _groups_issues():
        _log("Configuring sanlock user groups")
        _configure_groups()

    if _config_file_issues():
        _log("Configuring sanlock config file")
        backup = _configure_config_file()
        if backup:
            _log("Previous sanlock.conf copied to %s", backup)


# Checking and configuring groups.


def _groups_issues():
    """
    Return set of groups missing for user sanlock.
    """
    actual_groups = {
        g.gr_name for g in grp.getgrall() if constants.SANLOCK_USER in g.gr_mem
    }
    return REQUIRED_GROUPS - actual_groups


def _configure_groups():
    try:
        commands.run(
            [
                '/usr/sbin/usermod',
                '-a',
                '-G',
                ','.join(REQUIRED_GROUPS),
                constants.SANLOCK_USER,
            ]
        )
    except cmdutils.Error as e:
        raise RuntimeError("Failed to perform sanlock config: {}".format(e))


# Checking and configuring config file.


def _config_file_issues():
    """
    Return dict of options that need to be configured for vdsm.
    """
    conf = sanlockconf.load()
    return {
        option: value
        for option, value in _config_for_vdsm().items()
        if conf.get(option) != value
    }


def _configure_config_file():
    """
    Configure sanlock.conf for vdsm. If a previous configuration exists, return
    the path to the backup file.
    """
    conf = sanlockconf.load()
    conf.update(_config_for_vdsm())
    return sanlockconf.dump(conf)


def _config_for_vdsm():
    """
    Return dict with configuration options that vdsm cares about.
    """
    hardware_id = host.uuid()
    if hardware_id is None:
        raise RuntimeError(
            "Cannot get host hardware id: please add host to engine"
        )

    return {
        # If not configured, sanlock generates a new UUID on each
        # restart.  Using constant host name, recovery from unclean
        # shutdown is 3 times faster. Using the host hardware id will
        # make it easier to detect which host is related to sanlock
        # issues.
        # See https://bugzilla.redhat.com/1508098
        "our_host_name": hardware_id,
        # If not configured, sanlock uses 8 worker threads, limiting
        # concurrent add_lockspace calls. Using 40 worker threads,
        # activating a host with 40 storage domains is 3 times faster.
        # We use 50 worker threads to optimize for 50 storage domains.
        # See https://bugzilla.redhat.com/1902468
        "max_worker_threads": "50",
        # Since sanlock 5.0.0 (commit e68723c12a), there is a new caw
        # options. Which is enabled by default.
        # But this breaks compatibility with older versions of sanlock.
        # So we disable it explicitly.
        # Next to that, it also causes sanlock to run under uid 0 (root).
        "use_compare_and_write": "no",
        # Sanlock 5.0.0 (commit e68723c12a) also changed the default
        # on-disk lease format to paxos 7.0 / delta 5.0. Older sanlock
        # versions (e.g. 4.1.0 on EL9) cannot read the new format and
        # fail with "Lease format version on storage is not recognized",
        # breaking mixed clusters with hosts running older sanlock.
        # These options keep the old on-disk format (paxos 6.4 /
        # delta 4.0) that all sanlock versions supported by vdsm
        # understand. When introducing storage domain version 6, we can
        # reconsider and use a more recent lease format. The entries are
        # ignored on sanlock < 5.0.
        "create_old_paxos_disk_version": "6.4",
        "create_old_delta_disk_version": "4.0",
    }


# Checking daemon needs a restart.


def _restart_needed():
    """
    Return True if sanlock daemon needs a restart to pick up the current
    configuration.
    """
    groups = _daemon_groups()
    if groups is not None:
        if not REQUIRED_GROUPS.issubset(groups):
            return True

    options = _daemon_options()
    if options is not None:
        is_sanlock_5 = "use_compare_and_write" in options
        for key, value in _config_for_vdsm().items():
            # Sanlock < 5.0 ignores these entries in sanlock.conf and
            # never reports them in "client status -D".
            if key in _SANLOCK_5_OPTIONS and not is_sanlock_5:
                continue
            # Sanlock >= 5.0 reports the "create_old_*" config entries as
            # separate boolean flags in "client status -D".
            if key in _SANLOCK_STATUS_FLAGS:
                if options.get(_SANLOCK_STATUS_FLAGS[key]) != "1":
                    return True
            # When upgrading sanlock < 3.8.3, "max_worker_threads" is missing.
            # See https://bugzilla.redhat.com/2013383
            elif options.get(key) != value:
                return True

    return False


def _daemon_groups():
    """
    If sanlock daemon is running, return the supplementary groups.
    """
    try:
        with open(PID_FILE) as f:
            sanlock_pid = f.readline().strip()
    except FileNotFoundError:
        return None

    proc_status = os.path.join('/proc', sanlock_pid, 'status')
    try:
        with open(proc_status) as f:
            status = f.read()
    except FileNotFoundError:
        return None

    match = re.search(r"^Groups:\t?(.*)$", status, re.MULTILINE)
    if not match:
        raise RuntimeError(
            "Cannot get sanlock daemon groups: {!r}".format(status)
        )

    return {grp.getgrgid(int(s)).gr_name for s in match.group(1).split()}


def _daemon_options():
    """
    If sanlock daemon is running, return actual options used by the daemon.
    """
    try:
        out = commands.run(["sanlock", "client", "status", "-D"])
    except cmdutils.Error as e:
        if e.rc != 1 or e.out != b"":
            raise
        # Most likely sanlock daemon is not running.
        return None

    # Example result on misconfigured system:
    #
    # daemon 1a422c70-3b56-4677-9db8-dedb30d66824.host4
    #     our_host_name=1a422c70-3b56-4677-9db8-dedb30d66824.host4
    #     max_worker_threads=8
    #     use_watchdog=1
    #     ...
    # p -1 helper
    #     ...
    #
    # See https://pagure.io/sanlock/blob/master/f/src/client_cmd.c

    lines = out.decode("utf-8").splitlines()

    if not lines[0].startswith("daemon "):
        raise RuntimeError("Unexpected response: {!r}".format(out))

    options = {}
    for line in lines[1:]:
        if not line.startswith("    "):
            break  # End of section.

        key, value = line.split("=", 1)
        options[key.lstrip()] = value

    return options


# TODO: use standard logging
def _log(fmt, *args):
    sys.stdout.write(fmt % args + "\n")
