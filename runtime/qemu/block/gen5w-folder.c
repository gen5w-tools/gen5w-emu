/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/cutils.h"
#include "qemu/host-utils.h"
#include "qapi/error.h"
#include "gen5w-folder.h"

#include <dirent.h>
#include <sys/file.h>
#ifdef CONFIG_LINUX
#include <linux/fs.h>
#include <sys/ioctl.h>
#include <sys/xattr.h>
#include <sys/syscall.h>
#elif defined(CONFIG_DARWIN)
#include <sys/clonefile.h>
#include <copyfile.h>
#endif

#define SECTOR 512
#define CLUSTER_SECTORS 64
#define CLUSTER (SECTOR * CLUSTER_SECTORS)
#define PARTITION 2048
#define RESERVED 32
#define FAT_MASK 0x0fffffff
#define FAT_EOC FAT_MASK
#define FAT_MIN_CLUSTERS 65525
#define DIR_LIMIT (2 * 1024 * 1024)
#define DEPTH_LIMIT 128
#define ATTR_DIR 0x10
#define ATTR_VOLUME 0x08
#define ATTR_LFN 0x0f

typedef struct FolderEntry {
    char *path;
    struct stat st;
    uint32_t size;
    GArray *chain;
    GByteArray *directory;
} FolderEntry;

typedef struct FolderRun {
    uint32_t first;
    uint32_t count;
    uint32_t file_cluster;
    FolderEntry *entry;
} FolderRun;

typedef struct DirtyCluster {
    uint64_t mask, pending;
    uint64_t slot;
} DirtyCluster;

struct Gen5WFolder {
    int parent, root, work, writes;
    char *root_name, *work_path;
    GPtrArray *entries;
    GArray *runs;
    GHashTable *dirty;
    GArray *free_slots;
    uint64_t next_slot;
    uint8_t *prefix, *fat;
    uint32_t fat_sectors, clusters;
    uint64_t data_offset, size;
    bool changed, sync_pending, old_tree, write_failed;
};

static int transfer(int fd, void *buffer, size_t size, uint64_t offset,
                    bool write)
{
    uint8_t *bytes = buffer;

    while (size) {
        ssize_t done = write ? pwrite(fd, bytes, size, offset)
                             : pread(fd, bytes, size, offset);
        if (done < 0 && errno == EINTR) {
            continue;
        }
        if (done <= 0) {
            return done ? -errno : -EIO;
        }
        bytes += done;
        size -= done;
        offset += done;
    }
    return 0;
}

static int sync_fd(int fd)
{
    return fsync(fd) < 0 ? -errno : 0;
}

static int sync_filesystem(Gen5WFolder *s)
{
    int ret = sync_fd(s->work);

    if (!ret) {
        ret = sync_fd(s->parent);
    }
#ifdef CONFIG_DARWIN
    /* A full sync on a regular file on the same volume drains device caches. */
    if (!ret && fcntl(s->writes, F_FULLFSYNC) < 0) {
        ret = -errno;
    }
#endif
    if (!ret) {
        s->sync_pending = false;
    }
    return ret;
}

static int exchange(int parent, const char *root, int work, const char *stage)
{
#ifdef CONFIG_DARWIN
    return renameatx_np(parent, root, work, stage, RENAME_SWAP);
#elif defined(CONFIG_LINUX) && defined(SYS_renameat2)
    return syscall(SYS_renameat2, parent, root, work, stage, RENAME_EXCHANGE);
#else
    errno = ENOTSUP;
    return -1;
#endif
}

static void entry_free(gpointer opaque)
{
    FolderEntry *entry = opaque;

    g_free(entry->path);
    g_array_unref(entry->chain);
    if (entry->directory) {
        g_byte_array_unref(entry->directory);
    }
    g_free(entry);
}

static FolderEntry *entry_new(GPtrArray *entries, const char *path,
                              bool directory, uint32_t size)
{
    FolderEntry *entry = g_new0(FolderEntry, 1);

    entry->path = g_strdup(path);
    entry->size = size;
    entry->chain = g_array_new(false, false, sizeof(uint32_t));
    if (directory) {
        entry->directory = g_byte_array_new();
    }
    g_ptr_array_add(entries, entry);
    return entry;
}

static bool name_valid(const char *name)
{
    size_t size = strlen(name);

    if (!size || size > 255 || !g_utf8_validate(name, -1, NULL) ||
        !strcmp(name, ".") || !strcmp(name, "..") ||
        name[size - 1] == ' ' || name[size - 1] == '.') {
        return false;
    }
    for (const unsigned char *ch = (const unsigned char *)name; *ch; ch++) {
        if (*ch < 32 || strchr("\"*/:<>?\\|", *ch)) {
            return false;
        }
    }
    return true;
}

static bool add_name(GHashTable *names, const char *name)
{
    g_autofree char *folded = g_utf8_casefold(name, -1);
    g_autofree char *key = g_utf8_normalize(folded, -1, G_NORMALIZE_NFC);

    if (g_hash_table_contains(names, key)) {
        return false;
    }
    g_hash_table_add(names, g_steal_pointer(&key));
    return true;
}

static int compare_names(gconstpointer a, gconstpointer b)
{
    return strcmp(*(char *const *)a, *(char *const *)b);
}

