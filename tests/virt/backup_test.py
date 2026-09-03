# SPDX-FileCopyrightText: oVirt Developers
# SPDX-License-Identifier: GPL-2.0-or-later

import logging
import libvirt
import pytest

from testlib import make_uuid
from testlib import maybefail
from testlib import normalized

from vdsm.common import api
from vdsm.common import exception
from vdsm.common import nbdutils
from vdsm.common import response
from vdsm.common.units import GiB

from vdsm.storage import hsm
from vdsm.storage import qemuimg
from vdsm.storage import transientdisk
from vdsm.storage.dispatcher import Dispatcher

from vdsm.virt import backup
from vdsm.virt.vmdevices.storage import DISK_TYPE

from virt.fakedomainadapter import FakeCheckpoint
from virt.fakedomainadapter import FakeDomainAdapter

from . import vmfakelib as fake

# Full backup parameters
BACKUP_1_ID = make_uuid()
CHECKPOINT_1_ID = make_uuid()
CHECKPOINT_1_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <disks>
        <disk name='sda' checkpoint='bitmap' bitmap='{}'/>
        <disk name='vda' checkpoint='bitmap' bitmap='{}'/>
      </disks>
    </domaincheckpoint>
    """.format(
    CHECKPOINT_1_ID, BACKUP_1_ID, CHECKPOINT_1_ID, CHECKPOINT_1_ID
)

CHECKPOINT_1_WITH_CREATION_TIME_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <creationTime>1</creationTime>
      <disks>
        <disk name='sda' checkpoint='bitmap' bitmap='{}'/>
        <disk name='vda' checkpoint='bitmap' bitmap='{}'/>
      </disks>
    </domaincheckpoint>
    """.format(
    CHECKPOINT_1_ID, BACKUP_1_ID, CHECKPOINT_1_ID, CHECKPOINT_1_ID
)

DISKLESS_CHECKPOINT_ID = make_uuid()
DISKLESS_CHECKPOINT_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <creationTime>1</creationTime>
    </domaincheckpoint>
    """.format(
    DISKLESS_CHECKPOINT_ID, BACKUP_1_ID
)

# Incremental backup parameters
BACKUP_2_ID = make_uuid()
CHECKPOINT_2_ID = make_uuid()
CHECKPOINT_2_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <disks>
        <disk name='sda' checkpoint='bitmap' bitmap='{}'/>
        <disk name='vda' checkpoint='bitmap' bitmap='{}'/>
      </disks>
    </domaincheckpoint>
    """.format(
    CHECKPOINT_2_ID, BACKUP_2_ID, CHECKPOINT_2_ID, CHECKPOINT_2_ID
)

