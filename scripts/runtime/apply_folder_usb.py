#!/usr/bin/env python3
"""Install the Gen5W FAT32 host-folder protocol in pinned QEMU."""
from pathlib import Path
import shutil


def replace_once(path: Path, old: str, new: str) -> None:
    source = path.read_text()
    if new in source:
        return
    if source.count(old) != 1:
        raise RuntimeError(f'unexpected QEMU source in {path}')
    path.write_text(source.replace(old, new))


def apply(source: Path) -> None:
    owned = Path(__file__).resolve().parents[2] / 'runtime/qemu/block'
    for path in owned.glob('gen5w-folder*'):
        shutil.copyfile(path, source / 'block' / path.name)
    meson = source / 'block/meson.build'
    replace_once(meson, "if host_os == 'windows'\n",
                 "if host_os in ['darwin', 'linux']\n"
                 "  block_ss.add(files('gen5w-folder.c', 'gen5w-folder-block.c'))\n"
                 "endif\n\nif host_os == 'windows'\n")
    schema = source / 'qapi/block-core.json'
    replace_once(schema, "            'vmdk', 'vpc', 'vvfat' ] }",
                 "            'vmdk', 'vpc', 'vvfat', 'gen5w-folder' ] }")
    replace_once(schema, "##\n# @BlockdevOptionsGenericFormat:",
                 """##
# @BlockdevOptionsGen5wFolder:
#
# A partitioned FAT32 USB volume backed by a host directory.
#
# @dir: directory to attach with exclusive access
#
# Since: 10.1 (Gen5W runtime)
##
{ 'struct': 'BlockdevOptionsGen5wFolder',
  'data': { 'dir': 'str' } }

##
# @BlockdevOptionsGenericFormat:""")
    replace_once(schema, "      'vvfat':      'BlockdevOptionsVVFAT'",
                 "      'gen5w-folder': 'BlockdevOptionsGen5wFolder',\n"
                 "      'vvfat':      'BlockdevOptionsVVFAT'")
    replace_once(schema, "##\n# @blockdev-del:",
                 """##
# @gen5w-folder-flush:
#
# Validate and publish pending guest changes to a Gen5W host folder.
#
# @node-name: host folder block node name
#
# Since: 10.1 (Gen5W runtime)
##
{ 'command': 'gen5w-folder-flush', 'data': { 'node-name': 'str' },
  'allow-preconfig': true }

##
# @blockdev-del:""")
    blockdev = source / 'blockdev.c'
    replace_once(blockdev, 'void qmp_blockdev_del(const char *node_name, Error **errp)',
                 '''static bool is_gen5w_folder(BlockDriverState *bs)
{
    return bs->drv && !strcmp(bs->drv->format_name, "gen5w-folder");
}

static int gen5w_folder_checkpoint(BlockDriverState *bs, Error **errp)
{
    int ret = bdrv_flush(bs);

    if (ret < 0) {
        error_setg_errno(errp, -ret, "USB folder checkpoint failed; check the QEMU log");
    }
    return ret;
}

void qmp_gen5w_folder_flush(const char *node_name, Error **errp)
{
    BlockDriverState *bs;

    GLOBAL_STATE_CODE();
    GRAPH_RDLOCK_GUARD_MAINLOOP();

    bs = bdrv_find_node(node_name);
    if (!bs || !is_gen5w_folder(bs)) {
        error_setg(errp, "'%s' is not a Gen5W USB folder node", node_name);
        return;
    }
    bdrv_ref(bs);
    gen5w_folder_checkpoint(bs, errp);
    bdrv_unref(bs);
}

void qmp_blockdev_del(const char *node_name, Error **errp)''')
    remove = '    QTAILQ_REMOVE(&monitor_bdrv_states, bs, monitor_list);\n    bdrv_unref(bs);\n}'
    replace_once(blockdev, remove, '''    if (is_gen5w_folder(bs)) {
        int ret;

        bdrv_ref(bs);
        ret = gen5w_folder_checkpoint(bs, errp);
        bdrv_unref(bs);
        if (ret < 0 || bs->refcnt > 1) {
            if (ret >= 0) {
                error_setg(errp, "Block device %s is in use", node_name);
            }
            return;
        }
    }

''' + remove)