static int list_names(int fd, GPtrArray *names)
{
    int reader = openat(fd, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    DIR *dir;
    struct dirent *ent;
    int ret;

    if (reader < 0) {
        return -errno;
    }
    dir = fdopendir(reader);
    if (!dir) {
        ret = -errno;
        close(reader);
        return ret;
    }
    errno = 0;
    while ((ent = readdir(dir))) {
        if (strcmp(ent->d_name, ".") && strcmp(ent->d_name, "..")) {
            g_ptr_array_add(names, g_strdup(ent->d_name));
        }
    }
    ret = -errno;
    closedir(dir);
    g_ptr_array_sort(names, compare_names);
    return ret;
}

static bool same_mount(int parent, int child)
{
#ifdef CONFIG_LINUX
#ifdef STATX_MNT_ID
    struct statx a, b;

    if (!statx(parent, "", AT_EMPTY_PATH, STATX_MNT_ID, &a) &&
        !statx(child, "", AT_EMPTY_PATH, STATX_MNT_ID, &b) &&
        (a.stx_mask & b.stx_mask & STATX_MNT_ID)) {
        return a.stx_mnt_id == b.stx_mnt_id;
    }
#endif
#endif
    struct stat a_stat, b_stat;

    return !fstat(parent, &a_stat) && !fstat(child, &b_stat) &&
           a_stat.st_dev == b_stat.st_dev;
}

static int remove_tree(int fd, const char *name)
{
    int dir = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    g_autoptr(GPtrArray) names = g_ptr_array_new_with_free_func(g_free);
    int ret;

    if (dir < 0) {
        return errno == ENOENT ? 0 : -errno;
    }
    if (!same_mount(fd, dir)) {
        close(dir);
        return -EXDEV;
    }
    struct stat st;

    if (!fstat(dir, &st) && st.st_uid == geteuid() &&
        (st.st_mode & 0700) != 0700) {
        fchmod(dir, (st.st_mode & 0777) | 0700);
    }
    ret = list_names(dir, names);
    for (unsigned i = 0; !ret && i < names->len; i++) {
        const char *child = names->pdata[i];

        if (unlinkat(dir, child, 0) < 0) {
            if (errno == EISDIR || errno == EPERM) {
                ret = remove_tree(dir, child);
            } else {
                ret = -errno;
            }
        }
    }
    close(dir);
    if (!ret && unlinkat(fd, name, AT_REMOVEDIR) < 0) {
        ret = -errno;
    }
    return ret;
}

static const uint8_t lfn_offsets[] = { 1, 3, 5, 7, 9, 14, 16, 18, 20, 22,
                                      24, 28, 30 };

static uint8_t short_checksum(const uint8_t *name)
{
    uint8_t result = 0;

    for (int i = 0; i < 11; i++) {
        result = ((result >> 1) | (result << 7)) + name[i];
    }
    return result;
}

static void dir_slot(GByteArray *dir, const uint8_t *slot)
{
    g_byte_array_append(dir, slot, 32);
}

static void set_first(uint8_t *slot, uint32_t first)
{
    stw_le_p(slot + 20, first >> 16);
    stw_le_p(slot + 26, first);
}

static int append_entry(FolderEntry *parent, const char *name,
                        FolderEntry *child, unsigned index)
{
    g_autofree gunichar2 *units = NULL;
    long length;
    unsigned slots;
    uint8_t short_slot[32] = { 0 };
    char alias[12];
    struct tm tm;

    units = g_utf8_to_utf16(name, -1, NULL, &length, NULL);
    if (!units || length > 255) {
        return -EINVAL;
    }
    slots = DIV_ROUND_UP(length, 13);
    if (parent->directory->len + 32 * (slots + 1) > DIR_LIMIT) {
        return -ENOSPC;
    }

    snprintf(alias, sizeof(alias), "G%07X   ", index);
    memcpy(short_slot, alias, 11);
    short_slot[11] = child->directory ? ATTR_DIR : 0x20;
    if (localtime_r(&child->st.st_mtime, &tm) &&
        tm.tm_year >= 80 && tm.tm_year <= 207) {
        unsigned date = ((tm.tm_year - 80) << 9) |
                        ((tm.tm_mon + 1) << 5) | tm.tm_mday;
        unsigned time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec / 2);

        stw_le_p(short_slot + 14, time);
        stw_le_p(short_slot + 16, date);
        stw_le_p(short_slot + 18, date);
        stw_le_p(short_slot + 22, time);
        stw_le_p(short_slot + 24, date);
    }
    if (child->chain->len) {
        set_first(short_slot, g_array_index(child->chain, uint32_t, 0));
    }
    stl_le_p(short_slot + 28, child->size);

    for (unsigned n = slots; n; n--) {
        uint8_t slot[32] = { 0 };

        slot[0] = n | (n == slots ? 0x40 : 0);
        slot[11] = ATTR_LFN;
        slot[13] = short_checksum(short_slot);
        for (unsigned i = 0; i < G_N_ELEMENTS(lfn_offsets); i++) {
            unsigned pos = (n - 1) * 13 + i;

            stw_le_p(slot + lfn_offsets[i],
                     pos <= length ? units[pos] : 0xffff);
        }
        dir_slot(parent->directory, slot);
    }
    dir_slot(parent->directory, short_slot);
    return 0;
}

static void initialize_directory(FolderEntry *dir, uint32_t first, uint32_t up)
{
    uint8_t slot[32] = { 0 };

    memcpy(slot, ".          ", 11);
    slot[11] = ATTR_DIR;
    set_first(slot, first);
    dir_slot(dir->directory, slot);
    slot[1] = '.';
    set_first(slot, up == 2 ? 0 : up);
    dir_slot(dir->directory, slot);
}

/*
 * Reserve a directory's first cluster before descending, then add any
 * continuation clusters after its children. This fixes the root at cluster 2
 * without imposing a fixed size on any directory.
 */
static int allocate(FolderEntry *entry, uint32_t *next, uint32_t count)
{
    if ((uint64_t)*next + count > UINT32_MAX / CLUSTER_SECTORS) {
        return -EFBIG;
    }
    while (count--) {
        g_array_append_val(entry->chain, *next);
        ++*next;
    }
    return 0;
}

static int scan_directory(Gen5WFolder *s, FolderEntry *dir, int fd,
                          uint32_t *next, uint32_t up, unsigned depth,
                          Error **errp)
{
    g_autoptr(GPtrArray) names = g_ptr_array_new_with_free_func(g_free);
    g_autoptr(GHashTable) folded = g_hash_table_new_full(
        g_str_hash, g_str_equal, g_free, NULL);
    uint32_t first = *next;
    int ret = depth >= DEPTH_LIMIT ? -ENAMETOOLONG : allocate(dir, next, 1);

    if (!ret) {
        ret = list_names(fd, names);
    }
    if (ret) {
        error_setg_errno(errp, -ret, "Cannot enumerate USB directory '%s'",
                         dir->path);
        return ret;
    }
    if (depth) {
        initialize_directory(dir, first, up);
    } else {
        uint8_t label[32] = { 0 };

        memcpy(label, "GEN5W USB  ", 11);
        label[11] = ATTR_VOLUME;
        dir_slot(dir->directory, label);
    }
    for (unsigned i = 0; i < names->len; i++) {
        const char *name = names->pdata[i];

        if (!name_valid(name) || !add_name(folded, name)) {
            error_setg(errp, "Invalid or colliding FAT name: '%s/%s'",
                       dir->path, name);
            return -EINVAL;
        }
    }
    unsigned alias_index = 0;
    for (unsigned i = 0; i < names->len; i++) {
        const char *name = names->pdata[i];
        g_autofree char *path = g_build_filename(dir->path, name, NULL);
        struct stat st;
        FolderEntry *child;

        if (fstatat(fd, name, &st, AT_SYMLINK_NOFOLLOW) < 0) {
            ret = -errno;
            error_setg_errno(errp, -ret, "Cannot inspect USB folder entry '%s'",
                             path);
            return ret;
        }
        if (st.st_dev != dir->st.st_dev ||
            (!S_ISDIR(st.st_mode) && !S_ISREG(st.st_mode))) {
            error_setg(errp, "USB entry must be a regular file or directory "
                       "on the same filesystem: '%s'", path);
            return -EINVAL;
        }
        if (S_ISREG(st.st_mode) && st.st_size > UINT32_MAX) {
            error_setg(errp, "USB file exceeds the FAT32 4 GiB limit: '%s'",
                       path);
            return -EFBIG;
        }
        child = entry_new(s->entries, path, S_ISDIR(st.st_mode),
                          S_ISREG(st.st_mode) ? st.st_size : 0);
        child->st = st;
        if (child->directory) {
            int subdir = openat(fd, name, O_RDONLY | O_DIRECTORY |
                                O_NOFOLLOW | O_CLOEXEC);

            if (subdir < 0) {
                ret = -errno;
                error_setg_errno(errp, -ret, "Cannot open USB directory '%s'",
                                 path);
                return ret;
            }
            if (!same_mount(fd, subdir)) {
                close(subdir);
                error_setg(errp, "USB folder contains a mount point: '%s'", path);
                return -EXDEV;
            }
            ret = scan_directory(s, child, subdir, next, first, depth + 1,
                                 errp);
            close(subdir);
            if (ret) {
                return ret;
            }
        } else {
            ret = allocate(child, next,
                           DIV_ROUND_UP((uint64_t)child->size, CLUSTER));
        }
        if (!ret) {
            char alias[9];

            do {
                snprintf(alias, sizeof(alias), "g%07x", alias_index++);
            } while (g_hash_table_contains(folded, alias));
            ret = append_entry(dir, name, child, alias_index - 1);
        }
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot represent '%s' in FAT32",
                             path);
            return ret;
        }
    }

    ret = allocate(dir, next,
                   MAX(1, DIV_ROUND_UP(dir->directory->len, CLUSTER)) - 1);
    if (ret) {
        error_setg_errno(errp, -ret, "Cannot fit USB directory '%s'", dir->path);
    }
    return ret;
}