CHECKPOINT_2_WITH_CREATION_TIME_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <creationTime>2</creationTime>
      <disks>
        <disk name='sda' checkpoint='bitmap' bitmap='{}'/>
        <disk name='vda' checkpoint='bitmap' bitmap='{}'/>
      </disks>
    </domaincheckpoint>
    """.format(
    CHECKPOINT_2_ID, BACKUP_2_ID, CHECKPOINT_2_ID, CHECKPOINT_2_ID
)

MIXED_CHECKPOINT_XML = """
    <domaincheckpoint>
      <name>{}</name>
      <description>checkpoint for backup '{}'</description>
      <disks>
        <disk name='sda' checkpoint='bitmap' bitmap='{}'/>
      </disks>
    </domaincheckpoint>
    """.format(
    CHECKPOINT_1_ID, BACKUP_1_ID, CHECKPOINT_1_ID
)

CHECKPOINT_1 = FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID)
CHECKPOINT_2 = FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID)


class FakeDrive(object):

    def __init__(
        self,
        name,
        imageID,
        path="",
        diskType="file",
        format="cow",
        domainID="domain-id",
    ):
        self.name = name
        self.imageID = imageID
        self.path = path
        self.diskType = diskType
        self.format = format
        self.domainID = domainID
        self.scratch_disk = None


IMAGE_1_UUID = make_uuid()
IMAGE_2_UUID = make_uuid()

FAKE_DRIVES = {
    IMAGE_1_UUID: FakeDrive(
        name="sda",
        imageID=IMAGE_1_UUID,
        path="/path/to/backing1",
        diskType=DISK_TYPE.BLOCK,
    ),
    IMAGE_2_UUID: FakeDrive(
        name="vda",
        imageID=IMAGE_2_UUID,
        path="/path/to/backing2",
        diskType=DISK_TYPE.FILE,
    ),
}

FAKE_SCRATCH_DISKS = {
    "sda": "/path/to/scratch_sda",
    "vda": "/path/to/scratch_vda",
}

FAKE_CHECKPOINT_CFG = [
    {'id': CHECKPOINT_1_ID, 'xml': CHECKPOINT_1_XML},
    {'id': CHECKPOINT_2_ID, 'xml': CHECKPOINT_2_XML},
]


class FakeHSM(hsm.HSM):

    def __init__(self):
        """
        Overridden to avoid unwanted side effects of the original __init__.
        """

    @property
    def ready(self):
        return True


class FakeClientIF(object):

    def __init__(self):
        self.irs = Dispatcher(FakeHSM())


class FakeVm(object):

    def __init__(self, drives=FAKE_DRIVES):
        self.drives = drives
        self.id = "vm-id"
        self.log = logging.getLogger("test")
        self.cif = FakeClientIF()
        self.froze = False
        self.thawed = False
        self.errors = {}

    def findDriveByUUIDs(self, disk):
        return self.drives[disk['imageID']]

    def find_device_by_name_or_path(self, disk_name):
        for fake_drive in self.drives.values():
            if fake_drive.name == disk_name:
                return fake_drive

        raise LookupError("Disk %s not found" % disk_name)

    def getDiskDevices(self):
        return self.drives.values()

    @api.method
    @maybefail
    def freeze(self):
        self.froze = True
        return response.success()

    def thaw(self):
        self.thawed = True


@pytest.fixture
def tmp_dirs(tmpdir, monkeypatch):
    backup_dir = str(tmpdir.join("backup"))
    monkeypatch.setattr(backup, 'P_BACKUP', backup_dir)
    transient_dir = str(tmpdir.join("transient_disks"))
    monkeypatch.setattr(transientdisk, 'P_TRANSIENT_DISKS', transient_dir)


def test_start_stop_backup_transient_scratch_disk(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    socket = backup.socket_path(BACKUP_1_ID)
    scratch1 = scratch_disk_path(vm, BACKUP_1_ID, "sda")
    scratch2 = scratch_disk_path(vm, BACKUP_1_ID, "vda")

    fake_disks = create_fake_disks(vm)
    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    backup_xml = f"""
        <domainbackup mode='pull'>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='file' backupmode='full'
                exportname='sda' index='7'>
              <driver type='qcow2'/>
              <scratch file='{scratch1}'>
                <seclabel model='dac' relabel='no'/>
              </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='full'
                exportname='vda' index='8'>
              <driver type='qcow2'/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)

    # We don't monitor file based scratch disks.
    for drive in vm.drives.values():
        assert drive.scratch_disk is None

    verify_scratch_disks_exists(vm)

    # verify that the vm froze and thawed during the backup
    assert vm.froze
    assert vm.thawed

    assert 'checkpoint' not in res['result']
    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    verify_scratch_disks_removed(vm)


def test_start_stop_backup_engine_scratch_disks_without_scratch_ids(tmpdir):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    socket = backup.socket_path(BACKUP_1_ID)
    scratch1 = create_scratch_disk(tmpdir, "scratch1")
    scratch2 = create_scratch_disk(tmpdir, "scratch2")

    fake_disks = create_fake_disks(vm)

    # Block based scratch disk for block based disk.
    fake_disks[0]['scratch_disk'] = {
        'path': scratch1,
        'type': DISK_TYPE.BLOCK,
        # Engine does not send scratch disk IDs.
    }

    # File based scratch disk for file based disk.
    fake_disks[1]['scratch_disk'] = {
        'path': scratch2,
        'type': DISK_TYPE.FILE,
        # Engine does not send scratch disk IDs.
    }

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    backup_xml = f"""
        <domainbackup mode='pull'>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='block' backupmode='full'
                exportname='sda' index='7'>
              <driver type='qcow2'/>
              <scratch dev='{scratch1}'>
                <seclabel model='dac' relabel='no'/>
              </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='full'
                exportname='vda' index='8'>
              <driver type='qcow2'/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)

    # We monitor only block based scratch disks.
    assert vm.drives[IMAGE_1_UUID].scratch_disk == {"index": 7}
    assert vm.drives[IMAGE_2_UUID].scratch_disk is None

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    # Stopping backup remove the scratch disks from the drives.
    for drive in vm.drives.values():
        assert drive.scratch_disk is None


def test_start_stop_backup_engine_scratch_disks_with_scratch_ids(tmpdir):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    socket = backup.socket_path(BACKUP_1_ID)
    scratch1 = create_scratch_disk(tmpdir, "scratch1")
    scratch2 = create_scratch_disk(tmpdir, "scratch2")

    fake_disks = create_fake_disks(vm)

    # Block based scratch disk for block based disk.
    fake_disks[0]['scratch_disk'] = {
        'path': scratch1,
        'type': DISK_TYPE.BLOCK,
        # Engine sends scratch disk IDs.
        'domainID': make_uuid(),
        'imageID': make_uuid(),
        'volumeID': make_uuid(),
    }

    # File based scratch disk for file based disk.
    fake_disks[1]['scratch_disk'] = {
        'path': scratch2,
        'type': DISK_TYPE.FILE,
        # Engine sends scratch disk IDs.
        'domainID': make_uuid(),
        'imageID': make_uuid(),
        'volumeID': make_uuid(),
    }

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    backup_xml = f"""
        <domainbackup mode='pull'>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='block' backupmode='full'
                exportname='sda' index='7'>
              <driver type='qcow2'/>
              <scratch dev='{scratch1}'>
                <seclabel model='dac' relabel='no'/>
              </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='full'
                exportname='vda' index='8'>
              <driver type='qcow2'/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)

    # We monitor only block based scratch disks.
    assert vm.drives[IMAGE_1_UUID].scratch_disk == {
        "index": 7,
        'sd_id': fake_disks[0]['scratch_disk']['domainID'],
        'img_id': fake_disks[0]['scratch_disk']['imageID'],
        'vol_id': fake_disks[0]['scratch_disk']['volumeID'],
    }
    assert vm.drives[IMAGE_2_UUID].scratch_disk is None

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    # Stopping backup remove the scratch disks from the drives.
    for drive in vm.drives.values():
        assert drive.scratch_disk is None


