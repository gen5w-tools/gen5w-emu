/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Captured Mali-G51 identity with a software JM execution subset.
 * AS0 AArch64 4K translation, vertex shaders and bounded triangle rasterization execute
 * through gen5w-gpu-exec.h. Unsupported work reports an explicit job fault;
 * it never completes successfully. This is not a complete Bifrost GPU.
 * The entire 0x4000 aperture owns its holes.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "hw/sysbus.h"
#include "hw/irq.h"
#include "hw/qdev-properties.h"
#include "hw/core/cpu.h"
#include "system/runstate.h"
#include "migration/vmstate.h"
#include "qemu/log.h"
#include "qemu/main-loop.h"
#include "qemu/module.h"
#include "qemu/rcu.h"
#include "qemu/seqlock.h"
#include "qemu/thread.h"
#include "qemu/timer.h"
#include "system/dma.h"
#include "system/address-spaces.h"
#include "gen5w-display.h"
#if defined(__APPLE__) && defined(__aarch64__) && !defined(GEN5W_VULKAN)
#define GEN5W_GPU_METAL
#endif
#include "gen5w-gpu-exec.h"

#define TYPE_GEN5W_GPU_IDENTITY "gen5w-tcc803x-gpu-identity-status-storage"
OBJECT_DECLARE_SIMPLE_TYPE(Gen5WGPUIdentity, GEN5W_GPU_IDENTITY)

/* mali_midg_regmap.h:43-64,479-480 */
enum {
    GPU_IRQ_RAWSTAT = 0x020,
    GPU_IRQ_CLEAR = 0x024,
    GPU_IRQ_MASK = 0x028,
    GPU_IRQ_STATUS = 0x02c,
    GPU_COMMAND = 0x030,
    GPU_STATUS = 0x034,
    LATEST_FLUSH = 0x038,
    COHERENCY_ENABLE = 0x304,
    /* OSS-derived: mali_midg_regmap.h:203-206 */
    JM_CONFIG = 0xf00,
    SHADER_CONFIG = 0xf04,
    TILER_CONFIG = 0xf08,
    L2_MMU_CONFIG = 0xf0c,
    /* OSS-derived: mali_midg_regmap.h:208-216,267-273. */
    JOB_IRQ_RAWSTAT = 0x1000,
    JOB_IRQ_STATUS = 0x100c,
    JOB_IRQ_JS_STATE = 0x1010,
    MMU_IRQ_RAWSTAT = 0x2000,
    MMU_IRQ_STATUS = 0x200c,
    JOB_IRQ_CLEAR = 0x1004,
    JOB_IRQ_MASK = 0x1008,
    MMU_IRQ_CLEAR = 0x2004,
    MMU_IRQ_MASK = 0x2008,
    /* mali_midg_regmap.h:275-314,408-418. Only advertised AS0. */
    AS0_BASE = 0x2400,
    AS_COMMAND = 0x18,
    AS_STATUS = 0x28,
    JS0_BASE = 0x1800,
    JS_STRIDE = 0x80,
    JS_COMMAND_NEXT = 0x60,
    JS_SLOTS = 3,
    JS_SLOT_MASK = (1u << JS_SLOTS) - 1,
    JS_STATE_MASK = JS_SLOT_MASK | (JS_SLOT_MASK << 16),
    JS_ACTIVE = 0x08,
    JS_STOPPED = 0x03,
    JS_TERMINATED = 0x04,
    JS_CHAIN_FLAG = 1u << 11,
    RESET_COMPLETED = 1 << 8,
    POWER_CHANGED_ALL = 1 << 10,
    SOFT_RESET = 1,
    HARD_RESET = 2,
    MMU_PAGE_FAULT_AS0 = 1u << 0,
    MMU_BUS_ERROR_AS0 = 1u << 16,
};

typedef enum GPUObservation {
    GPU_OBSERVE_OFF,
    GPU_OBSERVE_START,
    GPU_OBSERVE_COMPLETION,
    GPU_OBSERVE_FAULT,
} GPUObservation;

typedef struct GPUCapturePage {
    uint64_t address;
    uint8_t bytes[4096];
} GPUCapturePage;

typedef struct GPUCapture {
    uint64_t submission;
    uint64_t epoch;
    uint64_t head;
    unsigned slot;
    unsigned limit;
    uint32_t config;
    uint32_t as0[6];
    uint32_t result;
    uint64_t terminal_head;
    uint64_t bytes_written;
    uint8_t header[32];
    bool header_valid;
    bool truncated;
    GPtrArray *pages;
    GHashTable *seen;
    GPUObservation phase;
} GPUCapture;

typedef struct GPUJob {
    GPUExec exec;
    uint64_t head;
    uint32_t config;
    uint32_t transcfg;
    uint32_t result;
    uint32_t stop_status;
    QemuMutex *framebuffer_lock;
    GPUCapture *capture;
} GPUJob;

typedef enum GPUMMUWait {
    GPU_MMU_IDLE,
    GPU_MMU_PENDING,
    GPU_MMU_PUBLISHED,
    GPU_MMU_RETRY,
} GPUMMUWait;

struct Gen5WGPUIdentity {
    SysBusDevice parent_obj;
    MemoryRegion regs;
    uint32_t words[42];
    uint32_t irq_rawstat;
    uint32_t irq_mask;
    /* Pending sources are produced by the execution backend. */
    uint32_t job_irq_mask;
    uint32_t job_irq_pending;
    uint32_t mmu_irq_mask;
    uint32_t mmu_irq_pending;
    /* Zero profile: profiled assumption; driver owns quirk computation. */
    uint32_t quirk_config[4];
    /* v5 zero profile; inert words, no coherency/status producers. */
    uint32_t coherency_enable;
    uint32_t gpu_status;
    /* v6: independent READY LO/HI storage, no physical power model. */
    uint32_t power_ready[6];
    /* v7: AS0 staging registers (TT, attributes, lock, configuration),
     * UPDATE snapshot and region-lock state. TLBs live only within each job.
     */
    uint32_t as_config[8];
    uint32_t as_applied[6];
    bool as_locked;
    /* v8: three advertised slots, seven NEXT configuration words each. */
    uint32_t js_next[21];
    uint32_t js_current[24];
    uint32_t js_status[3];
    uint32_t as_fault[3];
    /* v10: bus/page classification and secondary transaction address. */
    uint32_t as_fault_extra[2];
    uint32_t as_fault_type;
    /* v11: accepted NEXT work and the per-CLEAR active/NEXT snapshot. */
    uint32_t js_next_busy;
    uint32_t job_irq_js_state;
    /* BQL-published MMIO reads. Worker results become visible in the BH. */
    QemuSeqLock poll_seq;
    uint32_t poll_gpu_status, poll_gpu_raw, poll_gpu_irq;
    uint32_t poll_job_mask, poll_job_raw, poll_job_irq, poll_job_js_state;
    uint32_t poll_js_status[JS_SLOTS], poll_js_next_busy;
    GPUPipeline pipeline;
    /* Slot state and FIFO are owned by the BQL. Only the handoff of the
     * front job and its result is protected by worker_lock. */
    GPUJob jobs[JS_SLOTS];
    unsigned fifo[JS_SLOTS], queued;
    bool debug_hold;
#ifdef GEN5W_GPU_ACCEL
    GPUMetal *metal;
#endif
    QemuThread worker;
    QemuMutex framebuffer_lock;
    QemuMutex worker_lock;
    QemuCond worker_wake;
    GPUJob *worker_job;
    bool worker_stop, worker_draining;
    GPUMMUWait mmu_wait; /* Protected by worker_lock. */
    QEMUBH *complete_bh, *mmu_bh;
    VMChangeStateEntry *vm_change;
    GPUObservation observe_mode;
    unsigned observe_slot, observe_hits, observe_limit, observe_page;
    uint64_t observe_epoch, submission_sequence;
    GPUCapture *observed;
    uint32_t debug_fault_slot; /* Host observer: 3 disables; 4 selects any slot. */
    qemu_irq gpu_irq;
    qemu_irq job_irq;
    qemu_irq mmu_irq;
};