static int compare_runs(gconstpointer a, gconstpointer b)
{
    const FolderRun *left = a, *right = b;

    return (left->first > right->first) - (left->first < right->first);
}

static GArray *build_runs(GPtrArray *entries)
{
    GArray *runs = g_array_new(false, false, sizeof(FolderRun));

    for (unsigned i = 0; i < entries->len; i++) {
        FolderEntry *entry = entries->pdata[i];

        for (unsigned j = 0; j < entry->chain->len;) {
            FolderRun run = {
                .first = g_array_index(entry->chain, uint32_t, j),
                .count = 1,
                .file_cluster = j,
                .entry = entry,
            };

            j++;
            while (j < entry->chain->len &&
                   g_array_index(entry->chain, uint32_t, j) ==
                   run.first + run.count) {
                run.count++;
                j++;
            }
            g_array_append_val(runs, run);
        }
    }
    g_array_sort(runs, compare_runs);
    return runs;
}

static const FolderRun *find_run(GArray *runs, uint32_t cluster)
{
    unsigned lo = 0, hi = runs->len;

    while (lo < hi) {
        unsigned mid = lo + (hi - lo) / 2;
        const FolderRun *run = &g_array_index(runs, FolderRun, mid);

        if (cluster < run->first) {
            hi = mid;
        } else if (cluster >= run->first + run->count) {
            lo = mid + 1;
        } else {
            return run;
        }
    }
    return NULL;
}

static int format_disk(Gen5WFolder *s, uint32_t used)
{
    uint64_t wanted = MAX(FAT_MIN_CLUSTERS, (uint64_t)used +
                          MAX(32768, used / 4));
    uint64_t fat_sectors = DIV_ROUND_UP((wanted + 2) * 4, SECTOR);
    uint64_t sectors = RESERVED + fat_sectors + wanted * CLUSTER_SECTORS;
    uint8_t *partition, *boot, *info;

    if (sectors + PARTITION > UINT32_MAX) {
        return -EFBIG;
    }
    s->clusters = wanted;
    s->fat_sectors = fat_sectors;
    s->data_offset = (PARTITION + RESERVED + fat_sectors) * SECTOR;
    s->size = (PARTITION + sectors) * SECTOR;
    s->prefix = g_malloc0((PARTITION + RESERVED) * SECTOR);
    s->fat = g_malloc0(fat_sectors * SECTOR);

    partition = s->prefix + 446;
    partition[1] = 0xfe;
    partition[2] = 0xff;
    partition[3] = 0xff;
    partition[4] = 0x0c;
    memcpy(partition + 5, partition + 1, 3);
    stl_le_p(partition + 8, PARTITION);
    stl_le_p(partition + 12, sectors);
    stw_le_p(s->prefix + 510, 0xaa55);

    boot = s->prefix + PARTITION * SECTOR;
    memcpy(boot, "\xeb\x58\x90" "MSWIN4.1", 11);
    stw_le_p(boot + 11, SECTOR);
    boot[13] = CLUSTER_SECTORS;
    stw_le_p(boot + 14, RESERVED);
    /* One allocation table avoids races with delayed guest mirror writes. */
    boot[16] = 1;
    boot[21] = 0xf8;
    stw_le_p(boot + 24, 63);
    stw_le_p(boot + 26, 255);
    stl_le_p(boot + 28, PARTITION);
    stl_le_p(boot + 32, sectors);
    stl_le_p(boot + 36, fat_sectors);
    stl_le_p(boot + 44, 2);
    stw_le_p(boot + 48, 1);
    stw_le_p(boot + 50, 6);
    boot[64] = 0x80;
    boot[66] = 0x29;
    stl_le_p(boot + 67, g_random_int());
    memcpy(boot + 71, "GEN5W USB  FAT32   ", 19);
    stw_le_p(boot + 510, 0xaa55);
    memcpy(boot + 6 * SECTOR, boot, SECTOR);

    info = boot + SECTOR;
    stl_le_p(info, 0x41615252);
    stl_le_p(info + 484, 0x61417272);
    stl_le_p(info + 488, wanted - used);
    stl_le_p(info + 492, used + 2);
    stl_le_p(info + 508, 0xaa550000);
    memcpy(info + 6 * SECTOR, info, SECTOR);

    stl_le_p(s->fat, 0x0ffffff8);
    stl_le_p(s->fat + 4, FAT_EOC);
    for (unsigned i = 0; i < s->entries->len; i++) {
        FolderEntry *entry = s->entries->pdata[i];

        for (unsigned j = 0; j < entry->chain->len; j++) {
            uint32_t cluster = g_array_index(entry->chain, uint32_t, j);
            uint32_t next = j + 1 == entry->chain->len ? FAT_EOC :
                            g_array_index(entry->chain, uint32_t, j + 1);

            stl_le_p(s->fat + 4 * cluster, next);
        }
    }
    return 0;
}