def test_full_backup_with_backup_mode(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    socket = backup.socket_path(BACKUP_1_ID)
    scratch1 = scratch_disk_path(vm, BACKUP_1_ID, "sda")
    scratch2 = scratch_disk_path(vm, BACKUP_1_ID, "vda")

    fake_disks = create_fake_disks(vm, backup_mode=backup.MODE_FULL)
    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    backup.start_backup(vm, dom, config)
    assert dom.backing_up

    backup_xml = f"""
        <domainbackup mode='pull'>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='file' backupmode='full'
                exportname='sda' index='7'>
              <driver type='qcow2'/>
              <scratch file='{scratch1}'>
                <seclabel model='dac' relabel='no'/>
              </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='full'
                exportname='vda' index='8'>
              <driver type='qcow2'/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)


def test_incremental_backup_with_backup_mode(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    fake_disks = create_fake_disks(vm, backup_mode=backup.MODE_FULL)

    # start full backup
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'to_checkpoint_id': CHECKPOINT_1_ID,
    }

    backup.start_backup(vm, dom, config)
    backup.stop_backup(vm, dom, BACKUP_1_ID)

    # start incremental backup

    socket = backup.socket_path(BACKUP_2_ID)
    scratch1 = scratch_disk_path(vm, BACKUP_2_ID, "sda")
    scratch2 = scratch_disk_path(vm, BACKUP_2_ID, "vda")

    dom.output_checkpoints = [CHECKPOINT_1]

    # Set vda disk backup_mode to 'incremental'
    for disk in fake_disks:
        if disk["imageID"] == IMAGE_2_UUID:
            disk["backup_mode"] = backup.MODE_INCREMENTAL

    config = {
        'backup_id': BACKUP_2_ID,
        'disks': fake_disks,
        'from_checkpoint_id': CHECKPOINT_1_ID,
        'to_checkpoint_id': CHECKPOINT_2_ID,
    }

    backup.start_backup(vm, dom, config)

    backup_xml = f"""
        <domainbackup mode='pull'>
          <incremental>{CHECKPOINT_1_ID}</incremental>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='file' backupmode='full'
                exportname='sda' index='9'>
              <driver type='qcow2'/>
              <scratch file='{scratch1}'>
                <seclabel model='dac' relabel='no'/>
              </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='incremental'
                incremental='{CHECKPOINT_1_ID}' exportname='vda' index='10'>
              <driver type='qcow2'/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)


@pytest.mark.parametrize(
    "disks_in_checkpoint, expected_checkpoint_xml",
    [
        ([IMAGE_1_UUID, IMAGE_2_UUID], CHECKPOINT_1_XML),
        ([IMAGE_1_UUID], MIXED_CHECKPOINT_XML),
    ],
    ids=["cow", "mix"],
)
def test_start_stop_backup_with_checkpoint(
    tmp_dirs, disks_in_checkpoint, expected_checkpoint_xml
):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    fake_disks = create_fake_disks(vm, disks_in_checkpoint)
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'to_checkpoint_id': CHECKPOINT_1_ID,
    }

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up
    assert normalized(expected_checkpoint_xml) == (
        normalized(dom.input_checkpoint_xml)
    )

    verify_scratch_disks_exists(vm)

    # verify that the vm froze and thawed during the backup
    assert vm.froze
    assert vm.thawed

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    verify_scratch_disks_removed(vm)