static void identity_end_poll_update(Gen5WGPUIdentity *s)
{
    qatomic_set(&s->poll_gpu_status, s->gpu_status);
    qatomic_set(&s->poll_gpu_raw, s->irq_rawstat);
    qatomic_set(&s->poll_gpu_irq, s->irq_rawstat & s->irq_mask);
    qatomic_set(&s->poll_job_mask, s->job_irq_mask);
    qatomic_set(&s->poll_job_raw, s->job_irq_pending);
    qatomic_set(&s->poll_job_irq, s->job_irq_pending & s->job_irq_mask);
    qatomic_set(&s->poll_job_js_state, s->job_irq_js_state);
    qatomic_set(&s->poll_js_next_busy, s->js_next_busy);
    for (unsigned slot = 0; slot < JS_SLOTS; slot++) {
        qatomic_set(&s->poll_js_status[slot], s->js_status[slot]);
    }
    seqlock_write_end(&s->poll_seq);
}

static void identity_update_irq(Gen5WGPUIdentity *s)
{
    qemu_set_irq(s->gpu_irq, !!(s->irq_rawstat & s->irq_mask));
    qemu_set_irq(s->job_irq, !!(s->job_irq_pending & s->job_irq_mask));
    qemu_set_irq(s->mmu_irq, !!(s->mmu_irq_pending & s->mmu_irq_mask));
}

/* Pinned kbase_backend_gpuprops_get order, then get_features. */
static const uint16_t identity_offsets[] = {
    0x000, 0x004, 0x008, 0x00c, 0x010, 0x014, 0x018, 0x01c,
    0x0c0, 0x0c4, 0x0c8, 0x0cc, 0x0d0, 0x0d4, 0x0d8, 0x0dc,
    0x0e0, 0x0e4, 0x0e8, 0x0ec, 0x0f0, 0x0f4, 0x0f8, 0x0fc,
    0x0b0, 0x0b4, 0x0b8, 0x0bc,
    0x0a0, 0x0a4, 0x0a8, 0x0ac, 0x310,
    0x100, 0x104, 0x110, 0x114, 0x120, 0x124, 0xe00, 0xe04,
    0x300,
};

static int identity_index(hwaddr offset)
{
    unsigned i;
    for (i = 0; i < ARRAY_SIZE(identity_offsets); i++) {
        if (identity_offsets[i] == offset) {
            return i;
        }
    }
    return -1;
}

/* OSS-derived layout: mali_midg_regmap.h:126-199 (TCC803x).
 * Each action bank has shader/tiler/L2 LO/HI at 0x00/04,10/14,20/24.
 */
static int power_index(hwaddr offset)
{
    unsigned word = offset & 0x3f;
    if (offset < 0x140 || offset > 0x264 || word > 0x24 ||
        (word & 0xf) > 4 || offset % 4) {
        return -1;
    }
    return (word / 0x10) * 2 + (word % 0x10) / 4;
}

/* AS_PRESENT advertises one slot; sibling banks remain holes. */
static int as_config_index(hwaddr offset)
{
    if (offset >= AS0_BASE && offset <= AS0_BASE + 0x14) {
        return (offset - AS0_BASE) / 4;
    }
    if (offset == AS0_BASE + 0x30 || offset == AS0_BASE + 0x34) {
        return 6 + (offset - AS0_BASE - 0x30) / 4;
    }
    return -1;
}

/* mali_midg_regmap.h:254-270. JS_PRESENT=7, not sixteen slots. */
static int js_config_index(hwaddr offset)
{
    unsigned reg;
    if (offset < JS0_BASE || offset >= JS0_BASE + 3 * JS_STRIDE) {
        return -1;
    }
    reg = (offset - JS0_BASE) % JS_STRIDE;
    switch (reg) {
    case 0x40: case 0x44:
        reg = (reg - 0x40) / 4;
        break;
    case 0x50: case 0x54: case 0x58: case 0x5c:
        reg = 2 + (reg - 0x50) / 4;
        break;
    case 0x70:
        reg = 6;
        break;
    default:
        return -1;
    }
    return ((offset - JS0_BASE) / JS_STRIDE) * 7 + reg;
}

static bool js_command_next(hwaddr offset)
{
    return offset >= JS0_BASE && offset < JS0_BASE + 3 * JS_STRIDE &&
           (offset - JS0_BASE) % JS_STRIDE == JS_COMMAND_NEXT;
}

/* All backend physical accesses must target ordinary board RAM. In particular,
 * a malicious PTE cannot recurse into this device or touch unrelated MMIO. */
typedef struct GPUHostMemory {
    MemoryRegionCache bank[2];
    bool mapped[2];
    QemuMutex *framebuffer_lock;
    GPUJob *job;
    Gen5WGPUIdentity *worker_device;
} GPUHostMemory;

QemuMutex *gen5w_gpu_framebuffer_lock(DeviceState *gpu)
{
    return &GEN5W_GPU_IDENTITY(gpu)->framebuffer_lock;
}

static void gpu_framebuffer_write(void *opaque, bool begin)
{
    GPUHostMemory *host = opaque;
    if (begin) {
        qemu_mutex_lock(host->framebuffer_lock);
    } else {
        qemu_mutex_unlock(host->framebuffer_lock);
    }
}

static uint32_t gpu_stop_status(void *opaque)
{
    GPUHostMemory *host = opaque;
    return qatomic_read(&host->job->stop_status);
}

static bool gpu_retry_translation(void *opaque)
{
    GPUHostMemory *host = opaque;
    Gen5WGPUIdentity *s = host->worker_device;
    if (!s) { return false; }
    QEMU_LOCK_GUARD(&s->worker_lock);
    if (s->worker_draining || gpu_stop_status(host) == JS_TERMINATED) {
        return false;
    }
    s->mmu_wait = GPU_MMU_PENDING;
    qemu_bh_schedule(s->mmu_bh);
    qemu_cond_broadcast(&s->worker_wake);
    while (s->mmu_wait != GPU_MMU_RETRY && !s->worker_draining &&
           gpu_stop_status(host) != JS_TERMINATED) {
        qemu_cond_wait(&s->worker_wake, &s->worker_lock);
    }
    bool retry = s->mmu_wait == GPU_MMU_RETRY && !s->worker_draining &&
                 gpu_stop_status(host) != JS_TERMINATED;
    s->mmu_wait = GPU_MMU_IDLE;
    return retry;
}

static void gpu_physical_end(void *opaque)
{
    GPUHostMemory *host = opaque;
    for (unsigned i = 0; i < 2; i++) {
        if (host->mapped[i]) { address_space_cache_destroy(&host->bank[i]); }
    }
    g_free(host);
}

static MemoryRegionCache *gpu_physical_ram(void *opaque, uint64_t pa,
                                           size_t size, hwaddr *offset)
{
    static const uint64_t bases[2] = { 0x20000000, 0x1a0000000ULL };
    static const uint64_t ends[2] = { 0xc0000000, 0x200000000ULL };
    GPUHostMemory *host = opaque;
    for (unsigned i = 0; i < 2; i++) {
        if (!size || pa < bases[i] || pa >= ends[i] || size > ends[i] - pa) {
            continue;
        }
        MemoryRegionCache *cache = &host->bank[i];
        if (!host->mapped[i]) {
            address_space_cache_init(cache, &address_space_memory, bases[i],
                                     ends[i] - bases[i], true);
            host->mapped[i] = true;
        }
        *offset = pa - bases[i];
        if (!cache->ptr || !memory_region_is_ram(cache->mrs.mr) ||
            memory_region_is_ram_device(cache->mrs.mr) ||
            *offset >= cache->len || size > cache->len - *offset) { return NULL; }
        return cache;
    }
    return NULL;
}

static void gpu_capture_free(GPUCapture *capture)
{
    if (capture) {
        g_hash_table_unref(capture->seen);
        g_ptr_array_unref(capture->pages);
        g_free(capture);
    }
}