/* Resolve every component relative to the held directory, without symlinks. */
static int open_parent(int root, const char *path, const char **name)
{
    int dir = fcntl(root, F_DUPFD_CLOEXEC, 0);
    const char *slash;

    while (dir >= 0 && (slash = strchr(path, '/'))) {
        g_autofree char *component = g_strndup(path, slash - path);
        int next = openat(dir, component,
                          O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        int saved = errno;

        close(dir);
        errno = saved;
        dir = next;
        path = slash + 1;
    }
    *name = path;
    return dir;
}

static int open_entry(int root, const char *path, int flags)
{
    const char *name;
    int dir = open_parent(root, path, &name);
    int fd, saved;

    if (dir < 0) {
        return dir;
    }
    fd = openat(dir, *name ? name : ".", flags | O_NOFOLLOW | O_CLOEXEC, 0600);
    saved = errno;
    close(dir);
    errno = saved;
    return fd;
}

static DirtyCluster *dirty_cluster(Gen5WFolder *s, uint32_t cluster)
{
    return g_hash_table_lookup(s->dirty, GUINT_TO_POINTER(cluster));
}

static int read_clean(Gen5WFolder *s, uint32_t cluster, unsigned intra,
                      size_t size, uint8_t *buffer)
{
    const FolderRun *run = find_run(s->runs, cluster);
    size_t available = 0;
    int ret = 0;

    if (run) {
        const FolderEntry *entry = run->entry;
        uint64_t start = (uint64_t)(run->file_cluster + cluster - run->first) *
                         CLUSTER + intra;

        if (entry->directory && start < entry->directory->len) {
            available = MIN(size, entry->directory->len - start);
            memcpy(buffer, entry->directory->data + start, available);
        } else if (!entry->directory && start < entry->size) {
            int fd = open_entry(s->root, entry->path, O_RDONLY | O_NONBLOCK);
            struct stat current;

            if (fd < 0) {
                return -errno;
            }
            available = MIN(size, entry->size - start);
            if (fstat(fd, &current) < 0) {
                ret = -errno;
            } else if (current.st_dev != entry->st.st_dev ||
                       current.st_ino != entry->st.st_ino) {
                ret = -ESTALE;
            } else {
                ret = transfer(fd, buffer, available, start, false);
            }
            close(fd);
        }
    }
    memset(buffer + available, 0, size - available);
    return ret;
}

static int read_cluster(Gen5WFolder *s, uint32_t cluster, unsigned intra,
                        size_t size, uint8_t *buffer)
{
    DirtyCluster *dirty = dirty_cluster(s, cluster);

    while (size) {
        unsigned sector = intra / SECTOR;
        bool written = dirty && (dirty->mask & (UINT64_C(1) << sector));
        size_t take = size;
        int ret;

        if (dirty) {
            unsigned end = sector + 1;

            while (end < CLUSTER_SECTORS &&
                   !!(dirty->mask & (UINT64_C(1) << end)) == written) {
                end++;
            }
            take = MIN(size, end * SECTOR - intra);
        }
        if (written) {
            ret = transfer(s->writes, buffer, take,
                           dirty->slot * CLUSTER + intra, false);
        } else {
            ret = read_clean(s, cluster, intra, take, buffer);
        }
        if (ret) {
            return ret;
        }
        intra += take;
        buffer += take;
        size -= take;
    }
    return 0;
}

static int write_cluster(Gen5WFolder *s, uint32_t cluster, unsigned intra,
                         size_t size, const uint8_t *buffer)
{
    DirtyCluster *dirty = dirty_cluster(s, cluster);
    unsigned slots = s->free_slots->len;
    int ret;

    if (!dirty) {
        dirty = g_new0(DirtyCluster, 1);
        if (slots) {
            dirty->slot = g_array_index(s->free_slots, uint64_t, slots - 1);
            g_array_set_size(s->free_slots, slots - 1);
        } else {
            dirty->slot = s->next_slot++;
        }
        g_hash_table_insert(s->dirty, GUINT_TO_POINTER(cluster), dirty);
    }
    ret = transfer(s->writes, (void *)buffer, size,
                   dirty->slot * CLUSTER + intra, true);
    if (ret) {
        s->write_failed = true;
        return ret;
    }
    for (unsigned i = intra / SECTOR; i < (intra + size) / SECTOR; i++) {
        dirty->mask |= UINT64_C(1) << i;
        dirty->pending |= UINT64_C(1) << i;
    }
    s->changed = true;
    return 0;
}

static int write_prefix(Gen5WFolder *s, uint64_t offset, const uint8_t *buffer)
{
    unsigned sector = offset / SECTOR;
    uint8_t *old = s->prefix + offset;

    if (sector == PARTITION + 1 || sector == PARTITION + 7) {
        /* The free-space hints are advisory. */
        memcpy(old, buffer, SECTOR);
    } else if (sector == PARTITION || sector == PARTITION + 6) {
        /* Linux uses the NT reserved byte for the FAT dirty flag. */
        if (memcmp(old, buffer, 65) || memcmp(old + 66, buffer + 66, 446) ||
            ((old[65] ^ buffer[65]) & ~1)) {
            return -EPERM;
        }
        old[65] = buffer[65];
    } else if (memcmp(old, buffer, SECTOR)) {
        return -EPERM;
    }
    return 0;
}

static int folder_io(Gen5WFolder *s, uint64_t offset, size_t size,
                     uint8_t *read, const uint8_t *write)
{
    const uint64_t fat_start = (PARTITION + RESERVED) * SECTOR;

    if ((offset | size) % SECTOR || offset > s->size ||
        size > s->size - offset) {
        return -EINVAL;
    }
    while (size) {
        size_t take;
        int ret = 0;

        if (offset < fat_start) {
            take = SECTOR;
            if (write) {
                ret = write_prefix(s, offset, write);
            } else {
                memcpy(read, s->prefix + offset, take);
            }
        } else if (offset < s->data_offset) {
            size_t fat_bytes = s->fat_sectors * SECTOR;
            uint64_t relative = offset - fat_start;
            uint8_t *position = s->fat + relative;

            take = MIN(size, fat_bytes - relative);
            if (write) {
                if (memcmp(position, write, take)) {
                    memcpy(position, write, take);
                    s->changed = true;
                }
            } else {
                memcpy(read, position, take);
            }
        } else {
            uint64_t relative = offset - s->data_offset;
            uint32_t cluster = 2 + relative / CLUSTER;
            unsigned intra = relative % CLUSTER;

            take = MIN(size, CLUSTER - intra);
            if (write) {
                ret = write_cluster(s, cluster, intra, take, write);
            } else {
                ret = read_cluster(s, cluster, intra, take, read);
            }
        }
        if (ret) {
            return ret;
        }
        size -= take;
        offset += take;
        if (write) {
            write += take;
        } else {
            read += take;
        }
    }
    return 0;
}

int gen5w_folder_read(Gen5WFolder *s, uint64_t offset, size_t size,
                      uint8_t *buffer)
{
    return folder_io(s, offset, size, buffer, NULL);
}

int gen5w_folder_write(Gen5WFolder *s, uint64_t offset, size_t size,
                       const uint8_t *buffer)
{
    return folder_io(s, offset, size, NULL, buffer);
}

typedef struct LFN {
    gunichar2 text[260];
    unsigned slots, next;
    uint8_t checksum;
} LFN;

static bool lfn_slot(LFN *lfn, const uint8_t *slot)
{
    unsigned number = slot[0] & 0x3f;

    if (number < 1 || number > 20 || (slot[0] & 0x80) ||
        slot[12] || lduw_le_p(slot + 26)) {
        return false;
    }
    if (slot[0] & 0x40) {
        if (lfn->slots) {
            return false;
        }
        lfn->slots = number;
        lfn->next = number;
        lfn->checksum = slot[13];
    }
    if (number != lfn->next || slot[13] != lfn->checksum) {
        return false;
    }
    for (unsigned i = 0; i < G_N_ELEMENTS(lfn_offsets); i++) {
        lfn->text[(number - 1) * 13 + i] = lduw_le_p(slot + lfn_offsets[i]);
    }
    lfn->next--;
    return true;
}

static char *decode_lfn(const LFN *lfn, const uint8_t *slot)
{
    unsigned length = 0;
    unsigned limit = 13 * lfn->slots;

    if (lfn->next || lfn->checksum != short_checksum(slot)) {
        return NULL;
    }
    while (length < limit && lfn->text[length]) {
        if (lfn->text[length] == 0xffff) {
            return NULL;
        }
        length++;
    }
    if (length > 255 || length <= limit - 13) {
        return NULL;
    }
    for (unsigned i = length + 1; i < limit; i++) {
        if (lfn->text[i] != 0xffff) {
            return NULL;
        }
    }
    return g_utf16_to_utf8(lfn->text, length, NULL, NULL, NULL);
}

static char *decode_short_part(const uint8_t *slot, unsigned length, bool lower)
{
    char bytes[8];
    char *decoded;

    while (length && slot[length - 1] == ' ') {
        length--;
    }
    if (memchr(slot, 0, length)) {
        return NULL;
    }
    memcpy(bytes, slot, length);
    if (length && (uint8_t)bytes[0] == 0x05) {
        bytes[0] = (char)0xe5;
    }
    decoded = g_convert(bytes, length, "UTF-8", "CP437", NULL, NULL, NULL);
    if (decoded && lower) {
        char *lowered = g_utf8_strdown(decoded, -1);
        g_free(decoded);
        decoded = lowered;
    }
    return decoded;
}

static char *decode_short(const uint8_t *slot)
{
    g_autofree char *name = decode_short_part(slot, 8, slot[12] & 0x08);
    g_autofree char *ext = decode_short_part(slot + 8, 3, slot[12] & 0x10);

    if (!name || !*name || !ext) {
        return NULL;
    }
    return *ext ? g_strconcat(name, ".", ext, NULL) : g_steal_pointer(&name);
}

static uint32_t first_cluster(const uint8_t *slot)
{
    return (((uint32_t)lduw_le_p(slot + 20) << 16) | lduw_le_p(slot + 26)) &
           FAT_MASK;
}

static uint32_t fat_entry(Gen5WFolder *s, uint32_t cluster)
{
    return ldl_le_p(s->fat + cluster * 4) & FAT_MASK;
}

static bool chain_contains(const uint8_t *seen, uint32_t cluster)
{
    return seen[cluster / 8] & (1 << (cluster % 8));
}

static int parse_chain(Gen5WFolder *s, FolderEntry *entry, uint32_t start,
                       uint8_t *seen)
{
    uint32_t max = entry->directory ? DIR_LIMIT / CLUSTER :
                   DIV_ROUND_UP((uint64_t)entry->size, CLUSTER);
    uint32_t cluster = start;

    if (!cluster) {
        return max ? -EINVAL : 0;
    }
    do {
        if (cluster < 2 || cluster >= s->clusters + 2 ||
            chain_contains(seen, cluster) || entry->chain->len == max) {
            return -EINVAL;
        }
        seen[cluster / 8] |= 1 << (cluster % 8);
        g_array_append_val(entry->chain, cluster);
        cluster = fat_entry(s, cluster);
    } while (cluster < 0x0ffffff8);

    return !entry->directory && entry->chain->len != max ? -EINVAL : 0;
}

static int parse_directory(Gen5WFolder *s, GPtrArray *entries, FolderEntry *dir,
                           uint8_t *seen, uint32_t up, unsigned depth)
{
    g_autoptr(GHashTable) names = g_hash_table_new_full(g_str_hash, g_str_equal,
                                                      g_free, NULL);
    g_autoptr(GHashTable) aliases = g_hash_table_new_full(
        g_str_hash, g_str_equal, g_free, NULL);
    const uint8_t *bytes;
    unsigned skip = 0;
    LFN lfn = { 0 };

    if (depth >= DEPTH_LIMIT) {
        return -ENAMETOOLONG;
    }
    g_byte_array_set_size(dir->directory, dir->chain->len * CLUSTER);
    for (unsigned i = 0; i < dir->chain->len; i++) {
        uint32_t cluster = g_array_index(dir->chain, uint32_t, i);
        int ret = read_cluster(s, cluster, 0, CLUSTER,
                               dir->directory->data + i * CLUSTER);
        if (ret) {
            return ret;
        }
    }
    bytes = dir->directory->data;
    if (depth) {
        uint32_t parent = first_cluster(bytes + 32);
        uint32_t own = g_array_index(dir->chain, uint32_t, 0);

        if (memcmp(bytes, ".          ", 11) || bytes[11] != ATTR_DIR ||
            first_cluster(bytes) != own ||
            memcmp(bytes + 32, "..         ", 11) || bytes[43] != ATTR_DIR ||
            (parent != up && !(up == 2 && parent == 0))) {
            return -EINVAL;
        }
        skip = 64;
    }
    for (unsigned pos = skip; pos < dir->directory->len; pos += 32) {
        const uint8_t *slot = bytes + pos;
        g_autofree char *alias = NULL, *name = NULL, *path = NULL;
        FolderEntry *child;
        bool is_dir;
        uint32_t first, size;
        int ret;

        if (!slot[0]) {
            break;
        }
        if (slot[0] == 0xe5) {
            lfn.slots = 0;
            continue;
        }
        if (slot[11] == ATTR_LFN) {
            if (!lfn_slot(&lfn, slot)) {
                return -EINVAL;
            }
            continue;
        }
        if (slot[11] & ATTR_VOLUME) {
            if (lfn.slots || depth || slot[11] != ATTR_VOLUME) {
                return -EINVAL;
            }
            continue;
        }
        alias = decode_short(slot);
        if (!alias || !name_valid(alias) || !add_name(aliases, alias)) {
            return -EINVAL;
        }
        name = lfn.slots ? decode_lfn(&lfn, slot) : g_strdup(alias);
        lfn.slots = 0;
        if (!name || !name_valid(name) || !add_name(names, name)) {
            return -EINVAL;
        }

        path = g_build_filename(dir->path, name, NULL);
        if (strlen(path) >= PATH_MAX) {
            return -ENAMETOOLONG;
        }
        is_dir = slot[11] & ATTR_DIR;
        first = first_cluster(slot);
        size = ldl_le_p(slot + 28);
        if (is_dir && size) {
            return -EINVAL;
        }
        child = entry_new(entries, path, is_dir, size);
        ret = parse_chain(s, child, first, seen);
        if (!ret && is_dir) {
            ret = parse_directory(s, entries, child, seen,
                                  g_array_index(dir->chain, uint32_t, 0),
                                  depth + 1);
        }
        if (ret) {
            return ret;
        }
    }
    return lfn.slots ? -EINVAL : 0;
}

static int parse_disk(Gen5WFolder *s, GPtrArray *entries, Error **errp)
{
    g_autofree uint8_t *seen = g_malloc0(DIV_ROUND_UP(s->clusters + 2, 8));
    FolderEntry *root = entry_new(entries, "", true, 0);
    int ret;

    if (fat_entry(s, 0) != 0x0ffffff8 ||
        (fat_entry(s, 1) & 0x03ffffff) != 0x03ffffff) {
        error_setg(errp, "Invalid FAT32 reserved entries (%08x, %08x)",
                   fat_entry(s, 0), fat_entry(s, 1));
        return -EINVAL;
    }
    ret = parse_chain(s, root, 2, seen);
    if (!ret) {
        ret = parse_directory(s, entries, root, seen, 0, 0);
    }
    if (ret) {
        error_setg_errno(errp, -ret, "Inconsistent USB directory or FAT32 chain");
        return ret;
    }
    for (uint32_t i = 2; i < s->clusters + 2; i++) {
        if (!chain_contains(seen, i) && fat_entry(s, i)) {
            error_setg(errp, "USB FAT32 cluster %u is allocated without a file",
                       i);
            return -EINVAL;
        }
    }
    return 0;
}

static bool same_stat(const struct stat *a, const struct stat *b)
{
#ifdef CONFIG_DARWIN
    long ans = a->st_mtimespec.tv_nsec, bns = b->st_mtimespec.tv_nsec;
#else
    long ans = a->st_mtim.tv_nsec, bns = b->st_mtim.tv_nsec;
#endif
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino &&
           a->st_mode == b->st_mode && a->st_size == b->st_size &&
           a->st_uid == b->st_uid && a->st_gid == b->st_gid &&
           a->st_mtime == b->st_mtime && ans == bns;
}

static int stat_tree_entry(int root, FolderEntry *entry, struct stat *st)
{
    const char *name;
    int dir = open_parent(root, entry->path, &name);
    int ret;

    if (dir < 0) {
        return -errno;
    }
    ret = fstatat(dir, *name ? name : ".", st, AT_SYMLINK_NOFOLLOW) < 0 ?
          -errno : 0;
    close(dir);
    return ret;
}

static int check_host(Gen5WFolder *s, Error **errp)
{
    struct stat st;
    FolderEntry *root = s->entries->pdata[0];

    if (fstatat(s->parent, s->root_name, &st, AT_SYMLINK_NOFOLLOW) < 0 ||
        !same_stat(&st, &root->st)) {
        error_setg(errp, "Host replaced or changed the attached USB folder");
        return -ESTALE;
    }
    for (unsigned i = 1; i < s->entries->len; i++) {
        FolderEntry *entry = s->entries->pdata[i];

        if (stat_tree_entry(s->root, entry, &st) ||
            !same_stat(&st, &entry->st)) {
            error_setg(errp, "Host changed attached USB folder entry '%s'",
                       entry->path);
            return -ESTALE;
        }
    }
    return 0;
}

/*
 * Check whether the new chain still maps to a single old file at the same
 * logical offsets. Its path can change independently of those offsets.
 */
static FolderEntry *original_file(Gen5WFolder *s, FolderEntry *entry,
                                  FolderEntry *same_path)
{
    FolderEntry *source = NULL;

    if (!entry->chain->len) {
        return same_path && !same_path->directory ? same_path : NULL;
    }
    for (unsigned i = 0; i < entry->chain->len; i++) {
        uint32_t cluster = g_array_index(entry->chain, uint32_t, i);
        const FolderRun *run = find_run(s->runs, cluster);

        if (i && (uint64_t)i * CLUSTER >= source->size) {
            break;
        }
        if (!run || run->entry->directory ||
            run->file_cluster + cluster - run->first != i ||
            (source && source != run->entry)) {
            return NULL;
        }
        source = run->entry;
    }
    return source;
}

static uint64_t file_mask(FolderEntry *entry, unsigned index)
{
    uint64_t size = entry->size - (uint64_t)index * CLUSTER;
    unsigned sectors = MIN(CLUSTER_SECTORS, DIV_ROUND_UP(size, SECTOR));

    return sectors == 64 ? UINT64_MAX : (UINT64_C(1) << sectors) - 1;
}

static bool unchanged_file(Gen5WFolder *s, FolderEntry *entry,
                            FolderEntry *source)
{
    if (!source || source->size != entry->size) {
        return false;
    }
    for (unsigned i = 0; i < entry->chain->len; i++) {
        DirtyCluster *dirty = dirty_cluster(s,
                                  g_array_index(entry->chain, uint32_t, i));

        if (dirty && (dirty->pending & file_mask(entry, i))) {
            return false;
        }
    }
    return true;
}

static int stage_link(Gen5WFolder *s, const FolderEntry *source,
                      int stage, const FolderEntry *entry)
{
    const char *name;
    int parent = open_parent(s->root, source->path, &name);
    int ret;

    if (parent < 0) {
        return -errno;
    }
    ret = linkat(parent, name, stage, entry->path, 0) < 0 ? -errno : 0;
    if (!ret && strcmp(source->path, entry->path)) {
        int fd = openat(parent, name,
                        O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);

        if (fd < 0) {
            ret = -errno;
        } else {
            ret = sync_fd(fd);
            close(fd);
        }
    }
    close(parent);
    return ret;
}

static int copy_attributes(int source, int dest)
{
#ifdef CONFIG_DARWIN
    return fcopyfile(source, dest, NULL, COPYFILE_ACL | COPYFILE_XATTR) < 0 ?
           -errno : 0;
#elif defined(CONFIG_LINUX)
    ssize_t length = flistxattr(source, NULL, 0);
    g_autofree char *names = NULL;

    if (length <= 0) {
        return length < 0 && errno != ENOTSUP ? -errno : 0;
    }
    names = g_malloc(length);
    length = flistxattr(source, names, length);
    if (length < 0) {
        return -errno;
    }
    for (const char *name = names; name < names + length;
         name += strlen(name) + 1) {
        ssize_t size = fgetxattr(source, name, NULL, 0);
        g_autofree void *value = NULL;

        if (size < 0) {
            return -errno;
        }
        value = g_malloc(MAX(size, 1));
        size = fgetxattr(source, name, value, size);
        if (size < 0 || fsetxattr(dest, name, value, size, 0) < 0) {
            return -errno;
        }
    }
    return 0;
#else
    return -ENOTSUP;
#endif
}

static int preserve_metadata(Gen5WFolder *s, int fd, const FolderEntry *source)
{
    struct stat st;
    int input, ret;

    if (!source) {
        return 0;
    }
    if (fstat(fd, &st) < 0) {
        return -errno;
    }
    if ((st.st_uid != source->st.st_uid || st.st_gid != source->st.st_gid) &&
        fchown(fd, source->st.st_uid, source->st.st_gid) < 0) {
        return -errno;
    }
    if (fchmod(fd, source->st.st_mode & 0777) < 0) {
        return -errno;
    }

    input = open_entry(s->root, source->path, O_RDONLY | O_NONBLOCK);
    if (input < 0) {
        return -errno;
    }
    ret = copy_attributes(input, fd);
    close(input);
    return ret;
}

/*
 * For an existing file, clone its extents when the format and host support
 * that. Otherwise materialize only this changed file, preserving zero ranges
 * as holes. An untouched file always goes through stage_link().
 */
static int stage_file(Gen5WFolder *s, FolderEntry *entry, FolderEntry *source,
                      FolderEntry *metadata, int stage)
{
    g_autofree uint8_t *data = g_malloc(CLUSTER);
    const char *name;
    int parent, fd = -1, input = -1, ret = 0;
    bool cloned = false;

    parent = open_parent(stage, entry->path, &name);
    if (parent < 0) {
        return -errno;
    }
    if (source && source->size) {
        input = open_entry(s->root, source->path, O_RDONLY | O_NONBLOCK);
        if (input < 0) {
            ret = -errno;
            goto out;
        }
#ifdef CONFIG_DARWIN
        if (!fclonefileat(input, parent, name, CLONE_NOOWNERCOPY)) {
            cloned = true;
        }
#endif
    }
    fd = openat(parent, name, O_WRONLY | O_NOFOLLOW | O_CLOEXEC |
               (cloned ? 0 : O_CREAT | O_EXCL), 0600);
    if (fd < 0) {
        ret = -errno;
        goto out;
    }
#ifdef CONFIG_LINUX
    if (input >= 0 && !ioctl(fd, FICLONE, input)) {
        cloned = true;
    }
#endif
    if (ftruncate(fd, entry->size) < 0) {
        ret = -errno;
        goto out;
    }
    for (unsigned i = 0; i < entry->chain->len; i++) {
        uint32_t cluster = g_array_index(entry->chain, uint32_t, i);
        DirtyCluster *dirty = dirty_cluster(s, cluster);
        uint64_t offset = (uint64_t)i * CLUSTER;
        size_t size = MIN(CLUSTER, entry->size - offset);

        if (cloned && offset < source->size) {
            /* Keep sharing the extents the guest left untouched. */
            uint64_t mask = dirty ? dirty->mask & file_mask(entry, i) : 0;

            while (mask) {
                unsigned sector = ctz64(mask);
                unsigned intra = sector * SECTOR;
                size_t count = MIN(SECTOR, size - intra);

                ret = transfer(s->writes, data, count,
                               dirty->slot * CLUSTER + intra, false);
                if (!ret) {
                    ret = transfer(fd, data, count, offset + intra, true);
                }
                if (ret) {
                    goto out;
                }
                mask &= mask - 1;
            }
        } else {
            ret = read_cluster(s, cluster, 0, size, data);
            if (!ret && !buffer_is_zero(data, size)) {
                ret = transfer(fd, data, size, offset, true);
            }
            if (ret) {
                goto out;
            }
        }
    }
    ret = preserve_metadata(s, fd, metadata);
    if (!ret) {
        ret = sync_fd(fd);
    }
out:
    if (input >= 0) {
        close(input);
    }
    if (fd >= 0) {
        close(fd);
    }
    close(parent);
    return ret;
}

static FolderEntry *original_directory(Gen5WFolder *s, FolderEntry *entry,
                                       FolderEntry *same_path)
{
    uint32_t first = g_array_index(entry->chain, uint32_t, 0);
    const FolderRun *run = find_run(s->runs, first);

    if (same_path && same_path->directory) {
        return same_path;
    }
    if (run && run->entry->directory && !run->file_cluster &&
        run->first == first) {
        return run->entry;
    }
    return NULL;
}

static int stage_tree(Gen5WFolder *s, GPtrArray *entries, GHashTable *paths,
                      int stage, Error **errp)
{
    int ret = 0;

    for (unsigned i = 0; i < entries->len; i++) {
        FolderEntry *entry = entries->pdata[i];
        FolderEntry *same_path = g_hash_table_lookup(paths, entry->path);

        if (entry->directory) {
            if (*entry->path && mkdirat(stage, entry->path, 0700) < 0) {
                ret = -errno;
            }
        } else {
            FolderEntry *source = original_file(s, entry, same_path);

            if (unchanged_file(s, entry, source)) {
                ret = stage_link(s, source, stage, entry);
            } else {
                FolderEntry *metadata = source;

                if (!metadata && same_path && !same_path->directory) {
                    metadata = same_path;
                }
                ret = stage_file(s, entry, source, metadata, stage);
            }
        }
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot stage USB folder entry '%s'",
                             entry->path);
            return ret;
        }
    }
    for (unsigned i = entries->len; i-- > 0;) {
        FolderEntry *entry = entries->pdata[i];

        if (entry->directory) {
            FolderEntry *source = original_directory(
                s, entry, g_hash_table_lookup(paths, entry->path));
            int fd = open_entry(stage, entry->path, O_RDONLY | O_DIRECTORY);

            if (fd < 0) {
                ret = -errno;
            } else {
                ret = preserve_metadata(s, fd, source);
                if (!ret) {
                    ret = sync_fd(fd);
                }
                close(fd);
            }
        }
        if (!ret) {
            ret = stat_tree_entry(stage, entry, &entry->st);
        }
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot sync USB folder entry '%s'",
                             entry->path);
            return ret;
        }
    }
    return 0;
}

