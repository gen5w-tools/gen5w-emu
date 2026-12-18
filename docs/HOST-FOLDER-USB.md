# Writable host-folder USB storage

On macOS, choose **USB → Attach Host Folder**. On Linux, run
`gen5w usb attach ID PATH --folder`. Use a dedicated directory on a local host
filesystem with a writable parent and atomic directory exchange. Android
sees a partitioned FAT32 USB mass-storage disk on its existing EHCI port.
Stock storage service mounts it under `/storage/usb0` when USB host mode is
active. An Android app needs the usual external-storage permissions.

**Give Android exclusive access until eject.** Close host editors, sync
clients, and other tools that can modify the directory. Avoid attaching
overlapping directories to different VMs. QEMU locks selected directory
against a second cooperating attachment. At each publication it checks
the root and entries for changes in identity, size, modification time, mode,
or ownership. A detected conflict fails entire checkpoint. Host's
current files stay in place and pending guest writes remain in the running
VM. There is no automatic merge or retry against a new host version. A
process that ignores exclusive access can race these checks.

Unmount the drive in Android, then choose **Eject Flash Drive** or run
`gen5w usb eject ID`. Supervisor checkpoints the folder before removing
the device and QEMU checks it again before deleting the block node. If
eject reports a checkpoint error, inspect QEMU log and leave VM
running while you recover any pending guest data. Shutting down after a
failed flush can discard pending changes. Eject storage before saving or
restoring a VM checkpoint. **Attach Read-only IMG** still attaches an
existing raw disk image with the same read-only behavior.

## Layout and space

- Runtime generates FAT tables and directory entries in memory. It allocates
  an ordinary FAT32 cluster chain for the root, so thousands of long root
  names can fit. Initial contents are read directly from host files,
  including sparse files. Attaching never builds a copy of directory's
  contents or a disk-sized image.
- Virtual disk starts at about 2 GiB and grows with the size of the tree.
  It reserves at least 1 GiB or 25% of occupied clusters for guest growth,
  whichever is larger. Capacity is fixed for the attachment. FAT32
  limits individual files to 4 GiB minus one byte and directory entries to
  2 MiB of slots per directory. MBR and reserved growth limit total
  addressable space to less than 2 TiB.
- Tree can contain regular files and directories on a single filesystem.
  FAT-compatible UTF-8 names must be unique under case folding and Unicode
  normalization. Symbolic links, special files, mount points, and a path
  deeper than 128 levels are rejected. Exported disk geometry is fixed
  and formatting it in Android is unsupported.
- A transaction hard-links unchanged file contents, including files moved
  or renamed without a data change. A file edited within its original
  allocation can share its existing extents through APFS cloning or Linux
  reflinks. If cloning is unavailable or guest has rearranged a file's
  clusters, QEMU stages that individual changed file, preserving zero ranges
  as holes. Staged bytes briefly coexist with the old file. A large
  modification can need free space for both its pending writes and its staged
  replacement.
- A publication replaces directory objects. Reopen host folder by path
  after publication. Unchanged files retain their inodes and metadata.
  Existing permissions and extended attributes are carried forward where
  backend can identify the source object. FAT time, ownership, ACL and
  mode changes made in guest do not synchronize back as host metadata.

## Write-back and interruptions

USB writes first modify virtual disk's metadata or a private, sparse
scratch file beside the selected folder. On a SCSI cache flush (or eject),
QEMU checks allocation table, walks directory graph, verifies names and chain
lengths, and rejects orphan clusters, cycles, and cross-links. If guest
buffers are still dirty or FAT is between updates, sync and unmount
from Android before retrying. An incomplete view never replaces host
folder.

QEMU stages complete files and directories in the same filesystem, fsyncs
them, and atomically exchanges the staged tree with original path.
Then it fsyncs the parent and transaction directory. On macOS it also
requests a full device-cache flush. At acknowledgment the published guest
file data and names are durable under the host filesystem's guarantees.
If a sync fails after the exchange, the guest receives an error, and the
complete old tree is retained while QEMU retries durability on the next
flush. Visible folder is always a complete checkpoint. Other host
processes must still follow the exclusive-access rule.

Older Android FAT drivers can complete `sync` after issuing ordinary block
writes. QEMU attempts an additional checkpoint after one second of idle
time or after three seconds of continuous writes. A QEMU or host crash
can lose changes since the last valid, durable checkpoint, including
writes that Android has kept in its page cache. Large transactions and
an inconsistent FAT can extend that window. A successful USB cache
flush or supervisor eject provides an explicit durability boundary.
Unallocated sector contents and transient disk
metadata belong to the attachment, and next attachment synthesizes a
fresh FAT from durable files. An interrupted process can leave a
private `.gen5w-usb-*` directory beside the folder. It may contain an
unpublished tree, the prior complete tree, or scratch writes. With
VM stopped, inspect it before removing it. Selected folder remains
the published path.


## Verification

Run the block integration test against patched QEMU binary. It checks a
57 GiB sparse tree with 3,500 long root names, duplicate attachment, creation,
rename, deletion, modification, failed checkpoints, external conflicts,
and a read-only filesystem check of the result. Use macOS `fsck_msdos` or Linux
`fsck.fat` for that last check.

```sh
python3 tests/qemu/test_folder_usb.py /path/to/qemu-system-aarch64 \
  --update-folder "$HOME/Downloads/nemesis-usb-update-package-2"
```

Optional update folder is opened and its root names are compared with the
host. To test a stock Android mount through macOS supervisor, use
[real-core smoke test](../supervisor/macOS/README.md#verification) with
`GEN5W_DESKTOP_TEST_GUEST_USB=1` and optionally
`GEN5W_DESKTOP_TEST_UPDATE_FOLDER`. Use a disposable guest overlay.
`GEN5W_DESKTOP_TEST_GUEST_USB_WRITEBACK=1` additionally exercises file writes
and counts the update tarballs from Android. Test console needs access to mounted volume. If stock test profile has a console setup command,
pass it through `GEN5W_DESKTOP_TEST_GUEST_USB_CONSOLE_SETUP`.