static void gpu_capture_memory(GPUHostMemory *host, uint64_t pa, size_t size)
{
    GPUCapture *capture = host->job->capture;
    if (!capture || capture->truncated) {
        return;
    }
    for (uint64_t page = pa & ~4095ULL; page < pa + size; page += 4096) {
        if (g_hash_table_contains(capture->seen, &page)) {
            continue;
        }
        hwaddr offset;
        MemoryRegionCache *cache = gpu_physical_ram(host, page, 4096, &offset);
        if (!cache || capture->pages->len == capture->limit) {
            capture->truncated = true;
            return;
        }
        GPUCapturePage *data = g_new(GPUCapturePage, 1);
        data->address = page;
        if (address_space_read_cached(cache, offset, data->bytes,
                                      sizeof(data->bytes)) != MEMTX_OK) {
            g_free(data);
            capture->truncated = true;
            return;
        }
        g_ptr_array_add(capture->pages, data);
        g_hash_table_add(capture->seen, &data->address);
    }
}

static bool gpu_physical_check(void *opaque, uint64_t pa, size_t size, bool write)
{
    hwaddr offset;
    if (!gpu_physical_ram(opaque, pa, size, &offset)) {
        return false;
    }
    gpu_capture_memory(opaque, pa, size);
    return true;
}

static bool gpu_physical_io(void *opaque, uint64_t pa, void *data, size_t size,
                            bool write)
{
    hwaddr offset;
    MemoryRegionCache *cache = gpu_physical_ram(opaque, pa, size, &offset);
    if (!cache) { return false; }
    gpu_capture_memory(opaque, pa, size);
    /* Cache mappings live only for this submission.
     * QEMU owns their host pointers. Cached writes still invalidate CPU code
     * and dirty RAM for display/migration observers, just like ordinary DMA. */
    if (write) {
        if (address_space_write_cached(cache, offset, data, size) != MEMTX_OK) {
            return false;
        }
        address_space_cache_invalidate(cache, offset, size);
    } else if (address_space_read_cached(cache, offset, data, size) != MEMTX_OK) {
        return false;
    }
    return true;
}

static void gpu_capture_header(GPUJob *job, GPUHostMemory *host)
{
    GPUCapture *capture = job->capture;
    if (capture) {
        /* Use a private translation cache. Observation must leave the real
         * executor's TLB and fault fields untouched. */
        GPUExec probe = { .io = gpu_physical_io, .opaque = host,
                          .tt = job->exec.tt };
        if (!(probe.tt >> 40) && !(probe.tt & 4095) &&
            (job->transcfg & 15) == 6) {
            capture->header_valid =
                gpu_memory(&probe, job->head, capture->header,
                           sizeof(capture->header), false);
        }
    }
}

static GPUCapture *gpu_capture_new(Gen5WGPUIdentity *s, GPUJob *job, unsigned slot)
{
    GPUCapture *capture = g_new0(GPUCapture, 1);
    capture->submission = s->submission_sequence;
    capture->epoch = s->observe_epoch;
    capture->head = job->head;
    capture->slot = slot;
    capture->limit = s->observe_limit;
    capture->config = job->config;
    capture->phase = s->observe_mode;
    memcpy(capture->as0, s->as_applied, sizeof(capture->as0));
    capture->pages = g_ptr_array_new_with_free_func(g_free);
    capture->seen = g_hash_table_new(g_int64_hash, g_int64_equal);
    return capture;
}

static void gpu_observation_stop(Gen5WGPUIdentity *s, GPUJob *job)
{
    gpu_capture_free(s->observed);
    s->observed = job->capture;
    job->capture = NULL;
    s->observe_mode = GPU_OBSERVE_OFF;
    s->debug_hold = true;
    qemu_system_debug_request();
    if (current_cpu) {
        cpu_exit(current_cpu);
    }
}

static void gpu_run(GPUJob *job, Gen5WGPUIdentity *worker_device)
{
    GPUExec *exec = &job->exec;
    if ((job->transcfg & 15) != 6 || (exec->tt >> 40) || (exec->tt & 4095)) {
        exec->unsupported_stage = "address-space-configuration";
        job->result = 0x40;
    } else {
        GPUHostMemory *host = g_new0(GPUHostMemory, 1);
        host->framebuffer_lock = job->framebuffer_lock;
        host->job = job;
        host->worker_device = worker_device;
        exec->opaque = host;
        gpu_capture_header(job, host);
        job->result = gpu_execute(exec, &job->head, job->config);
        gpu_physical_end(exec->opaque);
    }
}

static void *gpu_worker(void *opaque)
{
    Gen5WGPUIdentity *s = opaque;
    rcu_register_thread();
    qemu_mutex_lock(&s->worker_lock);
    while (!s->worker_stop) {
        if (!s->worker_job) {
            qemu_cond_wait(&s->worker_wake, &s->worker_lock);
            continue;
        }
        GPUJob *job = s->worker_job;
        qemu_mutex_unlock(&s->worker_lock);
        gpu_run(job, s);
        qemu_mutex_lock(&s->worker_lock);
        s->worker_job = NULL;
        qemu_bh_schedule(s->complete_bh);
        qemu_cond_broadcast(&s->worker_wake);
    }
    qemu_mutex_unlock(&s->worker_lock);
    rcu_unregister_thread();
    return NULL;
}

static void gpu_publish_mmu_fault(Gen5WGPUIdentity *s, const GPUExec *exec)
{
    s->as_fault[0] = exec->fault_status;
    s->as_fault[1] = exec->fault_va;
    s->as_fault[2] = exec->fault_va >> 32;
    s->as_fault_extra[0] = exec->fault_extra;
    s->as_fault_extra[1] = exec->fault_extra >> 32;
    s->as_fault_type = exec->fault_type;
    s->mmu_irq_pending |= exec->fault_type == GPU_FAULT_BUS ?
                          MMU_BUS_ERROR_AS0 : MMU_PAGE_FAULT_AS0;
}

static void gpu_mmu_interrupt(void *opaque)
{
    Gen5WGPUIdentity *s = opaque;
    QEMU_LOCK_GUARD(&s->worker_lock);
    if (s->mmu_wait == GPU_MMU_PENDING) {
        const GPUExec *exec = &s->worker_job->exec;
        gpu_publish_mmu_fault(s, exec);
        s->mmu_wait = GPU_MMU_PUBLISHED;
        identity_update_irq(s);
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-as: demand fault status=0x%x "
                      "va=0x%" PRIx64 "\n", exec->fault_status, exec->fault_va);
    }
}

static void gpu_mmu_retry(Gen5WGPUIdentity *s)
{
    QEMU_LOCK_GUARD(&s->worker_lock);
    /* KBase updates the page table, clears the interrupt, then issues the
     * AS command that releases the stalled transaction. */
    if (s->mmu_wait == GPU_MMU_PUBLISHED &&
        !(s->mmu_irq_pending & MMU_PAGE_FAULT_AS0)) {
        s->mmu_wait = GPU_MMU_RETRY;
        qemu_cond_broadcast(&s->worker_wake);
    }
}