static bool same_tree(Gen5WFolder *s, GPtrArray *entries, GHashTable *paths)
{
    if (s->entries->len != entries->len) {
        return false;
    }
    for (unsigned i = 0; i < entries->len; i++) {
        FolderEntry *entry = entries->pdata[i];
        FolderEntry *old = g_hash_table_lookup(paths, entry->path);

        if (!old || (!!old->directory != !!entry->directory) ||
            (!entry->directory && !unchanged_file(
                s, entry, original_file(s, entry, old)))) {
            return false;
        }
        if (!entry->directory && original_file(s, entry, old) != old) {
            return false;
        }
        entry->st = old->st;
    }
    return true;
}

static void release_scratch(Gen5WFolder *s, uint64_t offset, size_t size)
{
#ifdef CONFIG_DARWIN
    fpunchhole_t hole = { .fp_offset = offset, .fp_length = size };

    fcntl(s->writes, F_PUNCHHOLE, &hole);
#elif defined(CONFIG_LINUX)
    fallocate(s->writes, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE,
              offset, size);
#endif
}

static void keep_tail(Gen5WFolder *s, DirtyCluster *dirty, size_t size)
{
    unsigned full = size / SECTOR;
    unsigned partial = size % SECTOR;
    uint64_t complete = full == 64 ? UINT64_MAX : (UINT64_C(1) << full) - 1;
    uint8_t tail[SECTOR];

    if (partial && (dirty->mask & (UINT64_C(1) << full)) &&
        !transfer(s->writes, tail, SECTOR - partial,
                  dirty->slot * CLUSTER + size, false) &&
        buffer_is_zero(tail, SECTOR - partial)) {
        complete |= UINT64_C(1) << full;
    }
    dirty->mask &= ~complete;
    dirty->pending = 0;
}

