/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "qemu/osdep.h"
#include "block/block-io.h"
#include "block/block_int.h"
#include "qapi/error.h"
#include "block/qdict.h"
#include "qemu/error-report.h"
#include "qemu/module.h"
#include "qemu/thread.h"
#include "block/thread-pool.h"
#include "qemu/iov.h"
#include "gen5w-folder.h"

typedef struct FolderBlock {
    Gen5WFolder *folder;
    QemuMutex mutex;
    QemuCond wake;
    QemuThread checkpointer;
    int64_t dirty_since, due;
    bool stopping;
} FolderBlock;

typedef struct FolderRequest {
    FolderBlock *block;
    QEMUIOVector *iov;
    uint64_t offset, bytes;
    bool write;
} FolderRequest;

/*
 * Older FAT guests can write back their buffers without issuing SCSI
 * SYNCHRONIZE CACHE. Try a checkpoint after a short quiet period, and also
 * during longer write bursts. A cache flush still waits for its own checkpoint.
 */
#define CHECKPOINT_IDLE_MS 1000
#define CHECKPOINT_MAX_DELAY_MS 3000

static int checkpoint_locked(FolderBlock *block, bool explicit)
{
    Error *error = NULL;
    int ret = gen5w_folder_flush(block->folder, &error);

    block->due = 0;
    block->dirty_since = 0;
    if (error) {
        if (explicit || ret != -EINVAL) {
            error_report_err(error);
        } else {
            error_free(error);
        }
    }
    return ret;
}

static void *checkpoint_thread(void *opaque)
{
    FolderBlock *block = opaque;

    qemu_mutex_lock(&block->mutex);
    while (!block->stopping) {
        int64_t wait;

        if (!block->due) {
            qemu_cond_wait(&block->wake, &block->mutex);
            continue;
        }
        wait = block->due - g_get_monotonic_time() / 1000;
        if (wait > 0) {
            qemu_cond_timedwait(&block->wake, &block->mutex, wait);
        } else {
            checkpoint_locked(block, false);
        }
    }
    qemu_mutex_unlock(&block->mutex);
    return NULL;
}

static void schedule_checkpoint(FolderBlock *block)
{
    int64_t now = g_get_monotonic_time() / 1000;

    if (!block->dirty_since) {
        block->dirty_since = now;
    }
    block->due = MIN(now + CHECKPOINT_IDLE_MS,
                     block->dirty_since + CHECKPOINT_MAX_DELAY_MS);
    qemu_cond_signal(&block->wake);
}

static int folder_open(BlockDriverState *bs, QDict *options, int flags,
                       Error **errp)
{
    FolderBlock *block = bs->opaque;
    const char *directory = qdict_get_try_str(options, "dir");

    if (!directory) {
        error_setg(errp, "gen5w-folder requires a directory");
        return -EINVAL;
    }
    block->folder = gen5w_folder_open(directory, errp);
    if (!block->folder) {
        return -EINVAL;
    }
    qdict_del(options, "dir");
    qemu_mutex_init(&block->mutex);
    qemu_cond_init(&block->wake);
    qemu_thread_create(&block->checkpointer, "gen5w-folder", checkpoint_thread,
                       block, QEMU_THREAD_JOINABLE);
    return 0;
}

static void folder_close(BlockDriverState *bs)
{
    FolderBlock *block = bs->opaque;

    qemu_mutex_lock(&block->mutex);
    block->stopping = true;
    qemu_cond_signal(&block->wake);
    qemu_mutex_unlock(&block->mutex);
    qemu_thread_join(&block->checkpointer);
    gen5w_folder_close(block->folder);
    qemu_cond_destroy(&block->wake);
    qemu_mutex_destroy(&block->mutex);
}

static void folder_limits(BlockDriverState *bs, Error **errp)
{
    bs->bl.request_alignment = 512;
    bs->bl.max_transfer = 1024 * 1024;
}

static int64_t coroutine_fn folder_length(BlockDriverState *bs)
{
    FolderBlock *block = bs->opaque;

    return gen5w_folder_size(block->folder);
}

static int folder_worker(void *opaque)
{
    FolderRequest *request = opaque;
    FolderBlock *block = request->block;
    g_autofree uint8_t *buffer = NULL;
    int ret;

    if (request->iov) {
        buffer = g_malloc(request->bytes);
        if (request->write) {
            qemu_iovec_to_buf(request->iov, 0, buffer, request->bytes);
        }
    }
    qemu_mutex_lock(&block->mutex);
    if (!request->iov) {
        ret = checkpoint_locked(block, true);
    } else if (request->write) {
        ret = gen5w_folder_write(block->folder, request->offset, request->bytes,
                                 buffer);
        if (!ret) {
            schedule_checkpoint(block);
        }
    } else {
        ret = gen5w_folder_read(block->folder, request->offset, request->bytes,
                                buffer);
    }
    qemu_mutex_unlock(&block->mutex);
    if (!ret && request->iov && !request->write) {
        qemu_iovec_from_buf(request->iov, 0, buffer, request->bytes);
    }
    return ret;
}

static int coroutine_fn folder_read(BlockDriverState *bs, int64_t offset,
                                    int64_t bytes, QEMUIOVector *iov,
                                    BdrvRequestFlags flags)
{
    FolderRequest request = {
        .block = bs->opaque, .offset = offset, .bytes = bytes, .iov = iov,
    };

    return thread_pool_submit_co(folder_worker, &request);
}

static int coroutine_fn folder_write(BlockDriverState *bs, int64_t offset,
                                     int64_t bytes, QEMUIOVector *iov,
                                     BdrvRequestFlags flags)
{
    FolderRequest request = {
        .block = bs->opaque, .offset = offset, .bytes = bytes, .iov = iov,
        .write = true,
    };

    return thread_pool_submit_co(folder_worker, &request);
}

static int coroutine_fn folder_flush(BlockDriverState *bs)
{
    FolderRequest request = { .block = bs->opaque };

    return thread_pool_submit_co(folder_worker, &request);
}

static const char *const folder_options[] = { "dir", NULL };

static BlockDriver folder_driver = {
    .format_name          = "gen5w-folder",
    .protocol_name        = "gen5w-folder",
    .instance_size        = sizeof(FolderBlock),
    .strong_runtime_opts  = folder_options,
    .bdrv_open            = folder_open,
    .bdrv_close           = folder_close,
    .bdrv_refresh_limits  = folder_limits,
    .bdrv_co_getlength    = folder_length,
    .bdrv_co_preadv       = folder_read,
    .bdrv_co_pwritev      = folder_write,
    .bdrv_co_flush        = folder_flush,
};

static void folder_init(void)
{
    bdrv_register(&folder_driver);
}

block_init(folder_init);