static void gpu_publish_result(Gen5WGPUIdentity *s, unsigned slot)
{
    GPUJob *job = &s->jobs[slot];
    const GPUExec *exec = &job->exec;
    uint64_t head = job->head;
    uint32_t result = job->result;
    uint32_t *current = s->js_current + slot * 8;
    current[0] = head; current[1] = head >> 32;
    current[2] = head; current[3] = head >> 32;
    s->js_status[slot] = result == 1 ? 0 : result;
    s->job_irq_pending |= 1u << (slot + (result == 1 ? 0 : 16));
    if (exec->fault_status) {
        gpu_publish_mmu_fault(s, exec);
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-gpu-exec: slot=%u result=0x%x "
                  "head=0x%" PRIx64 " bytes-written=%" PRIu64
                  " mmu-fault=0x%x fault-va=0x%" PRIx64
                  " vertices=%u shader-tuples=%u triangles=%u raster-pixels=%u\n",
                  slot, result, head, exec->bytes_written,
                  exec->fault_status, exec->fault_va, exec->vertex_invocations, exec->shader_tuples,
                  exec->tiler_triangles, exec->raster_pixels);
#ifdef GEN5W_GPU_ACCEL
    if (exec->metal_pixels || exec->metal_clears) {
        qemu_log_mask(LOG_UNIMP,
                      "gen5w-gpu-metal: slot=%u pixels=%u render-pixels=%u clears=%u\n",
                      slot, exec->metal_pixels, exec->metal_render_pixels, exec->metal_clears);
    }
#endif
    if (result == 0x40) {
        qemu_log_mask(LOG_GUEST_ERROR, "gen5w-gpu-exec: unsupported job or "
                      "descriptor configuration; reported JOB_CONFIG_FAULT "
                      "(backend limitation; stage=%s detail=%s pc=0x%" PRIx64
                      " header=0x%" PRIx64 " clause=%u tuple=%u fma=0x%08x add=0x%08x"
                      " attr=%u/%u vtx=%u inst=%u fmt=0x%x type=%u)\n",
                      exec->unsupported_stage ? exec->unsupported_stage : "unclassified",
                      exec->unsupported_detail ? exec->unsupported_detail : "none",
                      exec->debug_pc, exec->debug_header, exec->debug_clause,
                      exec->debug_tuple, exec->debug_fma, exec->debug_add,
                      exec->debug_attr_index, exec->debug_attr_count,
                      exec->debug_attr_vertex, exec->debug_attr_instance,
                      exec->debug_attr_format, exec->debug_attr_type);
    }
    if (exec->fault_status) {
        qemu_log_mask(LOG_GUEST_ERROR, "gen5w-gpu-exec: slot=%u MMU fault status=0x%x va=0x%" PRIx64 " result=0x%x\n",
                      slot, exec->fault_status, exec->fault_va, result);
    }
    identity_update_irq(s);
    if (job->capture) {
        GPUCapture *capture = job->capture;
        if (capture->epoch == s->observe_epoch &&
            (s->observe_mode == GPU_OBSERVE_COMPLETION ||
             (s->observe_mode == GPU_OBSERVE_FAULT && result >= 0x40)) &&
            --s->observe_hits == 0) {
            capture->result = result;
            capture->terminal_head = head;
            capture->bytes_written = exec->bytes_written;
            gpu_observation_stop(s, job);
        }
        gpu_capture_free(job->capture);
        job->capture = NULL;
    }
    if (result >= 0x40 && (slot == s->debug_fault_slot || s->debug_fault_slot == 4)) {
        s->debug_hold = true;
        /* Stop after publishing the real fault and IRQ. No successful job
         * is paused and no guest data or instructions are changed. *head
         * still addresses the faulting job: the executor returns before
         * advancing past it. */
        qemu_system_debug_request();
        if (current_cpu) { cpu_exit(current_cpu); }
    }
}

static void gpu_dispatch(Gen5WGPUIdentity *s)
{
    if (s->queued && !s->debug_hold) {
        QEMU_LOCK_GUARD(&s->worker_lock);
        assert(!s->worker_job);
        s->worker_job = &s->jobs[s->fifo[0]];
        qemu_cond_signal(&s->worker_wake);
    }
}

static void gpu_complete(void *opaque)
{
    Gen5WGPUIdentity *s = opaque;

    if (s->queued) {
        unsigned slot = s->fifo[0];
        s->queued--;
        memmove(s->fifo, s->fifo + 1, s->queued * sizeof(s->fifo[0]));
        seqlock_write_begin(&s->poll_seq);
        gpu_publish_result(s, slot);
        identity_end_poll_update(s);
        gpu_dispatch(s);
    }
}

static bool gpu_wait_worker(Gen5WGPUIdentity *s, bool discard)
{
    QEMU_LOCK_GUARD(&s->worker_lock);
    if (discard) {
        s->worker_draining = true;
        qemu_cond_broadcast(&s->worker_wake);
    }
    while (s->worker_job) {
        /* The stopped guest cannot service an MMU IRQ. Keep the job parked
         * until resume. The existing pre-save guard rejects queued jobs. */
        if (!discard && (s->mmu_wait == GPU_MMU_PENDING ||
                         s->mmu_wait == GPU_MMU_PUBLISHED)) {
            return false;
        }
        qemu_cond_wait(&s->worker_wake, &s->worker_lock);
    }
    s->worker_draining = false;
    qemu_bh_cancel(s->mmu_bh);
    qemu_bh_cancel(s->complete_bh);
    return true;
}

static void gpu_discard_queue(Gen5WGPUIdentity *s)
{
    gpu_wait_worker(s, true);
    s->queued = 0;
    s->debug_hold = false;
    for (unsigned i = 0; i < JS_SLOTS; i++) {
        gpu_capture_free(s->jobs[i].capture);
        s->jobs[i].capture = NULL;
    }
}

static void gpu_vm_change(void *opaque, bool running, RunState state)
{
    Gen5WGPUIdentity *s = opaque;
    if (running && s->debug_hold) {
        s->debug_hold = false;
        gpu_dispatch(s);
    } else if (!running) {
        while (s->queued && !s->debug_hold) {
            if (!gpu_wait_worker(s, false)) { break; }
            gpu_complete(s);
        }
    }
}

static void gpu_start(Gen5WGPUIdentity *s, unsigned slot)
{
    uint32_t *next = s->js_next + slot * 7;
    uint32_t *current = s->js_current + slot * 8;
    GPUJob *job = &s->jobs[slot];

    *job = (GPUJob){
        .exec = {
            .pipeline = &s->pipeline,
#ifdef GEN5W_GPU_ACCEL
            .metal = s->metal,
#endif
            .io = gpu_physical_io,
            .check = gpu_physical_check,
            .framebuffer_write = gpu_framebuffer_write,
            .stop_status = gpu_stop_status,
            .retry_translation = gpu_retry_translation,
            .tt = s->as_applied[0] | (uint64_t)s->as_applied[1] << 32,
        },
        .head = next[0] | (uint64_t)next[1] << 32,
        .config = next[4],
        .transcfg = s->as_applied[4],
        .framebuffer_lock = &s->framebuffer_lock,
    };
    s->js_next_busy &= ~(1u << slot);
    current[0] = next[0];
    current[1] = next[1];
    current[2] = next[0];
    current[3] = next[1];
    memcpy(current + 4, next + 2, 4 * sizeof(uint32_t));
    next[0] = next[1] = 0;
    qemu_log_mask(LOG_UNIMP, "gen5w-gpu-submit: t=%" PRIu64 " slot=%u head=0x%" PRIx64 "\n",
                  qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), slot, job->head);

    s->submission_sequence++;
    if (s->observe_mode != GPU_OBSERVE_OFF && slot == s->observe_slot) {
        if (s->observe_mode != GPU_OBSERVE_START) {
            job->capture = gpu_capture_new(s, job, slot);
        } else if (--s->observe_hits == 0) {
            GPUHostMemory *host = g_new0(GPUHostMemory, 1);
            host->job = job;
            job->capture = gpu_capture_new(s, job, slot);
            gpu_capture_header(job, host);
            gpu_physical_end(host);
            gpu_observation_stop(s, job);
        }
    }

    /* Paused MMIO diagnostics execute at the register boundary. Running
     * guests never hold the BQL while the software renderer runs. */
    if (!runstate_is_running() && !s->queued && !s->debug_hold) {
        gpu_run(job, NULL);
        gpu_publish_result(s, slot);
        return;
    }
    s->js_status[slot] = JS_ACTIVE;
    assert(s->queued < JS_SLOTS);
    s->fifo[s->queued++] = slot;
    if (s->queued == 1) {
        gpu_dispatch(s);
    }
}

/* Keep a terminal result visible until its IRQ is acknowledged. At that
 * boundary NEXT must advance without another START from the driver.
 * JS_STATE counts the promoted atom as remaining even if the executor
 * has posted its own completion by the time KBase reads it.
 */