def test_incremental_backup(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    fake_disks = create_fake_disks(vm)

    # start full backup
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'to_checkpoint_id': CHECKPOINT_1_ID,
    }

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    verify_scratch_disks_removed(vm)

    # start incremental backup

    socket = backup.socket_path(BACKUP_2_ID)
    scratch1 = scratch_disk_path(vm, BACKUP_2_ID, "sda")
    scratch2 = scratch_disk_path(vm, BACKUP_2_ID, "vda")

    dom.output_checkpoints = [CHECKPOINT_1]

    config = {
        'backup_id': BACKUP_2_ID,
        'disks': fake_disks,
        'from_checkpoint_id': CHECKPOINT_1_ID,
        'to_checkpoint_id': CHECKPOINT_2_ID,
    }

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    backup_xml = f"""
        <domainbackup mode='pull'>
          <incremental>{CHECKPOINT_1_ID}</incremental>
          <server transport='unix' socket='{socket}'/>
          <disks>
            <disk name='sda' backup='yes' type='file' backupmode='incremental'
                incremental='{CHECKPOINT_1_ID}' exportname='sda' index='9'>
                <driver type="qcow2"/>
                <scratch file='{scratch1}'>
                  <seclabel model="dac" relabel="no"/>
                </scratch>
            </disk>
            <disk name='vda' backup='yes' type='file' backupmode='incremental'
                incremental='{CHECKPOINT_1_ID}' exportname='vda' index='10'>
              <driver type="qcow2"/>
              <scratch file='{scratch2}'>
                <seclabel model="dac" relabel="no"/>
              </scratch>
            </disk>
          </disks>
        </domainbackup>
        """
    assert normalized(dom.backupGetXMLDesc()) == normalized(backup_xml)

    assert normalized(CHECKPOINT_2_XML) == (
        normalized(dom.input_checkpoint_xml)
    )

    verify_scratch_disks_exists(vm, BACKUP_2_ID)

    # verify that the vm froze and thawed during the backup
    assert vm.froze
    assert vm.thawed

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_2_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_2_ID)
    verify_scratch_disks_removed(vm)


def test_full_backup_without_checkpoint_with_previous_chain(tmp_dirs):
    vm = FakeVm()
    # This test checks an edge case when a chain of incremental backup was
    # taken for a VM with RAW disks that a snapshot created for them so their
    # format is now QCOW2 and they are valid for incremental backup. In this
    # case, when the snapshot is removed, the disk format is RAW again and only
    # a full backup without a checkpoint can be taken while there are defined
    # checkpoints for the VM.
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])
    fake_disks = create_fake_disks(vm)

    # Start full backup without a checkpoint
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
    }

    # Start a full backup while skipping the validation for the
    # last defined checkpoint with the given parent checkpoint
    # since there is none when a checkpoint isn't created.
    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up
    verify_scratch_disks_removed(vm)


def test_start_backup_failed_get_checkpoint(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["checkpointLookupByName"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )

    fake_disks = create_fake_disks(vm)
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'to_checkpoint_id': CHECKPOINT_1_ID,
    }

    res = backup.start_backup(vm, dom, config)
    assert dom.backing_up

    verify_scratch_disks_exists(vm)

    # verify that the vm froze and thawed during the backup
    assert vm.froze
    assert vm.thawed

    assert 'checkpoint' not in res['result']
    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    backup.stop_backup(vm, dom, BACKUP_1_ID)
    assert not dom.backing_up

    verify_scratch_disks_removed(vm)


def test_start_backup_disk_not_found():
    vm = FakeVm()
    dom = FakeDomainAdapter()

    fake_disks = create_fake_disks(vm)
    fake_disks.append(
        {
            'domainID': make_uuid(),
            'imageID': make_uuid(),
            'volumeID': make_uuid(),
            'checkpoint': False,
        }
    )

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    with pytest.raises(exception.BackupError):
        backup.start_backup(vm, dom, config)

    assert not dom.backing_up
    verify_scratch_disks_removed(vm)

    # verify that the vm didn't froze or thawed during the backup
    assert not vm.froze
    assert not vm.thawed


