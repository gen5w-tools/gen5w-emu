/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef GEN5W_FOLDER_H
#define GEN5W_FOLDER_H

typedef struct Gen5WFolder Gen5WFolder;

Gen5WFolder *gen5w_folder_open(const char *path, Error **errp);
void gen5w_folder_close(Gen5WFolder *folder);
int64_t gen5w_folder_size(Gen5WFolder *folder);
int gen5w_folder_read(Gen5WFolder *folder, uint64_t offset, size_t size,
                      uint8_t *buffer);
int gen5w_folder_write(Gen5WFolder *folder, uint64_t offset, size_t size,
                       const uint8_t *buffer);
int gen5w_folder_flush(Gen5WFolder *folder, Error **errp);

#endif