static void identity_job_irq_clear(Gen5WGPUIdentity *s, uint32_t value)
{
    uint32_t previous = s->job_irq_pending;
    uint32_t promote = 0;

    s->job_irq_pending &= ~value;
    for (unsigned slot = 0; slot < JS_SLOTS; slot++) {
        uint32_t done = 1u << slot;
        uint32_t fail = 1u << (slot + 16);
        uint32_t irq = done | fail;
        if (!(value & irq)) {
            continue;
        }
        s->job_irq_js_state &= ~irq;
        if ((value & fail) && (previous & fail)) {
            s->js_status[slot] = 0;
        }
        if (s->js_status[slot] == JS_ACTIVE) {
            s->job_irq_js_state |= done;
            if (s->js_next_busy & done) {
                s->job_irq_js_state |= fail;
            }
        } else if (s->js_next_busy & done) {
            if ((value & previous & irq) && !(s->job_irq_pending & irq)) {
                promote |= done;
                s->job_irq_js_state |= previous & fail ? fail : done;
            } else {
                s->job_irq_js_state |= fail;
            }
        }
    }

    identity_update_irq(s);
    for (unsigned slot = 0; slot < JS_SLOTS; slot++) {
        if (promote & (1u << slot)) {
            gpu_start(s, slot);
        }
    }
}

static bool js_current_register(hwaddr offset)
{
    unsigned reg = (offset - JS0_BASE) % JS_STRIDE;
    return offset >= JS0_BASE && offset < JS0_BASE + 3 * JS_STRIDE &&
           (reg <= 0x24);
}

static bool identity_accepts(void *opaque, hwaddr offset, unsigned size,
                            bool is_write, MemTxAttrs attrs)
{
    if (size != 4 || offset % 4) {
        return false;
    }
    if (js_current_register(offset)) {
        return ((offset - JS0_BASE) % JS_STRIDE == 0x20) ? is_write : !is_write;
    }
    if (offset >= AS0_BASE + 0x1c && offset <= AS0_BASE + 0x24) {
        return !is_write;
    }
    /* AS_FAULTEXTRA_LO/HI are read-only fault-report registers. The stock
     * MMU fault handler reads both on every AArch64 page/bus fault; without
     * them the handler takes a data abort and panics the guest. Bus faults
     * report their secondary physical/transaction address here. */
    if (offset == AS0_BASE + 0x38 || offset == AS0_BASE + 0x3c) {
        return !is_write;
    }
    if (js_config_index(offset) >= 0 || js_command_next(offset)) {
        return true;
    }
    if (as_config_index(offset) >= 0) {
        return true;
    }
    if (offset == AS0_BASE + AS_COMMAND) {
        return is_write;
    }
    if (offset == AS0_BASE + AS_STATUS) {
        return !is_write;
    }
    if (power_index(offset) >= 0) {
        unsigned bank = offset & ~0x3f;
        return is_write ? bank <= 0x1c0 :
                          (bank == 0x140 || bank >= 0x200);
    }
    if (offset >= JM_CONFIG && offset <= L2_MMU_CONFIG) {
        return true;
    }
    if (is_write) {
        return offset == GPU_IRQ_MASK || offset == GPU_IRQ_CLEAR ||
               offset == GPU_COMMAND || offset == COHERENCY_ENABLE ||
               offset == JOB_IRQ_MASK ||
               offset == JOB_IRQ_CLEAR || offset == MMU_IRQ_MASK ||
               offset == MMU_IRQ_CLEAR;
    }
    return identity_index(offset) >= 0 || offset == GPU_STATUS ||
           offset == LATEST_FLUSH ||
           offset == COHERENCY_ENABLE || offset == GPU_IRQ_RAWSTAT ||
           offset == GPU_IRQ_MASK || offset == GPU_IRQ_STATUS ||
           offset == JOB_IRQ_MASK || offset == MMU_IRQ_MASK ||
           offset == JOB_IRQ_RAWSTAT || offset == JOB_IRQ_STATUS ||
           offset == JOB_IRQ_JS_STATE || offset == MMU_IRQ_RAWSTAT ||
           offset == MMU_IRQ_STATUS;
}

static uint64_t identity_read(void *opaque, hwaddr offset, unsigned size)
{
    Gen5WGPUIdentity *s = opaque;
    uint32_t value;
    if (js_current_register(offset)) {
        unsigned slot = (offset - JS0_BASE) / JS_STRIDE;
        unsigned reg = (offset - JS0_BASE) % JS_STRIDE;
        return reg == 0x24 ? s->js_status[slot] : s->js_current[slot * 8 + reg / 4];
    }
    if (offset >= AS0_BASE + 0x1c && offset <= AS0_BASE + 0x24) {
        return s->as_fault[(offset - AS0_BASE - 0x1c) / 4];
    }
    if (offset == AS0_BASE + 0x38 || offset == AS0_BASE + 0x3c) {
        return s->as_fault_extra[(offset - AS0_BASE - 0x38) / 4];
    }
    if (js_command_next(offset)) {
        return (s->js_next_busy >> ((offset - JS0_BASE) / JS_STRIDE)) & 1;
    }
    if (js_config_index(offset) >= 0) {
        value = s->js_next[js_config_index(offset)];
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-job: read offset=0x%03"
                      HWADDR_PRIx " value=0x%08x\n", offset, value);
        return value;
    }
    if (as_config_index(offset) >= 0 || offset == AS0_BASE + AS_STATUS) {
        /* Commands complete synchronously: AS_ACTIVE is always clear.
         * Jobs execute synchronously under QEMU device serialization.
         */
        value = offset == AS0_BASE + AS_STATUS ? 0 :
                s->as_config[as_config_index(offset)];
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-as: read offset=0x%03"
                      HWADDR_PRIx " value=0x%08x\n", offset, value);
        return value;
    }
    if (power_index(offset) >= 0) {
        value = (offset & ~0x3f) == 0x140 ?
                s->power_ready[power_index(offset)] : 0;
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-power: read offset=0x%03"
                      HWADDR_PRIx " value=0x%08x\n", offset, value);
        return value;
    }
    switch (offset) {
    case JOB_IRQ_RAWSTAT: return s->job_irq_pending;
    case JOB_IRQ_STATUS: return s->job_irq_pending & s->job_irq_mask;
    case JOB_IRQ_JS_STATE: return s->job_irq_js_state;
    case MMU_IRQ_RAWSTAT: return s->mmu_irq_pending;
    case MMU_IRQ_STATUS: return s->mmu_irq_pending & s->mmu_irq_mask;
    case LATEST_FLUSH:
        /* Zero diagnostic profile: no coherency flush-ID producer. This is
         * an observed token, not a completed GPU job or cache operation.
         */
        value = 0;
        break;
    case COHERENCY_ENABLE:
        value = s->coherency_enable;
        break;
    case GPU_STATUS: return s->gpu_status;
    case JM_CONFIG:
    case SHADER_CONFIG:
    case TILER_CONFIG:
    case L2_MMU_CONFIG:
        value = s->quirk_config[(offset - JM_CONFIG) / 4];
        break;
    case GPU_IRQ_RAWSTAT: return s->irq_rawstat;
    case GPU_IRQ_MASK:
        value = s->irq_mask;
        break;
    case JOB_IRQ_MASK:
        value = s->job_irq_mask;
        break;
    case MMU_IRQ_MASK:
        value = s->mmu_irq_mask;
        break;
    case GPU_IRQ_STATUS: return s->irq_rawstat & s->irq_mask;
    default:
        return s->words[identity_index(offset)];
    }
    qemu_log_mask(LOG_UNIMP, "gen5w-gpu-reset: read offset=0x%03"
                  HWADDR_PRIx " value=0x%08x\n", offset, value);
    return value;
}