def test_backup_begin_failed(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["backupBegin"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )

    fake_disks = create_fake_disks(vm)

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    with pytest.raises(exception.BackupError):
        backup.start_backup(vm, dom, config)

    verify_scratch_disks_removed(vm)

    # verify that the vm froze and thawed during the backup
    assert vm.froze
    assert vm.thawed


def test_backup_begin_checkpoint_inconsistent(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["backupBegin"] = fake.libvirt_error(
        [libvirt.VIR_ERR_CHECKPOINT_INCONSISTENT], "Fake libvirt error"
    )

    fake_disks = create_fake_disks(vm)

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    with pytest.raises(exception.InconsistentCheckpointError):
        backup.start_backup(vm, dom, config)


def test_backup_begin_freeze_failed(tmp_dirs):
    vm = FakeVm()
    vm.errors["freeze"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )
    dom = FakeDomainAdapter()

    fake_disks = create_fake_disks(vm)

    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'require_consistency': True,
    }

    with pytest.raises(exception.BackupError):
        backup.start_backup(vm, dom, config)

    verify_scratch_disks_removed(vm)

    # verify that the vm didn't froze but thawed during the backup
    assert not vm.froze
    assert vm.thawed


@pytest.mark.parametrize("require_consistency", [False, None])
def test_backup_begin_consistency_not_required(tmp_dirs, require_consistency):
    vm = FakeVm()
    vm.errors["freeze"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )
    dom = FakeDomainAdapter()

    fake_disks = create_fake_disks(vm)
    config = {
        'backup_id': BACKUP_1_ID,
        'disks': fake_disks,
        'require_consistency': require_consistency,
    }

    res = backup.start_backup(vm, dom, config)

    verify_scratch_disks_exists(vm)

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)


def test_backup_begin_failed_no_disks(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    config = {'backup_id': BACKUP_1_ID, 'disks': ()}

    with pytest.raises(exception.BackupError):
        backup.start_backup(vm, dom, config)


def test_backup_begin_failed_full_with_inremental_disks(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()

    # Set disks backup_mode to 'incremental'
    fake_disks = create_fake_disks(vm, backup_mode=backup.MODE_INCREMENTAL)
    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    with pytest.raises(exception.BackupError):
        backup.start_backup(vm, dom, config)


def test_stop_backup_failed(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["abortJob"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )

    fake_disks = create_fake_disks(vm)

    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}

    res = backup.start_backup(vm, dom, config)

    verify_scratch_disks_exists(vm)

    result_disks = res['result']['disks']
    verify_backup_urls(vm, BACKUP_1_ID, result_disks)

    with pytest.raises(exception.BackupError):
        backup.stop_backup(vm, dom, BACKUP_1_ID)

    # Failed to stop, backup still alive
    assert dom.backing_up

    # verify scratch disks weren't removed
    verify_scratch_disks_exists(vm)


def test_stop_non_existing_backup():
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["backupGetXMLDesc"] = fake.libvirt_error(
        [libvirt.VIR_ERR_NO_DOMAIN_BACKUP], "Fake libvirt error"
    )

    # test that nothing is raised when stopping non-existing backup
    backup.stop_backup(vm, dom, BACKUP_1_ID)


def test_backup_info(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    fake_disks = create_fake_disks(vm)
    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}
    res = backup.start_backup(vm, dom, config)
    backup_info = backup.backup_info(vm, dom, BACKUP_1_ID)

    assert res['result']['disks'] == backup_info['result']['disks']
    assert 'checkpoint' not in backup_info['result']


def test_backup_info_no_backup_running():
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["backupGetXMLDesc"] = fake.libvirt_error(
        [libvirt.VIR_ERR_NO_DOMAIN_BACKUP], "Fake libvirt error"
    )

    with pytest.raises(exception.NoSuchBackupError):
        backup.backup_info(vm, dom, BACKUP_1_ID)


def test_backup_info_get_xml_desc_failed():
    vm = FakeVm()
    dom = FakeDomainAdapter()
    dom.errors["backupGetXMLDesc"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fakse libvirt error"
    )

    with pytest.raises(exception.BackupError):
        backup.backup_info(vm, dom, BACKUP_1_ID)


def test_fail_parse_backup_xml(tmp_dirs):
    vm = FakeVm()
    dom = FakeDomainAdapter()
    fake_disks = create_fake_disks(vm)
    config = {'backup_id': BACKUP_1_ID, 'disks': fake_disks}
    backup.start_backup(vm, dom, config)

    dom.backup_xml = """
        <domainbackup mode='pull'>
            <disks/>
        </domainbackup>
        """
    with pytest.raises(exception.BackupError):
        backup.backup_info(vm, dom, BACKUP_1_ID)


def test_list_checkpoints():
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])

    vm = FakeVm()
    res = backup.list_checkpoints(vm, dom)

    assert res["result"] == [CHECKPOINT_1.getName(), CHECKPOINT_2.getName()]


