#pragma once
#include <stddef.h>
#include <stdint.h>

#ifdef __APPLE__
#include <sys/types.h>

// The macOS SDK exposes the libarchive library but not its public headers.
struct archive;
struct archive_entry;
struct archive *archive_read_new(void);
int archive_read_support_format_tar(struct archive *);
int archive_read_next_header(struct archive *, struct archive_entry **);
int archive_read_free(struct archive *);
const char *archive_error_string(struct archive *);
const char *archive_entry_pathname(struct archive_entry *);
const char *archive_entry_hardlink(struct archive_entry *);
int64_t archive_entry_size(struct archive_entry *);
int archive_read_open_filename(struct archive *, const char *, size_t);
ssize_t archive_read_data(struct archive *, void *, size_t);
mode_t archive_entry_filetype(struct archive_entry *);
#else
#include <archive.h>
#include <archive_entry.h>
#endif

void gen5w_sha224(const void *bytes, size_t size, uint8_t digest[28]);