static MemTxResult identity_write(void *opaque, hwaddr offset, uint64_t value,
                                  unsigned size, MemTxAttrs attrs)
{
    Gen5WGPUIdentity *s = opaque;
    int index = as_config_index(offset);
    if (js_current_register(offset)) {
        unsigned slot = (offset - JS0_BASE) / JS_STRIDE;
        GPUJob *job = &s->jobs[slot];
        if (value > 7) {
            return MEMTX_ERROR;
        }
        if (value >= 2 && s->js_status[slot] == JS_ACTIVE &&
            (value < 4 || (value >= 6) == !!(job->config & JS_CHAIN_FLAG))) {
            if (value & 1) {
                qatomic_set(&job->stop_status, JS_TERMINATED);
                QEMU_LOCK_GUARD(&s->worker_lock);
                qemu_cond_broadcast(&s->worker_wake);
            } else {
                qatomic_cmpxchg(&job->stop_status, 0, JS_STOPPED);
            }
        }
        return MEMTX_OK;
    }
    if (js_config_index(offset) >= 0 || js_command_next(offset)) {
        if (js_command_next(offset)) {
            unsigned slot = (offset - JS0_BASE) / JS_STRIDE;
            if (value == 1) {
                uint32_t done = 1u << slot;
                uint32_t fail = 1u << (slot + 16);
                /* START accepts NEXT before checking the terminal IRQ gate.
                 * A blocked request remains queued with its configuration and
                 * current result intact until CLEAR promotes it. */
                s->js_next_busy |= done;
                if ((s->job_irq_pending & (done | fail)) ||
                    s->js_status[slot] == JS_ACTIVE) {
                    qemu_log_mask(LOG_UNIMP, "gen5w-gpu-job: slot=%u START "
                                  "queued behind rawstat=0x%08x\n",
                                  slot, s->job_irq_pending);
                } else {
                    gpu_start(s, slot);
                }
            } else if (value == 0) {
                s->js_next_busy &= ~(1u << slot);
            } else {
                return MEMTX_ERROR;
            }
        } else {
            s->js_next[js_config_index(offset)] = value;
        }
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-job: write offset=0x%03"
                      HWADDR_PRIx " value=0x%08" PRIx64 "\n", offset, value);
        return MEMTX_OK;
    }
    if (index >= 0 || offset == AS0_BASE + AS_COMMAND) {
        if (index >= 0) {
            s->as_config[index] = value;
        } else {
            switch (value) {
            case 0: /* NOP */
                break;
            case 1: /* UPDATE: publish TT, memory attributes and TRANSCFG. */
                memcpy(s->as_applied, s->as_config, 4 * sizeof(uint32_t));
                memcpy(s->as_applied + 4, s->as_config + 6,
                       2 * sizeof(uint32_t));
                break;
            case 2: /* LOCK: no producers exist to race the locked region. */
                s->as_locked = true;
                break;
            case 3: /* UNLOCK */
            case 4: /* FLUSH_PT */
            case 5: /* FLUSH_MEM */
                s->as_locked = false;
                gpu_mmu_retry(s);
                break;
            default:
                qemu_log_mask(LOG_GUEST_ERROR, "gen5w-gpu-as: rejected command "
                              "0x%08" PRIx64 "\n", value);
                return MEMTX_ERROR;
            }
        }
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-as: write offset=0x%03"
                      HWADDR_PRIx " value=0x%08" PRIx64 " locked=%u\n",
                      offset, value, s->as_locked);
        return MEMTX_OK;
    }
    index = power_index(offset);
    if (index >= 0) {
        uint32_t previous[6];
        memcpy(previous, s->power_ready, sizeof(previous));
        /* Transitions complete synchronously, but completion must still notify
         * kbase's PM state machine so atoms waiting for cores are retried. */
        switch (offset & ~0x3f) {
        case 0x140:
            s->power_ready[index] = value;
            break;
        case 0x180:
            s->power_ready[index] |= (uint32_t)value;
            /* mali_kbase_pm_driver.c: KBASE_L2_OFF powers the tiler to
             * bring up the first L2. This profile has one tiler/L2.
             */
            if (offset == 0x190 && (value & 1)) {
                s->power_ready[4] |= 1;
            }
            break;
        case 0x1c0:
            s->power_ready[index] &= ~(uint32_t)value;
            /* KBASE_L2_POWER_DOWN relies on L2 off also disabling tiler. */
            if (offset == 0x1e0 && (value & 1)) {
                s->power_ready[2] &= ~1u;
            }
            break;
        default:
            g_assert_not_reached();
        }
        if (memcmp(previous, s->power_ready, sizeof(previous))) {
            s->irq_rawstat |= POWER_CHANGED_ALL;
            identity_update_irq(s);
        }
        qemu_log_mask(LOG_UNIMP, "gen5w-gpu-power: write offset=0x%03"
                      HWADDR_PRIx " value=0x%08" PRIx64 " ready=0x%08x\n",
                      offset, value, s->power_ready[index]);
        return MEMTX_OK;
    }
    switch (offset) {
    case COHERENCY_ENABLE:
        s->coherency_enable = value;
        break;
    case JM_CONFIG:
    case SHADER_CONFIG:
    case TILER_CONFIG:
    case L2_MMU_CONFIG:
        s->quirk_config[(offset - JM_CONFIG) / 4] = value;
        break;
    case GPU_IRQ_MASK:
        s->irq_mask = value;
        identity_update_irq(s);
        break;
    case GPU_IRQ_CLEAR:
        s->irq_rawstat &= ~(uint32_t)value;
        identity_update_irq(s);
        break;
    case JOB_IRQ_MASK:
        s->job_irq_mask = value;
        identity_update_irq(s);
        break;
    case JOB_IRQ_CLEAR:
        identity_job_irq_clear(s, value);
        break;
    case MMU_IRQ_MASK:
        s->mmu_irq_mask = value;
        identity_update_irq(s);
        break;
    case MMU_IRQ_CLEAR:
        s->mmu_irq_pending &= ~(uint32_t)value;
        identity_update_irq(s);
        break;
    case GPU_COMMAND:
        if (value != SOFT_RESET && value != HARD_RESET) {
            qemu_log_mask(LOG_GUEST_ERROR, "gen5w-gpu-reset: rejected command "
                          "0x%08" PRIx64 "\n", value);
            return MEMTX_ERROR;
        }
        gpu_discard_queue(s);
        memset(s->js_current, 0, sizeof(s->js_current));
        memset(s->js_status, 0, sizeof(s->js_status));
        s->js_next_busy = 0;
        s->job_irq_js_state = 0;
        memset(s->as_fault, 0, sizeof(s->as_fault));
        memset(s->as_fault_extra, 0, sizeof(s->as_fault_extra));
        s->as_fault_type = GPU_FAULT_NONE;
        s->job_irq_pending = s->mmu_irq_pending = 0;
        /* Completed tiler output represents guest RAM, which a GPU reset
         * does not erase. Retain it for a later fragment START. Board reset
         * still clears the pipeline along with the machine's execution state. */
        s->irq_rawstat |= RESET_COMPLETED;
        break;
    default:
        g_assert_not_reached();
    }
    identity_update_irq(s);
    qemu_log_mask(LOG_UNIMP, "gen5w-gpu-reset: write offset=0x%03"
                  HWADDR_PRIx " value=0x%08" PRIx64
                  " rawstat=0x%08x mask=0x%08x irq=%u\n",
                  offset, value, s->irq_rawstat, s->irq_mask,
                  !!(s->irq_rawstat & s->irq_mask));
    return MEMTX_OK;
}

static bool identity_try_read_u32(void *opaque, hwaddr offset, uint32_t *value)
{
    Gen5WGPUIdentity *s = opaque;
    const uint32_t *word;
    unsigned seq = seqlock_read_begin(&s->poll_seq);

    switch (offset) {
    case GPU_STATUS: word = &s->poll_gpu_status; break;
    case GPU_IRQ_RAWSTAT: word = &s->poll_gpu_raw; break;
    case GPU_IRQ_STATUS: word = &s->poll_gpu_irq; break;
    case JOB_IRQ_MASK: word = &s->poll_job_mask; break;
    case JOB_IRQ_RAWSTAT: word = &s->poll_job_raw; break;
    case JOB_IRQ_STATUS: word = &s->poll_job_irq; break;
    case JOB_IRQ_JS_STATE: word = &s->poll_job_js_state; break;
    default:
        if (js_command_next(offset)) {
            unsigned slot = (offset - JS0_BASE) / JS_STRIDE;
            *value = (qatomic_read(&s->poll_js_next_busy) >> slot) & 1;
            return !seqlock_read_retry(&s->poll_seq, seq);
        }
        if (!js_current_register(offset) ||
            (offset - JS0_BASE) % JS_STRIDE != 0x24) {
            return false;
        }
        word = &s->poll_js_status[(offset - JS0_BASE) / JS_STRIDE];
        break;
    }
    *value = qatomic_read(word);
    return !seqlock_read_retry(&s->poll_seq, seq);
}