def test_list_empty_checkpoints():
    dom = FakeDomainAdapter()
    vm = FakeVm()
    res = backup.list_checkpoints(vm, dom)

    assert res["result"] == []


def test_redefine_checkpoints_succeeded():
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])

    vm = FakeVm()
    res = backup.redefine_checkpoints(vm, dom, FAKE_CHECKPOINT_CFG)

    expected_result = {
        'checkpoint_ids': [CHECKPOINT_1.getName(), CHECKPOINT_2.getName()],
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_validate_default():
    # The default is validating the checkpoints against qemu's live state.
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])
    vm = FakeVm()

    res = backup.redefine_checkpoints(vm, dom, FAKE_CHECKPOINT_CFG)

    expected_flags = (
        libvirt.VIR_DOMAIN_CHECKPOINT_CREATE_REDEFINE
        | libvirt.VIR_DOMAIN_CHECKPOINT_CREATE_REDEFINE_VALIDATE
    )
    assert res["result"]["checkpoint_ids"] == [
        CHECKPOINT_1.getName(),
        CHECKPOINT_2.getName(),
    ]
    assert [flags for xml, flags in dom.create_checkpoint_calls] == [
        expected_flags,
        expected_flags,
    ]


def test_redefine_checkpoints_without_validation():
    # Validation disabled: the redefine is a pure metadata operation, so a
    # checkpoint with a broken bitmap can be defined in order to delete it
    # (deleting it makes qemu remove its bitmap).
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])
    vm = FakeVm()

    res = backup.redefine_checkpoints(
        vm, dom, FAKE_CHECKPOINT_CFG, validate=False
    )

    expected_flags = libvirt.VIR_DOMAIN_CHECKPOINT_CREATE_REDEFINE
    assert res["result"]["checkpoint_ids"] == [
        CHECKPOINT_1.getName(),
        CHECKPOINT_2.getName(),
    ]
    assert [flags for xml, flags in dom.create_checkpoint_calls] == [
        expected_flags,
        expected_flags,
    ]