static void rebase(Gen5WFolder *s, GPtrArray *entries)
{
    GHashTableIter iter;
    gpointer key, value;

    g_array_unref(s->runs);
    g_ptr_array_unref(s->entries);
    s->entries = g_ptr_array_ref(entries);
    s->runs = build_runs(s->entries);
    g_hash_table_iter_init(&iter, s->dirty);
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        uint32_t cluster = GPOINTER_TO_UINT(key);
        DirtyCluster *dirty = value;
        const FolderRun *run = find_run(s->runs, cluster);

        uint64_t before = dirty->mask;

        if (run && run->entry->directory) {
            dirty->mask = 0;
        } else if (run) {
            uint32_t index = run->file_cluster + cluster - run->first;
            size_t size = MIN(CLUSTER, run->entry->size -
                              (uint64_t)index * CLUSTER);

            keep_tail(s, dirty, size);
        }
        if (!dirty->mask) {
            release_scratch(s, dirty->slot * CLUSTER, CLUSTER);
            g_array_append_val(s->free_slots, dirty->slot);
            g_hash_table_iter_remove(&iter);
        } else if (dirty->mask != before) {
            /* A retained partial sector needs only its containing host page. */
            for (unsigned sector = 0; sector < CLUSTER_SECTORS; sector += 8) {
                uint64_t page = UINT64_C(0xff) << sector;

                if ((before & page) && !(dirty->mask & page)) {
                    release_scratch(s, dirty->slot * CLUSTER + sector * SECTOR,
                                    8 * SECTOR);
                }
            }
        }
    }
    if (!g_hash_table_size(s->dirty)) {
        if (!ftruncate(s->writes, 0)) {
            s->next_slot = 0;
            g_array_set_size(s->free_slots, 0);
        }
    }
    s->changed = false;
}