static MemTxResult identity_write_mmio(void *opaque, hwaddr offset,
                                       uint64_t value, unsigned size,
                                       MemTxAttrs attrs)
{
    Gen5WGPUIdentity *s = opaque;

    /* CLEAR can retire a result and promote NEXT in the same write. Keep
     * the snapshot unavailable until the entire transaction has finished. */
    seqlock_write_begin(&s->poll_seq);
    MemTxResult result = identity_write(opaque, offset, value, size, attrs);
    identity_end_poll_update(s);
    return result;
}

static const MemoryRegionOps identity_ops = {
    .try_read_u32 = identity_try_read_u32,
    .read = identity_read,
    .write_with_attrs = identity_write_mmio,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4,
               .unaligned = false, .accepts = identity_accepts },
    .impl = { .min_access_size = 4, .max_access_size = 4 },
};

static void identity_reset(DeviceState *dev)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(dev);
    gpu_discard_queue(s);
    gpu_pipeline_clear(&s->pipeline);
    memset(s->words, 0, sizeof(s->words));
    /* GPU_ID2_MAKE(7, 0, 9, 0, 1, 1, 0), printed physical identity. */
    s->words[identity_index(0x000)] = 0x70901010;
    /* Minimal static profile; never evidence of working execution. */
    /* Captured at PA 0x10100014: 33 VA bits and 40 PA bits. The A32
     * driver's custom VA zone starts above 4 GiB; 32 VA bits reject every
     * context in kbase_region_tracker_init. See mali-context evidence.
     */
    s->words[identity_index(0x014)] = 0x2821;
    s->words[identity_index(0x018)] = 1;
    /* Physical JS_PRESENT=7: initialize all three scheduler slot lists.
     * The placeholder single slot crashes when a compute atom selects JS1.
     * All three slots share the synchronous reference executor.
     */
    s->words[identity_index(0x01c)] = 7;
    s->words[identity_index(0x0ac)] = 0xc0000000; /* IMPLEMENTATION_MODEL */
    s->words[identity_index(0x100)] = 1;
    s->words[identity_index(0x110)] = 1;
    s->words[identity_index(0x120)] = 1;
    s->words[identity_index(0x300)] = 0x80000000; /* COHERENCY_NONE */
    s->irq_rawstat = 0;
    s->irq_mask = 0;
    s->job_irq_mask = 0;
    s->job_irq_pending = 0;
    s->mmu_irq_mask = 0;
    s->mmu_irq_pending = 0;
    memset(s->quirk_config, 0, sizeof(s->quirk_config));
    s->coherency_enable = 0;
    s->gpu_status = 0;
    memset(s->power_ready, 0, sizeof(s->power_ready));
    memset(s->as_config, 0, sizeof(s->as_config));
    memset(s->as_applied, 0, sizeof(s->as_applied));
    s->as_locked = false;
    memset(s->js_next, 0, sizeof(s->js_next));
    memset(s->js_current, 0, sizeof(s->js_current));
    memset(s->js_status, 0, sizeof(s->js_status));
    s->js_next_busy = 0;
    s->job_irq_js_state = 0;
    memset(s->as_fault, 0, sizeof(s->as_fault));
    memset(s->as_fault_extra, 0, sizeof(s->as_fault_extra));
    s->as_fault_type = GPU_FAULT_NONE;
    seqlock_write_begin(&s->poll_seq);
    identity_update_irq(s);
    identity_end_poll_update(s);
}

static int identity_pre_load(void *opaque)
{
    Gen5WGPUIdentity *s = opaque;
    gpu_discard_queue(s);
    gpu_pipeline_clear(&s->pipeline);
    /* v1 lacks GPU IRQ; v1/v2 lack JOB/MMU; v1-v3 lack quirk words;
     * v1-v4 lack coherency/status storage; v1-v5 lack READY words;
     * v1-v6 lack AS0 configuration and command state;
     * v1-v7 lack job NEXT configuration; v1-v8 lack execution results;
     * v1-v9 lack bus/page classification and secondary fault addresses;
     * v1-v10 lack queued-NEXT state and the JOB_IRQ_CLEAR snapshot. */
    s->irq_rawstat = 0;
    s->irq_mask = 0;
    s->job_irq_mask = 0;
    s->job_irq_pending = 0;
    s->mmu_irq_mask = 0;
    s->mmu_irq_pending = 0;
    memset(s->quirk_config, 0, sizeof(s->quirk_config));
    s->coherency_enable = 0;
    s->gpu_status = 0;
    memset(s->power_ready, 0, sizeof(s->power_ready));
    memset(s->as_config, 0, sizeof(s->as_config));
    memset(s->as_applied, 0, sizeof(s->as_applied));
    s->as_locked = false;
    memset(s->js_next, 0, sizeof(s->js_next));
    memset(s->js_current, 0, sizeof(s->js_current));
    memset(s->js_status, 0, sizeof(s->js_status));
    s->js_next_busy = 0;
    s->job_irq_js_state = 0;
    memset(s->as_fault, 0, sizeof(s->as_fault));
    memset(s->as_fault_extra, 0, sizeof(s->as_fault_extra));
    s->as_fault_type = GPU_FAULT_NONE;
    return 0;
}

static int identity_post_load(void *opaque, int version_id)
{
    Gen5WGPUIdentity *s = opaque;
    /* JS_STATE is the last CLEAR snapshot. Its active bits may describe
     * work already completed by the executor. */
    s->js_next_busy &= JS_SLOT_MASK;
    s->job_irq_js_state &= JS_STATE_MASK;
    seqlock_write_begin(&s->poll_seq);
    identity_update_irq(s);
    identity_end_poll_update(s);
    return 0;
}

static int identity_pre_save(void *opaque)
{
    Gen5WGPUIdentity *s = opaque;
    return (s->queued || gpu_pipeline_pending(&s->pipeline)) ? -EINVAL : 0;
}

static const VMStateDescription identity_vmstate = {
    .name = TYPE_GEN5W_GPU_IDENTITY,
    .version_id = 11,
    .minimum_version_id = 1,
    .pre_save = identity_pre_save,
    .pre_load = identity_pre_load,
    .post_load = identity_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(words, Gen5WGPUIdentity, 42),
        VMSTATE_UINT32_V(irq_rawstat, Gen5WGPUIdentity, 2),
        VMSTATE_UINT32_V(irq_mask, Gen5WGPUIdentity, 2),
        VMSTATE_UINT32_V(job_irq_mask, Gen5WGPUIdentity, 3),
        VMSTATE_UINT32_V(job_irq_pending, Gen5WGPUIdentity, 3),
        VMSTATE_UINT32_V(mmu_irq_mask, Gen5WGPUIdentity, 3),
        VMSTATE_UINT32_V(mmu_irq_pending, Gen5WGPUIdentity, 3),
        VMSTATE_UINT32_ARRAY_V(quirk_config, Gen5WGPUIdentity, 4, 4),
        VMSTATE_UINT32_V(coherency_enable, Gen5WGPUIdentity, 5),
        VMSTATE_UINT32_V(gpu_status, Gen5WGPUIdentity, 5),
        VMSTATE_UINT32_ARRAY_V(power_ready, Gen5WGPUIdentity, 6, 6),
        VMSTATE_UINT32_ARRAY_V(as_config, Gen5WGPUIdentity, 8, 7),
        VMSTATE_UINT32_ARRAY_V(as_applied, Gen5WGPUIdentity, 6, 7),
        VMSTATE_BOOL_V(as_locked, Gen5WGPUIdentity, 7),
        VMSTATE_UINT32_ARRAY_V(js_next, Gen5WGPUIdentity, 21, 8),
        VMSTATE_UINT32_ARRAY_V(js_current, Gen5WGPUIdentity, 24, 9),
        VMSTATE_UINT32_ARRAY_V(js_status, Gen5WGPUIdentity, 3, 9),
        VMSTATE_UINT32_ARRAY_V(as_fault, Gen5WGPUIdentity, 3, 9),
        VMSTATE_UINT32_ARRAY_V(as_fault_extra, Gen5WGPUIdentity, 2, 10),
        VMSTATE_UINT32_V(as_fault_type, Gen5WGPUIdentity, 10),
        VMSTATE_UINT32_V(js_next_busy, Gen5WGPUIdentity, 11),
        VMSTATE_UINT32_V(job_irq_js_state, Gen5WGPUIdentity, 11),
        VMSTATE_END_OF_LIST()
    },
};