def test_redefine_checkpoints_failed():
    dom = FakeDomainAdapter()
    # simulating an error that raised during
    # checkpointCreateXML() method in libvirt.
    error_msg = "Create checkpoint XML Error"
    dom.errors["checkpointCreateXML"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR, '', error_msg], "Fake libvirt error"
    )
    vm = FakeVm()

    res = backup.redefine_checkpoints(vm, dom, FAKE_CHECKPOINT_CFG)

    expected_result = {
        'checkpoint_ids': [],
        'error': {'code': 1, 'message': error_msg},
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_failed_no_checkpoint():
    dom = FakeDomainAdapter()
    # VIR_ERR_NO_DOMAIN_CHECKPOINT is translated to NoSuchCheckpointError
    error_msg = "Checkpoint does not exist"
    dom.errors["checkpointCreateXML"] = fake.libvirt_error(
        [libvirt.VIR_ERR_NO_DOMAIN_CHECKPOINT, '', error_msg],
        "Fake libvirt error",
    )
    vm = FakeVm()

    res = backup.redefine_checkpoints(vm, dom, FAKE_CHECKPOINT_CFG)

    expected_result = {
        'checkpoint_ids': [],
        'error': {'code': 1611, 'message': error_msg},
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_failed_inconsistent_checkpoint():
    dom = FakeDomainAdapter()
    # VIR_ERR_CHECKPOINT_INCONSISTENT is translated to
    # InconsistentCheckpointError
    error_msg = "Checkpoint can't be used"
    dom.errors["checkpointCreateXML"] = fake.libvirt_error(
        [libvirt.VIR_ERR_CHECKPOINT_INCONSISTENT, '', error_msg],
        "Fake libvirt error",
    )
    vm = FakeVm()

    res = backup.redefine_checkpoints(vm, dom, FAKE_CHECKPOINT_CFG)

    expected_result = {
        'checkpoint_ids': [],
        'error': {'code': 1612, 'message': error_msg},
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_failed_after_one_succeeded():
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])

    vm = FakeVm()
    # Add non existing checkpoint to FAKE_CHECKPOINT_CFG
    # to fail the validation in checkpointCreateXML
    cfg = list(FAKE_CHECKPOINT_CFG)
    cfg.append({'id': make_uuid(), 'xml': "<xml/>"})
    res = backup.redefine_checkpoints(vm, dom, cfg)

    expected_result = {
        'checkpoint_ids': [CHECKPOINT_1.getName(), CHECKPOINT_2.getName()],
        'error': {'code': 1612, 'message': "Invalid checkpoint error"},
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_using_config():
    checkpoint_1 = FakeCheckpoint(
        CHECKPOINT_1_WITH_CREATION_TIME_XML, CHECKPOINT_1_ID
    )
    checkpoint_2 = FakeCheckpoint(
        CHECKPOINT_2_WITH_CREATION_TIME_XML, CHECKPOINT_2_ID
    )
    dom = FakeDomainAdapter(output_checkpoints=[checkpoint_1, checkpoint_2])
    vm = FakeVm()

    fake_disks = create_fake_disks(vm)
    fake_checkpoint_config_cfg = [
        {
            'id': CHECKPOINT_1_ID,
            'config': {
                'backup_id': BACKUP_1_ID,
                'disks': fake_disks,
                'to_checkpoint_id': CHECKPOINT_1_ID,
                'creation_time': 1,
            },
        },
        {
            'id': CHECKPOINT_2_ID,
            'config': {
                'backup_id': BACKUP_2_ID,
                'disks': fake_disks,
                'from_checkpoint_id': CHECKPOINT_1_ID,
                'to_checkpoint_id': CHECKPOINT_2_ID,
                'creation_time': 2,
            },
        },
    ]
    res = backup.redefine_checkpoints(vm, dom, fake_checkpoint_config_cfg)

    expected_result = {
        'checkpoint_ids': [checkpoint_1.getName(), checkpoint_2.getName()],
    }
    assert res["result"] == expected_result


def test_redefine_diskless_checkpoints_using_config():
    diskless_checkpoint = FakeCheckpoint(
        DISKLESS_CHECKPOINT_XML, DISKLESS_CHECKPOINT_ID
    )
    dom = FakeDomainAdapter(output_checkpoints=[diskless_checkpoint])
    vm = FakeVm()

    fake_checkpoint_config_cfg = [
        {
            'id': DISKLESS_CHECKPOINT_ID,
            'config': {
                'backup_id': BACKUP_1_ID,
                'disks': [],
                'to_checkpoint_id': DISKLESS_CHECKPOINT_ID,
                'creation_time': 1,
            },
        },
    ]
    res = backup.redefine_checkpoints(vm, dom, fake_checkpoint_config_cfg)

    expected_result = {
        'checkpoint_ids': [diskless_checkpoint.getName()],
    }
    assert res["result"] == expected_result


def test_redefine_checkpoints_failed_no_xml_or_config():
    dom = FakeDomainAdapter(output_checkpoints=[CHECKPOINT_1, CHECKPOINT_2])
    vm = FakeVm()
    checkpoint_cfg = [
        {
            'id': CHECKPOINT_1_ID,
        },
    ]

    with pytest.raises(exception.CheckpointError):
        backup.redefine_checkpoints(vm, dom, checkpoint_cfg)


def test_delete_all_checkpoints():
    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID, dom=dom),
        FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID, dom=dom),
    ]

    vm = FakeVm()
    res = backup.delete_checkpoints(
        vm, dom, [CHECKPOINT_1_ID, CHECKPOINT_2_ID]
    )

    expected_result = {'checkpoint_ids': [CHECKPOINT_1_ID, CHECKPOINT_2_ID]}
    assert res["result"] == expected_result

    res = backup.list_checkpoints(vm, dom)
    assert res["result"] == []


def test_delete_one_checkpoint():
    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID, dom=dom),
        FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID, dom=dom),
    ]

    vm = FakeVm()
    res = backup.delete_checkpoints(vm, dom, [CHECKPOINT_1_ID])

    expected_result = {'checkpoint_ids': [CHECKPOINT_1_ID]}
    assert res["result"] == expected_result

    res = backup.list_checkpoints(vm, dom)
    assert res["result"] == [CHECKPOINT_2_ID]


def test_delete_missing_checkpoint():
    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID, dom=dom)
    ]

    vm = FakeVm()
    res = backup.delete_checkpoints(
        vm, dom, [CHECKPOINT_1_ID, CHECKPOINT_2_ID]
    )

    expected_result = {'checkpoint_ids': [CHECKPOINT_1_ID, CHECKPOINT_2_ID]}
    # validate that the missing checkpoint reported as
    # successfully removed
    assert res["result"] == expected_result

    res = backup.list_checkpoints(vm, dom)
    assert res["result"] == []


def test_delete_checkpoint_from_empty_chain():
    dom = FakeDomainAdapter()
    vm = FakeVm()

    res = backup.delete_checkpoints(vm, dom, [CHECKPOINT_1_ID])

    expected_result = {'checkpoint_ids': [CHECKPOINT_1_ID]}
    # validate that the missing checkpoint reported as
    # successfully removed
    assert res["result"] == expected_result

    res = backup.list_checkpoints(vm, dom)
    assert res["result"] == []