int gen5w_folder_flush(Gen5WFolder *s, Error **errp)
{
    g_autoptr(GPtrArray) entries = g_ptr_array_new_with_free_func(entry_free);
    g_autoptr(GHashTable) paths = g_hash_table_new(g_str_hash, g_str_equal);
    int ret, stage;

    if (s->write_failed) {
        error_setg(errp, "USB scratch I/O failed. Pending changes cannot be published");
        return -EIO;
    }
    if (s->sync_pending) {
        ret = sync_filesystem(s);
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot sync published USB folder");
            return ret;
        }
    }
    if (s->old_tree && !remove_tree(s->work, "stage")) {
        s->old_tree = false;
    }
    if (!s->changed) {
        return 0;
    }

    ret = check_host(s, errp);
    if (ret) {
        return ret;
    }
    ret = parse_disk(s, entries, errp);
    if (ret) {
        return ret;
    }
    for (unsigned i = 0; i < s->entries->len; i++) {
        FolderEntry *old = s->entries->pdata[i];

        g_hash_table_insert(paths, old->path, old);
    }
    if (same_tree(s, entries, paths)) {
        rebase(s, entries);
        return 0;
    }

    if (s->old_tree || mkdirat(s->work, "stage", 0700) < 0) {
        ret = s->old_tree ? -EBUSY : -errno;
        error_setg_errno(errp, -ret, "Cannot prepare USB folder transaction");
        return ret;
    }
    s->old_tree = true;
    stage = open_entry(s->work, "stage", O_RDONLY | O_DIRECTORY);
    if (stage < 0) {
        ret = -errno;
        error_setg_errno(errp, -ret, "Cannot open USB folder transaction");
        return ret;
    }
    if (flock(stage, LOCK_EX | LOCK_NB) < 0) {
        ret = -errno;
        error_setg_errno(errp, -ret, "Cannot lock USB folder transaction");
        goto out;
    }
    ret = stage_tree(s, entries, paths, stage, errp);
    if (!ret) {
        ret = check_host(s, errp);
    }
    if (!ret) {
        ret = sync_fd(s->work);
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot sync staged USB folder");
        }
    }
    if (!ret && exchange(s->parent, s->root_name, s->work, "stage") < 0) {
        ret = -errno;
        error_setg_errno(errp, -ret, "Cannot publish USB folder atomically");
    }
    if (!ret) {
        close(s->root);
        s->root = stage;
        stage = -1;
        /* The root directory's status can change when its name is exchanged. */
        struct stat published;

        if (fstat(s->root, &published) == 0) {
            ((FolderEntry *)entries->pdata[0])->st = published;
        }
        rebase(s, entries);
        s->sync_pending = true;
        ret = sync_filesystem(s);
        if (ret) {
            error_setg_errno(errp, -ret, "Cannot sync published USB folder");
        }
    }