static void identity_init(Object *obj)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(obj);
    memory_region_init_io(&s->regs, obj, &identity_ops, s,
                          "gen5w.gpu-identity-status-storage", 0x4000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->regs);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->gpu_irq);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->job_irq);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->mmu_irq);
}

static void identity_realize(DeviceState *dev, Error **errp)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(dev);
    qemu_mutex_init(&s->worker_lock);
    qemu_mutex_init(&s->framebuffer_lock);
    qemu_cond_init(&s->worker_wake);
    s->complete_bh = qemu_bh_new(gpu_complete, s);
    s->mmu_bh = qemu_bh_new(gpu_mmu_interrupt, s);
    s->vm_change = qemu_add_vm_change_state_handler(gpu_vm_change, s);
    s->worker_stop = false;
#ifdef GEN5W_GPU_ACCEL
    if (g_strcmp0(g_getenv("GEN5W_GPU_METAL"), "0")) {
        s->metal = gpu_metal_create();
    }
#endif
    qemu_thread_create(&s->worker, "gen5w-mali", gpu_worker, s, QEMU_THREAD_JOINABLE);
}

static void identity_unrealize(DeviceState *dev)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(dev);
    qemu_del_vm_change_state_handler(s->vm_change);
    gpu_discard_queue(s);
    g_clear_pointer(&s->observed, gpu_capture_free);
    WITH_QEMU_LOCK_GUARD(&s->worker_lock) {
        s->worker_stop = true;
        qemu_cond_signal(&s->worker_wake);
    }
    qemu_thread_join(&s->worker);
#ifdef GEN5W_GPU_ACCEL
    gpu_metal_destroy(s->metal);
    s->metal = NULL;
#endif
    qemu_bh_delete(s->complete_bh);
    qemu_bh_delete(s->mmu_bh);
    qemu_cond_destroy(&s->worker_wake);
    qemu_mutex_destroy(&s->worker_lock);
    qemu_mutex_destroy(&s->framebuffer_lock);
    gpu_pipeline_clear(&s->pipeline);
}

static const Property identity_properties[] = {
    DEFINE_PROP_UINT32("debug-fault-slot", Gen5WGPUIdentity, debug_fault_slot, 3),
};

static void gpu_observer_set(Object *obj, const char *value, Error **errp)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(obj);
    if (!strcmp(value, "off")) {
        s->observe_mode = GPU_OBSERVE_OFF;
        s->observe_epoch++;
        g_clear_pointer(&s->observed, gpu_capture_free);
        return;
    }
    char mode[16];
    unsigned slot, hits, limit;
    char trailing;
    if (sscanf(value, "%15[^:]:%u:%u:%u%c", mode, &slot, &hits, &limit,
               &trailing) != 4 ||
        slot >= JS_SLOTS || !hits || hits > 10000 || !limit || limit > 2048) {
        error_setg(errp, "Use phase:slot:hits:page-limit (1–2048 pages)");
        return;
    }
    GPUObservation phase;
    if (!strcmp(mode, "start")) {
        phase = GPU_OBSERVE_START;
    } else if (!strcmp(mode, "completion")) {
        phase = GPU_OBSERVE_COMPLETION;
    } else if (!strcmp(mode, "fault")) {
        phase = GPU_OBSERVE_FAULT;
    } else {
        error_setg(errp, "Unknown GPU observation phase");
        return;
    }
    s->observe_epoch++;
    g_clear_pointer(&s->observed, gpu_capture_free);
    s->observe_mode = phase;
    s->observe_slot = slot;
    s->observe_hits = hits;
    s->observe_limit = limit;
    s->observe_page = 0;
}

static char *gpu_observer_receipt(Object *obj, Error **errp)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(obj);
    GPUCapture *c = s->observed;
    if (!c) {
        return g_strdup("");
    }
    g_autofree char *header = c->header_valid ?
        g_base64_encode(c->header, sizeof(c->header)) : g_strdup("");
    return g_strdup_printf(
        "{\"submission\":%" PRIu64 ",\"slot\":%u,\"head_va\":\"0x%" PRIx64
        "\",\"config\":\"0x%x\",\"result\":%u,\"terminalHead\":\"0x%" PRIx64
        "\",\"bytesWritten\":%" PRIu64 ",\"header\":\"%s\",\"pages\":%u,"
        "\"truncated\":%s,\"applied_as0\":[\"0x%x\",\"0x%x\",\"0x%x\","
        "\"0x%x\",\"0x%x\",\"0x%x\"]}",
        c->submission, c->slot, c->head, c->config, c->result, c->terminal_head,
        c->bytes_written, header, c->pages->len, c->truncated ? "true" : "false",
        c->as0[0], c->as0[1], c->as0[2], c->as0[3], c->as0[4], c->as0[5]);
}

static void gpu_observer_set_page(Object *obj, const char *value, Error **errp)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(obj);
    unsigned index;
    char trailing;
    if (sscanf(value, "%u%c", &index, &trailing) != 1 ||
        !s->observed || index >= s->observed->pages->len) {
        error_setg(errp, "GPU capture page offset is out of range");
        return;
    }
    s->observe_page = index;
}

static char *gpu_observer_pages(Object *obj, Error **errp)
{
    Gen5WGPUIdentity *s = GEN5W_GPU_IDENTITY(obj);
    GPUCapture *c = s->observed;
    GString *result = g_string_new("[");
    if (c) {
        /* Keep every reply below the ordinary QMP frame limit. */
        unsigned end = MIN(c->pages->len, s->observe_page + 32);
        for (unsigned i = s->observe_page; i < end; i++) {
            GPUCapturePage *page = g_ptr_array_index(c->pages, i);
            g_autofree char *base64 = g_base64_encode(page->bytes, sizeof(page->bytes));
            g_string_append_printf(result, "%s{\"pa\":\"0x%" PRIx64 "\",\"data\":\"%s\"}",
                                   i == s->observe_page ? "" : ",", page->address, base64);
        }
    }
    g_string_append_c(result, ']');
    return g_string_free(result, false);
}

static void identity_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);
    dc->realize = identity_realize;
    dc->unrealize = identity_unrealize;
    device_class_set_legacy_reset(dc, identity_reset);
    dc->vmsd = &identity_vmstate;
    device_class_set_props(dc, identity_properties);
    object_class_property_add_str(oc, "observe-job", NULL, gpu_observer_set);
    object_class_property_add_str(oc, "observed-job", gpu_observer_receipt, NULL);
    object_class_property_add_str(oc, "observed-pages", gpu_observer_pages, gpu_observer_set_page);
    dc->desc = "Mali JM with bounded reference rendering and explicit unsupported-job faults";
}

static const TypeInfo identity_type = {
    .name = TYPE_GEN5W_GPU_IDENTITY,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(Gen5WGPUIdentity),
    .instance_init = identity_init,
    .class_init = identity_class_init,
};
static void identity_register(void)
{
    type_register_static(&identity_type);
}
type_init(identity_register)