def test_failed_delete_checkpoint():
    error_msg = "Internal delete error"

    dom = FakeDomainAdapter()

    checkpoint_2 = FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID, dom=dom)
    # simulating an error that raised when calling the delete method
    # of a specific checkpoint
    checkpoint_2.errors["delete"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR, '', error_msg], "Fake libvirt error"
    )

    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID, dom=dom),
        checkpoint_2,
    ]

    vm = FakeVm()
    res = backup.delete_checkpoints(
        vm, dom, [CHECKPOINT_1_ID, CHECKPOINT_2_ID]
    )

    expected_result = {
        'checkpoint_ids': [CHECKPOINT_1_ID],
        'error': {'code': 1, 'message': error_msg},
    }
    assert res["result"] == expected_result

    res = backup.list_checkpoints(vm, dom)
    assert res["result"] == [CHECKPOINT_2_ID]


def test_dump_checkpoint():
    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID),
        FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID),
    ]

    for checkpoint_cfg in FAKE_CHECKPOINT_CFG:
        res = backup.dump_checkpoint(dom, checkpoint_cfg['id'])

        expected_result = {'checkpoint': checkpoint_cfg['xml']}
        assert res["result"] == expected_result


def test_dump_missing_checkpoint():
    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID),
    ]

    with pytest.raises(exception.NoSuchCheckpointError):
        backup.dump_checkpoint(dom, CHECKPOINT_2_ID)


def test_dump_checkpoint_lookup_failed():
    dom = FakeDomainAdapter()
    dom.errors["checkpointLookupByName"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR], "Fake libvirt error"
    )
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID),
        FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID),
    ]

    with pytest.raises(libvirt.libvirtError) as e:
        backup.dump_checkpoint(dom, CHECKPOINT_1_ID)
    assert e.value.get_error_code() == libvirt.VIR_ERR_INTERNAL_ERROR


def test_dump_checkpoint_get_xml_failed():
    checkpoint_2 = FakeCheckpoint(CHECKPOINT_2_XML, CHECKPOINT_2_ID)
    # simulating an error that raised when calling the getXMLDesc method
    # of a specific checkpoint
    checkpoint_2.errors["getXMLDesc"] = fake.libvirt_error(
        [libvirt.VIR_ERR_INTERNAL_ERROR, '', 'Internal get XML error'],
        "Fake libvirt error",
    )

    dom = FakeDomainAdapter()
    dom.output_checkpoints = [
        FakeCheckpoint(CHECKPOINT_1_XML, CHECKPOINT_1_ID),
        checkpoint_2,
    ]

    with pytest.raises(libvirt.libvirtError) as e:
        backup.dump_checkpoint(dom, CHECKPOINT_2_ID)
    assert e.value.get_error_code() == libvirt.VIR_ERR_INTERNAL_ERROR


def verify_scratch_disks_exists(vm, backup_id=BACKUP_1_ID):
    res = vm.cif.irs.list_transient_disks(vm.id)
    assert res["status"]["code"] == 0

    scratch_disks = [
        backup_id + "." + drive.name for drive in vm.drives.values()
    ]
    assert sorted(res["result"]) == sorted(scratch_disks)


def verify_backup_urls(vm, backup_id, result_disks):
    for image_id, drive in vm.drives.items():
        socket_path = backup.socket_path(backup_id)
        exp_addr = nbdutils.UnixAddress(socket_path).url(drive.name)
        assert result_disks[image_id] == exp_addr


def verify_scratch_disks_removed(vm):
    res = vm.cif.irs.list_transient_disks(vm.id)
    assert res['status']['code'] == 0
    assert res['result'] == []


def create_fake_disks(
    vm, disks_in_checkpoint=(IMAGE_1_UUID, IMAGE_2_UUID), backup_mode=None
):
    fake_disks = []
    for img_id in vm.drives:
        fake_disks.append(
            {
                'domainID': make_uuid(),
                'imageID': img_id,
                'volumeID': make_uuid(),
                'checkpoint': img_id in disks_in_checkpoint,
                'backup_mode': backup_mode,
            }
        )
    return fake_disks


def scratch_disk_path(vm, backup_id, drive_name):
    return transientdisk.disk_path(vm.id, backup_id + "." + drive_name)


def create_scratch_disk(tmpdir, name):
    path = str(tmpdir.join(name))
    qemuimg.create(path, size=GiB, format="qcow2", qcow2Compat='1.1').run()
    return path
