/* SPDX-License-Identifier: MIT
 * The narrow LK update_device_tree initrd advertisement action. No memory,
 * reservation inference. Optional eMMC profile supplies the two measured
 * platform selectors needed by stock init. Built against pinned QEMU libfdt.
 */
#include <libfdt.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <errno.h>
#include <string.h>

static int emmc_bootargs(void *fdt, int chosen)
{
    static const char *selectors[] = {
        "androidboot.hardware=tcc803x", "androidboot.mode=emmc"
    };
    int length;
    const char *old = fdt_getprop(fdt, chosen, "bootargs", &length);
    if (!old || length < 1 || old[length - 1] ||
        strlen(old) != (size_t)length - 1) return -FDT_ERR_BADVALUE;
    char *args = malloc(length + 128), *tokens = strdup(old);
    if (!args || !tokens) { free(args); free(tokens); return -FDT_ERR_NOSPACE; }
    memcpy(args, old, length);
    int found[2] = {0, 0}, rc = 0;
    char *save, *token = strtok_r(tokens, " \t\r\n", &save);
    for (; token; token = strtok_r(NULL, " \t\r\n", &save)) {
        for (int i = 0; i < 2; i++) {
            size_t key = strchr(selectors[i], '=') - selectors[i] + 1;
            if (!strncmp(token, selectors[i], key)) {
                if (strcmp(token, selectors[i]) || found[i]++) {
                    rc = -FDT_ERR_BADVALUE;
                    goto done;
                }
            }
        }
    }
    for (int i = 0; i < 2; i++) {
        if (!found[i]) {
            if (*args) strcat(args, " ");
            strcat(args, selectors[i]);
        }
    }
    rc = fdt_setprop_string(fdt, chosen, "bootargs", args);
done:
    free(args); free(tokens);
    return rc;
}

static uint64_t number(const char *s)
{
    char *end;
    errno = 0;
    uint64_t n = strtoull(s, &end, 0);
    if (errno || !*s || *s == '-' || *end) exit(2);
    return n;
}
int main(int argc, char **argv)
{
    if (argc != 5 && (argc != 6 || strcmp(argv[5], "--emmc-boot"))) return 2;
    uint64_t start = number(argv[3]), size = number(argv[4]);
    if (!size || start > UINT32_MAX || size > UINT32_MAX - start) return 2;
    FILE *in = fopen(argv[1], "rb");
    if (!in || fseek(in, 0, SEEK_END)) return 2;
    long length = ftell(in);
    if (length < 40 || length > 16 * 1024 * 1024 || fseek(in, 0, SEEK_SET)) return 2;
    void *original = malloc(length), *fdt = malloc(length + 4096);
    if (!original || !fdt || fread(original, 1, length, in) != (size_t)length) return 2;
    fclose(in);
    int rc = fdt_check_full(original, length);
    if (!rc) rc = fdt_open_into(original, fdt, length + 4096);
    int chosen = rc ? rc : fdt_path_offset(fdt, "/chosen");
    if (chosen < 0) rc = chosen;
    if (!rc && argc == 6) rc = emmc_bootargs(fdt, chosen);
    if (!rc) rc = fdt_setprop_u32(fdt, chosen, "linux,initrd-start", start);
    if (!rc) rc = fdt_setprop_u32(fdt, chosen, "linux,initrd-end", start + size);
    if (!rc) rc = fdt_pack(fdt);
    if (rc) { fprintf(stderr, "%s\n", fdt_strerror(rc)); return 1; }
    /* Refuse overwriting firmware or an earlier artifact. */
    FILE *out = fopen(argv[2], "wbx");
    if (!out) return 2;
    size_t total = fdt_totalsize(fdt);
    int failed = fwrite(fdt, 1, total, out) != total;
    if (fclose(out)) failed = 1;
    free(original); free(fdt);
    return failed;
}