out:
    if (stage >= 0) {
        close(stage);
    }
    if (!s->sync_pending && !remove_tree(s->work, "stage")) {
        s->old_tree = false;
    }
    return ret;
}

static int check_exchange(Gen5WFolder *s)
{
    int ret = 0;

    if (mkdirat(s->work, "a", 0700) < 0 || mkdirat(s->work, "b", 0700) < 0 ||
        exchange(s->work, "a", s->work, "b") < 0) {
        ret = -errno;
    }
    unlinkat(s->work, "a", AT_REMOVEDIR);
    unlinkat(s->work, "b", AT_REMOVEDIR);
    return ret;
}

Gen5WFolder *gen5w_folder_open(const char *path, Error **errp)
{
    g_autofree char *parent_path = g_path_get_dirname(path);
    g_autofree char *parent_real = NULL;
    Gen5WFolder *s = g_new0(Gen5WFolder, 1);
    FolderEntry *root;
    struct stat parent_st;
    uint32_t next = 2;
    int ret;

    s->parent = s->root = s->work = s->writes = -1;
    s->entries = g_ptr_array_new_with_free_func(entry_free);
    s->dirty = g_hash_table_new_full(g_direct_hash, g_direct_equal,
                                    NULL, g_free);
    s->free_slots = g_array_new(false, false, sizeof(uint64_t));
    s->root_name = g_path_get_basename(path);
    if (!strcmp(s->root_name, "/") || !strcmp(s->root_name, ".") ||
        !strcmp(s->root_name, "..")) {
        error_setg(errp, "Select a USB folder inside a writable parent");
        goto fail;
    }
    parent_real = realpath(parent_path, NULL);
    if (!parent_real) {
        error_setg_errno(errp, errno, "Cannot resolve USB folder parent");
        goto fail;
    }
    s->parent = open(parent_real, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (s->parent < 0) {
        error_setg_errno(errp, errno, "Cannot open USB folder parent");
        goto fail;
    }
    s->root = open_entry(s->parent, s->root_name, O_RDONLY | O_DIRECTORY);
    if (s->root < 0) {
        error_setg_errno(errp, errno, "Cannot open USB folder '%s'", path);
        goto fail;
    }
    if (flock(s->root, LOCK_EX | LOCK_NB) < 0) {
        error_setg_errno(errp, errno, "Cannot exclusively attach USB folder '%s'",
                         path);
        goto fail;
    }
    root = entry_new(s->entries, "", true, 0);
    if (fstat(s->root, &root->st) < 0 || fstat(s->parent, &parent_st) < 0) {
        error_setg_errno(errp, errno, "Cannot inspect USB folder '%s'", path);
        goto fail;
    }
    if (parent_st.st_dev != root->st.st_dev ||
        !same_mount(s->parent, s->root)) {
        error_setg(errp, "USB folder cannot itself be a mount point");
        goto fail;
    }
    ret = scan_directory(s, root, s->root, &next, 0, 0, errp);
    if (ret) {
        goto fail;
    }
    ret = format_disk(s, next - 2);
    if (ret) {
        error_setg_errno(errp, -ret, "USB folder exceeds FAT32 disk capacity");
        goto fail;
    }
    s->runs = build_runs(s->entries);
    s->work_path = g_build_filename(parent_real, ".gen5w-usb-XXXXXX", NULL);
    if (!g_mkdtemp(s->work_path)) {
        error_setg_errno(errp, errno, "Cannot create USB transaction directory");
        g_clear_pointer(&s->work_path, g_free);
        goto fail;
    }
    s->work = open(s->work_path,
                   O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (s->work < 0) {
        error_setg_errno(errp, errno, "Cannot open USB transaction directory");
        goto fail;
    }
    s->writes = openat(s->work, "writes", O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC,
                       0600);
    if (s->writes < 0) {
        error_setg_errno(errp, errno, "Cannot open USB folder scratch file");
        goto fail;
    }
    ret = check_exchange(s);
    if (!ret) {
        ret = sync_filesystem(s);
    }
    if (ret) {
        error_setg_errno(errp, -ret,
                         "USB folder requires durable atomic directory exchange");
        goto fail;
    }
    return s;

fail:
    gen5w_folder_close(s);
    return NULL;
}

void gen5w_folder_close(Gen5WFolder *s)
{
    if (s->writes >= 0) {
        close(s->writes);
    }
    if (s->work >= 0) {
        close(s->work);
    }
    if (s->work_path && !s->sync_pending) {
        const char *base = strrchr(s->work_path, '/') + 1;

        remove_tree(s->parent, base);
    }
    if (s->root >= 0) {
        close(s->root);
    }
    if (s->parent >= 0) {
        close(s->parent);
    }
    g_free(s->root_name);
    g_free(s->work_path);
    g_ptr_array_unref(s->entries);
    if (s->runs) {
        g_array_unref(s->runs);
    }
    g_hash_table_unref(s->dirty);
    g_array_unref(s->free_slots);
    g_free(s->prefix);
    g_free(s->fat);
    g_free(s);
}

int64_t gen5w_folder_size(Gen5WFolder *s)
{
    return s->size;
}
