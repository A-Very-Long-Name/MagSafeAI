#pragma once
#include <stdint.h>
/* 1 attached, 0 detached, -1 no matching connector available. */
int ms_cable(void);
int ms_open(void);
void ms_close(void);
int ms_read(void);
int ms_write(int value);
uint32_t ms_error(void);
